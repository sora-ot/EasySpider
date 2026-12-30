"""Shared document addressing for the Studio and the native Playwright executor."""
from contextlib import contextmanager
import time
from urllib.parse import urlsplit

from lxml import etree


class FrameError(ValueError):
    def __init__(self, kind, level, reason):
        self.kind, self.level = kind, level
        super().__init__(f"{kind} at frame level {level}: {reason}")


def origin(url):
    u = urlsplit(url)
    if u.scheme in ("https", "http") and u.hostname:
        return f"{u.scheme}://{u.netloc.rsplit('@', 1)[-1]}"
    return ""


def normalize_path(path, *, native=False):
    """Legacy XPath segments enter frames. Typed CSS segments enter an open root or a frame."""
    if not isinstance(path, list) or len(path) > 32:
        raise ValueError("frame_path must be an array of at most 32 frame locators")
    result = []
    for item in path:
        if isinstance(item, str):
            item = {"xpath": item}
        if not isinstance(item, dict) or item.get("type", "frame") not in ("shadow", "frame"):
            raise ValueError("Invalid frame locator")
        if "css" in item or item.get("type") == "shadow":
            if item.keys() - {"type", "css", "fallback_css", "fallbackCSS", "origin"}:
                raise ValueError("Invalid CSS context locator")
            kind = item.get("type", "frame")
            alternatives = item.get("fallback_css", item.get("fallbackCSS", []))
            if not isinstance(alternatives, list) or len(alternatives) > 3:
                raise ValueError("Invalid CSS context alternatives")
            selectors = [item.get("css"), *alternatives]
            if not all(isinstance(s, str) and s.strip() and len(s) <= 12000 for s in selectors):
                raise ValueError("Missing or invalid context CSS")
            selectors = list(dict.fromkeys(s.strip() for s in selectors))
            part = {"type": kind, "css": selectors[0]}
            if selectors[1:]:
                part["fallbackCSS" if native else "fallback_css"] = selectors[1:]
            if "origin" in item:
                value = item["origin"]
                if kind != "frame" or not isinstance(value, str) or not value or origin(value) != value:
                    raise ValueError("Invalid frame origin")
                part["origin"] = value
            result.append(part)
            continue
        if item.keys() - {"type", "xpath", "fallback_xpaths", "fallbackXPaths", "origin"}:
            raise ValueError("Invalid frame locator")
        backups = item.get("fallback_xpaths", item.get("fallbackXPaths", []))
        if not isinstance(backups, list) or len(backups) > 3:
            raise ValueError("Invalid frame XPath alternatives")
        paths = []
        for xp in [item.get("xpath"), *backups]:
            if not isinstance(xp, str) or not xp.strip() or len(xp) > 12000:
                raise ValueError("Missing or invalid frame XPath")
            try:
                etree.XPath(xp)
            except etree.XPathSyntaxError as exc:
                raise ValueError(f"Invalid frame XPath: {xp}") from exc
            if xp.strip() not in paths:
                paths.append(xp.strip())
        part = {"xpath": paths[0]}
        if len(paths) > 1:
            part["fallbackXPaths" if native else "fallback_xpaths"] = paths[1:]
        if "origin" in item:
            if not isinstance(item["origin"], str) or not item["origin"] or origin(item["origin"]) != item["origin"]:
                raise ValueError("Invalid frame origin")
            part["origin"] = item["origin"]
        result.append(part)
    return result


# IDs live only for this document. Persist only selectors proven unique in the direct parent.
_HOST_JS = r"""
const registry = window[Symbol.for('EasySpider.shadowIds')] ||= new WeakMap();
function shadowId(root) {
  if (!registry.has(root))
    registry.set(root,'S'+Array.from(crypto.getRandomValues(new Uint32Array(2)),x=>x.toString(36)).join(''));
  return registry.get(root);
}
function describe(e, isRoot=false) {
  const tag = e.localName, attrs = {}, paths = [];
  const literal = s => !s.includes("'") ? "'"+s+"'" : !s.includes('"') ? '"'+s+'"' : null;
  function candidate(xp) {
    const r = document.evaluate(xp, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE);
    if (r.snapshotLength === 1 && r.snapshotItem(0) === e && !paths.includes(xp))
      paths.push(xp);
  }
  const root = e.getRootNode(), shadow = root !== document;
  const css = isRoot || shadow;
  function cssCandidate(selector) {
    const matches = root.querySelectorAll(selector);
    if (matches.length===1 && matches[0]===e && !paths.includes(selector)) paths.push(selector);
  }
  for (const key of ['id','name','title','aria-label','data-testid','src']) {
    let val = e.getAttribute(key);
    if (!val) continue;
    if (key === 'src') {
      if (!/^(https?:|\/|\.|[a-z0-9_-]+[/.])/i.test(val)) continue;
      val = val.split(/[?#]/)[0];
      if (!val || val.includes('@')) continue;
    }
    if (val.length > 240) continue;
    attrs[key] = val;
    if (css) {
      if(val===e.getAttribute(key)) cssCandidate(CSS.escape(tag)+'['+key+'="'+CSS.escape(val)+'"]');
      continue;
    }
    if (!literal(val)) continue;
    const expr = key==='src' && val!==e.getAttribute(key)
      ? 'starts-with(@src,'+literal(val+'?')+')' : '@'+key+'='+literal(val);
    candidate('//'+tag+'['+expr+']');
  }
  if (css) {
    for(let p=e.parentElement;p && p!==document.body;p=p.parentElement)
      if(p.id) cssCandidate('#'+CSS.escape(p.id)+' '+CSS.escape(tag));
    if(!paths.length) cssCandidate(CSS.escape(tag));
  } else {
    for (let p=e.parentElement; p && p!==document.body; p=p.parentElement) {
      if (p.id && literal(p.id)) candidate('//*[@id='+literal(p.id)+']//'+tag);
    }
    if (!paths.length) candidate('//'+tag);
  }
  const r=e.getBoundingClientRect(), s=getComputedStyle(e);
  return {tag, ...attrs, paths, shadow, parent_shadow:shadow?shadowId(root):null,
    visible:!!(r.width && r.height && s.visibility!=='hidden'
    && s.display!=='none' && s.opacity!=='0')};
}
"""
HOST_INFO = "e => {" + _HOST_JS + "return describe(e)}"
SHADOW_INVENTORY = "() => {" + _HOST_JS + """
  const found=[], pending=[document];
  for (const root of pending) {
    for (const host of root.querySelectorAll('*')) {
      if (!host.shadowRoot) continue;
      pending.push(host.shadowRoot);
      found.push({...describe(host,true), shadow_id:shadowId(host.shadowRoot)});
    }
  }
  return found;
}"""
SHADOW_ID = "host => {" + _HOST_JS + "return host.shadowRoot && shadowId(host.shadowRoot)}"


# XPath cannot use a ShadowRoot (DocumentFragment) as its context node. Evaluate
# on an inert document and map results back to the live elements by tree order.
# Only shadow-scoped calls get this facade. Never mutate the site's document.
SCOPED_DOCUMENT = r"""
function scopedDocument(host) {
  if (!host) return document;
  const root=host.shadowRoot;
  if (!host.isConnected || !root) throw Error('Shadow root detached');
  function mirror() {
    const doc=document.implementation.createHTMLDocument('');
    for (const node of root.childNodes) doc.body.append(doc.importNode(node,true));
    return doc;
  }
  const element = new Proxy(root, {get(obj,k) {
    if (k==='cloneNode') return () => mirror().documentElement;
    if (k==='outerHTML') return root.innerHTML;
    if (k==='innerText') return Array.from(root.children,n=>n.innerText).join('\n');
    if (k==='scrollHeight' || k==='scrollWidth') return host[k];
    const value=obj[k];
    return typeof value==='function' ? value.bind(obj) : value;
  }});
  function evaluate(xp, scope, ns, type) {
    const doc=mirror();
    const live=Array.from(root.querySelectorAll('*')), clones=Array.from(doc.body.querySelectorAll('*'));
    const ctx=scope===api || scope===element || scope===root ? doc : clones[live.indexOf(scope)];
    if (!ctx) throw Error('XPath scope outside current shadow root');
    // Synthetic html/head/body wrappers must never appear in an element match,
    // including the first match when the expression is //*.
    const single=type===8 || type===9;
    const result=doc.evaluate(xp,ctx,ns,single ? 7 : type,null);
    const mapped=new Map(clones.map((n,i)=>[n,live[i]]));
    function original(n) {
      if (!n) return null;
      if (mapped.has(n)) return mapped.get(n);
      if (n.nodeType===2) return mapped.get(n.ownerElement)?.getAttributeNode(n.name) || null;
      if (n.nodeType===3 || n.nodeType===8) {
        const parent=n.parentNode===doc.body ? root : mapped.get(n.parentNode);
        if (parent) return parent.childNodes[Array.prototype.indexOf.call(n.parentNode.childNodes,n)] || null;
      }
      return null;
    }
    if (single || type===6 || type===7) {
      const hits=[];
      for(let i=0;i<result.snapshotLength;i++) {
        const hit=original(result.snapshotItem(i));
        if (hit) hits.push(hit);
        if (single && hits.length) break;
      }
      if (single) return {singleNodeValue:hits[0] || null, resultType:type};
      return {snapshotLength:hits.length, snapshotItem:i=>hits[i] || null, resultType:type};
    }
    if (result.resultType===4 || result.resultType===5)
      return {resultType:result.resultType, iterateNext() {
        for (let n; (n=result.iterateNext());) {
          const hit=original(n);
          if (hit) return hit;
        }
        return null;
      }};
    return result;
  }
  const api=new Proxy(document,{get(obj,k) {
    if (k==='evaluate') return evaluate;
    if (k==='documentElement' || k==='body') return element;
    if (['querySelector','querySelectorAll','getElementById','elementFromPoint'].includes(k))
      return root[k].bind(root);
    if (k==='getElementsByTagName') return tag=>root.querySelectorAll(tag==='*' ? '*' : CSS.escape(tag));
    if (k==='getElementsByClassName') return classes=>{
      const parts=String(classes).trim().split(/\s+/).filter(Boolean);
      return parts.length ? root.querySelectorAll('.'+parts.map(CSS.escape).join('.')) : [];
    };
    if (k==='getElementsByName') return name=>root.querySelectorAll('[name="'+CSS.escape(name)+'"]');
    if (k==='activeElement') return root.activeElement;
    const value=obj[k];
    return typeof value==='function' ? value.bind(obj) : value;
  }});
  return api;
}
"""


async def query_context(frame, host, selector, *, css=False):
    """Return live element handles within exactly one root, without implicit shadow piercing."""
    if host is None and not css:
        return await frame.query_selector_all("xpath=" + selector)
    array = await frame.evaluate_handle("p => {" + SCOPED_DOCUMENT + """
        const d=scopedDocument(p.host);
        if(p.css) return Array.from(d.querySelectorAll(p.selector));
        const result=d.evaluate(p.selector,d,null,7);
        return Array.from({length:result.snapshotLength},(_,i)=>result.snapshotItem(i)).filter(Boolean);
    }""", dict(host=host, selector=selector, css=css))
    try:
        return [el.as_element() for el in (await array.get_properties()).values() if el.as_element()]
    finally:
        await array.dispose()


async def resolve_context(page, path, records, *, reached=None, identity=None, expected=None):
    """Shared by execution and live observation. Caller owns the last shadow host."""
    from playwright.async_api import Error
    frame, host = page.main_frame, None
    for level, part in enumerate(path, 1):
        record = {"level": level, "matched": False}
        records.append(record)
        css = "css" in part
        choices = ([part["css"], *part.get("fallback_css", [])] if css else
                   [part["xpath"], *part.get("fallback_xpaths", [])])
        try:
            for rank, selector in enumerate(choices):
                hits = await query_context(frame, host, selector, css=css)
                if not hits:
                    continue
                next_host = None
                try:
                    if len(hits) != 1:
                        raise FrameError("FRAME_AMBIGUOUS", level, f"{len(hits)} matches for {selector}")
                    if part.get("type") == "shadow":
                        sid = await hits[0].evaluate(SHADOW_ID)
                        if not sid:
                            raise FrameError("FRAME_NOT_READY", level, "missing open shadow root")
                        target = frame
                    else:
                        if not await hits[0].evaluate("e => /^(iframe|frame)$/.test(e.localName)"):
                            raise FrameError("FRAME_CONTEXT_CHANGED", level, "expected a frame host")
                        target = await hits[0].content_frame()
                        if target is None or target.is_detached():
                            raise FrameError("FRAME_DETACHED", level, selector)
                        if target.url.startswith(("chrome-error:", "chrome:", "file:", "devtools:")):
                            raise FrameError("FRAME_ACCESS_DENIED", level, "unavailable document")
                        if part.get("origin") and origin(target.url) != part["origin"]:
                            kind = "FRAME_NOT_READY" if target.url in ("", "about:blank") else "FRAME_CONTEXT_CHANGED"
                            raise FrameError(kind, level, "unexpected document origin")
                        if await target.evaluate("document.readyState") == "loading":
                            raise FrameError("FRAME_NOT_READY", level, selector)
                        sid = None
                    if identity:
                        fid, version = identity(target)
                        fid = sid or fid
                        if expected and level == len(path) and expected != (fid, version):
                            raise FrameError("FRAME_CONTEXT_CHANGED", level, "observe the new document first")
                        record.update(frame_id=fid, document_version=version)
                    if sid:
                        next_host = hits[0]
                finally:
                    for hit in hits:
                        if hit is not next_host:
                            await hit.dispose()
                if host is not None:
                    await host.dispose()
                frame, host = target, next_host
                if reached:
                    reached(frame, host)
                record.update(matched=True, locator_index=rank)
                record["css" if css else "xpath"] = selector
                break
            else:
                raise FrameError("FRAME_NOT_FOUND", level, choices[0])
        except Error as exc:
            raise FrameError("FRAME_DETACHED", level, str(exc)) from exc
    return frame, host


@contextmanager
def in_document(driver, path, *, timeout=5, expected=None, failure=None):
    """Resolve before dispatch. Only the read-only resolution phase may retry."""
    previous = getattr(driver, "_active_frame_path", None)
    if path is None and previous is None:
        yield
        return
    path = normalize_path([] if path is None else path)
    deadline = time.monotonic() + max(0, timeout)
    failed = False
    driver._active_frame_path = path
    try:
        while True:
            try:
                driver._request("enter_path", path, expected)
                break
            except FrameError as exc:
                if exc.kind not in {"FRAME_NOT_FOUND", "FRAME_NOT_READY", "FRAME_DETACHED"} or time.monotonic() >= deadline:
                    raise
                time.sleep(.1)
        yield
    except Exception as exc:
        failed = True
        if failure:
            failure(exc)
        raise
    finally:
        driver._active_frame_path = previous
        try:
            if previous:
                driver._request("enter_path", previous, None)
            else:
                driver.switch_to.default_content()
        except Exception:
            # An action may detach either document. Preserve the first failure.
            if not failed:
                raise
