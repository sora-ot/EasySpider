const $ = id => document.getElementById(id);
const defaultModels = {deepseek:'deepseek-flash', gpt:'gpt-4o-mini', gemini:'gemini-2.5-flash', custom:''};
let session = sessionStorage.getItem('ai_rpa_session');
let config = null, messages = [], latestPlan = null, revision = 0;
let stateStatus = 'new', busy = false, timer = null, conversationEpoch = 0;
let attachedInputs = {}, availableInputs = [], uploadingFile = false;
let profileState = {profiles:[], active_manual_browsers:[], profile_root:'', easyspider_profiles_relative:''};

let taskOptions = null, globalEditing = false;
function globalOptions() { return {...config.global_options}; }
function currentOptions() { return taskOptions || globalOptions(); }
function optionsLabel() {
  if (!config) return;
  const o = currentOptions();
  const mode = {interactive:'正式探索在线操作，可能提交',offline:'正式探索离线',sample:'在线首行样本，可能提交',test:'测试环境'}[o.write_policy];
  $('options-label').textContent = [o.pre_explore ? '预探索最多 ' + o.pre_max_steps + ' 步' : '预探索关闭',
    mode, o.auto_replay ? '自动回放' : '手动回放', o.auto_sync ? '自动同步' : '手动同步'].join(' · ');
}
const fields = $('advanced-form').elements;
function optionsAvailability() {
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
}
function fillOptions(o) {
  for (const [name,value] of Object.entries(o)) {
    const input = fields.namedItem(name);
    if (!input) continue;
    if (input.type === 'checkbox') input.checked = value;
    else input.value = value;
  }
  optionsAvailability();
}
function openOptions(global) {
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
    else taskOptions = data.advanced;
    optionsLabel();
    $('advanced-dialog').close();
  } catch (exc) { $('options-error').textContent = exc.message; }
  finally { $('apply-options').disabled = false; }
};

function show(id, yes = true) { $(id).classList.toggle('hidden', !yes); }
function error(message = '') {
  const id = $('setup-card').open ? 'settings-error' : $('profile-browser-card').open ? 'profile-error' : 'error';
  $(id).textContent = message;
}
function statusLabel(status) {
  return status === 'closed' ? '自动控制浏览器已关闭，网页探索已结束。' : status;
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
function renderMessages(items) {
  const log = $('chat-log');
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
  log.scrollTop = log.scrollHeight;
}
let library = [], selectedId = null, activeResult = null;
function drawLibrary() {
  selectedId = null;
  $('import-confirm').disabled = true;
  $('library-error').textContent = '';
  const query = $('library-search').value.trim().toLowerCase();
  const matches = library.filter(item => ('#' + item.id + ' ' + item.name + ' ' + item.host).toLowerCase().includes(query));
  $('library-count').textContent = matches.length + ' 个任务';
  const list = $('library-list');
  list.replaceChildren();
  if (!matches.length) list.append(textElement('p', library.length ? '没有匹配的任务' : 'EasySpider 中还没有已保存的任务', 'hint'));
  for (const item of matches) {
    const row = textElement('button', '', 'library-row');
    row.setAttribute('aria-pressed','false');
    const title = textElement('strong', item.name);
    const stamp = new Date(item.modified * 1000).toLocaleDateString();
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
$('edit-existing').onclick = () => $('import-task').click();
$('import-task').onclick = async () => {
  library = []; $('library-search').value = '';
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
    const data = await api('/api/import', {id:selectedId, advanced:session ? globalOptions() : currentOptions()});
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
  const source = result.source_id == null ? '' : '来自任务 #' + result.source_id +
    (result.source_native ? ' · 已转换为 AI 流程，请核对节点与输出设置。' : ' · ');
  $('sync-info').textContent = source + (result.synced_id != null ?
    '已同步为 EasySpider 任务 #' + result.synced_id : result.sync_error ?
    '同步失败，请重试。' + result.sync_error : '同步时将创建新任务，保留原版本。');
  $('profile-path').textContent = result.profile_relative_source ? 'EasySpider 用户信息目录 · ' + result.profile_relative_source : '';
  $('sync').textContent = result.synced_id == null ? '同步到 EasySpider' : '已同步 #' + result.synced_id;
}
$('menu').onclick = () => document.body.classList.toggle('toggled');
$('sidebar').addEventListener('click', e => {
  if (e.target.closest('button') && matchMedia('(max-width: 820px)').matches) document.body.classList.remove('toggled');
});
document.querySelectorAll('[data-example]').forEach(button => button.onclick = () => {
  $('chat-input').value = button.dataset.example;
  $('chat-input').focus(); updateControls();
});

function updateControls() {
  const limit = config?.max_user_message_chars || 1000;
  const turns = config?.max_plan_turns || 15;
  const count = charCount($('chat-input').value.trim());
  const exhausted = !window.WorkflowEditor?.hasTask() && revision >= turns;
  const waiting = busy || uploadingFile || stateStatus === 'running' || stateStatus === 'planning' || stateStatus === 'awaiting_login';
  const hasTask = !!window.WorkflowEditor?.hasTask();
  const start = !latestPlan && !messages.length;
  document.body.classList.toggle('start',start);
  show('chat-log', !start && !hasTask);
  show('suggestions',start && !count);
  show('greeting',start);
  show('run',stateStatus === 'planned');
  show('turn-hint',!start && !hasTask);
  show('char-count', !!count);
  show('upload-excel',!hasTask);
  show('existing-input-select',!hasTask && availableInputs.length > 0);
  show('attached-inputs-bar',!hasTask && Object.keys(attachedInputs).length > 0);
  $('task-name').textContent = latestPlan?.task_name || '';
  $('chat-input').placeholder = hasTask ? '描述你想修改的步骤或字段…' : '描述目标网站、操作步骤和希望得到的结果…';
  $('import-task').disabled = $('edit-existing').disabled = waiting || !config;
  $('previous-task').disabled = $('toggle-profile-browser').disabled = waiting;
  $('sync').disabled = waiting || activeResult?.synced_id != null;
  $('model-badge').disabled = waiting || !config;
  $('save').disabled = $('replay').disabled = waiting;
  if (config) $('model-badge').textContent = $('model').value || $('provider').selectedOptions[0].textContent;
  $('chat-input').maxLength = limit;
  $('char-count').textContent = `${count}/${limit} 字`;
  $('turn-hint').textContent = `规划 ${revision}/${turns}`;
  $('chat-input').disabled = waiting || exhausted;
  $('new-task').disabled = waiting;
  $('change-settings').disabled = waiting || !config;
  $('task-options').disabled = !config || waiting;
  optionsLabel();
  if ($('upload-excel')) $('upload-excel').disabled = waiting || exhausted || hasTask;
  if ($('existing-input-select')) $('existing-input-select').disabled = waiting || exhausted || hasTask;
  $('send').disabled = !config || waiting || exhausted || !count || count > limit;
  $('run').disabled = waiting || stateStatus !== 'planned' || !latestPlan ||
    latestPlan.needs_clarification || !latestPlan.start_url;
  $('chat-hint').textContent = uploadingFile ? '正在上传并解析表格，请稍候…' :
    stateStatus === 'planning' || busy ? 'AI 正在处理，请稍候。' :
    stateStatus === 'awaiting_login' ? '请先在 Chrome 中完成登录并点击“已完成登录”。' :
    stateStatus === 'running' ? '已确认流程，正在探索网页。' : exhausted ?
    (latestPlan?.needs_clarification ? '已到对话上限且仍需补充，请开始新对话。' : '已到对话上限，可以确认当前流程或开始新对话。') :
    (!latestPlan ? '' :
      latestPlan.needs_clarification ? '请在下方回答一个或多个问题，AI 会保留此前要求并更新流程。' :
      (hasTask ? '已有流程图：继续输入将生成局部修改建议，确认后才应用。' : '可以确认当前流程，或继续发送修改意见。'));
}
function pickUnusedAlias(base, usedSet) {
  let clean = String(base || 'excel').replace(/[^A-Za-z0-9_]+/g, '_').replace(/^_+|_+$/g, '').toLowerCase() || 'excel';
  if (/^\d/.test(clean)) clean = 't_' + clean;
  let candidate = clean.slice(0, 32), idx = 2;
  while (usedSet.has(candidate)) { candidate = `${clean.slice(0, 28)}_${idx}`; idx += 1; }
  return candidate;
}
function renderAttachedInputs() {
  const bar = $('attached-inputs-bar');
  if (!bar) return;
  bar.replaceChildren();
  const entries = Object.entries(attachedInputs);
  show('attached-inputs-bar', entries.length > 0);
  entries.forEach(([alias, meta]) => {
    const pill = document.createElement('span');
    pill.className = 'pill';
    const cols = Array.isArray(meta.columns) && meta.columns.length ?
      ` · 列：${meta.columns.slice(0, 4).join('、')}${meta.columns.length > 4 ? '…' : ''}` : '';
    const rows = meta.row_count != null ? `${meta.row_count} 行 · ` : '';
    pill.append(textElement('span', `${meta.filename}（${rows}别名 ${alias}${cols}）`));
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = '×';
    btn.title = `移除 ${meta.filename}`;
    btn.setAttribute('aria-label', `移除 ${meta.filename}`);
    btn.onclick = () => {
      delete attachedInputs[alias];
      renderAttachedInputs();
      if ($('upload-hint')) $('upload-hint').textContent = `已从当前对话移除 ${meta.filename}（文件仍保存在 inputs/ 目录中）`;
    };
    pill.append(btn);
    bar.append(pill);
  });
}
function syncAttachedFromMap(map) {
  const next = {};
  const byFile = new Map(availableInputs.map(item => [item.filename, item]));
  Object.entries(map || {}).forEach(([alias, filename]) => {
    const known = byFile.get(filename) || attachedInputs[alias] || {};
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
  const out = {};
  Object.entries(attachedInputs).forEach(([alias, meta]) => {
    if (meta?.filename) out[alias] = meta.filename;
  });
  return out;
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
function renderProfiles(data, customNotice = '') {
  profileState = data || profileState;
  const active = profileState.active_manual_browsers || [];
  const profiles = profileState.profiles || [];
  const realProfiles = profiles.filter(p => !p.is_local_test);
  const localCount = profiles.length - realProfiles.length;
  if ($('close-profile-browser')) $('close-profile-browser').disabled = active.length === 0;
  if ($('saved-profiles-summary')) {
    $('saved-profiles-summary').textContent =
      `已保存的站点用户信息目录（${realProfiles.length} 个站点${localCount ? `，另有 ${localCount} 个本地测试目录` : ''}）`;
  }
  if ($('profiles-root-hint')) {
    $('profiles-root-hint').textContent =
      '工作台站点目录 · ' + profileState.profile_root;
  }
  const list = $('saved-profiles-list');
  if (list) {
    list.replaceChildren();
    if (!realProfiles.length) {
      list.append(textElement('div', '暂无已保存的真实站点用户信息目录；打开站点预登录浏览器后会自动创建。', 'hint'));
    } else {
      realProfiles.forEach(item => {
        const row = document.createElement('div');
        row.className = 'profile-item';
        const status = item.manual_browser_open ? ' · 预登录窗口已打开' :
          item.in_use_by_explore ? ' · AI 探索使用中' :
          item.has_cookies ? ' · 已含登录/Cookie' : ' · 空目录';
        const left = textElement('span', `${item.name}${status}`);
        const right = document.createElement('span');
        right.append(textElement('span', 'EasySpider 路径：'));
        right.append(textElement('code', item.easyspider_relative_path));
        row.append(left, right);
        list.append(row);
      });
    }
  }
  const infoBox = $('profile-info');
  if (!infoBox) return;
  if (active.length > 0) {
    const lines = active.map(item =>
      `已打开预登录浏览器：${item.url}\n` +
      `用户信息目录：${item.profile_dir}\n` +
      `EasySpider 用户信息路径 · ${item.easyspider_relative_path}`
    );
    lines.push('请在该 Chrome 中完成登录/验证后，关闭浏览器窗口（或点击上方“关闭预登录浏览器”），再开始 AI 探索。');
    infoBox.textContent = (customNotice ? customNotice + '\n' : '') + lines.join('\n\n');
    show('profile-info', true);
  } else if (customNotice) {
    infoBox.textContent = customNotice;
    show('profile-info', true);
  } else {
    show('profile-info', false);
  }
}
async function refreshProfiles(customNotice = '') {
  try {
    const res = await fetch('/api/profiles');
    if (!res.ok) return;
    renderProfiles(await res.json(), customNotice);
  } catch (_) {}
}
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
  for (const d of report.decisions || []) {
    const suggestion = d.suggested_level ? 'AI 建议 L' + d.suggested_level + '，' : '';
    lines.push(`${d.root_step_id || '诊断'} · ${suggestion}程序选择 ${d.level} · ${d.reason}`);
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
function hydrate(state) {
  taskOptions = state.advanced || globalOptions();
  messages = state.messages || [];
  latestPlan = state.plan || null;
  revision = state.revision || 0;
  stateStatus = state.status;
  syncAttachedFromMap(state.attached_inputs || state.plan?.inputs || {});
  $('status').textContent = statusLabel(state.status);
  renderMessages(messages);
  show('progress-card', stateStatus === 'running' || stateStatus === 'awaiting_login' ||
    stateStatus === 'error' || stateStatus === 'closed');
  show('login-card', stateStatus === 'awaiting_login');
  show('result-card', stateStatus === 'preview' || stateStatus === 'saved');
  show('saved-card', stateStatus === 'saved');
  if (stateStatus === 'preview' || stateStatus === 'saved') renderResult(state.result);
  else window.WorkflowEditor?.clear();
  if (stateStatus === 'saved') {
    $('saved-path').textContent = state.file;
  }
  if (stateStatus === 'error' || stateStatus === 'closed') error(state.error);
  if (stateStatus === 'preview' && state.auto_replay_pending && !busy) {
    void replayTask(true);
  }
  if (stateStatus === 'running' || stateStatus === 'planning' || stateStatus === 'awaiting_login') {
    timer = setInterval(poll, 1200);
    poll();
  }
  updateControls();
  window.WorkflowEditor?.receive(state);
}
async function sendMessage() {
  const epoch = conversationEpoch;
  const message = $('chat-input').value.trim();
  const limit = config.max_user_message_chars;
  if (!message) return error('请输入流程需求或修改意见');
  if (charCount(message) > limit) return error(`每条消息最多 ${limit} 字`);
  if (window.WorkflowEditor?.hasTask()) {
    await window.WorkflowEditor.proposeFromChat(message);
    $('chat-input').value = ''; updateControls(); return;
  }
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
    if (data.attached_inputs) syncAttachedFromMap(data.attached_inputs);
    stateStatus = latestPlan.needs_clarification ? 'clarifying' : 'planned';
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
    stateStatus = state.status;
    show('login-card', stateStatus === 'awaiting_login');
    if ((stateStatus === 'planned' || stateStatus === 'clarifying') && timer) {
      clearInterval(timer); timer = null;
      if (state.revision !== revision) {
        messages = state.messages || [];
        latestPlan = state.plan;
        revision = state.revision;
        renderMessages(messages);
      }
    }
    $('status').textContent = statusLabel(state.status);
    $('events').replaceChildren();
    (state.events || []).forEach(event => $('events').append(textElement('li', event)));
    if (state.advanced) taskOptions = state.advanced;
    if (stateStatus === 'preview' || stateStatus === 'saved') {
      clearInterval(timer); timer = null;
      renderResult(state.result);
      if (stateStatus === 'saved') {
        show('saved-card');
        $('saved-path').textContent = state.file;
      }
      $('result-card').scrollIntoView({behavior:'smooth'});
      if (stateStatus === 'preview' && state.auto_replay_pending && !replayInFlight) {
        await replayTask(true);
        return;
      }
    } else if (stateStatus === 'error' || stateStatus === 'closed') {
      clearInterval(timer); timer = null; error(state.error);
    }
    updateControls();
    window.WorkflowEditor?.receive(state);
  } catch (exc) {
    if (pollingSession !== session) return;
    clearInterval(timer); timer = null; error(exc.message);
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
  $('chat-input').focus();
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
  clearInterval(timer); timer = null; session = null; sessionStorage.removeItem('ai_rpa_session');
  taskOptions = null;
  messages = []; latestPlan = null; revision = 0; stateStatus = 'new'; busy = false;
  attachedInputs = {}; renderAttachedInputs();
  if ($('upload-hint')) $('upload-hint').textContent = '';
  $('chat-input').value = ''; error(); renderMessages(messages);
  ['progress-card','login-card','result-card','saved-card'].forEach(id => show(id, false));
  window.WorkflowEditor?.clear();
  updateControls(); $('chat-input').focus();
};
if ($('toggle-profile-browser')) {
  $('toggle-profile-browser').onclick = () => {
    $('profile-error').textContent = '';
    if (latestPlan?.start_url) $('profile-url').value = latestPlan.start_url;
    $('profile-browser-card').showModal();
    refreshProfiles();
  };
}
if ($('open-profile-browser')) {
  $('open-profile-browser').onclick = async () => {
    const url = $('profile-url').value.trim();
    if (!url) return error('请先输入需要预登录的目标站点网址');
    error(); $('open-profile-browser').disabled = true;
    try {
      const info = await api('/api/browser/open', {url});
      const note = info.already_open ? '该站点的预登录浏览器已在运行中：' : '已使用EasySpider 用户信息打开 Chrome：';
      await refreshProfiles(note);
    } catch (exc) { error(exc.message); }
    finally { $('open-profile-browser').disabled = false; }
  };
}
if ($('close-profile-browser')) {
  $('close-profile-browser').onclick = async () => {
    error(); $('close-profile-browser').disabled = true;
    let notice = '';
    try {
      await api('/api/browser/close', {});
      notice = '预登录浏览器已关闭，登录状态已保存在本地用户信息目录，现在可以进入对话让 AI 设计流程。';
    } catch (exc) { error(exc.message); }
    finally { await refreshProfiles(notice); }
  };
}
if ($('refresh-profiles')) {
  $('refresh-profiles').onclick = () => refreshProfiles();
}
if ($('profile-url')) {
  $('profile-url').onkeydown = event => {
    if (event.key === 'Enter') { event.preventDefault(); $('open-profile-browser').click(); }
  };
}
if ($('upload-excel') && $('excel-file-input')) {
  $('upload-excel').onclick = () => $('excel-file-input').click();
  $('excel-file-input').onchange = async event => {
    const file = event.target.files && event.target.files[0];
    event.target.value = '';
    if (!file) return;
    error(); uploadingFile = true; updateControls();
    if ($('upload-hint')) $('upload-hint').textContent = `正在上传并解析 ${file.name}…`;
    try {
      const content_base64 = await readFileAsBase64(file);
      const otherAliases = Object.entries(attachedInputs)
        .filter(([, v]) => v.filename !== file.name)
        .map(([k]) => k);
      const data = await api('/api/inputs/upload', {
        filename: file.name,
        content_base64,
        existing_aliases: otherAliases,
      });
      // Replace existing attachment if same filename was re-uploaded.
      for (const [k, v] of Object.entries(attachedInputs)) {
        if (v.filename === data.filename) delete attachedInputs[k];
      }
      attachedInputs[data.alias] = {
        filename: data.filename,
        alias: data.alias,
        columns: data.columns || [],
        row_count: data.row_count ?? 0,
      };
      renderAttachedInputs();
      if ($('upload-hint')) {
        $('upload-hint').textContent =
          `已保存到 inputs/${data.filename}（${data.row_count} 行，${(data.columns || []).length} 列）`;
      }
      await refreshInputs();
    } catch (exc) {
      if ($('upload-hint')) $('upload-hint').textContent = '';
      error(exc.message);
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
    const alias = pickUnusedAlias(found?.alias || filename.replace(/\.[^.]+$/, ''), new Set(Object.keys(attachedInputs)));
    attachedInputs[alias] = {
      filename,
      alias,
      columns: found?.columns || [],
      row_count: found?.row_count ?? null,
    };
    renderAttachedInputs();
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
    stateStatus = 'running'; show('progress-card');
    $('status').textContent = '正在启动浏览器…';
    timer = setInterval(poll, 1200); await poll();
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
  if (replayInFlight) return;
  if (!automatic && (activeResult?.source_id != null || ['offline','sample'].includes(currentOptions().write_policy)) &&
      !window.confirm('完整回放将在线操作全部记录，可能真实提交。继续执行吗？')) return;
  replayInFlight = true;
  busy = true; updateControls();
  error(); $('replay').disabled = true; if ($('repair')) $('repair').disabled = true;
  try {
    const data = await api('/api/replay', {session, automatic, headless:false, ...credentials()});
    hydrate(data.state);
    if (data.verdict && !data.verdict.passed) {
      const reasons = [...(data.verdict.errors || []), ...(data.verdict.silent_failure_reasons || [])];
      error('回放失败：' + (reasons.join('；') || '未通过验证'));
    } else if (!data.execution.ok) {
      error('回放失败：' + data.execution.errors.join('；'));
    }
  } catch (exc) { error(exc.message); }
  finally {
    replayInFlight = false;
    busy = false; updateControls();
    $('replay').disabled = false;
    if ($('repair')) $('repair').disabled = false;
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
