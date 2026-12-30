const $ = id => document.getElementById(id);
const defaultModels = {deepseek:'deepseek-flash', gpt:'gpt-4o-mini', gemini:'gemini-2.5-flash', custom:''};
let session = sessionStorage.getItem('ai_rpa_session');
let config = null, messages = [], latestPlan = null, revision = 0;
let stateStatus = 'new', busy = false, timer = null, conversationEpoch = 0;
let attachedInputs = {}, availableInputs = [], uploadingFile = false;
let attachmentKey = '', boundInputs = {}, plannedInputs = {};
let templateSlots = {};
let profileState = {profiles:[], active_manual_browsers:[], profile_root:'', easyspider_profiles_relative:''};

let taskOptions = null, globalEditing = false;
function globalOptions() { return {...config.global_options}; }
function currentOptions() { return taskOptions || globalOptions(); }
const fields = $('advanced-form').elements;
function optionsAvailability() {
  fields.profile_id.disabled = !fields.use_profile.checked;
  $('profile-note').textContent = fields.use_profile.checked ?
    '工作台探索、回放和修复会使用所选文件夹。可在侧栏的站点登录中管理。' :
    '使用临时浏览器。当前窗口中的登录状态不会保留到下一次探索或回放。';
  fields.pre_max_steps.disabled = !fields.pre_explore.checked;
  const policy = fields.write_policy.value;
  $('write-note').textContent = {
    offline:'只在副本上操作。动态请求不可用，手动回放会单独连接真实网站。',
    interactive:'正式探索会操作真实页面，填写、失焦或点击可能保存数据。',
    sample:'正式探索只加载每张输入表的第一条记录。网页仍可真实提交，回放将使用整张表。',
    test:'仅用于可重复写入的测试站点。自动回放会执行全部循环。'
  }[policy];
  fields.auto_replay.disabled = policy !== 'test';
  if (fields.auto_replay.disabled) fields.auto_replay.checked = false;
  fields.auto_repair.disabled = config.repair_mode === 'off';
  if (fields.auto_repair.disabled) fields.auto_repair.checked = false;
  fields.max_rounds.disabled = fields.auto_repair.disabled;
  const hybrid = config.repair_mode === 'hybrid';
  const single = fields.max_rounds.valueAsNumber === 1;
  fields.repair_timeout.disabled = !hybrid;
  fields.allow_reexploration.disabled = !hybrid || single;
  fields.max_reexplorations.disabled = fields.allow_reexploration.disabled || !fields.allow_reexploration.checked;
  fields.reexplore_steps.max = Math.max(30, config.advanced_defaults.reexplore_steps);
  fields.reexplore_steps.disabled = fields.max_reexplorations.disabled || !fields.max_reexplorations.valueAsNumber;
  $('repair-note').textContent = !hybrid ? '故障探索和总超时适用于混合修复模式。'
    : single ? '只修复一轮时没有后续轮次，故障探索不会启动。'
    : fields.reexplore_steps.disabled ? '故障探索已关闭，仍可根据失败快照修复。'
    : '同一故障最多探索一次。查看控件、观察、点击、滚动或等待各算一步。前缀恢复和总结不计步。';
}
function fillOptions(o) {
  profileChoices(fields.profile_id, o.profile_id);
  for (const [name,value] of Object.entries(o)) {
    const input = fields.namedItem(name);
    if (!input) continue;
    if (input.type === 'checkbox') input.checked = value;
    else input.value = value;
  }
  optionsAvailability();
}
async function openOptions(global) {
  try { await loadProfiles(); } catch (exc) { error(exc.message); return; }
  globalEditing = global;
  $('options-error').textContent = '';
  $('options-title').textContent = global ? '全局高级选项' : '本任务高级选项';
  $('options-scope').textContent = global ? '在 EasySpider 本地保存新任务的默认值。已有任务保留自己的设置。' : '只影响本次生成和回放，可随时重新载入全局设置。';
  $('reset-options').textContent = global ? '还原初始设置' : '载入全局设置';
  $('apply-options').textContent = global ? '保存全局设置' : '应用到本任务';
  fillOptions(global ? globalOptions() : currentOptions());
  $('advanced-dialog').showModal();
}
$('global-options').onclick = () => openOptions(true);
$('task-options').onclick = () => openOptions(false);
$('advanced-form').onchange = optionsAvailability;
$('advanced-form').oninput = optionsAvailability;
$('cancel-options').onclick = () => $('advanced-dialog').close();
$('reset-options').onclick = () => fillOptions(globalEditing ? config.advanced_defaults : globalOptions());
$('advanced-form').onsubmit = async event => {
  event.preventDefault();
  const value = {};
  for (const key of Object.keys(config.advanced_defaults)) {
    const f = fields.namedItem(key);
    value[key] = f.type === 'checkbox' ? f.checked : f.type === 'number' ? f.valueAsNumber : f.value;
  }
  $('apply-options').disabled = true;
  try {
    const data = await api('/api/advanced', {advanced:value, global:globalEditing, session:globalEditing ? null : session});
    if (globalEditing) config.global_options = data.advanced;
    else if (data.state) hydrate(data.state);
    else taskOptions = data.advanced;
    $('advanced-dialog').close();
  } catch (exc) { $('options-error').textContent = exc.message; }
  finally { $('apply-options').disabled = false; }
};

function show(id, yes = true) { $(id).classList.toggle('hidden', !yes); }
function error(message = '') {
  const id = $('setup-card').open ? 'settings-error' : $('profile-browser-card').open ? 'profile-error' : 'error';
  $(id).textContent = message;
}
function atBottom(scroller) {
  // scrollTop can be fractional at non-integer display scales.
  return scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2;
}
function progressVisible() {
  return !$('progress-card').classList.contains('hidden');
}
function resultReady() {
  return stateStatus === 'preview' || stateStatus === 'saved';
}
let newProgress = false;
function updateJumpButton() {
  if (!progressVisible()) return;
  const button = $('progress-latest');
  const ready = resultReady();
  button.hidden = ready ? $('result-card').getBoundingClientRect().top < innerHeight - 70 :
    atBottom(document.scrollingElement);
  if (button.hidden) { newProgress = false; return; }
  const label = ready ? '查看生成结果' : stateStatus === 'awaiting_login' ? '前往登录确认' :
    stateStatus === 'error' || stateStatus === 'closed' ? '查看停止原因' :
    newProgress ? '有新进展，回到底部' : '回到底部';
  const caption = button.querySelector('span');
  if (caption.textContent !== label) caption.textContent = label;
}
function jumpToLatest() {
  if (resultReady()) $('result-card').scrollIntoView({block:'start'});
  else document.scrollingElement.scrollTop = document.scrollingElement.scrollHeight;
  updateJumpButton();
}
$('progress-latest').onclick = jumpToLatest;
window.addEventListener('scroll', updateJumpButton, {passive:true});
window.addEventListener('resize', updateJumpButton);

function progressStatus(state) {
  if (state.status === 'running') return state.activity || '正在打开目标网页…';
  if (state.status === 'awaiting_login') return '探索已暂停，请在浏览器中完成登录或验证。';
  if (state.status === 'closed') return '浏览器已关闭，网页探索已结束。';
  if (state.status === 'error') {
    const reason = state.error || '';
    if (reason.includes('达到模型决策预算')) return '已达到生成轮数上限，尚未生成流程。请细化需求，或在本任务选项中调高“最多生成轮数”。';
    if (reason.startsWith('模型请求失败')) return '模型请求失败，请检查网络和模型设置后重试。';
    if (/登录|用户信息/.test(reason) && reason.length < 80) return reason;
    return '探索未完成。请查看错误详情，调整需求或设置后重试。';
  }
  return '探索完成，可在下方查看流程。';
}
function renderProgress(state, reset = false) {
  const list = $('events');
  const events = state.events || [];
  if (reset) {
    list.replaceChildren();
    $('progress-details').open = false;
    newProgress = false;
  }
  // The server sends the whole append-only history. Keep existing rows (and text selections) intact.
  for (let i = list.childElementCount; i < events.length; i++) {
    list.append(textElement('li', events[i]));
    newProgress = true;
  }
  const status = $('status'), label = progressStatus(state);
  status.dataset.state = state.status;
  if (status.textContent !== label) status.textContent = label;
  $('progress-details').hidden = !state.error || state.error === label;
  $('progress-error').textContent = state.error || '';
}
function charCount(value) { return Array.from(value).length; }
function credentials() {
  return {provider:$('provider').value, model:$('model').value.trim(), api_key:$('api-key').value.trim()};
}
async function api(path, body) {
  const res = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}
function textElement(tag, value, className) {
  const element = document.createElement(tag);
  element.textContent = value;
  if (className) element.className = className;
  return element;
}
function renderPlan(bubble, plan, number) {
  if (plan.risk_assessment) {
    const review = plan.risk_assessment;
    const label = `AI \u5b89\u5168\u5ba1\u6838: ${review.risk || 'unknown'}${review.reason ? ` - ${review.reason}` : ''}`;
    bubble.append(textElement('div', label, 'meta'));
  }
  bubble.append(textElement('div', `AI · 第 ${number} 版流程`, 'who'));
  bubble.append(textElement('h3', plan.task_name || '通用流程'));
  bubble.append(textElement('div', '起始网址：' + (plan.start_url || '待确定') +
    '\n选择理由：' + (plan.url_reason || '未说明'), 'meta'));
  const steps = document.createElement('ol');
  (plan.steps || []).forEach(step => steps.append(textElement('li', step)));
  bubble.append(steps);
  const pagination = plan.pagination === 'until_end' ? '直到没有下一页' :
    plan.pagination === 'page_limit' ? `最多 ${plan.page_limit || '?'} 页` : '不翻页';
  const inputEntries = Object.entries(plan.inputs || {});
  const inputsLine = inputEntries.length ?
    '\n输入表格：' + inputEntries.map(([alias, fname]) => `${fname}（别名 ${alias}）`).join('；') : '';
  bubble.append(textElement('div', '输出字段：' + ((plan.fields || []).join('、') || '无（动作或填写流程）') +
    '\n翻页方式：' + pagination + inputsLine, 'meta'));
  if (plan.notes) bubble.append(textElement('p', plan.notes, 'hint'));
  if (plan.needs_clarification) {
    bubble.append(textElement('h3', '请继续补充'));
    const questions = document.createElement('ol');
    (plan.questions || []).forEach(question => questions.append(textElement('li', question)));
    bubble.append(questions);
  }
}
function updateChatJump() {
  $('chat-latest').hidden = atBottom($('chat-log'));
}
$('chat-log').addEventListener('scroll', updateChatJump, {passive:true});
new ResizeObserver(updateChatJump).observe($('chat-log'));
$('chat-latest').onclick = () => {
  $('chat-log').scrollTop = $('chat-log').scrollHeight;
  updateChatJump();
};
function renderMessages(items) {
  const log = $('chat-log');
  const follow = atBottom(log), top = log.scrollTop;
  log.replaceChildren();
  let number = 0;
  items.forEach(item => {
    const bubble = document.createElement('div');
    bubble.className = 'bubble ' + item.role;
    if (item.role === 'user') {
      bubble.append(textElement('div', '你', 'who'));
      bubble.append(textElement('div', item.content || ''));
    } else {
      if (item.edit) {
        bubble.append(textElement('div', 'AI · 局部修改建议', 'who'));
        bubble.append(textElement('p', item.edit.summary || ''));
        (item.edit.questions || []).forEach(q => bubble.append(textElement('p', q)));
        bubble.append(textElement('div', '请在下方流程图区域查看改动并确认应用。', 'hint'));
      } else {
        number += 1;
        renderPlan(bubble, item.plan, number);
      }
    }
    log.append(bubble);
  });
  log.scrollTop = follow ? log.scrollHeight : top;
  updateChatJump();
}
let library = [], selectedId = null, activeResult = null;
function drawLibrary() {
  selectedId = null;
  $('import-confirm').disabled = true;
  $('library-error').textContent = '';
  const query = $('library-search').value.trim().toLowerCase();
  const matches = library.filter(item => ('#' + item.id + ' ' + item.name + ' ' + item.host).toLowerCase().includes(query));
  const [key, direction] = $('library-sort').value.split('-');
  matches.sort((a,b) => (direction === 'asc' ? 1 : -1) * (a[key] - b[key] || a.id - b.id));
  $('library-count').textContent = matches.length + ' 个任务';
  const list = $('library-list');
  list.replaceChildren();
  if (!matches.length) list.append(textElement('p', library.length ? '没有匹配的任务' : 'EasySpider 中还没有已保存的任务', 'hint'));
  for (const item of matches) {
    const row = textElement('button', '', 'library-row');
    row.setAttribute('aria-pressed','false');
    const title = textElement('strong', item.name);
    const stamp = new Date(item.modified * 1000).toLocaleString('zh-CN', {hour12:false});
    row.append(title, textElement('small', [item.ai ? 'AI 流程' : '原生流程', '#' + item.id, item.host, stamp].filter(Boolean).join(' · ')));
    row.onclick = () => {
      list.querySelector('[aria-pressed=true]')?.setAttribute('aria-pressed','false');
      row.setAttribute('aria-pressed','true');
      selectedId = item.id;
      $('library-error').textContent = item.issue || '';
      $('import-confirm').disabled = !!item.issue;
    };
    if (item.issue) title.append(textElement('small','需原设计器','unsupported'));
    list.append(row);
  }
}
$('library-search').oninput = drawLibrary;
$('library-sort').onchange = drawLibrary;
function updateImportMode() {
  $('import-confirm').textContent = $('import-template').checked ? '从模板新建' : '导入并编辑';
}
$('import-edit').onchange = $('import-template').onchange = updateImportMode;
$('import-task').onclick = async () => {
  library = []; $('library-search').value = '';
  $('import-edit').checked = true;
  updateImportMode();
  drawLibrary();
  $('library-list').textContent = '正在读取本地任务…';
  $('library-dialog').showModal();
  try {
    const res = await fetch('/api/library');
    if (!res.ok) throw new Error('无法读取任务库');
    library = (await res.json()).items;
    drawLibrary();
  } catch (exc) { $('library-error').textContent = exc.message; }
};
function rememberPrevious() {
  if (!session) return;
  sessionStorage.setItem('ai_rpa_previous_session', session);
  show('previous-task');
}
$('import-confirm').onclick = async () => {
  if (selectedId === null || busy) return;
  $('import-confirm').disabled = true;
  busy = true; updateControls();
  try {
    const mode = $('import-template').checked ? 'template' : 'edit';
    const data = await api('/api/import', {id:selectedId, mode, advanced:session ? globalOptions() : currentOptions()});
    rememberPrevious();
    conversationEpoch++;
    session = data.session;
    sessionStorage.setItem('ai_rpa_session', session);
    $('library-dialog').close();
    $('chat-input').value = $('edit-message').value = $('upload-hint').textContent = '';
    error();
    hydrate(data.state);
    window.scrollTo(0,0);
  } catch (exc) { $('library-error').textContent = exc.message; }
  finally { busy = false; updateControls(); $('import-confirm').disabled = false; }
};
$('sync').onclick = async () => {
  if (busy || !activeResult) return;
  error(); busy = true; updateControls();
  try {
    const data = await api('/api/sync', {session,version:activeResult.edit_version});
    hydrate(data.state);
  } catch (exc) { error(exc.message); }
  finally { busy = false; updateControls(); }
};
function showSync(result) {
  activeResult = result;
  $('result-name').textContent = result.task.name;
  const source = result.source_id == null ? '' : (result.import_mode === 'template' ? '基于模板 #' : '来自任务 #') + result.source_id +
    (result.source_native ? ' · 已转换为 AI 流程，请核对节点与输出设置。' : ' · ');
  $('sync-info').textContent = source + (result.synced_id != null ?
    '已同步为 EasySpider 任务 #' + result.synced_id : result.sync_error ?
    '同步失败，请重试。' + result.sync_error : '同步时将创建新任务，保留原版本。');
  $('profile-path').textContent = result.profile_relative_source ?
    '工作台用户信息目录 · ' + result.profile_relative_source : '工作台使用临时浏览器';
  $('sync').textContent = result.synced_id == null ? '同步到 EasySpider' : '已同步 #' + result.synced_id;
}
$('menu').onclick = () => document.body.classList.toggle('toggled');
$('sidebar').addEventListener('click', e => {
  if (e.target.closest('button') && matchMedia('(max-width: 820px)').matches) document.body.classList.remove('toggled');
});

function updateControls() {
  const limit = config?.max_user_message_chars || 1000;
  const turns = config?.max_plan_turns || 15;
  const hasTask = !!window.WorkflowEditor?.hasTask();
  const count = charCount($(hasTask ? 'edit-message' : 'chat-input').value.trim());
  const exhausted = !hasTask && revision >= turns;
  const waiting = busy || uploadingFile || stateStatus === 'running' || stateStatus === 'planning' || stateStatus === 'awaiting_login';
  const start = !latestPlan && !messages.length;
  document.body.classList.toggle('start',start);
  const slot = $(hasTask ? 'edit-composer' : 'plan-composer');
  if ($('composer-panel').parentElement !== slot) slot.append($('composer-panel'));
  show('plan-composer', stateStatus !== 'running' && stateStatus !== 'awaiting_login');
  show('chat-input', !hasTask);
  show('send', !hasTask);
  show('edit-message', hasTask);
  show('propose-edit', hasTask);
  // Keep the plan above the timeline in place when the result arrives.
  const showPlan = !start && (!hasTask || progressVisible());
  show('chat-card', !hasTask || showPlan);
  const revealPlan = showPlan && $('chat-log').classList.contains('hidden');
  show('chat-log', showPlan);
  if (revealPlan) $('chat-log').scrollTop = $('chat-log').scrollHeight;
  if (!showPlan) $('chat-latest').hidden = true;
  show('greeting',start);
  show('run',stateStatus === 'planned');
  show('turn-hint',showPlan);
  show('char-count', !!count);
  show('existing-input-select',availableInputs.length > 0);
  show('attached-inputs-bar',Object.keys(attachedInputs).length > 0);
  $('attached-inputs-bar').inert = waiting || exhausted;
  $('task-name').textContent = latestPlan?.task_name || '';
  $('import-task').disabled = waiting || !config;
  $('previous-task').disabled = $('toggle-profile-browser').disabled = waiting;
  const unbound = Object.keys(templateSlots).length > 0;
  $('sync').disabled = waiting || unbound || activeResult?.synced_id != null;
  $('model-badge').disabled = waiting || !config;
  $('save').disabled = $('replay').disabled = waiting || unbound;
  if ($('repair')) $('repair').disabled = waiting || unbound;
  $('template-inputs').inert = waiting;
  window.WorkflowEditor?.setBusy(waiting);
  if (config) $('model-badge').textContent = $('model').value || $('provider').selectedOptions[0].textContent;
  $('chat-input').maxLength = limit;
  $('char-count').textContent = `${count}/${limit} 字`;
  $('turn-hint').textContent = `规划 ${revision}/${turns}`;
  $('chat-input').disabled = waiting || exhausted || hasTask;
  $('new-task').disabled = waiting;
  $('change-settings').disabled = waiting || !config;
  $('task-options').disabled = !config || waiting;
  $('upload-excel').disabled = $('existing-input-select').disabled = waiting || exhausted;
  $('send').disabled = hasTask || !config || waiting || exhausted || !count || count > limit;
  const changed = stateStatus === 'planned' && !matchesAttachments(plannedInputs);
  $('run').disabled = waiting || changed || stateStatus !== 'planned' || !latestPlan ||
    latestPlan.needs_clarification || !latestPlan.start_url;
  $('chat-hint').textContent = hasTask ? '' : uploadingFile ? '正在上传并解析表格，请稍候…' :
    progressVisible() ? '' :
    replayInFlight ? '正在隔离回放，完成后可以继续编辑。' :
    stateStatus === 'planning' || busy ? 'AI 正在处理，请稍候。' :
    changed ? '表格已变更，请发送补充要求，更新计划后再开始探索。' :
    exhausted ? (latestPlan?.needs_clarification ? '已到对话上限且仍需补充，请开始新对话。' : '已到对话上限，可以确认当前流程或开始新对话。') :
    (!latestPlan || hasTask ? '' :
      latestPlan.needs_clarification ? '请在下方回答一个或多个问题，AI 会保留此前要求并更新流程。' :
      '可以确认当前流程，或继续发送修改意见。');
}
function pickUnusedAlias(base, usedSet) {
  let clean = String(base || 'excel').replace(/[^A-Za-z0-9_]+/g, '_').replace(/^_+|_+$/g, '').toLowerCase() || 'excel';
  if (/^\d/.test(clean)) clean = 't_' + clean;
  let candidate = clean.slice(0, 32), idx = 2;
  while (usedSet.has(candidate)) { candidate = `${clean.slice(0, 28)}_${idx}`; idx += 1; }
  return candidate;
}
function missingTemplateInputs() {
  return Object.keys(templateSlots).filter(alias => !Object.hasOwn(attachedInputs, alias));
}
function attachTable(meta) {
  const slots = Object.keys(templateSlots);
  const alias = slots.length === 1 && missingTemplateInputs().length
    ? slots[0] : pickUnusedAlias(meta.alias, new Set([...slots, ...Object.keys(attachedInputs)]));
  attachedInputs[alias] = {...meta, alias};
  return alias;
}
function renderTemplateInputs() {
  const panel = $('template-inputs');
  const slots = Object.entries(templateSlots);
  panel.replaceChildren();
  show('template-inputs', !!slots.length);
  if (!slots.length) return;
  const single = slots.length === 1;
  panel.append(textElement('div', single ? '为新任务选择输入表格' : '为每张原表指定新任务使用的表格'));
  panel.append(textElement('div', single ?
    '上传或选择已有表格，第一张表会接替原表。确认应用后才能回放或同步。' :
    '先在下方添加表格，再为每项选择对应文件。确认应用后才能回放或同步。', 'hint'));
  for (const [slot, oldFile] of slots) {
    const label = textElement('label', '替换「' + oldFile + '」');
    const select = document.createElement('select');
    select.append(new Option('请选择对应的表格', ''));
    for (const [alias, meta] of Object.entries(attachedInputs)) {
      select.append(new Option(meta.filename, alias));
    }
    select.value = Object.hasOwn(attachedInputs, slot) ? slot : '';
    select.onchange = () => {
      const from = select.value;
      if (from === slot) return;
      const previous = attachedInputs[slot], chosen = attachedInputs[from];
      delete attachedInputs[slot];
      if (chosen) {
        delete attachedInputs[from];
        attachedInputs[slot] = {...chosen, alias:slot};
      }
      if (previous) {
        const alias = from || pickUnusedAlias(previous.filename.replace(/\.[^.]+$/, ''),
          new Set([...Object.keys(templateSlots), ...Object.keys(attachedInputs)]));
        attachedInputs[alias] = {...previous, alias};
      }
      renderAttachedInputs();
      updateControls();
    };
    label.append(select);
    panel.append(label);
  }
}
function renderAttachedInputs() {
  renderTemplateInputs();
  const bar = $('attached-inputs-bar');
  if (!bar) return;
  bar.replaceChildren();
  const entries = Object.entries(attachedInputs);
  show('attached-inputs-bar', entries.length > 0);
  entries.forEach(([alias, meta]) => {
    const pill = document.createElement('span');
    pill.className = 'pill';
    const bound = Object.hasOwn(boundInputs, alias);
    if (resultReady()) {
      pill.classList.toggle('pending', !bound);
      pill.append(textElement('small', bound ? '原流程' : Object.hasOwn(templateSlots, alias) ? '替换原表' : '待应用'));
    }
    const cols = Array.isArray(meta.columns) && meta.columns.length ?
      ` · 列：${meta.columns.slice(0, 4).join('、')}${meta.columns.length > 4 ? '…' : ''}` : '';
    const rows = meta.row_count != null ? `${meta.row_count} 行 · ` : '';
    pill.append(textElement('span', `${meta.filename}（${rows}别名 ${alias}${cols}）`));
    bar.append(pill);
    if (bound) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = '×';
    btn.title = `移除 ${meta.filename}`;
    btn.setAttribute('aria-label', `移除 ${meta.filename}`);
    btn.onclick = () => {
      delete attachedInputs[alias];
      renderAttachedInputs();
      updateControls();
      if ($('upload-hint')) $('upload-hint').textContent = `已从当前对话移除 ${meta.filename}（文件仍保存在 inputs/ 目录中）`;
    };
    pill.append(btn);
  });
}
function syncSessionInputs(state) {
  const key = [session, state.revision, state.result?.edit_version, state.pending_edit?.proposal_id].join(':');
  // Settings, save and replay refresh the same version. Preserve unsent additions.
  if (key === attachmentKey) return;
  attachmentKey = key;
  boundInputs = state.result?.task?.v2Workflow?.inputs || {};
  templateSlots = state.result?.template_slots || {};
  plannedInputs = state.attached_inputs || state.plan?.inputs || {};
  syncAttachedFromMap(state.pending_edit?.attached_inputs || (state.result ? boundInputs : plannedInputs));
  $('upload-hint').textContent = '';
}
function syncAttachedFromMap(map) {
  const next = Object.create(null);
  const byFile = new Map(availableInputs.map(item => [item.filename, item]));
  Object.entries(map || {}).forEach(([alias, filename]) => {
    const known = byFile.get(filename) || (attachedInputs[alias]?.filename === filename ? attachedInputs[alias] : {});
    next[alias] = {
      filename,
      alias,
      columns: known.columns || [],
      row_count: known.row_count ?? null,
    };
  });
  attachedInputs = next;
  renderAttachedInputs();
}
function attachedInputsPayload() {
  return Object.fromEntries(Object.entries(attachedInputs).map(([alias, meta]) => [alias, meta.filename]));
}
function matchesAttachments(map) {
  return Object.keys(attachedInputs).length === Object.keys(map).length &&
    Object.entries(map).every(([alias, filename]) => attachedInputs[alias]?.filename === filename);
}
async function refreshInputs() {
  const select = $('existing-input-select');
  if (!select) return;
  try {
    const res = await fetch('/api/inputs');
    if (!res.ok) return;
    const data = await res.json();
    availableInputs = data.files || [];
    select.replaceChildren();
    select.append(textElement('option', '已有表格'));
    select.firstChild.value = '';
    availableInputs.forEach(item => {
      const opt = document.createElement('option');
      opt.value = item.filename;
      opt.textContent = item.error ?
        `${item.filename}（解析异常）` :
        `${item.filename}（${item.row_count} 行，${(item.columns || []).length} 列）`;
      select.append(opt);
    });
    const byFile = new Map(availableInputs.map(item => [item.filename, item]));
    let changed = false;
    Object.values(attachedInputs).forEach(meta => {
      const known = byFile.get(meta.filename);
      if (known && (meta.row_count == null || !meta.columns?.length)) {
        meta.columns = known.columns || [];
        meta.row_count = known.row_count ?? null;
        changed = true;
      }
    });
    if (changed) renderAttachedInputs();
    updateControls();
  } catch (_) {}
}
function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('读取本地文件失败'));
    reader.onload = () => {
      const text = String(reader.result || '');
      const comma = text.indexOf(',');
      resolve(comma >= 0 ? text.slice(comma + 1) : text);
    };
    reader.readAsDataURL(file);
  });
}
function profileChoices(select, value) {
  const opts = [new Option('跟随 EasySpider 设置（按站点匹配旧目录）','')];
  for (const p of profileState.profiles) {
    opts.push(new Option(p.name + ' · ' + p.source + (p.manual_browser_open ? ' · 已打开' : ''), p.id));
  }
  if (value && !profileState.profiles.some(p => p.id === value)) {
    opts.push(new Option('原文件夹已移除，请重新选择', value));
  }
  select.replaceChildren(...opts);
  if (opts.some(o => o.value === value)) select.value = value;
}
async function loadProfiles() {
  const res = await fetch('/api/profiles');
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || '无法加载用户信息');
  profileState = data;
}
let loginId = '', profilePage = 0, editingId = '', deletingId = '';
const profilesPerPage = 10;
function selectedProfile() {
  return profileState.profiles.find(item => item.id === loginId);
}
function canOpenProfile() {
  const item = selectedProfile();
  return !!$('profile-url').value.trim() && (!loginId || !!item) &&
    !item?.manual_browser_open && !item?.in_use_by_explore;
}
function showSelection() {
  const item = selectedProfile();
  $('login-selection').textContent = item ? '当前选择 · ' + item.name :
    loginId ? '原文件夹已移除，请重新选择' : '跟随 EasySpider 设置';
  $('open-profile-browser').disabled = !canOpenProfile();
}
function renderProfilePage() {
  const list = $('profile-list');
  const profiles = profileState.profiles;
  const pages = Math.max(1,Math.ceil(profiles.length / profilesPerPage));
  profilePage = Math.max(0,Math.min(profilePage,pages-1));
  const first = profilePage * profilesPerPage;
  list.replaceChildren();
  $('profile-count').textContent = '用户信息文件夹 · ' + profiles.length;
  $('profile-page').textContent = '第 ' + (profilePage+1) + ' / ' + pages + ' 页';
  $('profile-prev').disabled = profilePage === 0;
  $('profile-next').disabled = profilePage + 1 >= pages;
  for (const item of profiles.slice(first,first+profilesPerPage)) {
    const row = document.createElement('div');
    row.className = 'profile-row';
    const label = document.createElement('label');
    const choice = document.createElement('input');
    choice.type = 'radio';
    choice.name = 'login-profile';
    choice.value = item.id;
    choice.checked = loginId === item.id;
    choice.onchange = () => { loginId = item.id; showSelection(); };
    const info = textElement('span','','profile-text');
    info.title = item.easyspider_relative_path;
    const status = item.manual_browser_open ? '已打开' : item.in_use_by_explore ? '使用中' :
      item.desktop_default ? 'EasySpider 默认' : item.source;
    info.append(textElement('strong', item.name),textElement('span',status,'profile-source'));
    if (item.description) info.append(textElement('span',item.description,'profile-description'));
    label.append(choice,info);
    const buttons = textElement('div','','profile-buttons');
    const edit = textElement('button','编辑','plain edit-profile');
    const remove = textElement('button','删除','plain remove-profile');
    edit.disabled = item.manual_browser_open || item.in_use_by_explore;
    edit.onclick = () => editProfile(item);
    remove.disabled = edit.disabled || !item.removable;
    remove.title = !item.removable ? '默认目录及旧版目录受保护' : edit.disabled ? '正在使用' : '删除文件夹';
    remove.onclick = () => confirmDeleteProfile(item);
    buttons.append(edit,remove);
    row.append(label,buttons);
    list.append(row);
  }
  list.scrollTop = 0;
  showSelection();
}
$('profile-prev').onclick = () => { profilePage--; renderProfilePage(); };
$('profile-next').onclick = () => { profilePage++; renderProfilePage(); };
async function refreshProfiles(value = loginId, focusId = null) {
  await loadProfiles();
  const profiles = profileState.profiles;
  loginId = value || profiles.find(item => item.desktop_default)?.id || '';
  if (focusId !== null) {
    const index = profiles.findIndex(item => item.id === (focusId || loginId));
    profilePage = Math.max(0, Math.floor(index / profilesPerPage));
  }
  renderProfilePage();
  if (focusId) {
    const index = profiles.findIndex(item => item.id === focusId);
    if (index >= 0) $('profile-list').children[index % profilesPerPage]?.scrollIntoView({block:'nearest'});
  }
  const selected = profiles.find(p => p.id === currentOptions().profile_id);
  if (activeResult && selected) {
    activeResult.profile_relative_source = selected.easyspider_relative_path;
    showSync(activeResult);
  }
  const list = $('active-logins');
  list.replaceChildren();
  for (const entry of profileState.active_manual_browsers) {
    const row = document.createElement('div');
    row.className = 'profile-item';
    const name = profileState.profiles.find(p => p.id === entry.profile_id)?.name || entry.profile_name;
    const button = textElement('button','关闭浏览器','secondary');
    button.onclick = () => profileOperation(button, async () => {
      await api('/api/browser/close', {profile_id:entry.profile_id});
      await refreshProfiles();
    });
    row.append(textElement('span',name + ' · ' + new URL(entry.url).hostname),button);
    list.append(row);
  }
}
async function profileOperation(button, action) {
  button.disabled = true;
  error();
  $('profile-info').textContent = '';
  try { await action(); }
  catch (exc) { error(exc.message); }
  finally {
    button.disabled = false;
    if (button === $('open-profile-browser')) button.disabled = !canOpenProfile();
  }
}
function editProfile(item = null) {
  editingId = item?.id || '';
  $('profile-edit-error').textContent = '';
  $('profile-form-title').textContent = item ? '编辑文件夹' : '新建文件夹';
  $('profile-name-label').textContent = item && !item.removable ? '显示名称（保留原目录路径）' : '文件夹名称';
  $('profile-name').value = item?.name || '';
  $('profile-description').value = item?.description || '';
  $('save-profile').textContent = item ? '保存修改' : '创建';
  $('profile-form-dialog').showModal();
  $('profile-name').select();
}
$('create-profile').onclick = () => editProfile();
$('cancel-profile').onclick = () => $('profile-form-dialog').close();
$('profile-editor').onsubmit = async event => {
  event.preventDefault();
  const id = editingId;
  const payload = {name:$('profile-name').value.trim(), description:$('profile-description').value.trim()};
  if (id) payload.profile_id = id;
  $('save-profile').disabled = true;
  try {
    const result = await api('/api/profiles/' + (id ? 'rename' : 'create'), payload);
    $('profile-form-dialog').close();
    $('profile-info').textContent = $('profile-error').textContent = '';
    await refreshProfiles(id ? loginId : result.profile_id, result.profile_id);
  } catch (exc) {
    if ($('profile-form-dialog').open) $('profile-edit-error').textContent = exc.message;
    else error(exc.message);
  } finally { $('save-profile').disabled = false; }
};
function confirmDeleteProfile(item) {
  deletingId = item.id;
  $('delete-profile-name').textContent = item.name;
  $('delete-profile-path').textContent = item.easyspider_relative_path;
  $('profile-delete-error').textContent = '';
  $('profile-delete-dialog').showModal();
}
$('cancel-profile-delete').onclick = () => $('profile-delete-dialog').close();
$('confirm-profile-delete').onclick = async () => {
  const id = deletingId;
  $('confirm-profile-delete').disabled = true;
  try {
    await api('/api/profiles/delete',{profile_id:id,confirm:true});
    $('profile-delete-dialog').close();
    await refreshProfiles(loginId === id ? '' : loginId);
    $('profile-error').textContent = '';
    $('profile-info').textContent = '已移到本地回收目录。' +
      (currentOptions().profile_id === id ? '请在本任务选项中重新选择用户信息。' : '');
  } catch (exc) {
    if ($('profile-delete-dialog').open) $('profile-delete-error').textContent = exc.message;
    else error(exc.message);
  } finally { $('confirm-profile-delete').disabled = false; }
};
$('profile-url').oninput = () => { $('open-profile-browser').disabled = !canOpenProfile(); };
function fillTable(id, rows) {
  const table = $(id); table.replaceChildren(); if (!rows.length) return;
  const columns = Object.keys(rows[0]);
  const head = document.createElement('tr');
  columns.forEach(column => head.append(textElement('th', column)));
  table.append(head);
  rows.forEach(row => {
    const tr = document.createElement('tr');
    columns.forEach(column => {
      const value = String(row[column] ?? '');
      const cell = textElement('td', id === 'samples' ? '' : value);
      if (id === 'samples') {
        const content = textElement('div', value, 'sample-value');
        content.title = value;
        cell.append(content);
      }
      tr.append(cell);
    });
    table.append(tr);
  });
}
function formatFailureReasons(result) {
  const run = result.replay;
  if (run?.timed_out) {
    const duration = run.timeout_seconds ? '（' + run.timeout_seconds + ' 秒）' : '';
    return run.executor_started === false ?
      '原生执行器启动超时' + duration + '，尚未开始执行流程。请检查 Python 环境和执行日志。' :
      '隔离回放超时' + duration + '，已停止执行。请检查网页和执行日志，重试前确认有无已提交的操作。';
  }
  if (run?.verification_page) {
    return '失败页面的标题提示网站可能需要人工验证。请在“站点登录”中完成验证，并为任务选择同一份用户信息后重试。';
  }
  const parts = [];
  const errs = result.replay_verdict?.errors || result.replay?.errors || [];
  const silents = result.replay_verdict?.silent_failure_reasons || [];
  if (errs.length) parts.push(errs.join('；'));
  if (silents.length) parts.push('输出异常：' + silents.join('；'));
  return parts.join('；') || '回放未通过验证';
}
function renderRepairSummary(report) {
  const box = $('repair-summary');
  if (!box) return;
  if (!report) { show('repair-summary', false); box.textContent = ''; return; }
  const mode = report.mode || 'adaptive';
  const lastRound = (report.rounds || []).slice(-1)[0] || {};
  const diag = lastRound.diagnosis || {};
  const lines = [];
  if (report.recovered_without_edit) {
    lines.push('诊断重试已通过，保留原流程。');
  } else if (report.already_passed) {
    lines.push(`AI 回放修复（${mode}）：当前回放已通过验证，无需修改。`);
  } else if (report.repaired) {
    const cand = report.selected_candidate || {};
    lines.push(`AI 回放修复成功（模式：${mode}，共 ${report.rounds_used} 轮，回放 ${report.replay_attempts} 次）`);
    if (diag.root_step_id) lines.push(`根因步骤：${diag.root_step_id}${diag.summary ? ' · ' + diag.summary : ''}`);
    if (cand.id || cand.rationale) lines.push(`采用补丁：${cand.id || ''}${cand.rationale ? ' — ' + cand.rationale : ''}`);
  } else {
    lines.push(`AI 回放修复未通过验证（模式：${mode}，共 ${report.rounds_used} 轮，已保留原流程）`);
    if (diag.root_step_id) lines.push(`根因定位：${diag.root_step_id}${diag.summary ? ' · ' + diag.summary : ''}`);
  }
  if (report.exploration_count) {
    lines.push('故障探索 ' + report.exploration_count + ' 次，共 ' + report.exploration_steps + ' 步');
  }
  for (const d of report.decisions || []) {
    const suggestion = d.suggested_level ? 'AI 建议 L' + d.suggested_level + '，' : '';
    lines.push(`${d.root_step_id || '诊断'} · ${suggestion}程序选择 ${d.level} · ${d.reason}`);
  }
  for (const round of report.rounds || []) {
    if (round.reused_exploration) {
      lines.push('第 ' + round.round + ' 轮复用第 ' + round.reused_exploration + ' 轮的探索记录');
    }
    const exp = round.exploration;
    if (!exp) continue;
    lines.push(`第 ${round.round} 轮故障探索 · ${exp.steps} 步 · ${exp.stop}`);
    if (exp.summary) lines.push(exp.summary);
    if (exp.evidence_ids?.length) lines.push('总结引用 ' + exp.evidence_ids.join('、'));
    if (exp.unverified?.length) lines.push('待核实 · ' + exp.unverified.join('、'));
    const blocked = Object.entries(exp.blocked || {}).map(([type, count]) => type + ' ' + count + ' 次');
    if (blocked.length) lines.push('已拦截 · ' + blocked.join('、'));
    for (const event of exp.transitions || []) {
      lines.push([event.event_id, event.action, event.target, ...(event.revealed || [])].filter(Boolean).join(' · '));
    }
  }
  if (report.stop_reason) lines.push(report.stop_reason);
  if (report.model_calls != null) lines.push('模型请求 ' + report.model_calls + ' 次');
  box.textContent = lines.join('\n');
  show('repair-summary', true);
}
function renderResult(result) {
  showSync(result);
  show('preflight-result', !!result.preflight);
  if (result.preflight) {
    const p = result.preflight;
    const list = document.createElement('ol');
    for (const stage of p.outline) list.append(textElement('li',
      [stage.intent, stage.requires, stage.expected].filter(Boolean).join(' · ')));
    $('preflight-content').replaceChildren(textElement('p', p.summary),list,
      textElement('p', '预探索结束原因 · ' + p.observations.stop, 'hint'));
    const blocked = Object.entries(p.observations.blocked || {}).filter(([reason]) => reason !== '其他资源');
    if (blocked.length) $('preflight-content').append(textElement('p',
      '预探索拦截记录 · ' + blocked.map(([reason, count]) => reason + ' ' + count + ' 次').join('，'), 'hint'));
  }
  if ($('verification')) {
    $('verification').textContent = result.verification === 'repaired_and_replayed' ?
      'AI 诊断修复并回放通过。请核对输出与业务结果（可随时撤销恢复原流程）。' :
      result.verification === 'replayed' ?
      '原生执行器回放完成。请核对输出与业务结果。' :
      result.verification === 'replay_failed' ?
      '回放存在错误：' + formatFailureReasons(result) : '已编译，尚未完整回放。';
  }
  renderRepairSummary(result.repair_report);
  const repairAllowed = (config?.repair_mode || 'adaptive') !== 'off';
  if ($('repair')) show('repair', repairAllowed && result.verification === 'replay_failed');
  fillTable('samples', result.samples || []);
  fillTable('mapping', result.mapping || []);
  $('pagination-result').textContent = result.pagination === 'until_end' ?
    '已生成翻页循环：直到没有下一页。下一页 XPath：' + result.next_xpath :
    result.pagination === 'page_limit' ?
      `已生成翻页循环：最多 ${result.page_limit} 页。下一页 XPath：${result.next_xpath}` :
      '通用流程的循环和翻页方式请查看流程节点。';
  show('result-card');
  window.WorkflowEditor?.render(result);
}
function hydrate(state, {keepProgress = false} = {}) {
  taskOptions = state.advanced || globalOptions();
  messages = state.messages || [];
  latestPlan = state.plan || null;
  revision = state.revision || 0;
  stateStatus = state.status;
  syncSessionInputs(state);
  if (!keepProgress) {
    renderMessages(messages);
    show('progress-card', stateStatus === 'running' || stateStatus === 'awaiting_login' ||
      stateStatus === 'error' || stateStatus === 'closed');
    if (progressVisible()) renderProgress(state, true);
  }
  show('login-card', stateStatus === 'awaiting_login');
  show('result-card', stateStatus === 'preview' || stateStatus === 'saved');
  show('saved-card', stateStatus === 'saved');
  if (stateStatus === 'preview' || stateStatus === 'saved') renderResult(state.result);
  else window.WorkflowEditor?.clear();
  if (stateStatus === 'saved') {
    $('saved-path').textContent = state.file;
  }
  if (stateStatus === 'preview' && state.auto_replay_pending && !busy) {
    void replayTask(true);
  }
  updateControls();
  window.WorkflowEditor?.receive(state);
  if (progressVisible() && !keepProgress) jumpToLatest();
  if (stateStatus === 'running' || stateStatus === 'planning' || stateStatus === 'awaiting_login') {
    clearTimeout(timer);
    timer = setTimeout(poll, 1200);
  }
}
async function sendMessage() {
  const epoch = conversationEpoch;
  const message = $('chat-input').value.trim();
  const limit = config.max_user_message_chars;
  if (!message) return error('请输入流程需求或修改意见');
  if (charCount(message) > limit) return error(`每条消息最多 ${limit} 字`);
  if (window.WorkflowEditor?.hasTask()) return;
  if (revision >= config.max_plan_turns) return error('本次对话已到轮数上限');
  error(); busy = true; updateControls();
  renderMessages([...messages, {role:'user', content:message}]);
  $('chat-hint').textContent = 'AI 正在生成通用流程…';
  try {
    const payload = {session, advanced:currentOptions(), message, ...credentials(), attached_inputs: attachedInputsPayload()};
    const data = await api('/api/plan', payload);
    if (epoch !== conversationEpoch) return;
    session = data.session; sessionStorage.setItem('ai_rpa_session', session);
    taskOptions = data.advanced;
    messages = data.messages; latestPlan = data.plan; revision = data.revision;
    stateStatus = latestPlan.needs_clarification ? 'clarifying' : 'planned';
    syncSessionInputs(data);
    $('chat-input').value = '';
    ['progress-card','result-card','saved-card'].forEach(id => show(id, false));
    renderMessages(messages);
  } catch (exc) {
    if (epoch !== conversationEpoch) return;
    renderMessages(messages);
    error(exc.message);
  } finally {
    if (epoch === conversationEpoch) { busy = false; updateControls(); }
  }
}
async function poll() {
  const pollingSession = session;
  try {
    const res = await fetch('/api/state?session=' + encodeURIComponent(pollingSession));
    const state = await res.json();
    if (pollingSession !== session) return;
    if (!res.ok) throw new Error(state.error);
    // Sample just before changing the layout, including when a login prompt or the result arrives.
    const follow = atBottom(document.scrollingElement);
    stateStatus = state.status;
    show('login-card', stateStatus === 'awaiting_login');
    if (stateStatus === 'planned' || stateStatus === 'clarifying') {
      if (state.revision !== revision) {
        messages = state.messages || [];
        latestPlan = state.plan;
        revision = state.revision;
        renderMessages(messages);
      }
    }
    if (progressVisible()) renderProgress(state);
    if (state.advanced) taskOptions = state.advanced;
    if (resultReady()) {
      syncSessionInputs(state);
      renderResult(state.result);
      if (stateStatus === 'saved') {
        show('saved-card');
        $('saved-path').textContent = state.file;
      }
    }
    updateControls();
    window.WorkflowEditor?.receive(state);
    if (progressVisible() && follow) jumpToLatest();
    else updateJumpButton();
    if (stateStatus === 'preview' && state.auto_replay_pending && !replayInFlight) {
      await replayTask(true);
    } else if (['running', 'planning', 'awaiting_login'].includes(stateStatus)) {
      // Schedule only after the previous response, so a slow poll cannot rewind the timeline.
      timer = setTimeout(poll, 1200);
    }
  } catch (exc) {
    if (pollingSession !== session) return;
    clearTimeout(timer); timer = null; error(exc.message);
  }
}

function updateConfigHint() {
  const provider = $('provider').value;
  $('config-hint').textContent = '本地 .env：' +
    (config.configured_keys[provider] ? '已配置当前服务的 Key' : '当前服务尚未配置 Key') +
    `。DOM 模式：${config.dom_mode || 'interactive'}；DOM 裁剪：${config.dom_prune || 'none'}；回放修复：${config.repair_mode || 'adaptive'}。页面不会保存手动输入的 Key。` + (provider === 'custom' ?
      (config.custom_base_url_configured ? ' 已配置 CUSTOM_BASE_URL。' : ' 请在 .env 中填写 CUSTOM_BASE_URL。') +
      ' 第三方接口需兼容 OpenAI Chat Completions，支持 JSON 输出及所选模型的图片输入。' : '');
  $('model').placeholder = provider === 'custom' ? '填写服务商提供的模型 ID，例如 vendor/model-name' : '使用默认模型';
}
$('provider').onchange = () => {
  const provider = $('provider').value;
  $('model').value = config && provider === config.provider ? config.model : defaultModels[provider];
  $('api-key').value = '';
  if (config) updateConfigHint();
};
$('enter-chat').onclick = () => {
  error();
  const custom = $('provider').value === 'custom';
  if (custom && !config.custom_base_url_configured)
    return error('请先在本地 .env 中填写 CUSTOM_BASE_URL，然后刷新页面');
  if (!config.configured_keys[$('provider').value] && !$('api-key').value.trim())
    return error('请填写当前服务的 API Key，或在本地 .env 中配置');
  const modelPattern = custom ? /^[A-Za-z0-9._:/-]{1,200}$/ : /^[A-Za-z0-9._-]{1,100}$/;
  if (!modelPattern.test($('model').value.trim()))
    return error(custom ? '请填写第三方模型 ID（最多 200 字符，支持斜杠和冒号）' :
      '模型名仅可包含字母、数字、点、下划线和连字符，最多 100 字符');
  sessionStorage.setItem('ai_rpa_provider', $('provider').value);
  sessionStorage.setItem('ai_rpa_model', $('model').value.trim());
  initialCredentials = null;
  $('setup-card').close();
  updateControls();
  $(resultReady() ? 'edit-message' : 'chat-input').focus();
};
let initialCredentials;
$('setup-card').addEventListener('close', () => {
  if (initialCredentials) {
    $('provider').value = initialCredentials.provider;
    $('model').value = initialCredentials.model;
    $('api-key').value = initialCredentials.api_key;
    initialCredentials = null;
    updateConfigHint();
  }
});
$('change-settings').onclick = $('model-badge').onclick = () => {
  initialCredentials = credentials();
  $('settings-error').textContent = '';
  $('setup-card').showModal();
};
$('previous-task').onclick = () => {
  const previous = sessionStorage.getItem('ai_rpa_previous_session');
  if (!previous || busy) return;
  if (session) sessionStorage.setItem('ai_rpa_previous_session', session);
  else sessionStorage.removeItem('ai_rpa_previous_session');
  sessionStorage.setItem('ai_rpa_session', previous);
  location.reload();
};
$('new-task').onclick = async () => {
  if (stateStatus === 'awaiting_login' && session) api('/api/cancel-login', {session}).catch(() => {});
  rememberPrevious();
  activeResult = null;
  $('edit-message').value = '';
  conversationEpoch += 1;
  clearTimeout(timer); timer = null; session = null; sessionStorage.removeItem('ai_rpa_session');
  taskOptions = null;
  messages = []; latestPlan = null; revision = 0; stateStatus = 'new'; busy = false;
  attachmentKey = ''; boundInputs = {}; plannedInputs = {}; templateSlots = {};
  attachedInputs = {}; renderAttachedInputs();
  if ($('upload-hint')) $('upload-hint').textContent = '';
  $('chat-input').value = ''; error(); renderMessages(messages);
  ['progress-card','login-card','result-card','saved-card'].forEach(id => show(id, false));
  window.WorkflowEditor?.clear();
  updateControls(); $('chat-input').focus();
};
$('toggle-profile-browser').onclick = async () => {
  $('profile-error').textContent = $('profile-info').textContent = '';
  if (latestPlan?.start_url) $('profile-url').value = latestPlan.start_url;
  $('profile-browser-card').showModal();
  try { await refreshProfiles(currentOptions().profile_id, currentOptions().profile_id); }
  catch (exc) { error(exc.message); }
};
$('open-profile-browser').onclick = () => profileOperation($('open-profile-browser'), async () => {
  const url = $('profile-url').value.trim();
  const opened = await api('/api/browser/open', {url, profile_id:loginId});
  await refreshProfiles(opened.profile_id, opened.profile_id);
});
$('refresh-profiles').onclick = () => profileOperation($('refresh-profiles'), () => refreshProfiles());
$('profile-url').onkeydown = event => {
  if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); $('open-profile-browser').click(); }
};
if ($('upload-excel') && $('excel-file-input')) {
  $('upload-excel').onclick = () => $('excel-file-input').click();
  $('excel-file-input').onchange = async event => {
    const files = Array.from(event.target.files);
    event.target.value = '';
    if (!files.length) return;
    error(); uploadingFile = true; updateControls();
    const saved = [], failed = [];
    try {
      for (const file of files) {
        $('upload-hint').textContent = `正在上传并解析 ${file.name}…`;
        try {
          const {alias, filename, columns, row_count} = await api('/api/inputs/upload', {
            filename:file.name, content_base64:await readFileAsBase64(file),
            existing_aliases:Object.keys(attachedInputs),
          });
          // Uploading a missing original by name restores it under its existing alias.
          const existing = Object.entries(attachedInputs).filter(([, item]) => item.filename === filename);
          if (existing.length) {
            for (const [, item] of existing) Object.assign(item, {columns, row_count});
            saved.push(filename + '（已恢复原表）');
          } else {
            attachTable({filename, alias, columns, row_count});
            saved.push(file.name === filename ? filename : `${file.name}（另存为 ${filename}）`);
          }
          renderAttachedInputs();
        } catch (exc) {
          failed.push(`${file.name} 上传失败，${exc.message}`);
        }
      }
      if (saved.length) await refreshInputs();
      $('upload-hint').textContent = [
        saved.length ? '已附加 ' + saved.join('、') : '', ...failed
      ].filter(Boolean).join('。');
    } finally {
      uploadingFile = false; updateControls();
    }
  };
}
if ($('existing-input-select')) {
  $('existing-input-select').onchange = event => {
    const filename = event.target.value;
    event.target.value = '';
    if (!filename) return;
    const existingEntry = Object.values(attachedInputs).find(v => v.filename === filename);
    if (existingEntry) {
      if ($('upload-hint')) $('upload-hint').textContent = `${filename} 已附加在当前对话中`;
      return;
    }
    const found = availableInputs.find(item => item.filename === filename);
    if (found?.error) return error(`表格 ${filename} 解析失败：${found.error}`);
    const alias = attachTable({
      filename,
      alias:found?.alias || filename.replace(/\.[^.]+$/, ''),
      columns: found?.columns || [],
      row_count: found?.row_count ?? null,
    });
    renderAttachedInputs();
    updateControls();
    if ($('upload-hint')) {
      $('upload-hint').textContent = `已附加已有表格 inputs/${filename}（别名 ${alias}）`;
    }
  };
}
$('chat-input').oninput = updateControls;
$('chat-input').onkeydown = event => {
  if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') { event.preventDefault(); if (!$('send').disabled) sendMessage(); }
};
$('send').onclick = sendMessage;
$('run').onclick = async () => {
  const epoch = conversationEpoch;
  error(); busy = true; updateControls();
  try {
    const advanced = currentOptions();
    if (advanced.auto_replay && !window.confirm('已开启测试环境自动回放。确认可在当前站点执行全部循环和可能的提交？')) return;
    await api('/api/run', {session, advanced, ...credentials()});
    if (epoch !== conversationEpoch) return;
    const follow = atBottom(document.scrollingElement);
    stateStatus = 'running'; show('progress-card');
    renderProgress({status:stateStatus}, true);
    busy = false; updateControls();
    if (follow) jumpToLatest();
    else updateJumpButton();
    await poll();
  } catch (exc) { if (epoch === conversationEpoch) error(exc.message); }
  finally { if (epoch === conversationEpoch) { busy = false; updateControls(); } }
};
$('login-complete').onclick = async () => {
  error(); $('login-complete').disabled = true;
  try { await api('/api/login-complete', {session}); $('status').textContent = '正在验证登录并重新打开目标页…'; }
  catch (exc) { error(exc.message); }
  finally { $('login-complete').disabled = false; }
};
$('cancel-login').onclick = async () => {
  error(); $('cancel-login').disabled = true;
  try { await api('/api/cancel-login', {session}); $('status').textContent = '正在取消探索…'; }
  catch (exc) { error(exc.message); }
  finally { $('cancel-login').disabled = false; }
};
let replayInFlight = false;
$('replay').onclick = () => replayTask(false);
async function replayTask(automatic) {
  if (replayInFlight || (busy && !automatic)) return;
  if (!automatic && (activeResult?.source_id != null || ['offline','sample'].includes(currentOptions().write_policy)) &&
      !window.confirm('完整回放将在线操作全部记录，可能真实提交。继续执行吗？')) return;
  replayInFlight = true;
  busy = true; updateControls();
  error();
  const button = $('replay'), idleLabel = button.textContent;
  const previous = $('verification').textContent;
  $('verification').textContent = '正在隔离回放。你可以查看流程图，回放结束后可编辑、保存或同步。';
  const started = performance.now();
  const updateElapsed = () => {
    button.textContent = '回放中 · ' + Math.floor((performance.now() - started) / 1000) + ' 秒';
  };
  updateElapsed();
  const clock = setInterval(updateElapsed, 1000);
  try {
    const data = await api('/api/replay', {session, automatic, headless:false, ...credentials()});
    hydrate(data.state, {keepProgress:automatic && progressVisible()});
    if ((data.verdict && !data.verdict.passed) || !data.execution.ok) {
      error('回放失败：' + formatFailureReasons(data.state.result));
    }
  } catch (exc) {
    $('verification').textContent = previous;
    error(exc.message);
  } finally {
    clearInterval(clock);
    button.textContent = idleLabel;
    replayInFlight = false;
    busy = false; updateControls();
  }
}
if ($('repair')) {
  $('repair').onclick = async () => {
    error(); $('repair').disabled = true; $('replay').disabled = true;
    busy = true; updateControls();
    $('verification').textContent = 'AI 正在结合失败 DOM 诊断根因并验证局部修复补丁，请稍候…';
    try {
      const data = await api('/api/repair', {session, headless:false, ...credentials()});
      hydrate(data.state);
      if (data.repair && !data.repair.repaired) {
        error('AI 诊断修复未通过回放验证，已保留原流程。');
      }
    } catch (exc) { error(exc.message); }
    finally {
      busy = false; $('repair').disabled = false; $('replay').disabled = false;
      updateControls();
    }
  };
}
$('save').onclick = async () => {
  error(); busy = true; updateControls();
  try {
    const data = await api('/api/save', {session});
    if (data.state) hydrate(data.state);
    stateStatus = 'saved'; $('saved-path').textContent = data.file;
    show('saved-card'); $('saved-card').scrollIntoView({behavior:'smooth'});
  } catch (exc) { error(exc.message); }
  finally { busy = false; updateControls(); }
};
async function initialize() {
  try {
    const res = await fetch('/api/config');
    if (!res.ok) throw new Error('无法读取本地配置');
    config = await res.json();
    $('global-options').disabled = false;
    fields.max_actions.max = Math.max(500, config.max_actions);
    show('previous-task', !!sessionStorage.getItem('ai_rpa_previous_session'));
    const provider = sessionStorage.getItem('ai_rpa_provider') || config.provider;
    $('provider').value = provider;
    $('model').value = sessionStorage.getItem('ai_rpa_model') ||
      (provider === config.provider ? config.model : defaultModels[provider]);
    updateConfigHint();
    if (session) {
      const response = await fetch('/api/state?session=' + encodeURIComponent(session));
      if (response.ok) hydrate(await response.json());
      else { session = null; sessionStorage.removeItem('ai_rpa_session'); }
    }
    updateControls();
    refreshInputs();
  } catch (exc) { error(exc.message); }
}
initialize();
