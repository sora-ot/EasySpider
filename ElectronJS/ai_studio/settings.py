"""Small, v2-only configuration layer for local model calls."""
from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from dom_pruner import (
    PRUNE_MODES,
    PRUNE_RULE_ORDER,
    parse_prune_rules,
    resolve_prune_config,
)

from project_paths import ROOT, LEGACY

ENV_FILE = ROOT / ".env"
DEFAULT_MODELS = {
    "deepseek": "deepseek-flash",
    "gpt": "gpt-4o-mini",
    "gemini": "gemini-2.5-flash",
    "custom": "",
}
KEY_NAMES = {"deepseek": "DEEPSEEK_API_KEY", "gpt": "OPENAI_API_KEY",
             "gemini": "GEMINI_API_KEY", "custom": "CUSTOM_API_KEY"}
MAX_PLAN_TURNS = 15
MAX_USER_MESSAGE_CHARS = 1000
DOM_MODES = {"interactive", "initial", "single_shot"}
DOM_PRUNE_MODES = set(PRUNE_MODES)
DOM_PRUNE_RULES = PRUNE_RULE_ORDER
REPAIR_MODES = (
    "off",
    "hybrid",
    "adaptive",
    "full",
    "single_patch",
    "no_snapshot",
    "baseline_rewrite",
)
MAX_REPAIR_ROUNDS = 5


def read_env(path=ENV_FILE):
    values = {}
    if path == ENV_FILE and not path.exists():
        path = LEGACY / ".env"
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip().strip('"').strip("'")
    return values


def setting(name, env=None):
    values = env if env is not None else read_env()
    return os.environ.get(name) or values.get(name, "")


def validate_model_name(provider, model):
    pattern = r"[A-Za-z0-9._:/-]{1,200}" if provider == "custom" else r"[A-Za-z0-9._-]{1,100}"
    if not re.fullmatch(pattern, model):
        raise ValueError("模型名格式无效")


def custom_endpoint(env=None):
    value = setting("CUSTOM_BASE_URL", env).strip().rstrip("/")
    error = "CUSTOM_BASE_URL 必须为有效的 HTTP(S) API 地址，不能包含账号密码、查询参数或片段"
    try:
        parts = urlsplit(value)
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.query or parts.fragment or "\\" in value
                or re.search(r"\s|[\x00-\x1f\x7f]", value)):
            raise ValueError
    except ValueError:
        raise ValueError(error) from None
    return value if parts.path.endswith("/chat/completions") else value + "/chat/completions"


def resolve_model_config(data, env=None):
    values = env if env is not None else read_env()
    provider = (data.get("provider") or setting("AI_RPA_PROVIDER", values) or "deepseek").strip()
    if provider not in DEFAULT_MODELS:
        raise ValueError("仅支持 deepseek、gpt、gemini、custom")
    model = (data.get("model") or setting("AI_RPA_MODEL", values)
             or DEFAULT_MODELS[provider]).strip()
    if provider != (setting("AI_RPA_PROVIDER", values) or "deepseek") and not data.get("model"):
        model = DEFAULT_MODELS[provider]
    key = (data.get("api_key") or setting(KEY_NAMES[provider], values)).strip()
    validate_model_name(provider, model)
    if provider == "custom":
        custom_endpoint(values)
    return provider, key, model


def max_actions(env=None):
    try:
        amount = int(setting("AI_RPA_MAX_ACTIONS", env) or 30)
    except ValueError as exc:
        raise ValueError("AI_RPA_MAX_ACTIONS 必须为正整数") from exc
    if amount < 1:
        raise ValueError("AI_RPA_MAX_ACTIONS 必须为正整数")
    return amount


def dom_mode(env=None):
    value = (setting("AI_RPA_DOM_MODE", env) or "interactive").strip().lower()
    if value not in DOM_MODES:
        raise ValueError("AI_RPA_DOM_MODE 只能是 interactive、initial 或 single_shot")
    return value


def dom_prune(env=None):
    raw = setting("AI_RPA_DOM_PRUNE", env).strip().lower()
    if not raw:
        return "custom" if dom_prune_rules(env) else "none"
    if raw not in DOM_PRUNE_MODES:
        raise ValueError("AI_RPA_DOM_PRUNE 只能是 none、css_only、safe_clean 或 custom")
    return raw


def dom_prune_rules(env=None):
    raw = setting("AI_RPA_DOM_PRUNE_RULES", env).strip()
    return parse_prune_rules(raw) if raw else ()


def dom_prune_threshold(env=None):
    raw = setting("AI_RPA_DOM_PRUNE_THRESHOLD", env).strip()
    if not raw:
        return 0
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError("AI_RPA_DOM_PRUNE_THRESHOLD 必须为非负整数") from exc
    if value < 0:
        raise ValueError("AI_RPA_DOM_PRUNE_THRESHOLD 必须为非负整数")
    return value


def dom_prune_config(env=None):
    raw_mode = setting("AI_RPA_DOM_PRUNE", env).strip().lower()
    rules = dom_prune_rules(env)
    threshold = dom_prune_threshold(env)
    mode = raw_mode if raw_mode else None
    return resolve_prune_config(mode, rules=rules or None, threshold=threshold)


MAX_CONFIGURABLE_KEEP_RECENT = 30


def keep_recent_max(env=None):
    try:
        amount = int(setting("AI_RPA_KEEP_RECENT_MAX", env) or 6)
    except ValueError as exc:
        raise ValueError(f"AI_RPA_KEEP_RECENT_MAX 必须为 1 到 {MAX_CONFIGURABLE_KEEP_RECENT} 的整数") from exc
    if not 1 <= amount <= MAX_CONFIGURABLE_KEEP_RECENT:
        raise ValueError(f"AI_RPA_KEEP_RECENT_MAX 必须为 1 到 {MAX_CONFIGURABLE_KEEP_RECENT} 的整数")
    return amount


def strict_verified(env=None):
    value = (setting("AI_RPA_STRICT_VERIFIED", env) or "false").strip().lower()
    return value in {"1", "true", "yes", "on"}


def validate_repair_mode(value) -> str:
    mode = str(value or "").strip().lower()
    if mode not in REPAIR_MODES:
        allowed = "、".join(REPAIR_MODES)
        raise ValueError(f"AI_RPA_REPAIR_MODE 只能是 {allowed}")
    return mode


def repair_mode(env=None) -> str:
    raw = setting("AI_RPA_REPAIR_MODE", env).strip().lower()
    if not raw:
        return "hybrid"
    return validate_repair_mode(raw)


def validate_repair_max_rounds(value) -> int:
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"AI_RPA_REPAIR_MAX_ROUNDS 必须为 1 到 {MAX_REPAIR_ROUNDS} 的整数")
    try:
        amount = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"AI_RPA_REPAIR_MAX_ROUNDS 必须为 1 到 {MAX_REPAIR_ROUNDS} 的整数") from exc
    if not 1 <= amount <= MAX_REPAIR_ROUNDS:
        raise ValueError(f"AI_RPA_REPAIR_MAX_ROUNDS 必须为 1 到 {MAX_REPAIR_ROUNDS} 的整数")
    return amount


def repair_max_rounds(env=None) -> int:
    raw = setting("AI_RPA_REPAIR_MAX_ROUNDS", env).strip()
    if not raw:
        return 3
    return validate_repair_max_rounds(raw)


def maintenance_options(env=None):
    values = read_env() if env is None else env
    def integer(name, default, upper, lower=1):
        raw = setting(name, values).strip() or str(default)
        if not raw.isdecimal() or not lower <= int(raw) <= upper:
            raise ValueError(f"{name} 需要 {lower} 到 {upper} 的整数")
        return int(raw)
    key = "AI_RPA_ALLOW_REEXPLORATION"
    return dict(allow_exploration=_parse_bool_setting(key, setting(key, values), default=True),
                max_actions=integer("AI_RPA_REEXPLORATION_STEPS", 12, 100),
                max_explorations=integer("AI_RPA_MAX_REEXPLORATIONS", 2, 5, 0),
                timeout=integer("AI_RPA_MAINTENANCE_TIMEOUT", 600, 3600, 60))


def _parse_bool_setting(name: str, raw: str, *, default: bool) -> bool:
    text = raw.strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} 必须为布尔值（true/false）")


def auto_repair_on_replay(env=None) -> bool:
    return _parse_bool_setting(
        "AI_RPA_AUTO_REPAIR_ON_REPLAY",
        setting("AI_RPA_AUTO_REPAIR_ON_REPLAY", env),
        default=False,
    )


def replay_diagnostic(env=None) -> bool:
    raw = setting("AI_RPA_REPLAY_DIAGNOSTIC", env)
    if raw.strip():
        return _parse_bool_setting("AI_RPA_REPLAY_DIAGNOSTIC", raw, default=True)
    return repair_mode(env) != "off"


DEFAULT_LLM_TIMEOUT = 180
MIN_LLM_TIMEOUT = 10
MAX_LLM_TIMEOUT = 900
DEFAULT_LLM_RETRIES = 2
MAX_LLM_RETRIES = 5
LLM_STREAM_MODES = {"auto", "true", "false"}


def llm_timeout(env=None) -> int:
    raw = setting("AI_RPA_LLM_TIMEOUT", env).strip()
    if not raw:
        return DEFAULT_LLM_TIMEOUT
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"AI_RPA_LLM_TIMEOUT 必须为 {MIN_LLM_TIMEOUT} 到 {MAX_LLM_TIMEOUT} 的整数秒") from exc
    if not MIN_LLM_TIMEOUT <= value <= MAX_LLM_TIMEOUT:
        raise ValueError(f"AI_RPA_LLM_TIMEOUT 必须为 {MIN_LLM_TIMEOUT} 到 {MAX_LLM_TIMEOUT} 的整数秒")
    return value


def llm_retries(env=None) -> int:
    raw = setting("AI_RPA_LLM_RETRIES", env).strip()
    if not raw:
        return DEFAULT_LLM_RETRIES
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"AI_RPA_LLM_RETRIES 必须为 0 到 {MAX_LLM_RETRIES} 的整数") from exc
    if not 0 <= value <= MAX_LLM_RETRIES:
        raise ValueError(f"AI_RPA_LLM_RETRIES 必须为 0 到 {MAX_LLM_RETRIES} 的整数")
    return value


def llm_stream(env=None) -> str:
    raw = setting("AI_RPA_LLM_STREAM", env).strip().lower()
    if not raw or raw == "auto":
        return "auto"
    if raw in {"1", "true", "yes", "on"}:
        return "true"
    if raw in {"0", "false", "no", "off"}:
        return "false"
    raise ValueError("AI_RPA_LLM_STREAM 只能是 auto、true 或 false")


def llm_stop_first_object(env=None) -> bool:
    return _parse_bool_setting(
        "AI_RPA_LLM_STOP_FIRST_OBJECT",
        setting("AI_RPA_LLM_STOP_FIRST_OBJECT", env),
        default=False,
    )


def public_config(env=None):
    values = env if env is not None else read_env()
    provider = setting("AI_RPA_PROVIDER", values) or "deepseek"
    if provider not in DEFAULT_MODELS:
        provider = "deepseek"
    prune_cfg = dom_prune_config(values)
    return {
        "provider": provider,
        "model": setting("AI_RPA_MODEL", values) or DEFAULT_MODELS[provider],
        "configured_keys": {p: bool(setting(name, values)) for p, name in KEY_NAMES.items()},
        "custom_base_url_configured": bool(setting("CUSTOM_BASE_URL", values).strip()),
        "max_actions": max_actions(values),
        "dom_mode": dom_mode(values),
        "dom_prune": prune_cfg.mode,
        "dom_prune_rules": list(prune_cfg.rules),
        "dom_prune_threshold": prune_cfg.threshold,
        "keep_recent_max": keep_recent_max(values),
        "strict_verified": strict_verified(values),
        "repair_mode": repair_mode(values),
        "maintenance": maintenance_options(values),
        "repair_max_rounds": repair_max_rounds(values),
        "auto_repair_on_replay": auto_repair_on_replay(values),
        "replay_diagnostic": replay_diagnostic(values),
        "llm_timeout": llm_timeout(values),
        "llm_retries": llm_retries(values),
        "llm_stream": llm_stream(values),
        "llm_stop_first_object": llm_stop_first_object(values),
        "max_plan_turns": MAX_PLAN_TURNS,
        "max_user_message_chars": MAX_USER_MESSAGE_CHARS,
    }
