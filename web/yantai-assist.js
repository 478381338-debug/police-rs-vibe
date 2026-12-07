// 只读判读卡。人工结论与对助手的评价在专题页单独提交。
window.YantaiAssist = function ({ esc, api, state }) {
  const pending = new Set();
  const gates = { gap_stop: "先补有效观测", exclude: "核对反证后再排除", retain: "保留候选，交人工核查",
    need_more: "先补资料", unverified: "来源未核实", stopped: "本次已停止" };
  const envs = { agentarts_runtime: "华为云 AgentArts Runtime", agentarts_studio_preview: "AgentArts Studio 预览",
    local_multi: "本地多智能体", stopped_fail_safe: "严格模式停机" };
  const get = id => document.getElementById(id);
  function referenceable(event) {
    const b = event.latest_assist;
    return b && b.source_run_id === event.run_id && ["exclude", "retain", "gap_stop", "need_more"].includes(b.gate);
  }
  function list(title, items, empty) {
    return '<h4>' + title + '</h4>' + (items?.length ?
      '<ul>' + items.map(v => '<li>' + esc(v) + '</li>').join('') + '</ul>' : '<p>' + empty + '</p>');
  }
  function block(event) {
    const b = event.latest_assist;
    const busy = pending.has(event.id);
    let results = '';
    if (b && state.user) {
      results = '<h4 class="yw-assist-gate">' + esc(gates[b.gate] || '需人工核对') + '</h4><p>' + esc(b.reason) + '</p>' +
        (b.source_run_id !== event.run_id ? '<p>分析批次已变化，请重新判读。</p>' : '') +
        '<p class="yw-assist-meta">' + esc(envs[b.execution_env] || '执行环境未标注') +
        (b.degraded ? ' · 云端失败后回退' : '') + ' · ' + esc(b.generated_at) + '</p>' +
        '<details><summary>查看判读依据与运行记录</summary>' +
        list("事件反证", b.counter, "本次未返回反证。") +
        list("待补资料", b.missing, "本次未列出缺项，资料完备性仍需核对。") +
        (b.gate !== 'gap_stop' ? list("建议核对事项", b.actions, "本次未提供清单。") : '') +
        list("相似记录（仅供对照）", (b.memories || []).map(m =>
          (m.source === 'episodic_memory' ? '人工策展' : '静态反证库') + ' · ' + m.title + ' · ' + m.id +
          (m.version ? ' · ' + m.version : '')), "本次未返回相似记录。") +
        '<p>观测窗口 ' + esc(b.window || '未返回') + '<br>分析批次 ' + esc(b.source_run_id) +
        '<br>判读运行 ' + esc(b.agent_run_id) + '<br>调用工具 ' + esc(b.tools.join('、') || '无回执') + '</p></details>';
    }
    return '<section class="yw-block yw-assist" aria-labelledby="yw-assist-title"><h3 id="yw-assist-title">遥感判读助手</h3>' +
      '<p class="yw-assist-meta">' + esc(event.id) + ' · 只读分析</p>' +
      '<p>核对观测与反证，列出待补资料。审核员可在复核反馈中评价这次建议。</p>' + results +
      '<p role="status" id="yw-assist-status">' + (busy ? '正在核对事件与工具回执…' : '') + '</p>' +
      '<div class="yw-review-actions">' + (state.user ? '<button class="yw-btn primary" type="button" id="yw-assist-run"' +
        (busy ? ' disabled' : '') + '>' + (b ? '重新判读' : '生成辅助判读') + '</button>' : '') +
      '<a class="yw-btn" href="/agent?event_id=' + encodeURIComponent(event.id) + '">' +
      (state.user ? '继续向智能体提问' : '登录智能体') + '</a></div>' +
      '<nav aria-label="本事件办理步骤" class="yw-assist-steps"><a href="#yw-human-review">人工研判</a>' +
      '<a href="#yw-event-feedback">复核与策展</a><a href="#yw-timeline">查看时间线</a></nav></section>';
  }
  function bind() {
    const button = get("yw-assist-run");
    if (!button) return;
    button.onclick = async () => {
      const id = state.event.id;
      if (pending.has(id)) return;
      pending.add(id);
      button.disabled = true;
      get("yw-assist-status").textContent = "正在核对事件与工具回执，可继续查看影像…";
      try {
        const brief = await api("/api/yantai/events/" + encodeURIComponent(id) + "/assist", { method: "POST" });
        if (state.event?.id !== id) return;
        state.event.latest_assist = brief;
        pending.delete(id);
        const panel = document.querySelector("#yw-detail .yw-assist");
        if (!panel) return;
        panel.outerHTML = block(state.event);
        bind();
        get("yw-assist-status").textContent = "本次运行已记录。";
        const select = get("yw-assessment");
        if (select) { select.disabled = !referenceable(state.event); select.value = ""; }
      } catch (err) {
        if (state.event?.id === id && get("yw-assist-status"))
          get("yw-assist-status").textContent = "本次判读失败，可重试。" + err.message;
      } finally {
        pending.delete(id);
        if (state.event?.id === id && get("yw-assist-run")) get("yw-assist-run").disabled = false;
      }
    };
  }
  return { block, bind, referenceable };
};
