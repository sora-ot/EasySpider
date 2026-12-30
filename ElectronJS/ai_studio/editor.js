/* Read-only flow preview and generic AI workflow revision controls. */
window.WorkflowEditor = (() => {
  let task = null, version = 1, proposalId = null, undoCount = 0, newRequest = '';
  let proposalInputs = null;
  const el = id => document.getElementById(id);
  const messageBox = el('edit-message');
  const defaultPlaceholder = messageBox.placeholder;
  const log = el('edit-log');
  const latest = el('edit-latest');
  let turns = [], asking = false;
  function updateJump() {
    latest.hidden = !log.clientHeight || atBottom(log);
  }
  function latestMessage() {
    log.scrollTop = log.scrollHeight;
    updateJump();
  }
  latest.onclick = latestMessage;
  log.addEventListener('scroll', updateJump, {passive:true});
  new ResizeObserver(updateJump).observe(log);
  function renderDialogue(items) {
    log.replaceChildren();
    for (const turn of items) {
      if (turn.accepted) {
        log.append(textElement('div', turn.accepted, 'accepted'));
        continue;
      }
      log.append(textElement('div', turn.request, 'bubble user'));
      if (turn.sending) continue;
      const reply = textElement('div', '', 'bubble assistant');
      reply.append(textElement('div', turn.questions?.length ? 'AI · 需要你补充' : 'AI · 修改建议', 'who'));
      if (turn.summary) reply.append(textElement('div', turn.summary));
      if (turn.questions?.length) {
        const list = document.createElement('ol');
        for (const question of turn.questions) list.append(textElement('li', question));
        reply.append(list);
      }
      log.append(reply);
    }
    latestMessage();
  }
  function setBusy(waiting) {
    // The diagram is read-only and remains usable while a replay owns the task.
    el('undo-edit').disabled = waiting || !undoCount;
    el('edit-message').disabled = waiting;
    el('propose-edit').disabled = waiting || missingTemplateInputs().length > 0;
    el('cancel-clarify').disabled = waiting;
    const stale = proposalInputs && !matchesAttachments(proposalInputs);
    show('edit-outdated', !!stale);
    el('edit-proposal').querySelectorAll('button').forEach(button => {
      button.disabled = waiting || (stale && button.id !== 'discard-edit');
    });
  }
  async function perform(fn, status = '正在处理修改…') {
    error(); busy = true; updateControls();
    el('edit-progress').textContent = status;
    try { await fn(); } catch (exc) { error(exc.message); }
    finally {
      el('edit-progress').textContent = '';
      busy = false; updateControls();
    }
  }
  function call(path, extra = {}) {
    return api('/api/editor/' + path, {session, version, ...extra, ...credentials()});
  }
  function accept(state) { hydrate(state); }
  function proposal(value) {
    proposalId = value?.proposal_id || null;
    proposalInputs = value?.attached_inputs || null;
    asking = !!value?.questions?.length;
    show('edit-clarify', asking);
    el('propose-edit').textContent = asking ? '发送补充' : value ? '更新修改建议' : '生成局部修改建议';
    messageBox.placeholder = asking ? '在这里回答上面的问题，按 Ctrl + Enter 发送…' :
      value ? '继续补充要求，AI 会更新上面的建议…' : defaultPlaceholder;
    messageBox.setAttribute('aria-label', asking ? '补充回答' : '修改要求');
    show('edit-proposal', !!value && !asking);
    if (!value || asking) return;
    newRequest = value.new_request || '';
    el('proposal-title').textContent = newRequest ? '重新规划新任务' :
      value.needs_exploration ? '需要网页探索' : '待确认的修改';
    const lines = [];
    if (value.summary && value.summary !== turns.at(-1)?.summary) lines.push(value.summary);
    if (newRequest) lines.push('将开启独立任务，不沿用旧的输入表、页面快照或登录目录。');
    for (const m of value.operations || []) {
      if (m.operation === 'attach') lines.push('新增表格：' + Object.values(m.inputs).join('、'));
      if (m.start_step_id) lines.push([m.id, m.start_step_id + ' → ' + m.end_step_id,
        m.requires_exploration ? '现场' : '离线', m.goal || m.operation].join(' · '));
    }
    if (value.exploration) lines.push('现场预演已完成，模型调用 ' + value.exploration.model_calls +
      ' 次。抽样与未命中的分支仍需独立验证。');
    if (value.verification) {
      const v = value.verification;
      lines.push(v.passed ? '独立回放通过，输出 ' + v.rows_extracted + ' 行。请核对业务结果。' :
        '候选回放失败 ' + [...v.errors, ...v.silent_failure_reasons].join(' / '));
    }
    el('edit-summary').textContent = lines.join('\n');
    el('edit-changes').replaceChildren();
    for (const change of value.changes || []) {
      const row = document.createElement('div'); row.className = 'patch-change';
      row.append(textElement('div', change.path), textElement('code',
        (JSON.stringify(change.before) ?? '无') + ' → ' + (JSON.stringify(change.after) ?? '无')));
      el('edit-changes').append(row);
    }
    const ready = value.operations?.length && !value.questions?.length && !value.needs_exploration;
    show('edit-live', !!value.needs_exploration);
    el('edit-writes').checked = false;
    show('new-edit-task', !!newRequest);
    show('verify-edit', !!ready && !value.verification?.passed);
    show('confirm-edit', !!ready && value.verification?.passed !== false);
  }
  function render(result) {
    if (!result?.task?.graph?.length) { clear(); return; }
    task = result.task; version = result.edit_version || 1;
    window.WorkflowDiagram.render(task, result);
    el('workflow-card').classList.remove('hidden');
    el('edit-title').textContent = result.import_mode === 'template' && result.source_unmodified ?
      '基于模板设计新任务' : '让 AI 修改当前流程';
    el('workflow-version').textContent = `${task.name} · ${task.graph.length - 1} 个节点 · 本地第 ${version} 版`;
    el('samples-state').textContent = Object.keys(templateSlots).length ?
      '已保留模板步骤。请在流程图下方为新任务选表并发送要求，确认应用后即可回放或同步。' : result.samples_stale ?
      '流程已改变，请重新执行隔离回放并核对结果。' :
      result.verification === 'repaired_and_replayed' ?
        '已通过 AI 诊断修复并完成隔离回放验证，可保存或点击“撤销上一版修改”恢复原流程。' :
        '当前为生成结果，可保存或执行隔离回放验证。';
    el('edit-message').maxLength = config?.max_user_message_chars || 1000;
  }
  function receive(state) {
    undoCount = state.undo_count || 0;
    turns = state.edit_messages || [];
    renderDialogue(turns);
    proposal(state.pending_edit);
    setBusy(busy || uploadingFile);
  }
  function clear() {
    task = null; version = 1; undoCount = 0;
    turns = []; renderDialogue(turns); messageBox.value = '';
    window.WorkflowDiagram.clear(); el('workflow-card').classList.add('hidden'); proposal(null);
  }
  async function propose(message) {
    const limit = config?.max_user_message_chars || 1000;
    if (!message?.trim() || charCount(message.trim()) > limit)
      throw new Error(`修改要求须为 1 到 ${limit} 字`);
    renderDialogue([...turns, {request:message.trim(), sending:true}]);
    messageBox.value = '';
    try {
      accept(await call('propose', {message:message.trim(), attached_inputs:attachedInputsPayload()}));
    } catch (err) {
      messageBox.value = message;
      renderDialogue(turns);
      throw err;
    }
  }
  el('propose-edit').onclick = async () => {
    await perform(() => propose(messageBox.value), asking ? 'AI 正在根据补充信息更新建议…' : 'AI 正在整理修改建议…');
    if (asking || messageBox.value) {
      messageBox.focus({preventScroll:true});
      el('edit-clarify').scrollIntoView({block:'nearest'});
      messageBox.scrollIntoView({block:'nearest'});
    } else if (proposalId) {
      el('edit-proposal').scrollIntoView({block:'nearest'});
    }
  };
  el('edit-message').oninput = updateControls;
  el('edit-message').onkeydown = event => {
    if (!event.isComposing && (event.ctrlKey || event.metaKey) && event.key === 'Enter') {
      event.preventDefault();
      el('propose-edit').click();
    }
  };
  el('explore-edit').onclick = () => perform(async () => accept(await call('explore', {
    proposal_id:proposalId, loop_mode:el('edit-loop-mode').value, allow_writes:el('edit-writes').checked
  })), '正在执行原流程并探索修改区间…');
  el('verify-edit').onclick = () => {
    if (window.confirm('将从头执行完整流程，包括所有循环和可能的写入。确认可以执行吗？'))
      perform(async () => accept(await call('verify', {proposal_id:proposalId})), '正在独立回放候选流程…');
  };
  el('new-edit-task').onclick = () => perform(async () => {
    const data = await api('/api/plan', {message:newRequest, isolated_profile:true, advanced:globalOptions(), ...credentials()});
    sessionStorage.setItem('ai_rpa_previous_session', session);
    session = data.session;
    sessionStorage.setItem('ai_rpa_session', session);
    accept({...data, status:data.plan.needs_clarification ? 'clarifying' : 'planned'});
    show('previous-task', true);
  }, '正在独立规划新任务…');
  el('confirm-edit').onclick = () => perform(async () => {
    accept(await call('apply', {proposal_id:proposalId}));
    messageBox.value = '';
  });
  el('cancel-clarify').onclick = el('discard-edit').onclick = () => perform(async () => {
    accept(await call('discard', {proposal_id:proposalId}));
    messageBox.value = '';
  });
  el('undo-edit').onclick = () => perform(async () => accept(await call('undo')));
  return {render, receive, clear, setBusy, hasTask:() => !!task};
})();
