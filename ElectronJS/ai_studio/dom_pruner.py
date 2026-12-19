"""Modular, configurable, threshold-cascading Level-1 DOM pruner.

Each pruning rule is defined as a self-contained block ordered by safety
(safest first) so ablation studies can toggle any subset independently and
threshold mode can stop as soon as the serialized DOM fits within budget.

Safety order (most conservative -> least conservative):
  1. base64          Fold oversized data:image/...;base64,... payloads (keeps <img> & attrs)
  2. comments_meta   Remove original HTML comments & non-functional <head> SEO/icon meta/link
                     (preserves functional <meta> like charset/viewport/refresh/CSP & <link rel="next/prev">)
  3. svg_geometry    Strip pure vector geometry inside <svg> for text-LLM observation (keeps <svg>,
                     <text>, <title>, <use>, and definition shells referenced by <use href="#...">
                     for non-dangling DOM/ID integrity; pruned HTML is not meant for visual
                     re-rendering while the live browser DOM remains 100% visually intact)
  4. telemetry_attrs Remove strictly blacklisted analytics/tracking data-* attributes
                     (e.g. data-hydro*, data-ga*, data-gtm*, data-spm*, data-ved/usg/cthref/ctorig*;
                     does NOT match generic data-ct* or business data-*)
  5. css             Strip <style>/stylesheet <link> & decorative inline styles while keeping
                     visibility/clickable/scrollable signals via getComputedStyle hints

Invariants across ALL rules:
  - <script> tags and their attributes/bodies are 100% untouched.
  - <img> elements and normal image URLs (src/data-src/alt/title) are 100% preserved.
  - Raw snapshots, offline XPath verification, and EasySpider replay always use raw HTML.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Iterable

PRUNE_RULE_ORDER: tuple[str, ...] = (
    "base64",
    "comments_meta",
    "svg_geometry",
    "telemetry_attrs",
    "css",
)

PRUNE_MODES: frozenset[str] = frozenset({"none", "css_only", "safe_clean", "custom"})

PRUNE_PRESET_RULES: dict[str, tuple[str, ...]] = {
    "none": (),
    "css_only": ("css",),
    "safe_clean": PRUNE_RULE_ORDER,
}

# ---------------------------------------------------------------------------
# Individual modular rule blocks (each is a standalone JS function(root, ctx))
# ---------------------------------------------------------------------------

RULE_BASE64_JS = r"""
function(root, ctx) {
  let folded = 0;
  let attrsTouched = 0;
  function shortHash(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(16).padStart(8, '0').slice(0, 6);
  }
  const BASE64_RE = /data:image\/([a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=%\r\n]{48,})/gi;
  const SVG_URI_RE = /^data:image\/svg\+xml,(?:utf8,|charset=[^,]+,)?([\s\S]{128,})$/i;
  for (const el of root.querySelectorAll('*')) {
    if (el.tagName.toUpperCase() === 'SCRIPT') continue;
    for (const attr of [...el.attributes]) {
      const val = attr.value || '';
      if (!val || val.indexOf('data:image/') < 0) continue;
      let next = val;
      if (SVG_URI_RE.test(next)) {
        next = next.replace(SVG_URI_RE, (_, payload) => {
          folded++;
          return 'data:image/svg+xml,[omitted:' + payload.length + ',h:' + shortHash(payload) + ']';
        });
      } else {
        next = next.replace(BASE64_RE, (_, fmt, payload) => {
          folded++;
          return 'data:image/' + fmt + ';base64,[omitted:' + payload.length + ',h:' + shortHash(payload) + ']';
        });
      }
      if (next !== val) {
        el.setAttribute(attr.name, next);
        attrsTouched++;
      }
    }
  }
  return { folded, attrs_touched: attrsTouched };
}
""".strip()

RULE_COMMENTS_META_JS = r"""
function(root, ctx) {
  let commentsRemoved = 0;
  let headMetaRemoved = 0;
  let headMetaKept = 0;
  let headLinkRemoved = 0;
  const PRESERVED_HINTS = new Set(['[hidden]', '[clickable]']);
  const toRemoveComments = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_COMMENT);
  let cnode;
  while ((cnode = walker.nextNode())) {
    const val = (cnode.nodeValue || '').trim();
    if (!PRESERVED_HINTS.has(val)) {
      toRemoveComments.push(cnode);
    }
  }
  for (const c of toRemoveComments) {
    if (c.parentNode) {
      c.parentNode.removeChild(c);
      commentsRemoved++;
    }
  }
  const KEEP_META_HTTP_EQUIV = new Set([
    'content-type', 'refresh', 'content-security-policy', 'default-style',
  ]);
  const KEEP_META_NAMES = new Set(['viewport']);
  function isFunctionalMeta(meta) {
    if (meta.hasAttribute('charset')) return true;
    const httpEquiv = (meta.getAttribute('http-equiv') || '').trim().toLowerCase();
    if (httpEquiv && KEEP_META_HTTP_EQUIV.has(httpEquiv)) return true;
    const name = (meta.getAttribute('name') || '').trim().toLowerCase();
    if (name && KEEP_META_NAMES.has(name)) return true;
    return false;
  }
  const NON_FUNC_LINK_RELS = new Set([
    'icon', 'shortcut', 'apple-touch-icon', 'apple-touch-icon-precomposed',
    'mask-icon', 'fluid-icon', 'manifest', 'dns-prefetch', 'preconnect',
    'prefetch', 'prerender', 'modulepreload', 'canonical', 'alternate',
    'search', 'pingback', 'shortlink', 'license', 'help', 'author',
    'assets', 'bookmark', 'amphtml', 'edituri', 'wlwmanifest',
  ]);
  const head = root.querySelector('head');
  if (head) {
    for (const meta of [...head.querySelectorAll('meta')]) {
      if (isFunctionalMeta(meta)) {
        headMetaKept++;
        continue;
      }
      meta.remove();
      headMetaRemoved++;
    }
    for (const link of [...head.querySelectorAll('link')]) {
      const relRaw = (link.getAttribute('rel') || '').trim().toLowerCase();
      if (!relRaw) continue;
      const tokens = relRaw.split(/\s+/).filter(Boolean);
      if (tokens.includes('stylesheet') || tokens.includes('preload')) continue;
      if (tokens.length > 0 && tokens.every(t => NON_FUNC_LINK_RELS.has(t))) {
        link.remove();
        headLinkRemoved++;
      }
    }
  }
  return {
    comments_removed: commentsRemoved,
    head_meta_removed: headMetaRemoved,
    head_meta_kept: headMetaKept,
    head_link_removed: headLinkRemoved,
  };
}
""".strip()

RULE_SVG_GEOMETRY_JS = r"""
function(root, ctx) {
  let svgTouched = 0;
  let geometryRemoved = 0;
  let emptyGroupsRemoved = 0;
  let usedTargetsKept = 0;
  const SVG_GEOMETRY_TAGS = new Set([
    'path', 'polygon', 'circle', 'rect', 'ellipse', 'line', 'polyline',
    'defs', 'clippath', 'mask', 'lineargradient', 'radialgradient', 'pattern',
    'filter', 'stop', 'metadata', 'style',
    'animate', 'animatemotion', 'animatetransform', 'set', 'mpath', 'marker',
  ]);
  const SVG_WRAPPER_TAGS = new Set(['g', 'symbol', 'switch', 'defs']);

  // Collect all local #id references from <use href="#..."> / <use xlink:href="#...">
  // so definitions targeted by retained <use> elements keep non-dangling DOM IDs and semantic
  // <title>/<text> metadata for text-LLM inspection (pruned snapshots are not visually re-rendered;
  // live DOM rendering stays completely untouched).
  const usedIds = new Set();
  for (const useEl of root.querySelectorAll('use')) {
    const ref = (useEl.getAttribute('href') || useEl.getAttribute('xlink:href') || '').trim();
    if (ref.startsWith('#') && ref.length > 1) {
      usedIds.add(ref.slice(1));
    }
  }
  const protectedNodes = new Set();
  if (usedIds.size > 0) {
    for (const svg of root.querySelectorAll('svg')) {
      for (const el of svg.querySelectorAll('[id]')) {
        const idVal = el.getAttribute('id') || '';
        if (!idVal || !usedIds.has(idVal)) continue;
        usedTargetsKept++;
        let cur = el;
        while (cur) {
          protectedNodes.add(cur);
          if (cur === svg) break;
          cur = cur.parentElement;
        }
      }
    }
  }

  for (const svg of [...root.querySelectorAll('svg')]) {
    let removedInSvg = 0;
    const descendants = [...svg.querySelectorAll('*')];
    for (const el of descendants) {
      if (!svg.contains(el)) continue;
      const t = el.tagName.toLowerCase();
      if (SVG_GEOMETRY_TAGS.has(t) || t.startsWith('fe')) {
        if (protectedNodes.has(el)) {
          // Keep the referenced element / enclosing <defs> shell, but strip heavy drawing coordinates
          // if the referenced node itself is a geometry leaf (e.g. <path id="p1" d="..."/>).
          if (el.hasAttribute('d')) { el.removeAttribute('d'); removedInSvg++; }
          if (el.hasAttribute('points')) { el.removeAttribute('points'); removedInSvg++; }
          continue;
        }
        el.remove();
        geometryRemoved++;
        removedInSvg++;
      }
    }
    const wrappers = [...svg.querySelectorAll('*')].reverse();
    for (const el of wrappers) {
      if (!svg.contains(el)) continue;
      if (protectedNodes.has(el)) continue;
      const t = el.tagName.toLowerCase();
      if (SVG_WRAPPER_TAGS.has(t) && el.children.length === 0 && !(el.textContent || '').trim()) {
        el.remove();
        emptyGroupsRemoved++;
        removedInSvg++;
      }
    }
    if (removedInSvg > 0) svgTouched++;
  }
  return {
    svg_touched: svgTouched,
    geometry_removed: geometryRemoved,
    empty_groups_removed: emptyGroupsRemoved,
    used_targets_kept: usedTargetsKept,
  };
}
""".strip()

RULE_TELEMETRY_ATTRS_JS = r"""
function(root, ctx) {
  let attrsRemoved = 0;
  let elementsTouched = 0;
  const TELEMETRY_ATTR_RE = /^(?:data-(?:hydro|ga|gtm|analytics|tracking|telemetry|metrics|beacon|spm|bi|clstag)(?:-.*)?|data-(?:track|report|log)-(?:click|view|query|event|action|label|category|expo|exposure|impression|params|extra|info|data|link|nav|pos|position|meta)(?:-.*)?|data-(?:ved|usg|cthref|ctorig.*))$/;
  for (const el of root.querySelectorAll('*')) {
    if (el.tagName.toUpperCase() === 'SCRIPT') continue;
    let touched = false;
    for (const attr of [...el.attributes]) {
      const name = attr.name.toLowerCase();
      if (TELEMETRY_ATTR_RE.test(name)) {
        el.removeAttribute(attr.name);
        attrsRemoved++;
        touched = true;
      }
    }
    if (touched) elementsTouched++;
  }
  return {
    attrs_removed: attrsRemoved,
    elements_touched: elementsTouched,
  };
}
""".strip()

RULE_CSS_JS = r"""
function(root, ctx) {
  const NATIVE_CLICK = new Set(['A', 'BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'OPTION', 'SUMMARY', 'LABEL']);
  const SKIP_HINT_TAGS = new Set([
    'HTML', 'HEAD', 'META', 'LINK', 'STYLE', 'SCRIPT', 'TITLE', 'NOSCRIPT', 'BR', 'HR', 'BASE',
    'USE', 'TSPAN', 'DESC', 'DEFS', 'SYMBOL', 'PATH', 'POLYGON', 'CIRCLE', 'RECT', 'ELLIPSE',
    'LINE', 'POLYLINE', 'G', 'CLIPPATH', 'MASK', 'STOP',
  ]);
  let hiddenAnnotated = 0;
  let pointerAnnotated = 0;
  let styleTagsRemoved = 0;
  let styleLinksRemoved = 0;
  let inlineStylesCleaned = 0;

  function keepNecessaryInlineDecls(rawStyle) {
    if (!rawStyle) return '';
    const kept = [];
    const seen = new Set();
    for (const decl of rawStyle.split(';')) {
      const idx = decl.indexOf(':');
      if (idx < 0) continue;
      const prop = decl.slice(0, idx).trim().toLowerCase();
      const val = decl.slice(idx + 1).trim().toLowerCase().replace(/\s*!important\s*$/, '');
      if (!prop || !val) continue;
      let keep = false;
      if (prop === 'display' && val === 'none') keep = true;
      else if (prop === 'visibility' && val === 'hidden') keep = true;
      else if (prop === 'opacity' && (val === '0' || val === '0.0')) keep = true;
      else if (prop === 'cursor' && val === 'pointer') keep = true;
      else if ((prop === 'overflow' || prop === 'overflow-x' || prop === 'overflow-y') && (val === 'auto' || val === 'scroll')) keep = true;
      if (keep && !seen.has(prop)) {
        seen.add(prop);
        kept.push(prop + ':' + val);
      }
    }
    return kept.join(';');
  }

  const pendingComments = [];
  for (const cl of [...root.querySelectorAll('*')]) {
    const tag = cl.tagName.toUpperCase();
    if (tag === 'STYLE' || tag === 'LINK' || tag === 'SCRIPT') continue;
    const rawStyle = cl.getAttribute('style') || '';
    const keptStyle = keepNecessaryInlineDecls(rawStyle);
    if (rawStyle) {
      if (keptStyle) {
        if (keptStyle !== rawStyle) {
          cl.setAttribute('style', keptStyle);
          inlineStylesCleaned++;
        }
      } else {
        cl.removeAttribute('style');
        inlineStylesCleaned++;
      }
    }
    const live = ctx.liveByClone.get(cl);
    if (!SKIP_HINT_TAGS.has(tag) && live && live.nodeType === 1) {
      const cs = window.getComputedStyle(live);
      if (cs) {
        const hasInlineHidden = keptStyle.includes('display:none') || keptStyle.includes('visibility:hidden') || keptStyle.includes('opacity:0');
        const isHiddenByCss = cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0';
        if (isHiddenByCss && !hasInlineHidden) {
          const pcs = live.parentElement ? window.getComputedStyle(live.parentElement) : null;
          const parentAlreadyHidden = pcs && (pcs.display === 'none' || pcs.visibility === 'hidden' || pcs.opacity === '0');
          if (!parentAlreadyHidden) {
            pendingComments.push([cl, '[hidden]']);
            hiddenAnnotated++;
          }
        } else if (!isHiddenByCss && cs.cursor === 'pointer' && !NATIVE_CLICK.has(tag) && !keptStyle.includes('cursor:pointer')) {
          const pcs = live.parentElement ? window.getComputedStyle(live.parentElement) : null;
          if (!pcs || pcs.cursor !== 'pointer') {
            pendingComments.push([cl, '[clickable]']);
            pointerAnnotated++;
          }
        }
      }
    }
  }

  for (const [node, text] of pendingComments) {
    if (node.parentNode) {
      const prev = node.previousSibling;
      if (!(prev && prev.nodeType === 8 && prev.nodeValue === text)) {
        node.parentNode.insertBefore(document.createComment(text), node);
      }
    }
  }

  for (const el of [...root.querySelectorAll('style')]) {
    el.remove();
    styleTagsRemoved++;
  }
  for (const el of [...root.querySelectorAll('link')]) {
    const rel = (el.getAttribute('rel') || '').toLowerCase();
    const asAttr = (el.getAttribute('as') || '').toLowerCase();
    if (rel.includes('stylesheet') || (rel.includes('preload') && asAttr === 'style')) {
      el.remove();
      styleLinksRemoved++;
    }
  }
  return {
    style_tags_removed: styleTagsRemoved,
    style_links_removed: styleLinksRemoved,
    inline_styles_cleaned: inlineStylesCleaned,
    hidden_annotated: hiddenAnnotated,
    pointer_annotated: pointerAnnotated,
  };
}
""".strip()

RULE_REGISTRY: dict[str, dict[str, object]] = {
    "base64": {
        "safety_rank": 1,
        "description": "折叠超长 Base64 图片占位/内联负载（保留 <img> 标签及所有属性）",
        "js": RULE_BASE64_JS,
    },
    "comments_meta": {
        "safety_rank": 2,
        "description": "移除原页面 HTML 注释与 <head> 中纯 SEO/图标元标签（保留 charset/viewport/refresh/CSP 等功能性 <meta> 与 <link rel=\"next/prev\">）",
        "js": RULE_COMMENTS_META_JS,
    },
    "svg_geometry": {
        "safety_rank": 3,
        "description": "移除 <svg> 内部纯几何路径（保留 <svg> 外壳、<text>/<title>、<use> 图标引用及被 <use> 引用的定义壳）",
        "js": RULE_SVG_GEOMETRY_JS,
    },
    "telemetry_attrs": {
        "safety_rank": 4,
        "description": "严格黑名单移除纯统计/埋点/追踪属性（如 data-hydro*、data-ga*、data-spm*、data-ved/usg/cthref/ctorig*；不删泛 data-ct* 及业务 data-*）",
        "js": RULE_TELEMETRY_ATTRS_JS,
    },
    "css": {
        "safety_rank": 5,
        "description": "移除 <style>/样式表 <link> 与装饰性内联样式，保留隐藏/可点击/可滚动信号",
        "js": RULE_CSS_JS,
    },
}


@dataclass(frozen=True)
class PruneConfig:
    mode: str = "none"
    rules: tuple[str, ...] | None = None
    threshold: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.mode, str):
            raise ValueError(f"未知 DOM 裁剪模式：{self.mode!r}；仅支持 {', '.join(sorted(PRUNE_MODES))}")
        norm_mode = self.mode.strip().lower()
        if norm_mode not in PRUNE_MODES:
            raise ValueError(
                f"未知 DOM 裁剪模式：{self.mode!r}；仅支持 {', '.join(sorted(PRUNE_MODES))}"
            )
        if isinstance(self.threshold, bool) or not isinstance(self.threshold, int):
            raise ValueError("DOM 裁剪阈值必须为非负整数")
        if self.threshold < 0:
            raise ValueError("DOM 裁剪阈值必须为非负整数")
        if self.rules is None:
            norm_rules = PRUNE_PRESET_RULES.get(norm_mode, ())
        else:
            norm_rules = parse_prune_rules(self.rules)
            if norm_mode in {"css_only", "safe_clean"} and not norm_rules:
                raise ValueError(f"预设模式 {norm_mode!r} 不能显式指定空规则列表")
        if norm_mode == "none" and (norm_rules or self.threshold > 0):
            raise ValueError("dom_prune='none' 时不能同时指定裁剪规则或非零阈值")
        object.__setattr__(self, "mode", norm_mode)
        object.__setattr__(self, "rules", norm_rules)

    @property
    def enabled(self) -> bool:
        return self.mode != "none" and bool(self.rules)

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "rules": list(self.rules),
            "threshold": self.threshold,
        }


def parse_prune_rules(raw: str | Iterable[str] | None) -> tuple[str, ...]:
    """Parse a comma-separated string or iterable of rule names in canonical safety order."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        if text.lower() in {"all", "*"}:
            return PRUNE_RULE_ORDER
        items = [part.strip().lower() for part in text.split(",") if part.strip()]
    else:
        items = [str(part).strip().lower() for part in raw if str(part).strip()]
    if "all" in items or "*" in items:
        return PRUNE_RULE_ORDER
    unknown = [item for item in items if item not in RULE_REGISTRY]
    if unknown:
        valid = ", ".join(PRUNE_RULE_ORDER)
        raise ValueError(f"未知 DOM 裁剪规则：{unknown}；可选规则：{valid}")
    chosen = set(items)
    return tuple(name for name in PRUNE_RULE_ORDER if name in chosen)


def _validate_threshold(value: int | str | None) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError("DOM 裁剪阈值必须为非负整数")
    if isinstance(value, int):
        t = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        try:
            t = int(text, 10)
        except ValueError as exc:
            raise ValueError("DOM 裁剪阈值必须为非负整数") from exc
    else:
        # Reject floats and arbitrary non-integer types instead of silently truncating.
        raise ValueError("DOM 裁剪阈值必须为非负整数")
    if t < 0:
        raise ValueError("DOM 裁剪阈值必须为非负整数")
    return t


def resolve_prune_config(
    mode: str | PruneConfig | None = "none",
    rules: str | Iterable[str] | None = None,
    threshold: int | None = None,
) -> PruneConfig:
    """Resolve mode + optional rule override + threshold into a validated PruneConfig."""
    if isinstance(mode, PruneConfig):
        # Always re-validate/normalize even if object fields were tampered with.
        base_rules = parse_prune_rules(mode.rules) if rules is None else parse_prune_rules(rules)
        base_threshold = _validate_threshold(mode.threshold if threshold is None else threshold)
        base_mode = mode.mode
        if base_mode == "none" and rules is not None and base_rules:
            raise ValueError("dom_prune='none' 时不能同时指定裁剪规则；请省略 mode 或使用 'custom'")
        return PruneConfig(mode=base_mode, rules=base_rules, threshold=base_threshold)

    has_explicit_rules = rules is not None and (not isinstance(rules, str) or bool(rules.strip()))
    parsed_rules = parse_prune_rules(rules) if has_explicit_rules else ()
    t = _validate_threshold(threshold)

    if mode is None:
        if parsed_rules:
            return PruneConfig(mode="custom", rules=parsed_rules, threshold=t)
        if t > 0:
            raise ValueError("指定了 DOM 裁剪阈值但未启用裁剪模式；请设置 dom_prune='safe_clean' 或指定 dom_prune_rules")
        return PruneConfig(mode="none", rules=(), threshold=0)

    if not isinstance(mode, str):
        raise ValueError(f"未知 DOM 裁剪模式：{mode!r}；仅支持 {', '.join(sorted(PRUNE_MODES))}")

    norm_mode = (mode or "none").strip().lower()
    if norm_mode not in PRUNE_MODES:
        raise ValueError(
            f"未知 DOM 裁剪模式：{mode!r}；仅支持 {', '.join(sorted(PRUNE_MODES))}"
        )

    if norm_mode == "none":
        if parsed_rules or t > 0:
            raise ValueError("dom_prune='none' 时不能同时指定裁剪规则或非零阈值；请省略 dom_prune 或使用 'custom'")
        return PruneConfig(mode="none", rules=(), threshold=0)

    if has_explicit_rules:
        resolved_rules = parsed_rules
    elif norm_mode in PRUNE_PRESET_RULES:
        resolved_rules = PRUNE_PRESET_RULES[norm_mode]
    else:
        # mode == "custom" without explicit rules -> no-op safe empty tuple
        resolved_rules = ()

    return PruneConfig(mode=norm_mode, rules=resolved_rules, threshold=t)


def build_prune_script() -> str:
    """Assemble the browser-side modular capture + threshold waterfall JS script."""
    rule_entries = ",\n".join(
        f"  {json.dumps(name)}: {RULE_REGISTRY[name]['js']}"
        for name in PRUNE_RULE_ORDER
    )
    return (
        "const enabledRules = Array.isArray(arguments[0]) ? arguments[0] : [];\n"
        "const threshold = Number(arguments[1] || 0);\n"
        "const modeLabel = String(arguments[2] || 'custom');\n"
        "const RULES = {\n"
        + rule_entries
        + "\n};\n"
        + r"""
const origRoot = document.documentElement;
const root = origRoot.cloneNode(true);
const origAll = [...origRoot.querySelectorAll('*')];
const cloneAll = [...root.querySelectorAll('*')];
const liveByClone = new WeakMap();

// 1. Sync live form values, redact secrets, and bind live-element map (raw baseline)
for (let i = 0; i < origAll.length && i < cloneAll.length; i++) {
  const live = origAll[i];
  const cl = cloneAll[i];
  liveByClone.set(cl, live);
  const tag = cl.tagName.toUpperCase();
  if (tag === 'INPUT') {
    if (!['password', 'hidden'].includes(live.type)) cl.setAttribute('value', live.value);
    cl.toggleAttribute('checked', live.checked);
    if (['password', 'hidden'].includes(live.type)) cl.removeAttribute('value');
  } else if (tag === 'TEXTAREA') {
    cl.textContent = live.value;
  } else if (tag === 'SELECT') {
    [...cl.options].forEach((o, j) => o.toggleAttribute('selected', Boolean(live.options[j] && live.options[j].selected)));
  }
  for (const a of [...cl.attributes]) {
    if (/^(data-)?(token|secret|csrf|authorization|api-key)$/i.test(a.name)) {
      cl.setAttribute(a.name, '[redacted]');
    }
  }
}

const rawHtml = root.outerHTML;
const rawChars = rawHtml.length;
const ctx = { liveByClone };

// 2. Threshold-gated waterfall across enabled rules in canonical safety order
const steps = [];
const appliedRules = [];
const skippedRules = [];
let currentHtml = rawHtml;
let triggered = false;
let reachedThreshold = threshold > 0 ? (rawChars <= threshold) : null;

if (enabledRules.length > 0 && (threshold === 0 || rawChars > threshold)) {
  triggered = true;
  for (let idx = 0; idx < enabledRules.length; idx++) {
    const ruleName = enabledRules[idx];
    const fn = RULES[ruleName];
    if (!fn) continue;
    const beforeChars = currentHtml.length;
    const stats = fn(root, ctx) || {};
    currentHtml = root.outerHTML;
    const afterChars = currentHtml.length;
    appliedRules.push(ruleName);
    steps.push({
      rule: ruleName,
      before_chars: beforeChars,
      after_chars: afterChars,
      saved_chars: beforeChars - afterChars,
      stats,
    });
    if (threshold > 0 && afterChars <= threshold) {
      reachedThreshold = true;
      for (let j = idx + 1; j < enabledRules.length; j++) {
        skippedRules.push(enabledRules[j]);
      }
      break;
    }
  }
  if (threshold > 0 && currentHtml.length > threshold) {
    reachedThreshold = false;
  }
} else {
  for (const r of enabledRules) skippedRules.push(r);
}

const prunedChars = currentHtml.length;
const savedChars = rawChars - prunedChars;
const savedPct = rawChars ? Math.round(savedChars * 10000 / rawChars) / 100 : 0;

// Surface flat legacy CSS counters when css rule ran for easy inspection
const cssStep = steps.find(s => s.rule === 'css');
const cssStats = cssStep ? cssStep.stats : {};

return {
  raw_html: rawHtml,
  pruned_html: currentHtml,
  url: location.href,
  title: document.title,
  scroll: { top: scrollY, left: scrollX, height: origRoot.scrollHeight, width: origRoot.scrollWidth },
  scrollables: [...origRoot.querySelectorAll('*')].filter(e => e.clientHeight > 0 &&
    (e.scrollHeight > e.clientHeight + 2 || e.scrollWidth > e.clientWidth + 2)).map(e => ({
      tag: e.tagName, id: e.id, class: e.className, top: e.scrollTop, left: e.scrollLeft,
      height: e.clientHeight, scrollHeight: e.scrollHeight, width: e.clientWidth, scrollWidth: e.scrollWidth })),
  frame_count: document.querySelectorAll('iframe').length,
  prune_metrics: {
    mode: modeLabel,
    threshold,
    triggered,
    reached_threshold: reachedThreshold,
    enabled_rules: enabledRules,
    applied_rules: appliedRules,
    skipped_rules: skippedRules,
    raw_chars: rawChars,
    pruned_chars: prunedChars,
    saved_chars: savedChars,
    saved_pct: savedPct,
    steps,
    style_tags_removed: cssStats.style_tags_removed || 0,
    style_links_removed: cssStats.style_links_removed || 0,
    hidden_annotated: cssStats.hidden_annotated || 0,
    pointer_annotated: cssStats.pointer_annotated || 0,
  },
};
"""
    )


CAPTURE_MODULAR_PRUNED: str = build_prune_script()


def build_prune_prompt_notice(cfg: PruneConfig) -> str:
    """Build a concise system prompt note matching only the enabled pruning rules."""
    if not cfg.enabled:
        return ""
    rule_set = set(cfg.rules)
    parts: list[str] = []
    if cfg.threshold > 0:
        parts.append(
            f"当前DOM观察已开启阈值触发式安全裁剪（阈值 {cfg.threshold} 字符，启用规则：{','.join(cfg.rules)}；"
            f"仅当原始DOM超过阈值时按安全顺序依次清理，降至阈值以内即停止；未超阈值时提供完整原始DOM）"
        )
    else:
        parts.append(
            f"当前DOM观察已开启安全裁剪（启用规则：{','.join(cfg.rules)}）"
        )
    notes: list[str] = []
    if "base64" in rule_set:
        notes.append(
            "超长Base64图片负载已折叠为 data:image/...;base64,[omitted:...,h:...]（<img>与普通URL不变；若遇懒加载占位图请检查data-src等属性或先滚动）"
        )
    if "comments_meta" in rule_set:
        notes.append(
            "原页面HTML注释及<head>中纯SEO/图标类<meta>/<link>已移除（保留<title>、<base>、<link rel=\"next/prev\">及charset/viewport/refresh/CSP等功能性<meta>）"
        )
    if "svg_geometry" in rule_set:
        notes.append("<svg>内纯几何绘图路径已清理，但<svg>外壳、图表<text>、<use>图标引用及被引用的定义壳均保留")
    if "telemetry_attrs" in rule_set:
        notes.append("纯统计埋点属性已按严格黑名单移除（不删泛data-ct*及业务data-*属性）")
    if "css" in rule_set:
        notes.append(
            "已移除<style>与装饰性内联样式，保留必要内联CSS；元素前的 <!--[hidden]--> 与 <!--[clickable]--> 注释表示渲染后的隐藏/可点击提示（切勿点击被 <!--[hidden]--> 标记的元素，且勿将注释写入XPath）"
        )
    notes.append("完整<script>、业务<img>节点与节点结构顺序均保留；inspect_xpath核验与最终回放均在未裁剪的原始DOM上执行。")
    return "\n" + "。".join(parts) + "：" + "；".join(notes)
