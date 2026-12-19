/* Read-only flow preview and generic AI workflow revision controls. */
window.WorkflowEditor = (() => {
  let task = null, version = 1, proposalId = null, undoCount = 0, newRequest = '';
  const el = id => document.getElementById(id);
  async function perform(fn, status = '正在处理修改…') {
    error(); busy = true; updateControls();
    el('edit-progress').textContent = status;
    el('workflow-card').querySelectorAll('button').forEach(button => button.disabled = true);
    try { await fn(); } catch (exc) { error(exc.message); }
    finally {
      el('edit-progress').textContent = '';
      busy = false; updateControls();
      el('workflow-card').querySelectorAll('button').forEach(button => button.disabled = false);
      el('undo-edit').disabled = !undoCount;
    }
  }
  function call(path, extra = {}) {
    return api('/api/editor/' + path, {session, version, ...extra, ...credentials()});
  }
  function accept(state) { hydrate(state); }
  function proposal(value) {
    proposalId = value?.proposal_id || null;
    el('edit-proposal').classList.toggle('hidden', !value);
    if (!value) return;
    newRequest = value.new_request || '';
    const lines = [value.summary];
    if (value.questions?.length) lines.push('请补充 ' + value.questions.join(' / '));
    if (newRequest) lines.push('将开启独立任务，不沿用旧的输入表、页面快照或登录目录。');
    for (const m of value.operations || []) {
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
    el('workflow-version').textContent = `${task.name} · ${task.graph.length - 1} 个节点 · 本地第 ${version} 版`;
    el('samples-state').textContent = result.samples_stale ?
      '流程已改变，请重新执行隔离回放并核对结果。' :
      result.verification === 'repaired_and_replayed' ?
        '已通过 AI 诊断修复并完成隔离回放验证，可保存或点击“撤销上一版修改”恢复原流程。' :
        '当前为生成结果，可保存或执行隔离回放验证。';
    el('edit-message').maxLength = config?.max_user_message_chars || 1000;
  }
  function receive(state) {
    undoCount = state.undo_count || 0;
    el('undo-edit').disabled = !undoCount;
    proposal(state.pending_edit);
  }
  function clear() {
    task = null; version = 1; undoCount = 0;
    window.WorkflowDiagram.clear(); el('workflow-card').classList.add('hidden'); proposal(null);
  }
  async function propose(message) {
    const limit = config?.max_user_message_chars || 1000;
    if (!message?.trim() || charCount(message.trim()) > limit)
      throw new Error(`修改要求须为 1 到 ${limit} 字`);
    accept(await call('propose', {message:message.trim()}));
    el('edit-proposal').scrollIntoView({block:'nearest',behavior:'smooth'});
  }
  el('propose-edit').onclick = () => perform(() => propose(el('edit-message').value));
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
  el('confirm-edit').onclick = () => perform(async () => accept(await call('apply', {proposal_id:proposalId})));
  el('discard-edit').onclick = () => perform(async () => accept(await call('discard', {proposal_id:proposalId})));
  el('undo-edit').onclick = () => perform(async () => accept(await call('undo')));
  return {render, receive, clear, hasTask:() => !!task,
    proposeFromChat:message => perform(() => propose(message))};
})();
