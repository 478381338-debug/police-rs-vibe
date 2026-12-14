// 只读判读卡。人工结论与对助手的评价在专题页单独提交。
window.YantaiAssist = function ({ esc, api, state }) {
  const pending = new Set();
  const gates = { gap_stop: "先补有效观测", exclude: "核对反证后再排除", retain: "保留候选，交人工核查",
    need_more: "先补资料", unverified: "来源未核实", stopped: "本次已停止" };
  const envs = { agentarts_runtime: "华为云 AgentArts Runtime", agentarts_studio_preview: "AgentArts Studio 预览",
    local_multi: "本地多智能体", stopped_fail_safe: "严格模式停机" };
  const hints = {
    exclude: "可优先按反证排除，避免盲目出警。",
    retain: "未见足够排误反证，建议转办核查。",
    gap_stop: "观测或资料不足，系统已主动止步，防止错判。",
    need_more: "资料不全，补齐后再定性，避免错立。",
    unverified: "来源未核实，仅供人工参考。",
    stopped: "本次已停止，人工研判与复核不受影响。",
  };
  const get = id => document.getElementById(id);
  const toolLabel = name => (window.SiteGlossary && window.SiteGlossary.tool
    ? window.SiteGlossary.tool(name) : "平台只读工具");
  const localTime = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai",
    dateStyle: "short", timeStyle: "short" });
  function referenceable(event) {
    const b = event.latest_assist;
    return b && b.source_run_id === event.run_id && ["exclude", "retain", "gap_stop", "need_more"].includes(b.gate);
  }
  function summary(event) {
    const b = event && event.latest_assist;
    if (!b) return { text: "尚未生成判读；先看真实影像与事实，不预置结论。", tone: "" };
    const stale = b.source_run_id !== event.run_id;
    const env = envs[b.execution_env] || "执行环境未标注";
    return {
      text: (gates[b.gate] || "需人工核对") + " · " + String(b.reason || "").slice(0, 90) +
        " · " + env + (stale ? " · 批次已变化，需重新判读" : ""),
      tone: stale || b.degraded ? "warn" : "",
    };
  }
  function list(title, items, empty) {
    return '<h4>' + title + '</h4>' + (items?.length ?
      '<ul>' + items.map(v => '<li>' + esc(v) + '</li>').join('') + '</ul>' : '<p>' + empty + '</p>');
  }
  function shortList(items, limit, empty) {
    const rows = (items || []).slice(0, limit);
    return rows.length
      ? '<ul class="yw-ab-list">' + rows.map(v => '<li>' + esc(v) + '</li>').join('') + '</ul>'
      : '<p class="yw-ab-empty">' + empty + '</p>';
  }
  function copyText(text, button) {
    const done = () => { if (button) { button.textContent = "已复制"; setTimeout(() => { button.textContent = "复制运行号"; }, 1600); } };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(() => fallback());
    } else fallback();
    function fallback() {
      const ta = document.createElement("textarea");
      ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      try { document.execCommand("copy"); done(); } catch (_) { /* ignore */ }
      document.body.removeChild(ta);
    }
  }
  function block(event) {
    const b = event.latest_assist;
    const busy = pending.has(event.id);
    let results = '';
    if (b && state.user) {
      const generated = Date.parse(b.generated_at);
      const stale = b.source_run_id !== event.run_id;
      const toolCount = (b.tools || []).length;
      const latency = Number.isFinite(checkNum(b.latency_ms)) ? " · " + b.latency_ms + " ms" : "";
      const memoryHits = (b.memories || []).filter(m => m.source === 'episodic_memory').length;
      results = '<div class="yw-assist-think" id="yw-assist-think"></div>' +
        '<div class="yw-assist-verdict">' +
          '<h4 class="yw-assist-gate">' + esc(gates[b.gate] || '需人工核对') + '</h4>' +
          '<p class="yw-assist-reason">' + esc(b.reason) + '</p>' +
          (hints[b.gate] ? '<p class="yw-assist-hint">实效：' + esc(hints[b.gate]) + '</p>' : '') +
        '</div>' +
        (stale ? '<p class="yw-assist-stale">分析批次已变化，请重新判读。</p>' : '') +
        (b.memory_conflict ? '<p class="yw-assist-conflict">⚠ ' + esc(b.memory_conflict_note ||
          '历史案例结论冲突，须以本批次影像与现地材料为准。') + '</p>' : '') +
        '<div class="yw-assist-brief">' +
          '<div class="yw-ab-card"><b>排误反证与同类经验</b>' + shortList(b.counter, 2, '本次未返回反证。') +
            (memoryHits ? '<i>命中人工策展经验 ' + memoryHits + ' 条</i>' : '') + '</div>' +
          '<div class="yw-ab-card"><b>还缺哪些材料</b>' + shortList(b.missing, 4, '本次未列出缺项，资料完备性仍需核对。') + '</div>' +
          (b.gate !== 'gap_stop' ? '<div class="yw-ab-card"><b>下一步核查建议</b>' +
            shortList(b.actions, 2, '本次未提供清单。') + '</div>' : '') +
        '</div>' +
        '<div class="yw-assist-source">' +
          '<span class="yw-env' + (b.degraded ? ' degraded' : '') + '">' +
            esc(envs[b.execution_env] || '执行环境未标注') + (b.degraded ? ' · 云端失败后回退' : '') + '</span>' +
          '<span>' + (toolCount ? '调用 ' + toolCount + ' 个工具' : '未调用工具') + latency + '</span>' +
          (Number.isFinite(generated) ? '<span>' + esc(localTime.format(generated)) + '（北京时间）</span>' : '') +
        '</div>' +
        ((b.fact_records && b.fact_records.length) ?
          '<div class="yw-assist-facts"><b>事实来源（' + b.fact_records.length +
          ' 条，可回查工具与字段）</b><ul>' +
          b.fact_records.slice(0, 8).map(f =>
            '<li data-fact-patch="' + esc(f.patch_id || '') + '" data-fact-phase="' +
            esc(f.phase || '') + '" data-fact-pair="' + esc(f.pair_id || '') +
            '" data-fact-version="' + esc(f.version_id || '') + '" data-fact-field="' +
            esc(f.field_path || '') + '">' + esc(f.tool || '工具') + ' · ' + esc(f.field_path || '字段') +
            ' = ' + esc(f.value == null ? '—' : String(f.value)) +
            (f.unit ? ' ' + esc(f.unit) : '') +
            (f.tool_call_id ? ' · ' + esc(f.tool_call_id) : '') + '</li>').join('') +
          '</ul><p>核对 ' + esc((b.claim_audit || {}).checked || 0) + ' 条，未核验 ' +
          esc((b.claim_audit || {}).unsupported || 0) + ' 条已拦截，不进入处置依据。</p></div>' : '') +
        '<details><summary>查看判读依据与运行记录</summary>' +
        list("事件反证", b.counter, "本次未返回反证。") +
        list("待补资料", b.missing, "本次未列出缺项，资料完备性仍需核对。") +
        (b.gate !== 'gap_stop' ? list("建议核对事项", b.actions, "本次未提供清单。") : '') +
        list("相似记录（仅供对照）", (b.memories || []).map(m =>
          (m.source === 'episodic_memory' ? '人工策展' : '静态反证库') + ' · ' +
          (m.verdict === 'confirmed' ? '属实' : m.verdict === 'excluded' ? '排除' : '未标注') + ' · ' +
          m.title + ' · ' + m.id + (m.version ? ' · ' + m.version : '') +
          (m.exclusion_rule ? '｜适用条件：' + m.exclusion_rule : '')), "本次未返回相似记录。") +
        '<p>观测窗口 ' + esc(b.window || '未返回') + '<br>分析批次 ' + esc(b.source_run_id) +
        '<br>判读运行 ' + esc(b.agent_run_id) +
        ' <button type="button" class="yw-assist-copy" data-run="' + esc(b.agent_run_id || '') + '">复制运行号</button></p>' +
        list("本次调用的工具", (b.tools || []).map(toolLabel), "无工具回执。") +
        '</details>';
    }
    return '<section class="yw-block yw-assist" aria-labelledby="yw-assist-title"><h3 id="yw-assist-title">遥感判读助手</h3>' +
      '<p class="yw-assist-meta">' + esc(event.id) + ' · 只读分析</p>' +
      (b ? results : '<p>核对观测与反证，列出待补资料。</p>') +
      '<p role="status" id="yw-assist-status">' + (busy ? '正在核对事件与工具回执…' : '') + '</p>' +
      '<div class="yw-review-actions">' + (state.user ? '<button class="yw-btn primary" type="button" id="yw-assist-run"' +
        (busy ? ' disabled' : '') + '>' + (b ? '重新判读' : '生成辅助判读') + '</button>' : '') +
      '<a class="yw-btn" href="/agent?event_id=' + encodeURIComponent(event.id) + '">' +
      (state.user ? '继续向智能体提问' : '登录智能体') + '</a></div>' +
      '<nav aria-label="本事件办理步骤" class="yw-assist-steps"><a href="#yw-human-review">人工研判</a>' +
      '<a href="#yw-event-feedback">复核与策展</a><a href="#yw-timeline">查看时间线</a></nav></section>';
  }
  function checkNum(value) {
    return value == null || Number.isNaN(Number(value)) ? NaN : Number(value);
  }
  function bind() {
    const thinkHost = get("yw-assist-think");
    const brief = state.event && state.event.latest_assist;
    if (thinkHost && window.AgentThinking && brief && brief.thinking_steps && brief.thinking_steps.length) {
      window.AgentThinking.staticCard(thinkHost, brief.thinking_steps, {
        gate: brief.gate,
        elapsed_ms: brief.latency_ms
      });
    }
    const button = get("yw-assist-run");
    const copyBtn = get("yw-assist-copy-run") || document.querySelector(".yw-assist-copy");
    if (copyBtn) copyBtn.onclick = () => copyText(copyBtn.dataset.run || "", copyBtn);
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
        state.runtimeRunId = brief.agent_run_id || "";
        pending.delete(id);
        const panel = document.querySelector("#yw-detail .yw-assist");
        if (!panel) return;
        panel.outerHTML = block(state.event);
        bind();
        if (typeof window.__ywSyncAssistGlance === "function") window.__ywSyncAssistGlance(state.event);
        get("yw-assist-status").textContent = "本次运行已记录。";
        const select = get("yw-assessment");
        if (select) { select.disabled = !referenceable(state.event); select.value = ""; }
      } catch (err) {
        if (state.event?.id === id && get("yw-assist-status"))
          get("yw-assist-status").textContent = err.status === 429
            ? "本次未能判读：今日预算已用完或请求过于频繁；人工研判与复核照常可用。" + err.message
            : err.status === 403 ? "本次未能判读：当前角色无辅助判读权限。" + err.message
            : "本次判读失败，可重试。" + err.message;
      } finally {
        pending.delete(id);
        if (state.event?.id === id && get("yw-assist-run")) get("yw-assist-run").disabled = false;
      }
    };
  }
  return { block, bind, referenceable, summary };
};
