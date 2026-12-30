"""HTTP adapters for official APIs and third-party Chat Completions gateways."""
import http.client
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar

from settings import (
    DEFAULT_MODELS,
    custom_endpoint,
    llm_retries,
    llm_stop_first_object,
    llm_stream,
    llm_timeout,
    validate_model_name,
)


_remaining = ContextVar("repair_time_remaining", default=None)


@contextmanager
def model_deadline(check):
    """Share one wall-clock budget across transport retries, without affecting other sessions."""
    token = _remaining.set(check)
    try:
        yield
    finally:
        _remaining.reset(token)


def _bounded(seconds):
    check = _remaining.get()
    return min(seconds, check()) if check else seconds

RETRYABLE_HTTP_CODES = {408, 429, 500, 502, 503, 504}


class ModelResponseError(ValueError):
    """An invalid model response, distinct from transport/configuration errors."""
    def __init__(self, message, attempts):
        super().__init__(message)
        self.attempts = attempts


class _RetryableStreamError(RuntimeError):
    """Transient upstream/overload error delivered inside an HTTP 200 SSE stream."""


_TRANSIENT_STREAM_ERROR_MARKERS = (
    "upstream_error",
    "overloaded",
    "rate_limit",
    "server_error",
    "service_unavailable",
    "bad_gateway",
    "gateway_timeout",
    "timeout",
    "try again",
    "temporarily unavailable",
)


def _decode_object(output):
    """Accept a JSON object, including a single fenced object from a model."""
    if not isinstance(output, str) or not output.strip():
        raise ValueError("模型返回了空内容")
    content = output.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", content, re.I)
    if fenced:
        content = fenced.group(1).strip()
    # deepseek-flash has returned this exact closing tool-protocol trailer in
    # message.content despite response_format=json_object. Remove only the
    # known, fully closed trailer, then strictly parse the entire remainder.
    # Never accept arbitrary XML, prose or a second JSON object after it.
    content = re.sub(r'</｜｜DSML｜｜ parameter>\s*</｜｜DSML｜｜ invoke>\s*</｜｜DSML｜｜ calls>\s*\Z', '', content).strip()
    try:
        value = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(f"模型响应不是单个完整JSON对象：{exc.msg}（第{exc.lineno}行第{exc.colno}列）") from exc
    if not isinstance(value, dict):
        raise ValueError("模型返回的 JSON 必须是对象")
    return value


def _extract_delta_text(delta_content):
    if isinstance(delta_content, str):
        return delta_content
    if isinstance(delta_content, list):
        parts = []
        for item in delta_content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


class _FirstJsonObjectTracker:
    """Incrementally track the first balanced top-level JSON object in streamed text."""

    def __init__(self):
        self.buf = []
        self.total_len = 0
        self.start_idx = None
        self.completed_end = None
        self.depth = 0
        self.in_string = False
        self.escaped = False
        self.saw_trailing_payload = False

    def feed(self, piece: str) -> bool:
        """Feed a streamed text chunk. Return True if trailing data after object #1 started."""
        if not piece:
            return False
        base = self.total_len
        self.buf.append(piece)
        self.total_len += len(piece)
        for offset, ch in enumerate(piece):
            idx = base + offset
            if self.completed_end is not None:
                if ch in " \t\r\n`":
                    continue
                self.saw_trailing_payload = True
                return True
            if self.start_idx is None:
                if ch == "{":
                    self.start_idx = idx
                    self.depth = 1
                continue
            if self.in_string:
                if self.escaped:
                    self.escaped = False
                elif ch == "\\":
                    self.escaped = True
                elif ch == '"':
                    self.in_string = False
                continue
            if ch == '"':
                self.in_string = True
            elif ch == "{":
                self.depth += 1
            elif ch == "}":
                self.depth -= 1
                if self.depth == 0:
                    self.completed_end = idx + 1
        return False

    def first_object_text(self) -> str:
        full = "".join(self.buf)
        if self.start_idx is not None and self.completed_end is not None:
            return full[self.start_idx:self.completed_end]
        return full


def _trim_first_json_object_if_concatenated(text: str) -> str:
    """Extract the first complete JSON object if a model concatenated multiple objects."""
    if not isinstance(text, str) or not text.strip():
        return text
    tracker = _FirstJsonObjectTracker()
    tracker.feed(text)
    if tracker.completed_end is not None and tracker.saw_trailing_payload:
        return tracker.first_object_text()
    return text


def _read_sse_chat_completion(response, *, stop_first_object=False):
    """Consume an OpenAI-compatible SSE stream and reassemble a standard response dict."""
    content_parts = []
    finish_reason = ""
    usage = None
    model_name = ""
    raw_non_sse_lines = []
    saw_sse = False
    tracker = _FirstJsonObjectTracker() if stop_first_object else None
    truncated_early = False

    for raw_line in response:
        if _remaining.get():
            _remaining.get()()
        line = raw_line.decode("utf-8", "replace").strip()
        if not line:
            continue
        if line.startswith(":"):
            # SSE keep-alive comment heartbeat
            saw_sse = True
            continue
        if line.startswith("data:"):
            saw_sse = True
            data_str = line[5:].strip()
            if not data_str:
                continue
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("error"):
                err_text = json.dumps(chunk["error"], ensure_ascii=False)[:1000]
                msg = f"模型流式响应返回错误: {err_text}"
                if any(marker in err_text.lower() for marker in _TRANSIENT_STREAM_ERROR_MARKERS):
                    raise _RetryableStreamError(msg)
                raise RuntimeError(msg)
            if chunk.get("model") and not model_name:
                model_name = str(chunk["model"])
            if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                usage = chunk["usage"]
            choices = chunk.get("choices") or []
            if choices and isinstance(choices[0], dict):
                choice0 = choices[0]
                if choice0.get("finish_reason"):
                    finish_reason = str(choice0["finish_reason"])
                delta = choice0.get("delta")
                piece = ""
                if isinstance(delta, dict):
                    piece = _extract_delta_text(delta.get("content"))
                elif isinstance(choice0.get("message"), dict):
                    piece = _extract_delta_text(choice0["message"].get("content"))
                if piece:
                    content_parts.append(piece)
                    if tracker is not None and tracker.feed(piece):
                        truncated_early = True
                        finish_reason = "stop"
                        break
        elif not saw_sse:
            raw_non_sse_lines.append(line)

    if not saw_sse and raw_non_sse_lines:
        # Some gateways ignore stream=true and return a single JSON object.
        data = json.loads("\n".join(raw_non_sse_lines))
        if stop_first_object and isinstance(data, dict):
            choices = data.get("choices") or []
            if choices and isinstance(choices[0], dict) and isinstance(choices[0].get("message"), dict):
                msg_content = choices[0]["message"].get("content")
                if isinstance(msg_content, str):
                    choices[0]["message"]["content"] = _trim_first_json_object_if_concatenated(msg_content)
        return data

    if saw_sse and not content_parts and not finish_reason:
        raise http.client.IncompleteRead(b"")

    final_content = tracker.first_object_text() if (truncated_early and tracker is not None) else "".join(content_parts)
    assembled = {
        "choices": [{
            "finish_reason": finish_reason or "stop",
            "message": {"role": "assistant", "content": final_content},
        }],
    }
    if model_name:
        assembled["model"] = model_name
    if usage is not None:
        assembled["usage"] = usage
    if truncated_early:
        assembled["v2_stream_truncated_first_object"] = True
    return assembled


def _should_use_stream(provider):
    if provider == "gemini":
        return False
    mode = llm_stream()
    if mode == "false":
        return False
    # In "auto" and "true", stream OpenAI-compatible chat completions so long
    # thinking/large-DOM responses stay alive via SSE chunks instead of blocking
    # on a single non-streaming HTTP read.
    return provider in {"custom", "deepseek", "gpt"}


def _post(url, payload, headers):
    timeout = llm_timeout()
    retries = llm_retries()
    stop_first = llm_stop_first_object()
    req_payload = dict(payload)
    want_stream = bool(req_payload.get("stream"))
    last_exc = None
    transport_attempt = 0
    stream_fallbacks = 0

    while True:
        request_timeout = _bounded(timeout)
        data = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
        accept = "text/event-stream, application/json" if want_stream else "application/json"
        # Identify this application explicitly: some API gateways reject urllib's
        # default Python-urllib User-Agent before the request reaches the model.
        req = urllib.request.Request(url, data=data, headers={
            "User-Agent": "ai-rpa-prototype/0.1", "Accept": accept, **headers}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=request_timeout) as response:
                content_type = (response.headers.get("Content-Type") or "").lower()
                if want_stream or "text/event-stream" in content_type:
                    return _read_sse_chat_completion(response, stop_first_object=stop_first)
                res_obj = json.load(response)
                if stop_first and isinstance(res_obj, dict):
                    choices = res_obj.get("choices") or []
                    if choices and isinstance(choices[0], dict) and isinstance(choices[0].get("message"), dict):
                        msg_content = choices[0]["message"].get("content")
                        if isinstance(msg_content, str):
                            choices[0]["message"]["content"] = _trim_first_json_object_if_concatenated(msg_content)
                return res_obj
        except urllib.error.HTTPError as exc:
            detail = exc.read(1500).decode("utf-8", "replace")
            if want_stream and stream_fallbacks < 2 and exc.code in {400, 422} and (
                "stream_options" in detail.lower() or "stream" in detail.lower()
            ):
                # Graceful fallback if a third-party gateway rejects stream_options or stream=true.
                stream_fallbacks += 1
                if "stream_options" in req_payload and "stream_options" in detail.lower():
                    req_payload.pop("stream_options", None)
                else:
                    req_payload.pop("stream", None)
                    req_payload.pop("stream_options", None)
                    want_stream = False
                last_exc = RuntimeError(f"模型 API 返回 HTTP {exc.code}: {detail}")
                continue
            if exc.code in RETRYABLE_HTTP_CODES and transport_attempt < retries:
                transport_attempt += 1
                last_exc = RuntimeError(f"模型 API 返回 HTTP {exc.code}: {detail}")
                time.sleep(_bounded(min(6.0, 1.5 * transport_attempt)))
                continue
            raise RuntimeError(f"模型 API 返回 HTTP {exc.code}: {detail}") from exc
        except (
            _RetryableStreamError,
            TimeoutError,
            socket.timeout,
            urllib.error.URLError,
            http.client.HTTPException,
            ConnectionError,
            ssl.SSLError,
            OSError,
        ) as exc:
            last_exc = exc
            if transport_attempt < retries:
                transport_attempt += 1
                time.sleep(_bounded(min(6.0, 1.5 * transport_attempt)))
                continue
            raise


def ask_json(provider, api_key, model, system, user, screenshot_b64=None, *, on_usage=None):
    # JSON mode providers require an explicit format instruction regardless of
    # whether a particular DOM happens to contain the token "json".
    system = system + '\nReturn exactly one valid JSON object. Do not append DSML/XML tool-call tags.'
    if provider not in DEFAULT_MODELS:
        raise ValueError("仅支持 deepseek、gpt、gemini、custom（第三方 OpenAI 兼容接口）")
    if not api_key:
        raise ValueError("请提供模型 API Key")
    model = model or DEFAULT_MODELS[provider]
    validate_model_name(provider, model)
    endpoint = custom_endpoint() if provider == "custom" else (
        "https://api.deepseek.com/chat/completions" if provider == "deepseek"
        else "https://api.openai.com/v1/chat/completions")
    use_stream = _should_use_stream(provider)
    last_error = None
    attempts = []
    for attempt in range(2):
        retry_note = ("\n\n上次响应无法解析。请只输出一个完整且简短的 JSON 对象，"
                      "不要使用 Markdown，不要附加解释，不要连续输出多个对象。具体错误：" + str(last_error) if attempt else "")
        # Reasoning models count hidden reasoning against the completion budget.
        # A short visible JSON object can therefore still end with `length`.
        output_budget = (8192 if attempt == 0 else 16384) if provider in {"deepseek", "custom"} else (
            4096 if attempt == 0 else 8192)
        if provider == "gemini":
            parts = [{"text": system + "\n\n" + user + retry_note}]
            if screenshot_b64:
                parts.append({"inline_data": {"mime_type": "image/png", "data": screenshot_b64}})
            result = _post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                {"contents": [{"role": "user", "parts": parts}],
                 "generationConfig": {"responseMimeType": "application/json",
                                      "temperature": 0.1, "maxOutputTokens": output_budget}},
                {"Content-Type": "application/json", "x-goog-api-key": api_key},
            )
            candidates = result.get("candidates") or []
            item = candidates[0] if candidates else {}
            output = "".join(p.get("text", "") for p in item.get("content", {}).get("parts", []))
            finish_reason = item.get("finishReason", "")
        else:
            content = [{"type": "text", "text": user + retry_note}]
            if screenshot_b64:
                content.append({"type": "image_url", "image_url": {
                    "url": "data:image/png;base64," + screenshot_b64, "detail": "low"}})
            output_limit = ({"max_tokens": output_budget} if provider in {"deepseek", "custom"}
                            else {"max_completion_tokens": output_budget})
            payload = {
                "model": model, "temperature": 0.1, **output_limit,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": content if screenshot_b64
                              else user + retry_note}],
            }
            if use_stream:
                payload["stream"] = True
                payload["stream_options"] = {"include_usage": True}
            result = _post(
                endpoint,
                payload,
                {"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
            )
            choices = result.get("choices") or []
            item = choices[0] if choices else {}
            output = item.get("message", {}).get("content")
            finish_reason = item.get("finish_reason", "")
        if on_usage is not None:
            on_usage(result.get("usage") or result.get("usageMetadata") or {})
        try:
            if str(finish_reason).lower() in ("length", "max_tokens"):
                raise ValueError("模型输出达到长度限制，JSON 被截断")
            return _decode_object(output)
        except ValueError as exc:
            last_error = exc
            attempts.append({'attempt': attempt+1, 'output': output,
                             'finish_reason': finish_reason, 'error': str(exc)})
    raise ModelResponseError(f"模型连续两次未返回合法JSON：{last_error}。请仅返回一个完整JSON对象。", attempts) from last_error
