"""Small compiler-owned actions executed inside the unchanged native executor.

This file is loaded by absolute path by native custom nodes. Only the payload
contains model-selected XPath/JavaScript; Python itself is fixed application
code. Artifacts are written relative to the isolated execution sandbox.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from pathlib import Path


_TRANSIENT_NAV_MARKERS = (
    'execution context was destroyed',
    'cannot find context with specified id',
    'frame was detached',
    'target frame was detached',
    'inspected target navigated or closed',
    'stale element reference',
)


_FAST_INPUT_THRESHOLD = 15
_SEND_KEYS_CHUNK_SIZE = 12
_FAST_FILL_JS = '''
const el = arguments[0];
const val = arguments[1];
const tag = (el.tagName || '').toLowerCase();
const type = (el.getAttribute('type') || el.type || 'text').toLowerCase();
const okInput = tag === 'textarea' || (tag === 'input' && /^(text|search|email|url|tel|password|number|)$/i.test(type));
if (!okInput) return false;
const prev = el.value;
el.focus();
const proto = tag === 'textarea'
  ? window.HTMLTextAreaElement.prototype
  : window.HTMLInputElement.prototype;
const desc = Object.getOwnPropertyDescriptor(proto, 'value');
if (desc && desc.set) {
  desc.set.call(el, val);
} else {
  el.value = val;
}
if (el._valueTracker && typeof el._valueTracker.setValue === 'function') {
  el._valueTracker.setValue(prev);
}
try {
  el.dispatchEvent(new InputEvent('input', { bubbles: true, cancelable: true, data: val, inputType: 'insertText' }));
} catch (_) {
  el.dispatchEvent(new Event('input', { bubbles: true }));
}
el.dispatchEvent(new Event('change', { bubbles: true }));
return el.value === val;
'''


def _send_keys_chunked(element, text: str, chunk_size: int = _SEND_KEYS_CHUNK_SIZE) -> None:
    """Split long send_keys calls into small chunks so Playwright's per-call timeout is never hit."""
    for start in range(0, len(text), chunk_size):
        element.send_keys(text[start:start + chunk_size])


def _is_transient_navigation_error(exc: Exception) -> bool:
    msg = f'{type(exc).__name__}: {exc}'.lower()
    return any(marker in msg for marker in _TRANSIENT_NAV_MARKERS)


def _in_v2_sandbox() -> bool:
    if os.environ.get('AI_RPA_V2_SANDBOX') == '1':
        return True
    try:
        sandbox_root = Path(os.environ.get('EASYSPIDER_STUDIO_DATA', Path(__file__).parent)) / 'executor_sandbox'
        return Path.cwd().resolve().is_relative_to(sandbox_root)
    except Exception:
        return False


def _journal(record):
    if not _in_v2_sandbox():
        return
    with Path('v2_events.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(record, ensure_ascii=False, default=str) + '\n')


def _capture_dom_snapshot(browser, *, step_id=None, op='', error='', filename='failure_snapshot.json', overwrite=False, failure=None):
    if not _in_v2_sandbox():
        return False
    target = Path(filename)
    if target.exists() and not overwrite:
        return False
    try:
        v2_dir = str(Path(__file__).resolve().parent)
        if v2_dir not in sys.path:
            sys.path.insert(0, v2_dir)
        from dom_pruner import CAPTURE_MODULAR_PRUNED, PRUNE_RULE_ORDER

        data = browser.execute_script(
            CAPTURE_MODULAR_PRUNED,
            list(PRUNE_RULE_ORDER),
            0,
            'safe_clean',
        )
        payload = {
            'step_id': step_id,
            'op': op,
            'error': error,
            'url': data.get('url', ''),
            'title': data.get('title', ''),
            'raw_html': data.get('raw_html', ''),
            'pruned_html': data.get('pruned_html', ''),
            'prune_metrics': data.get('prune_metrics', {}),
        }
    except Exception:
        try:
            raw_html = browser.execute_script('return document.documentElement ? document.documentElement.outerHTML : "";')
            url = browser.execute_script('return location.href;')
            title = browser.execute_script('return document.title;')
        except Exception:
            raw_html, url, title = '', '', ''
        payload = {
            'step_id': step_id,
            'op': op,
            'error': error,
            'url': url,
            'title': title,
            'raw_html': raw_html,
            'pruned_html': raw_html,
            'prune_metrics': {},
        }
    path = getattr(browser, '_active_frame_path', None)
    if path is not None:
        resolution = getattr(browser, 'frame_resolution', [])
        reached = sum(bool(r.get("matched")) for r in resolution)
        payload.update(frame_path=path, snapshot_path=path[:reached], frame_resolution=resolution,
                       main_url=browser.current_url,
                       failure_type=getattr(failure, 'kind', 'ELEMENT_NOT_FOUND' if 'ZERO_MATCH' in error else ''),
                       failed_level=getattr(failure, 'level', None))
    if not path and not getattr(browser, "iframe_env", False):
        # Keep sibling documents separate. A child is never part of the parent XPath tree.
        try:
            from frame_observation import FrameObservation
            _, view = FrameObservation(browser, "safe_clean", budget=60000).capture(({}, {}))
            if view.get("frames"):
                payload["frames"] = view["frames"]
        except Exception as exc:
            payload["frame_observation_error"] = str(exc)[:200]
    target.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return True


def execute(executor, payload):
    try:
        from playwright_driver import By, Keys
    except ImportError:
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
    action = json.loads(base64.b64decode(payload).decode('utf-8'))
    browser = executor.browser
    op = action['op']
    step_id = action.get('step_id')
    def locators():
        from utils import replace_field_values
        for raw in [action.get('xpath', '//body'), *action.get('fallback_xpaths', [])]:
            yield replace_field_values(raw, executor.outputParameters, executor)

    def target():
        for rank, path in enumerate(locators()):
            hits = browser.find_elements(By.XPATH, path)
            if hits:
                if rank:
                    executor.print_and_log(f"XPath fallback {rank}: {path}")
                return path, hits[0]
        raise ValueError(f"Element not found: xpath={action.get('xpath')}")

    try:
        if op == 'load_inputs':
            v2_dir = str(Path(__file__).resolve().parent)
            if v2_dir not in sys.path:
                sys.path.insert(0, v2_dir)
            from generic_runtime import read_input_file, resolve_input_path

            declared = dict(action.get('inputs') or {})
            param_nodes = dict(action.get('param_nodes') or {})
            procedure = getattr(executor, 'procedure', None) or []
            service = getattr(executor, 'service', None) or {}
            service_excel = str(service.get('inputExcel', '') or '').strip()

            resolved_sources = {}
            for alias, default_src in declared.items():
                chosen = str(default_src or '').strip()
                holder_id = param_nodes.get(alias)
                overridden_by_param = False
                if isinstance(holder_id, int) and 0 <= holder_id < len(procedure):
                    raw_text = str(procedure[holder_id].get('parameters', {}).get('textList', '') or '')
                    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
                    if lines:
                        if lines[0] != chosen:
                            overridden_by_param = True
                        chosen = lines[0]
                if len(declared) == 1 and service_excel and not overridden_by_param:
                    chosen = service_excel
                resolved_sources[alias] = chosen

            loaded = {}
            summary = {}
            for alias, raw_src in resolved_sources.items():
                file_path = resolve_input_path(raw_src, allow_external_paths=True)
                rows = read_input_file(file_path)
                loaded[alias] = rows
                summary[alias] = {'path': str(file_path), 'rows': len(rows)}
                log_fn = getattr(executor, 'print_and_log', None)
                msg = f'已加载输入表格 {alias}: {file_path} ({len(rows)} 行)'
                if callable(log_fn):
                    log_fn(msg)
                else:
                    print(msg, flush=True)

            executor._v2_inputs_data = loaded
            browser.execute_script(
                'window.rpa = window.rpa || {}; window.rpa.inputs = arguments[0];',
                loaded,
            )
            result = summary
        elif op == 'step_probe':
            target_op = action.get('target_op', '')
            scope_id = action.get('scope_id')
            for rank, path in enumerate(locators()):
                if action.get("legacy_iframe") and not scope_id:
                    # The old native scanner enters the first matching child.
                    browser.switch_to.default_content()
                    if not browser.find_elements(By.XPATH, path, iframe=True):
                        probe = {"matched": 0, "visible": False}
                        continue
                probe = browser.execute_script(
                    '''
                    const scopeId = arguments[0];
                    const xpath = scopeId && arguments[1].startsWith("/") ? "." + arguments[1] : arguments[1];
                    const root = scopeId ? (window.__rpa_scopes && window.__rpa_scopes[scopeId]) : document;
                    if (!root) return { matched: 0, visible: false, url: location.href, missing_scope: true };
                    const snap = document.evaluate(xpath, root, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
                    const matched = snap.snapshotLength;
                    let visible = false;
                    let firstTag = '';
                    let firstText = '';
                    if (matched > 0) {
                      const el = snap.snapshotItem(0);
                      firstTag = (el && el.tagName) ? el.tagName.toLowerCase() : '';
                      firstText = (el && el.textContent ? el.textContent.trim() : '').slice(0, 80);
                      if (el && el.nodeType === 1) {
                        const cs = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        const isTransparentCheckable = firstTag === 'input'
                          && /^(checkbox|radio)$/i.test((el.getAttribute('type') || el.type || '').trim());
                        const opacityOk = isTransparentCheckable ? true : (cs.opacity !== '0');
                        visible = cs.display !== 'none' && cs.visibility !== 'hidden' && cs.visibility !== 'collapse'
                                  && opacityOk && cs.pointerEvents !== 'none'
                                  && (rect.width > 0 || rect.height > 0);
                      }
                    }
                    return { matched, visible, first_tag: firstTag, first_text: firstText, url: location.href, missing_scope: false };
                    ''',
                    scope_id,
                    path,
                )
                if probe.get('matched') or probe.get('missing_scope'):
                    break
            matched = int(probe.get('matched', 0))
            visible = bool(probe.get('visible', False))
            err = ''
            if probe.get('missing_scope'):
                err = f'PROBE_MISSING_SCOPE: scope {scope_id} missing for {target_op} ({path})'
            elif matched == 0:
                err = f'PROBE_ZERO_MATCH: {target_op} XPath matched 0 elements: {path}'
            elif target_op == 'click' and not visible:
                err = f'PROBE_HIDDEN_ELEMENT: click target is hidden or zero-size: {path}'
            if err:
                _capture_dom_snapshot(
                    browser,
                    step_id=step_id,
                    op=target_op or op,
                    error=err,
                    filename='failure_snapshot.json',
                    overwrite=False,
                )
                if action.get("legacy_iframe"):
                    browser.switch_to.default_content()
                _journal({
                    'op': op, 'step_id': step_id, 'target_op': target_op,
                    'frame_path': action.get('frame_path', []),
                    'xpath': path, 'matched': matched, 'visible': visible,
                    'url': probe.get('url', ''), 'ok': False, 'error': err,
                })
                return
            if action.get("legacy_iframe"):
                browser.switch_to.default_content()
            _journal({
                'op': op, 'step_id': step_id, 'target_op': target_op,
                'xpath': path, 'matched': matched, 'visible': visible,
                'frame_path': action.get('frame_path', []),
                'locator_index': rank,
                'url': probe.get('url', ''), 'ok': True,
                'result': {'matched': matched, 'visible': visible, 'first_tag': probe.get('first_tag', '')},
            })
            return
        elif op == 'page_snapshot':
            _capture_dom_snapshot(
                browser,
                step_id=step_id,
                op='page_snapshot',
                error='',
                filename='last_snapshot.json',
                overwrite=True,
            )
            _journal({'op': op, 'step_id': step_id, 'ok': True, 'result': {'saved': 'last_snapshot.json'}})
            return
        elif op == 'navigation_before':
            executor._v2_click_target = None
            # The designer may have changed the native node since the bridge was compiled.
            click = next((n["parameters"] for n in getattr(executor, "procedure", [])
                          if step_id and n.get("v2StepId") == step_id and n["option"] == 2), None)
            if click and (action.get("fallback_xpaths") or click.get("fallbackXPaths")):
                action.update(xpath=click["xpath"], fallback_xpaths=click.get("fallbackXPaths", []))
            path, element = target()
            if action.get('fallback_xpaths'):
                executor._v2_click_target = (step_id, path, element)
            try:
                browser.execute_script(
                    'arguments[0].scrollIntoView({block:"center",inline:"nearest"});',
                    element,
                )
            except Exception:
                pass
            raw_href = ''
            try:
                raw_href = str(element.get_attribute('href') or '').strip()
            except Exception:
                raw_href = ''
            before_url = ''
            try:
                before_url = str(browser.current_url or '')
            except Exception:
                before_url = ''
            state=getattr(executor,'_v2_navigation',{})
            state[action['key']]={
                'handles':list(browser.window_handles),
                'expected_new':bool(action.get('new_tab')) or element.get_attribute('target')=='_blank',
                'before_url':before_url,
                'expects_same_tab_nav':bool(
                    raw_href
                    and not raw_href.startswith('#')
                    and not raw_href.lower().startswith('javascript:')
                    and raw_href != before_url
                ),
            }
            executor._v2_navigation=state
            result=True
        elif op == 'navigation_after':
            state=executor._v2_navigation.pop(action['key'])
            deadline=time.monotonic()+float(action.get('timeout',15))
            nav_start_deadline=time.monotonic()+0.4
            while True:
                try:
                    opened=[h for h in browser.window_handles if h not in state['handles']]
                    if opened:browser.switch_to.window(opened[-1])
                    ready=browser.execute_script('return document.readyState;')
                    cur_url=browser.current_url
                    if (
                        not state['expected_new']
                        and not opened
                        and state.get('expects_same_tab_nav')
                        and ready == 'complete'
                        and cur_url == state.get('before_url')
                        and time.monotonic() < nav_start_deadline
                    ):
                        time.sleep(0.05)
                        continue
                    if (not state['expected_new'] or opened) and ready in ('interactive','complete'):
                        executor.history['handle']=browser.current_window_handle
                        executor.history['index']=browser.execute_script('return history.length;')
                        cached_inputs = getattr(executor, '_v2_inputs_data', None)
                        if cached_inputs:
                            try:
                                browser.execute_script(
                                    'window.rpa = window.rpa || {}; if (!window.rpa.inputs) { window.rpa.inputs = arguments[0]; }',
                                    cached_inputs,
                                )
                            except Exception:
                                pass
                        result=cur_url
                        break
                except Exception as exc:
                    if time.monotonic()>=deadline:raise TimeoutError('Navigation did not settle') from exc
                if time.monotonic()>=deadline:raise TimeoutError('Navigation or expected tab did not settle')
                time.sleep(.1)
        elif op == 'input':
            from utils import replace_field_values
            element = None
            for rank, resolved_xpath in enumerate(locators()):
                element = browser.execute_script('''
                    const root=arguments[0] ? window.__rpa_scopes[arguments[0]] : document;
                    const matches=document.evaluate(arguments[1],root,null,XPathResult.ORDERED_NODE_SNAPSHOT_TYPE,null);
                    if(matches.snapshotLength>1)throw new Error('input XPath must match exactly one element, got '+matches.snapshotLength);
                    return matches.snapshotItem(0);
                ''', action.get('scope_id'), resolved_xpath)
                if element is not None:
                    break
            if element is None:
                raise ValueError('input XPath must match exactly one element, got 0')
            if rank:
                executor.print_and_log(f"XPath fallback {rank}: {resolved_xpath}")
            value = action.get('value', '')
            if 'value_js' in action:
                value = browser.execute_script(action['value_js'])
            else:
                value = replace_field_values(str(value), executor.outputParameters, executor)
            text_value = '' if value is None else str(value).replace('\r\n', '\n').replace('\r', '\n')
            should_blur = bool(action.get('blur', True))
            fast_filled = False
            if should_blur and len(text_value) > _FAST_INPUT_THRESHOLD:
                try:
                    fast_filled = bool(browser.execute_script(_FAST_FILL_JS, element, text_value))
                except Exception:
                    fast_filled = False
            if not fast_filled:
                existing = element.get_attribute('value')
                if existing:
                    # Only clear when non-empty: Backspace on an empty multi-select search input
                    # deletes the previously selected tag/chip in Ant Design / Element / React-Select.
                    element.send_keys(Keys.CONTROL, 'a')
                    element.send_keys(Keys.BACKSPACE)
                if text_value:
                    _send_keys_chunked(element, text_value)
            if should_blur:
                element.send_keys(Keys.TAB)
            result = element.get_attribute('value')
            if result != text_value:
                raise ValueError('Input readback mismatch: '+str(result))
        elif op == 'keypress':
            _, element = target()
            element.send_keys(getattr(Keys, action['key']))
            time.sleep(float(action.get('wait', 0.1)))
            result = action['key']
        elif op in ('assert', 'wait'):
            timeout_sec = float(action.get('timeout', 10))
            deadline = time.monotonic() + timeout_sec
            assert_nav_deadline = time.monotonic() + 0.5
            while True:
                try:
                    if action.get('code'):
                        result = browser.execute_script(action['code'])
                    else:
                        result = any(browser.find_elements(By.XPATH, xp) for xp in locators())
                except Exception as exc:
                    if _is_transient_navigation_error(exc):
                        limit = assert_nav_deadline if op == 'assert' else deadline
                        if time.monotonic() < limit:
                            time.sleep(0.1)
                            continue
                        if op == 'wait':
                            raise TimeoutError(
                                f'Wait timed out during page navigation: {exc}'
                            ) from exc
                    raise
                if result:
                    break
                if op == 'assert' or time.monotonic() >= deadline:
                    raise AssertionError(action.get('message', 'Workflow condition failed'))
                time.sleep(0.1)
        elif op == 'extract_rows':
            rows = browser.execute_script(action['code'])
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError('extract_rows JavaScript must return an array of objects')
            columns = action['columns']
            for row in rows:
                if set(row) != set(columns):
                    raise ValueError('Row columns differ from declared output: '+str(list(row)))
                for name in columns:
                    executor.outputParameters[name] = str(row[name]) if row[name] is not None else ''
                executor.OUTPUT.append(list(executor.outputParameters.values()))
            executor.saveData()
            result = {'rows': len(rows), 'samples': rows[:5]}
        else:
            raise ValueError('Unknown native bridge action: '+op)
        _journal({'op': op, 'step_id': step_id, 'ok': True, 'result': result})
    except Exception as exc:
        _capture_dom_snapshot(
            browser,
            step_id=step_id,
            op=op,
            error=str(exc),
            filename='failure_snapshot.json',
            overwrite=False,
        )
        _journal({'op': op, 'step_id': step_id, 'ok': False, 'error': str(exc)})
        print('V2_ACTION_ERROR: '+str(exc), flush=True)
        raise
