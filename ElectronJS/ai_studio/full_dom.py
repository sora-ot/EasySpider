"""Whole live DOM snapshots and optional modular, threshold-cascading Level-1 pruning."""
from __future__ import annotations

import hashlib
import time
from typing import Iterable

from dom_pruner import (
    CAPTURE_MODULAR_PRUNED,
    PruneConfig,
    resolve_prune_config,
)

_TRANSIENT_CAPTURE_MARKERS = (
    "execution context was destroyed",
    "cannot find context with specified id",
    "frame was detached",
    "target frame was detached",
    "inspected target navigated or closed",
    "reading 'clonenode'",
    "null is not an object",
)


def _execute_capture_with_retry(driver, script: str, *args, timeout: float = 10.0):
    """Retry DOM capture briefly when a page transition destroys the frame or documentElement is null."""
    deadline = time.monotonic() + float(timeout)
    while True:
        try:
            return driver.execute_script(script, *args)
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}".lower()
            if any(m in msg for m in _TRANSIENT_CAPTURE_MARKERS) and time.monotonic() < deadline:
                time.sleep(0.2)
                continue
            raise

CAPTURE = r"""
const root=document.documentElement.cloneNode(true);
// HTML attributes do not reflect edited form properties. Include live state.
const originals=[...document.documentElement.querySelectorAll('input,textarea,select')];
for(const [i,e] of [...root.querySelectorAll('input,textarea,select')].entries()){
  const live=originals[i];
  if(e.tagName==='INPUT'){
    if(!['password','hidden'].includes(live.type))e.setAttribute('value',live.value);
    e.toggleAttribute('checked',live.checked);
  }else if(e.tagName==='TEXTAREA')e.textContent=live.value;
  else [...e.options].forEach((o,j)=>o.toggleAttribute('selected',live.options[j].selected));
}
// Redact only secrets; preserve page structure, script bodies, all business DOM.
for(const e of root.querySelectorAll('input[type="password"],input[type="hidden"]')){
  e.removeAttribute('value');
}
for(const e of root.querySelectorAll('*')){
  for(const a of [...e.attributes]){
    if(/^(data-)?(token|secret|csrf|authorization|api-key)$/i.test(a.name))e.setAttribute(a.name,'[redacted]');
  }
}
return {
 html:root.outerHTML,
 url:location.href,title:document.title,
 scroll:{top:scrollY,left:scrollX,height:document.documentElement.scrollHeight,width:document.documentElement.scrollWidth},
 scrollables:[...document.documentElement.querySelectorAll('*')].filter(e=>e.clientHeight>0&&
   (e.scrollHeight>e.clientHeight+2||e.scrollWidth>e.clientWidth+2)).map(e=>({
    tag:e.tagName,id:e.id,class:e.className,top:e.scrollTop,left:e.scrollLeft,
    height:e.clientHeight,scrollHeight:e.scrollHeight,width:e.clientWidth,scrollWidth:e.scrollWidth})),
 frame_count:document.querySelectorAll('iframe').length
};
"""


def capture(driver):
    result = _execute_capture_with_retry(driver, CAPTURE)
    # Never silently truncate the baseline. Oversized pages produce an explicit error.
    if len(result['html']) > 3_000_000:
        raise ValueError('DOM exceeds 3,000,000 characters; full capture refused instead of silently truncating')
    result['sha256'] = hashlib.sha256(result['html'].encode()).hexdigest()
    result['truncated'] = False
    return result


def capture_with_prune(
    driver,
    dom_prune: str | PruneConfig = "none",
    *,
    dom_prune_rules: str | Iterable[str] | None = None,
    dom_prune_threshold: int | None = None,
) -> tuple[dict, dict]:
    """Return (raw_snapshot, observation_snapshot) for lossless storage and optional pruned viewing."""
    cfg = resolve_prune_config(dom_prune, rules=dom_prune_rules, threshold=dom_prune_threshold)
    if not cfg.enabled:
        snap = capture(driver)
        return snap, snap
    data = _execute_capture_with_retry(
        driver,
        CAPTURE_MODULAR_PRUNED,
        list(cfg.rules),
        int(cfg.threshold),
        cfg.mode,
    )
    raw_html = data["raw_html"]
    if len(raw_html) > 3_000_000:
        raise ValueError('DOM exceeds 3,000,000 characters; full capture refused instead of silently truncating')
    sha = hashlib.sha256(raw_html.encode()).hexdigest()
    common = {
        "url": data["url"],
        "title": data["title"],
        "scroll": data["scroll"],
        "scrollables": data["scrollables"],
        "frame_count": data["frame_count"],
        "sha256": sha,
        "truncated": False,
    }
    raw_snap = {"html": raw_html, **common}
    obs_snap = {
        "html": data["pruned_html"],
        **common,
        "dom_prune": data["prune_metrics"],
    }
    return raw_snap, obs_snap
