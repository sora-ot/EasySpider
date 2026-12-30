"""Browser exploration protocol, separate from the compiled workflow IR."""
from __future__ import annotations
import math
import time

from browser_backend import By, Keys, Select, ActionChains


ACTION_PROMPT = r'''
【当前探索动作协议，与下文最终workflow的op协议不同】
每次只返回一个JSON对象，顶层必须使用action，禁止返回动作数组、禁止连续拼接多个JSON对象（如 {...}{...}）或直接返回op节点。
{"action":"inspect_xpath","xpath":"..."} 只读验证数量、文本、实时值、可见性与标签；若要验证循环内相对XPath（如 ./td[1] 或 .//input[...]），加可选 "scope_xpath":"外层循环XPath"（多层可传数组）；若网页已离开历史状态，可加可选 "snapshot_turn":轮次 离线验证历史快照XPath
{"action":"evaluate","code":"return ...;"} 浏览器JS观察、计算、维护window.rpa上下文（必须有最外层return才算程序通过）
{"action":"click","xpath":"..."} 点击唯一元素
{"action":"input","xpath":"...","value":"..."} 填写唯一元素并默认失焦(TAB)触发change保存；若为可搜索下拉框/联想输入框，加可选 "blur":false 保持焦点不关闭下拉浮层
{"action":"keypress","xpath":"...","key":"PAGE_DOWN"} 真实按键；另支持PAGE_UP/END/HOME/RIGHT/LEFT/TAB/ENTER
{"action":"select","xpath":"...","value":"...","by":"value"} 原生select，by可为value/text/index
{"action":"hover","xpath":"..."} 悬停唯一元素
{"action":"scroll","code":"定位容器并scrollBy;","wait":0.2} 滚动后等待
{"action":"wait","code":"return 就绪条件;","timeout":10} 或用xpath等待元素出现
{"action":"observe"} 重新观察DOM
{"action":"finish","workflow":{...}} 或 {"action":"finish","use_draft":true} 提交完整可复用流程；只有workflow.steps和draft_patch的step内才使用op。
script、loop、extract、condition等属于最终流程op，不是探索action。探索时运行JS必须用evaluate。
interactive模式：每次动作后下一轮都会重新发送当时的完整主文档DOM和滚动状态；异步加载需显式wait就绪条件。
填写探索只做必要的小样本验证，完整批量填写放在最终workflow；禁止在探索期重复提交整批数据。
不要只描述建议；但在提交 finish 前每轮只能迈出当前这 1 步真实浏览器动作，绝不替浏览器预演后续轮次。最终提交 finish 时给出完整可复用 workflow，不把试采值硬编码。
'''


def build_memory_prompt(keep_recent_max=6):
    kmax = max(1, int(keep_recent_max))
    bounce = min(3, kmax)
    return f'''
【可选上下文与增量流程草稿协议（所有字段均可选，省略不报错）】
每轮上下文包含：
- action_log：不限条数的极简全量记录（含每轮ev_id与program_passed），不含大段HTML；
- history：最近effective_k轮带完整工具输出/报错的短期工作记忆；
- workflow_draft：当前已积累的可修订最终op流程表（每步带step_id、verified、verification_status与evidence_ids）；
- working_summary：你上轮留下的进度总结；
- memory_policy：当前effective_k、允许范围keep_recent_range([1, {kmax}])与剩余探索轮次。
你可在返回action的同一JSON中附带以下可选控制字段：
1. "working_summary":"<=500字当前进度、已探明规律与下一步打算"（每轮覆盖，省略则沿用上轮）。
2. "keep_recent": 1到{kmax}的整数（以每轮memory_policy.keep_recent_range为准），自主决定下轮history保留最近几轮详细记录（刚折叠阶段可设为1，排错对比时可调大；出错时程序会自动保底>={bounce}）。
3. "draft_patch":[...] 增量维护workflow_draft里的最终op节点，支持5种原语：
   - {{"op":"insert","step":{{...}},"evidence_ids":["ev_1"]}}（可加 before/after 指定邻接step_id，或 parent_id/branch_index 插入循环或条件分支内）
   - {{"op":"update","step_id":"s2","patch":{{...}},"evidence_ids":["ev_4"]}}（修改xpath/code/value_js会自动清空旧证据，须重新引用精确匹配的新证据才会verified=true）
   - {{"op":"wrap","target_ids":["s2","s3"],"wrapper":{{"op":"loop","kind":"xpath","xpath":"..."}},"evidence_ids":["ev_5"]}}（将连续兄弟节点包进循环，保留内部合法验证状态）
   - {{"op":"remove","step_id":"s4"}}
   - {{"op":"replace_all","steps":[...]}}
严格双签原则：verified由程序严格判定——须先看过先前轮次探测结果，并引用真实通过(program_passed=true)、规范化表达式完全相等且同一页面上下文的ev_id；循环内相对XPath须通过带scope_xpath的inspect_xpath精确验证；历史快照验证标为snapshot_verified；网页回不去时的动态JS修改标为pending_replay留待回放验证。
草稿完备时可直接返回 {{"action":"finish","use_draft":true}}（也可同时附最后一次draft_patch），或照常返回 {{"action":"finish","workflow":{{...}}}}。
'''


MEMORY_PROMPT = build_memory_prompt(6)

ACTIONS = {'inspect_xpath', 'evaluate', 'click', 'input', 'keypress', 'observe',
           'finish', 'select', 'hover', 'scroll', 'wait', 'inspect_frame'}
ALIASES = {'script': 'evaluate', 'execute_script': 'evaluate', 'execute_js': 'evaluate',
           'fill': 'input', 'type': 'input', 'press': 'keypress'}
KEYS = ('PAGE_DOWN', 'PAGE_UP', 'END', 'HOME', 'RIGHT', 'LEFT', 'TAB', 'ENTER')
MEMORY_FIELDS = {'keep_recent', 'working_summary', 'draft_patch'}

INSPECT_XPATH_JS = r"""
const primary = arguments[0], alternatives = arguments[2] || [];
const scopeXPaths = Array.isArray(arguments[1]) ? arguments[1] : [];
const attrNames = ['id','name','type','role','aria-label','data-field','data-row-key','data-saved','placeholder','href','class'];
function serializeNode(node, scopeIndex) {
  if (node && node.nodeType === 1) {
    const tag = node.tagName.toLowerCase();
    const rect = node.getBoundingClientRect();
    const style = window.getComputedStyle(node);
    const visible = style.display !== 'none' && style.visibility !== 'hidden' && (rect.width > 0 || rect.height > 0);
    const attrs = {};
    for (const k of attrNames) {
      if (node.hasAttribute(k)) attrs[k] = String(node.getAttribute(k) || '').slice(0, 160);
    }
    const clone = node.cloneNode(true);
    for (const secret of clone.querySelectorAll('input[type="password"],input[type="hidden"]')) {
      secret.removeAttribute('value');
    }
    if (clone.tagName === 'INPUT' && ['password', 'hidden'].includes((clone.type || '').toLowerCase())) {
      clone.removeAttribute('value');
    }
    const item = {
      tag,
      text: String(node.innerText || node.textContent || '').trim().slice(0, 500),
      visible,
      attrs,
      outerHTML: String(clone.outerHTML || '').slice(0, 2500),
    };
    if (scopeIndex !== null && scopeIndex !== undefined) item.scope_index = scopeIndex;
    if (tag === 'input') {
      const itype = (node.type || '').toLowerCase();
      item.value = ['password', 'hidden'].includes(itype) ? '' : String(node.value || '').slice(0, 200);
      if (itype === 'checkbox' || itype === 'radio') item.checked = Boolean(node.checked);
    } else if (tag === 'textarea') {
      item.value = String(node.value || '').slice(0, 200);
    } else if (tag === 'select') {
      item.value = String(node.value || '').slice(0, 200);
    }
    return item;
  }
  const fallback = {tag: '#node', text: String(node ? node.nodeValue || '' : '').slice(0, 500), outerHTML: ''};
  if (scopeIndex !== null && scopeIndex !== undefined) fallback.scope_index = scopeIndex;
  return fallback;
}
function inspect(xpath) {
const groups = [];
if (!scopeXPaths.length) {
  const snapshot = document.evaluate(xpath, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
  const elements = [];
  const limit = Math.min(snapshot.snapshotLength, 8);
  for (let i = 0; i < limit; i++) {
    elements.push(serializeNode(snapshot.snapshotItem(i), null));
  }
  groups.push(Array.from({length:snapshot.snapshotLength}, (_,i)=>snapshot.snapshotItem(i)));
  return {groups, count: snapshot.snapshotLength, source: 'live', elements};
}
const MAX_SCOPES = 500;
const PER_SCOPE_PREVIEW_LIMIT = 20;
let roots = [document];
let scopeTruncated = false;
let totalScopeCount = 0;
for (const sx of scopeXPaths) {
  const nextRoots = [];
  let levelTotal = 0;
  for (const root of roots) {
    const snap = document.evaluate(sx, root, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
    levelTotal += snap.snapshotLength;
    for (let i = 0; i < snap.snapshotLength; i++) {
      if (nextRoots.length < MAX_SCOPES) {
        nextRoots.push(snap.snapshotItem(i));
      } else {
        scopeTruncated = true;
      }
    }
  }
  roots = nextRoots;
  totalScopeCount = levelTotal;
}
const checkedCount = roots.length;
const partial = scopeTruncated || checkedCount < totalScopeCount;
const perScopeCounts = [];
const nonUniqueSamples = [];
const elements = [];
let totalMatches = 0;
let allGeOne = checkedCount > 0;
let allEqOne = checkedCount > 0;
for (let si = 0; si < checkedCount; si++) {
  const snap = document.evaluate(xpath, roots[si], null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
  const c = snap.snapshotLength;
  groups.push(Array.from({length:c}, (_,i)=>snap.snapshotItem(i)));
  if (si < PER_SCOPE_PREVIEW_LIMIT) perScopeCounts.push(c);
  if (c < 1) allGeOne = false;
  if (c !== 1) {
    allEqOne = false;
    if (nonUniqueSamples.length < 5) nonUniqueSamples.push({scope_index: si, count: c});
  }
  totalMatches += c;
  for (let j = 0; j < c && elements.length < 8; j++) {
    elements.push(serializeNode(snap.snapshotItem(j), si));
  }
}
const out = {
  groups,
  count: totalMatches,
  scope_count: totalScopeCount,
  checked_scope_count: checkedCount,
  partial,
  per_scope_counts: perScopeCounts,
  all_at_least_one_in_scope: !partial && allGeOne,
  all_unique_in_scope: !partial && allEqOne,
  scope_xpaths: scopeXPaths,
  source: 'live',
  elements,
};
if (nonUniqueSamples.length) out.non_unique_samples = nonUniqueSamples;
return out;
}
function query(xpath) {
  try { return inspect(xpath); }
  catch (e) {
    if (!alternatives.length) throw e;
    return {groups:[],count:0,elements:[],source:'live',error:String(e.message).slice(0,300)};
  }
}
const {groups, ...result} = query(primary);
if (alternatives.length) {
  result.xpath = primary;
  result.fallback_results = alternatives.map(xpath => {
    const {groups:rows, ...other} = query(xpath);
    const same_count = !result.error && !other.error && groups.length === rows.length &&
      groups.every((g,i)=>g.length === rows[i].length);
    const same_elements = result.count > 0 && same_count && groups.every((g,i)=>{
      const set = new Set(rows[i]);
      return g.every(n=>n.nodeType===1 && set.has(n));
    });
    const same_order = same_elements && groups.every((g,i)=>g.every((n,j)=>n===rows[i][j]));
    const equivalent = same_order && result.count>0 && !result.partial &&
      result.all_at_least_one_in_scope !== false && xpath !== primary;
    return {xpath,...other,same_count,same_elements,same_order,equivalent};
  });
}
return result;
"""


def _text(action, name):
    value = action.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"动作 {action['action']} 缺少有效的 {name} 字段")
    return value


def _seconds(value, name, maximum):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(name + ' 必须为有效秒数') from None
    if not math.isfinite(number) or not 0 <= number <= maximum:
        raise ValueError(f'{name} 必须在0到{maximum}秒之间')
    return number


def normalize_action(decision):
    """Accept a small explicit compatibility set; never execute structural ops."""
    if not isinstance(decision, dict):
        raise ValueError('探索响应必须是单个JSON对象，包含action字段')
    if 'action' not in decision and 'op' not in decision:
        core_keys = set(decision) - MEMORY_FIELDS
        if core_keys == {'workflow'} and isinstance(decision['workflow'], dict):
            decision = {**decision, 'action': 'finish'}
        elif isinstance(decision.get('steps'), list) and isinstance(decision.get('start_url'), str):
            # A bare final workflow is still compiled and checked against the
            # confirmed plan; its steps are never run as exploration actions.
            wf = {k: v for k, v in decision.items() if k not in MEMORY_FIELDS}
            decision = {'action': 'finish', 'workflow': wf}
    raw = decision.get('action', decision.get('op'))
    kind = ALIASES.get(raw, raw) if isinstance(raw, str) else None
    if 'action' in decision and 'op' in decision:
        op = decision['op']
        if kind != (ALIASES.get(op, op) if isinstance(op, str) else None):
            raise ValueError('探索响应中的action与op冲突；每次只允许一个action')
    if kind not in ACTIONS:
        if raw is None:
            raise ValueError('探索响应缺少action；收到的顶层字段：'+str(list(decision)[:20])+
                             '。工具动作使用action，最终流程使用{"action":"finish","workflow":{...}}')
        raise ValueError(f'未知探索action：{str(raw)[:120]!r}；支持 ' + '、'.join(sorted(ACTIONS)) +
                         '。流程节点必须放在finish.workflow.steps内')
    action = {k: v for k, v in decision.items() if k != 'op' and k not in MEMORY_FIELDS}
    action['action'] = kind
    if "frame_path" in action or "framePath" in action:
        raise ValueError("探索动作请使用 frame_id 指定目标文档")
    if "frame_id" in action and (not isinstance(action["frame_id"], str) or not action["frame_id"]):
        raise ValueError("frame_id 必须是观察中的有效编号")
    if kind in {'evaluate', 'scroll'}:
        _text(action, 'code')
    if kind in {'inspect_xpath', 'click', 'input', 'keypress', 'select', 'hover'}:
        _text(action, 'xpath')
    if kind == 'inspect_xpath' and action.get('snapshot_turn') is not None:
        st = action['snapshot_turn']
        if isinstance(st, bool) or not isinstance(st, int) or st < 1:
            raise ValueError('inspect_xpath 的 snapshot_turn 必须为正整数轮次')
    if kind == 'inspect_xpath' and action.get('scope_xpath') is not None:
        sx = action['scope_xpath']
        if isinstance(sx, str):
            if not sx.strip():
                raise ValueError('inspect_xpath 的 scope_xpath 不能为空字符串')
            action['scope_xpaths'] = [sx.strip()]
        elif isinstance(sx, list) and sx and all(isinstance(x, str) and x.strip() for x in sx):
            action['scope_xpaths'] = [x.strip() for x in sx]
        else:
            raise ValueError('inspect_xpath 的 scope_xpath 必须为非空字符串或非空字符串数组')
    elif kind == 'inspect_xpath' and action.get('scope_xpaths') is not None:
        sxs = action['scope_xpaths']
        if isinstance(sxs, list) and sxs and all(isinstance(x, str) and x.strip() for x in sxs):
            action['scope_xpaths'] = [x.strip() for x in sxs]
        else:
            raise ValueError('inspect_xpath 的 scope_xpaths 必须为非空字符串数组')
    if kind in {'input', 'select'}:
        if 'value' not in action or action['value'] is None or isinstance(action['value'], (dict, list)):
            raise ValueError(f'动作 {kind} 缺少有效的value字段')
    if kind == 'input' and action.get('blur') is not None:
        if not isinstance(action['blur'], bool):
            raise ValueError('input 的 blur 必须是布尔值')
    if kind == 'keypress' and action.get('key') not in KEYS:
        raise ValueError('keypress的key无效：' + str(action.get('key')))
    if kind == 'select' and action.get('by', 'value') not in {'value', 'text', 'index'}:
        raise ValueError('select的by必须是value/text/index')
    if kind == 'wait':
        _text(action, 'code' if action.get('code') else 'xpath')
        action['timeout'] = _seconds(action.get('timeout', 10), 'timeout', 60)
    if kind == 'scroll':
        action['wait'] = _seconds(action.get('wait', .2), 'wait', 10)
    if kind == 'finish':
        use_draft = bool(action.get('use_draft'))
        has_wf = isinstance(action.get('workflow'), dict)
        if not has_wf and not use_draft:
            raise ValueError('finish必须包含workflow对象，或设置use_draft=true使用已积累的workflow_draft')
    return action


def execute_action(driver, action, *, display=None):
    """Execute a validated exploration action against the live browser."""
    kind = action['action']
    fid = action.get("frame_id")
    if fid and fid != "MAIN":
        resolved = getattr(driver, "frame_resolution", None)
        if (not getattr(driver, "_active_frame_path", None) or not resolved
                or resolved[-1].get("frame_id") != fid):
            raise ValueError("请先进入对应 frame_id 的文档")
    if kind == 'observe':
        return {'observed': True}
    if kind in {'evaluate', 'scroll'}:
        result = driver.execute_script(action['code'])
        if kind == 'scroll':
            time.sleep(action['wait'])
        return result
    if kind == 'wait':
        deadline = time.monotonic() + action['timeout']
        while True:
            result = (driver.execute_script(action['code']) if action.get('code') else
                      any(driver.find_elements(By.XPATH, path)
                          for path in [action['xpath'], *action.get('fallback_xpaths', [])]))
            if result:
                return {'ready': True, 'result': result}
            if time.monotonic() >= deadline:
                raise TimeoutError('wait条件在指定时间内未就绪')
            time.sleep(.1)
    if kind == 'inspect_xpath':
        return driver.execute_script(INSPECT_XPATH_JS, action['xpath'], action.get('scope_xpaths') or [], action.get('fallback_xpaths') or [])
    elements = driver.find_elements(By.XPATH, action['xpath'])
    if len(elements) != 1:
        raise ValueError(f'动作XPath须唯一匹配，实际{len(elements)}')
    element = elements[0]
    # Read the caption before navigation, without changing tool results or model history.
    if display is not None and kind != "keypress":
        try:
            display["label"] = driver.execute_script("""
                const el = arguments[0];
                const name = el.getAttribute('aria-label') || el.getAttribute('placeholder') ||
                  (el.matches('button,a,summary,[role=button],[role=tab]') && !el.isContentEditable
                    ? el.innerText : '');
                return name && name.length <= 40 ? name : '';
            """, element)
        except Exception:
            pass  # A missing or stale label must never prevent the action.
    if kind == 'click':
        handles = set(driver.window_handles)
        element.click()
        time.sleep(.2)
        opened = [h for h in driver.window_handles if h not in handles]
        if opened:
            driver.switch_to.window(opened[-1])
    elif kind == 'input':
        if element.get_attribute('value'):
            element.send_keys(Keys.CONTROL, 'a'); element.send_keys(Keys.BACKSPACE)
        text_val = str(action['value'])
        if text_val:
            element.send_keys(text_val)
        if action.get('blur', True):
            element.send_keys(Keys.TAB)
    elif kind == 'keypress':
        element.send_keys(getattr(Keys, action['key']))
    elif kind == 'hover':
        ActionChains(driver).move_to_element(element).perform()
    elif kind == 'select':
        select = Select(element)
        by = action.get('by', 'value')
        if by == 'index': select.select_by_index(int(action['value']))
        elif by == 'text': select.select_by_visible_text(str(action['value']))
        else: select.select_by_value(str(action['value']))
    return {'executed': kind}
