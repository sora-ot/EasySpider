"""Bounded DOM-derived accessibility view. Control IDs belong to a single observation."""
import json
from .online import ObservationUnavailable

# IDs and element references are assigned in the same traversal. Never mark the page with attributes.
_VIEW = r"""
const clean = x => String(x||'').replace(/\s+/g,' ').trim().slice(0,96);
const children = e => e.localName === 'slot' && e.assignedElements
  ? e.assignedElements({flatten:true}) : Array.from((e.shadowRoot || e).children);
const visible = e => {
  const r=e.getBoundingClientRect(), s=getComputedStyle(e);
  return e.isConnected && r.width>0 && r.height>0 && s.display!=='none' &&
    s.visibility==='visible' && s.opacity!=='0' && !e.closest('[hidden],[aria-hidden=true],[inert]');
};
const label = e => {
  const refs = (e.getAttribute('aria-labelledby')||'').split(/\s+/);
  return clean(refs.map(id=>e.getRootNode().getElementById?.(id)?.innerText||'').join(' ')) ||
    clean(e.getAttribute('aria-label') || e.labels?.[0]?.innerText || e.placeholder);
};
const roles = {a:'link',input:'textbox',textarea:'textbox',select:'combobox',summary:'summary',
  form:'form',nav:'navigation',ul:'list',ol:'list',li:'listitem',tr:'row',th:'columnheader',
  table:'table',section:'region',fieldset:'group',article:'article',main:'main',aside:'complementary'};
const roleOf = e => e.getAttribute('role') ||
  (e.localName==='input' && ['radio','checkbox','button','submit','search'].includes(e.type)
    ? e.type : roles[e.localName] || e.localName);
const describe = e => {
  const role=clean(roleOf(e)), name=label(e) || clean(e.title || (e.matches('input[type=button],input[type=submit],input[type=reset]')?e.value:
    e.matches('input,select,textarea')?'':e.innerText) || e.name || e.id);
  const disabled=e.matches(':disabled,[aria-disabled=true]');
  const blocked = disabled || !e.matches('button,a,summary,[role=button],[role=tab],[role=link],[aria-expanded]');
  const state={};
  if (disabled) state.disabled=true;
  for(const key of ['expanded','selected','checked','pressed','required']) {
    const v=e.getAttribute('aria-'+key);
    if(v!==null) state[key]=clean(v);
  }
  if (e.matches('input[type=checkbox],input[type=radio]')) state.checked=e.checked;
  if (e.matches('details > summary')) state.expanded=e.parentElement.open;
  if (e.matches('select')) state.options=Array.from(e.options).slice(0,8).map(o=>clean(o.text));
  return {role,name,state,action:blocked?'':'click'};
};
const boxes=Array.from(document.querySelectorAll('dialog,[role=dialog],[role=alertdialog],.ant-modal,.el-dialog,.modal')).filter(visible);
const scope=boxes.at(-1)||document.body||document.documentElement;
const nodes=[], controls=[], lines=[];
let scanned=0, truncated=false;
const visit=(e,depth,level)=>{
  if (scanned++>=4000 || level>64 || lines.length>=300 || controls.length>=100) {truncated=true;return;}
  if (e.matches('script,style,template,noscript,svg,[hidden],[aria-hidden=true],[inert]')) return;
  const style=getComputedStyle(e);
  if(style.display==='none'||style.opacity==='0')return;
  const shown=visible(e);
  if (e.matches('iframe,frame')) {
    if (shown) {
      const desc=clean(e.title || e.name || e.id).replace(/https?:\/\/\S+|\S+@\S+/gi,'…');
      lines.push([depth,e.localName+' '+desc+'']);
    }
    return;
  }
  if(shown && e.matches('button,a,input,textarea,select,summary,[role=button],[role=tab],[role=link],[role=checkbox],[role=radio],[role=combobox],[role=menuitem],[role=switch],[role=textbox],[aria-expanded]')){
    const el=describe(e);
    nodes.push(e);
    controls.push(el);
    lines.push([depth,nodes.length]);
    return;
  }
  const group=e.matches('main,aside,section,nav,article,fieldset,form,dialog,table,tr,ul,ol,li,[role],.ant-modal,.el-dialog,.modal');
  if(shown && group) {
    const title=label(e)||clean(e.querySelector(':scope > legend,:scope > caption,:scope > h1,:scope > h2,:scope > h3')?.innerText);
    lines.push([depth,roleOf(e)+(title?' '+title:'')]);
    depth++;
  }
  if(shown && !e.isContentEditable && !e.matches('option')) {
    const content=e.localName==='slot' && e.assignedNodes ? e.assignedNodes({flatten:true}) : e.childNodes;
    const text=clean(Array.from(content).filter(n=>n.nodeType===3).map(n=>n.textContent).join(' '));
    if(text)lines.push([depth,(e.matches('h1,h2,h3,h4,h5,h6,[role=heading]')?'heading ':'text ')+text]);
  }
  if(e.isContentEditable)return;
  const counts={};
  for(const child of children(e)){
    if(e.matches('details:not([open])') && !child.matches('summary'))continue;
    if(scanned>=4000 || lines.length>=300 || controls.length>=100){truncated=true;break;}
    if(child.matches('tr,li,[role=row],[role=listitem]') && visible(child)){
      const kind=roleOf(child);
      counts[kind]=(counts[kind]||0)+1;
      if(counts[kind]>4){
        if(counts[kind]===5)lines.push([depth,'… 其余重复项已折叠']);
        truncated=true;
        continue;
      }
    }
    visit(child,depth,level+1);
  }
};
visit(scope,0,0);
if(arguments[0]) window.__studioPreflightTarget = i => {
  const e=nodes[i];
  if(!e || !visible(e) || JSON.stringify(describe(e))!==JSON.stringify(controls[i]))return null;
  return e;
};
return {controls,lines,truncated,dialogs:boxes.length,
  heading:clean(scope.querySelector('h1,h2,h3,[role=heading],.ant-modal-title')?.innerText)};
"""

_INSPECT = r"""
const e=window.__studioPreflightTarget?.(arguments[0]);
if(!e)return null;
// Only describe the element and its container chain. No form values, URLs or executable content.
const copy = el => {
  const out=document.createElement(el.localName.includes('-')?'div':el.localName);
  for(const k of ['id','name','type','role','class','placeholder','title','aria-label','aria-expanded',
                  'aria-disabled','aria-checked','aria-selected','aria-controls','data-testid','data-role']) {
    if(el.hasAttribute(k)) out.setAttribute(k,el.getAttribute(k).slice(0,100));
  }
  return out;
};
let box=copy(e);
if(!e.matches('input,textarea,select')&&!e.isContentEditable)box.textContent=(e.innerText||'').trim().slice(0,120);
let p=e.parentElement;
for(let i=0;p && i<3 && p!==document.body;i++,p=p.parentElement) {
  const outer=copy(p);
  outer.appendChild(box);
  box=outer;
}
return box.outerHTML.slice(0,1600);
"""
TREE_BUDGET = 16000


def _read(driver, interactive=True, policy="low_risk"):
    state = driver.execute_script(_VIEW, interactive)
    for i, el in enumerate(state['controls'], 1):
        kind = el.pop('action')
        el.update(idx=i, allowed=kind if interactive and policy == 'low_risk' else '')
    return state


def _lines(state, first_idx=1, offset=0):
    idx = first_idx
    for depth, item in state["lines"][offset:]:
        local = None
        if isinstance(item, int):
            local = item
            el = state["controls"][item-1]
            flags = " ".join(f"{key}={val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)}"
                             for key, val in el["state"].items())
            item = f'[{idx}] {el["role"]} "{el["name"]}" {flags + " " if flags else ""}{el["allowed"] or "只读"}'
            idx += 1
        yield "  " * min(depth, 10) + item, local


def view(driver, interactive=True, policy="low_risk"):
    state = _read(driver, interactive, policy)
    state["a11y_tree"] = "\n".join(line for line, _ in _lines(state))
    del state["lines"]
    return state


def observe_tree(tab, *, policy="low_risk", focus=None, budget=None, offset=0):
    """Spend the budget in breadth-first order or on one explicitly requested frame."""
    directory = tab.inventory()
    if focus and not any(d["frame_id"] == focus for d in directory):
        raise ValueError("目标框架已离开页面，请重新观察")
    remaining = TREE_BUDGET if budget is None else budget
    lines, controls = [], []
    result = dict(controls=controls, frames=directory, heading="", dialogs=0, truncated=False)
    if focus:
        result["focus"] = focus
    exhausted = False
    for item in directory:
        fid = item["frame_id"]
        if (focus and fid != focus) or exhausted:
            item["omitted"] = "focus" if focus else "budget"
            result["truncated"] = True
            continue
        try:
            page = _read(tab.document(fid), policy=policy)
        except (ObservationUnavailable, ValueError):
            item["omitted"] = "unavailable"
            result["truncated"] = True
            continue
        header = f"[{fid} ← {item['parent_id']}] " if item["parent_id"] else "[MAIN] "
        block, group = [header + (item.get("title") or item["name"])], []
        start = offset if focus else 0
        if start and start >= len(page["lines"]):
            raise ValueError("文档已变化，请重新获取语义树")
        cost = len(block[0])+1
        for pos, (line, local) in enumerate(_lines(page, len(controls)+1, start), start):
            entry = None
            if local is not None:
                idx = len(controls)+len(group)+1
                entry = dict(page["controls"][local-1], idx=idx, local_idx=local, frame_id=fid)
                cost += len(json.dumps(entry, ensure_ascii=False)) + 2
            cost += len(line)+1
            if cost > remaining:
                exhausted = result["truncated"] = True
                if not lines and pos > start:
                    item["next_offset"] = pos
                break
            if entry:
                group.append(entry)
            block.append(line)
        if exhausted and lines:
            item["omitted"] = "budget"
            continue
        remaining -= cost
        if page["truncated"] or exhausted:
            item["truncated"] = result["truncated"] = True
        lines.extend(block)
        controls.extend(group)
        result["heading"] = result["heading"] or page["heading"]
        result["dialogs"] += page["dialogs"]
    tab.controls = controls
    result["a11y_tree"] = "\n".join(lines)
    return result


def inspect_control(driver, control):
    if "frame_id" in control:
        idx = control["idx"]
        if not 1 <= idx <= len(driver.controls) or driver.controls[idx-1] is not control:
            raise ValueError("控件编号不属于当前观察轮次")
        driver = driver.document(control["frame_id"])
    fragment = driver.execute_script(_INSPECT, control.get("local_idx", control["idx"]) - 1)
    if not fragment:
        raise ValueError("控件已失效，请重新观察页面")
    return {**control, "local_html": fragment}
