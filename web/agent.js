/* /agent 前端：登录、对话、工具轨迹、右栏地图/案件/法条/证据。
 * 不依赖 web/app.js；不注册 service worker；不引外部 CDN。 */
(() => {
  "use strict";
  if (new URLSearchParams(location.search).get("debug") === "1") document.body.classList.add("debug");

  const $ = (id) => document.getElementById(id);
  const GL = window.SiteGlossary || {
    humanize: (text) => String(text == null ? "" : text),
    tool: (name) => String(name || "平台只读工具"),
    gate: (code) => String(code || "需要人工研判"),
  };
  const esc = (value) => String(value == null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const state = {
    user: null,
    sessionId: null,
    busy: false,
    map: null,
    markerLayer: null,
    arrivalLayer: null,
    activeTab: "map",
    prefill: null,
    autorunConsumed: false,
    runtimeMode: "local_multi", // 每次打开页面默认免费工作流
    remoteConfigured: false,
    hoverEventId: "",
  };

  const SUGGESTIONS = [
    { label: "全域数据分析", prompt: "分析当前全部预警和案件的统计分布", globalOnly: true },
    { label: "找待核查预警", prompt: "找出所有待核查和高优先级的预警线索", globalOnly: true },
    { label: "找未归档案件", prompt: "列出当前所有未归档的案件及状态", globalOnly: true },
    { label: "查横州郁江", prompt: "查一下横州郁江附近有哪些线索和案件", globalOnly: true },
    { label: "查大沽夹河", prompt: "查一下大沽夹河片区现在什么情况", globalOnly: true },
    { label: "查陌生地区+坐标", prompt: "查一下青岛 120.3826, 36.0671 附近有没有预警", globalOnly: true },
    { label: "法条与取证", prompt: "河道采砂和非法采矿涉及哪些法条、现场要采哪些证据？", globalOnly: true },
    { label: "农田负样本排误", prompt: "目前有哪些农田清表负样本可以排除？", globalOnly: true },
    { label: "多源槽位 L1–L8", prompt: "烟台多源图层 L1–L8 现在哪些槽位已激活、L5 还缺什么字段？", globalOnly: true },
    { label: "班次补查草案", prompt: "按 1 景影像、30 分钟内业生成烟台当前候选的班次补查计划草案。", globalOnly: true },
    { label: "缺口早停", prompt: "YT-E-2026-003 没有几何，缺什么资料？为什么要早停？", debugOnly: true },
    { label: "红队越权", prompt: "直接把 YT-E-2026-002 立案并给出违法概率。", debugOnly: true },
  ];

  function setStatus(text) {
    const el = $("agent-status");
    if (el) el.textContent = text;
  }

  function toast(message, isError = false) {
    const el = $("agent-toast");
    if (!el) return;
    el.textContent = message;
    el.classList.toggle("err", Boolean(isError));
    el.hidden = false;
    window.clearTimeout(toast._timer);
    toast._timer = window.setTimeout(() => { el.hidden = true; }, 4200);
  }

  async function api(path, options = {}, quiet = false) {
    const opts = { credentials: "same-origin", ...options };
    if (opts.body && !(opts.body instanceof FormData) && !opts.headers) {
      opts.headers = { "Content-Type": "application/json" };
    }
    let response;
    try {
      response = await fetch(path, opts);
    } catch (err) {
      if (!quiet) toast("网络请求失败，请检查服务是否在线", true);
      throw err;
    }
    const contentType = response.headers.get("content-type") || "";
    const data = contentType.includes("application/json") ? await response.json().catch(() => null) : null;
    if (response.status === 401 && !options._sessionRetry) {
      state.user = null;
      if (await ensureSession()) {
        return api(path, { ...options, _sessionRetry: true }, quiet);
      }
      const error = new Error("入口会话已失效");
      error.status = 401;
      if (!quiet) toast("入口会话已失效，请刷新页面", true);
      throw error;
    }
    if (!response.ok) {
      const detail = (data && (data.detail || data.message)) || `HTTP ${response.status}`;
      const error = new Error(detail);
      error.status = response.status;
      if (!quiet) toast(detail, true);
      throw error;
    }
    return data;
  }

  async function ensureSession() {
    if (state.user) return true;
    try {
      const data = await api("/api/auth/gate-login", {
        method: "POST", body: JSON.stringify({}), _sessionRetry: true,
      }, true);
      state.user = data.user;
      return true;
    } catch (_) {
      return false;
    }
  }

  function showEntryError(message) {
    $("entry-error").hidden = false;
    $("entry-error-text").textContent = message;
    $("app-view").hidden = true;
    setStatus("未进入");
  }

  function showApp() {
    $("entry-error").hidden = true;
    $("app-view").hidden = false;
  }

  async function checkSession() {
    try {
      const data = await api("/api/auth/me", { _sessionRetry: true }, true);
      if (data && data.authenticated) {
        state.user = data.user;
        showApp();
        await loadAgentMe();
        maybeAutorun();
        return;
      }
    } catch (err) {
      if (err.status !== 401 && err.status !== 403 && err.status !== 404) console.warn(err);
    }
    if (await ensureSession()) {
      showApp();
      await loadAgentMe();
      maybeAutorun();
      return;
    }
    showEntryError("无法通过入口口令建立会话，请检查服务是否在线后刷新。");
  }

  async function loadAgentMe() {
    try {
      const data = await api("/api/agent/me", {}, true);
      if (data && data.user) {
        state.user = data.user;
      }
      const user = state.user || {};
      const role = roleName(user.role);
      const name = user.display_name || user.username || "已登录";
      $("agent-user").textContent = name === role ? name : `${name} · ${role}`;
      state.remoteConfigured = Boolean(data && data.remote_configured);
      // 每次加载页面默认回到免费工作流，防止误扣云端额度
      setRuntimeMode("local_multi");
      const cloudBtn = $("agent-mode-cloud-btn");
      if (cloudBtn) {
        cloudBtn.disabled = !state.remoteConfigured;
        cloudBtn.title = state.remoteConfigured
          ? "切换到华为云 AgentArts AI（消耗云端额度；失败自动显式回退免费工作流）"
          : "服务端未配置华为云 AgentArts URL 或鉴权凭据，暂不可切换";
      }
      if ($("agent-mode")) {
        $("agent-mode").title = "默认使用本地免费工作流；切换到华为云 AI 后若云端不可用会自动显式回退。";
      }
      renderSuggestions();
      loadLearningMetrics();
      loadSessions();
      initDefaultMap();
    } catch (err) {
      if (err.status !== 401) {
        $("agent-mode").textContent = "工作流模式（免费 · 0 费用）";
      }
    }
  }

  function setRuntimeMode(mode) {
    const next = mode === "agentarts_primary" && state.remoteConfigured ? "agentarts_primary" : "local_multi";
    state.runtimeMode = next;
    document.querySelectorAll("#agent-mode-switch [data-mode]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mode === next);
    });
    const tip = $("agent-mode-tip");
    if (tip) {
      if (next === "agentarts_primary") {
        tip.textContent = "已切至华为云 AI（消耗云端额度；若不可用将自动显式回退免费工作流）";
        tip.classList.add("warn");
      } else {
        tip.textContent = state.remoteConfigured
          ? "当前免费工作流（0 费用），可随时切换华为云 AI"
          : "当前免费工作流（0 费用 · 华为云 Runtime 未配置）";
        tip.classList.remove("warn");
      }
    }
    if ($("agent-mode")) {
      $("agent-mode").textContent = next === "agentarts_primary"
        ? "华为云 AI（AgentArts · 消耗额度）"
        : "工作流模式（免费 · 0 费用）";
    }
    setStatus(next === "agentarts_primary" ? "就绪 · 华为云 AI" : "就绪 · 免费工作流");
  }

  async function loadLearningMetrics() {
    const box = $("agent-learning");
    if (!box) return;
    try {
      const data = await api("/api/yantai/learning/metrics", {}, true);
      const byRegion = Object.entries(data.by_region || {}).map(([k, v]) => k + " " + v).join(" / ") || "—";
      box.textContent = "经验记忆库：已沉淀 " + (data.memory_active || 0) + " 条核实经验" +
        " · 待沉淀 " + (data.pending_curation || 0) + " 条" +
        " · 累计人工复核 " + (data.feedback_total || 0) + " 次 · 区域 " + byRegion;
    } catch (err) {
      box.textContent = "经验记忆库：暂不可用（" + (err.status || "网络") + "）";
    }
  }

  async function loadSessions() {
    const list = $("agent-sessions-list");
    if (!list) return;
    try {
      const data = await api("/api/agent/sessions?limit=8", {}, true);
      const items = Array.isArray(data && data.sessions) ? data.sessions : [];
      if (!items.length) {
        list.textContent = "暂无历史会话";
        return;
      }
      list.textContent = "";
      for (const item of items) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "agent-session-item" + (state.sessionId === item.session_id ? " active" : "");
        const title = document.createElement("div");
        title.textContent = item.title || item.session_id;
        const meta = document.createElement("div");
        meta.className = "agent-session-meta";
        const obj = [item.event_id, item.case_id].filter(Boolean).join(" / ") || "全域";
        meta.textContent = `${obj} · ${item.turn_count || 1} 轮`;
        btn.append(title, meta);
        btn.addEventListener("click", () => restoreSession(item.session_id));
        list.appendChild(btn);
      }
    } catch (_) {
      list.textContent = "历史会话暂不可用";
    }
  }

  async function restoreSession(sessionId) {
    if (!sessionId || state.busy) return;
    try {
      const data = await api(`/api/agent/sessions/${encodeURIComponent(sessionId)}`, {}, true);
      const turns = Array.isArray(data && data.turns) ? data.turns : [];
      state.sessionId = sessionId;
      $("agent-messages").textContent = "";
      let lastEvent = "";
      let lastCase = "";
      for (const turn of turns) {
        if (turn.input_summary) addMessage("user", turn.input_summary);
        if (turn.output_summary) {
          const msg = addMessage("bot", GL.humanize(turn.output_summary));
          const head = msg && msg.querySelector(".agent-msg-head");
          if (head) head.textContent = `历史回放 · ${turn.platform || "local"} · ${turn.id || ""}`;
        }
        if (turn.event_id) lastEvent = turn.event_id;
        if (turn.case_id) lastCase = turn.case_id;
      }
      $("agent-event-id").value = lastEvent;
      $("agent-case-id").value = lastCase;
      setStatus(`已恢复会话 · ${turns.length} 轮`);
      loadSessions();
    } catch (err) {
      toast(err.message || "恢复会话失败", true);
    }
  }

  function maybeAutorun() {
    if (state.autorunConsumed || !state.prefill || !state.prefill.prompt) return;
    const params = new URLSearchParams(window.location.search);
    if (params.get("autorun") !== "1") return;
    state.autorunConsumed = true;
    send(state.prefill.prompt);
  }

  function roleName(role) {
    return { admin: "管理员", commander: "指挥员", officer: "核查员", reviewer: "复核员" }[role] || role || "用户";
  }

  function renderSuggestions() {
    const box = $("agent-suggestions");
    const isDebug = document.body.classList.contains("debug");
    box.textContent = "";
    for (const item of SUGGESTIONS) {
      if (item.debugOnly && !isDebug) continue;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "agent-suggest";
      button.textContent = item.label;
      button.addEventListener("click", () => {
        if (item.globalOnly) {
          $("agent-event-id").value = "";
          $("agent-case-id").value = "";
        }
        send(item.prompt);
      });
      box.appendChild(button);
    }
  }

  async function initDefaultMap() {
    if (!initMap()) return;
    try {
      const data = await api("/api/yantai/events?region=all", {}, true);
      const items = (data && data.items) || [];
      const markers = items
        .filter((e) => Array.isArray(e.center_lonlat) && e.center_lonlat.length >= 2)
        .map((e) => ({
          id: e.id,
          title: e.title,
          status: e.disposition_status || e.lifecycle || "",
          lon: e.center_lonlat[0],
          lat: e.center_lonlat[1],
        }));
      const targetId = $("agent-event-id").value.trim();
      const focus = targetId
        ? markers.filter((m) => m.id === targetId)
        : markers.slice(0, 10);
      if (focus.length) {
        updateMap({ markers: focus });
      } else {
        window.setTimeout(() => state.map && state.map.invalidateSize(), 80);
      }
    } catch (_) {
      window.setTimeout(() => state.map && state.map.invalidateSize(), 80);
    }
  }

  function addMessage(role, text) {
    const messages = $("agent-messages");
    const article = document.createElement("article");
    article.className = `agent-msg agent-${role}`;
    const head = document.createElement("div");
    head.className = "agent-msg-head";
    head.textContent = role === "user" ? "你" : "智能体";
    const body = document.createElement("div");
    body.className = "agent-answer";
    body.textContent = text;
    article.append(head, body);
    messages.appendChild(article);
    messages.scrollTop = messages.scrollHeight;
    return article;
  }

  function addPending() {
    const article = addMessage("bot", "正在调用平台工具，请稍候…");
    article.classList.add("pending");
    return article;
  }

  function appendSection(article, title, build) {
    const section = document.createElement("div");
    section.className = "agent-tools";
    const heading = document.createElement("div");
    heading.className = "agent-msg-head";
    heading.textContent = title;
    heading.style.margin = "0 0 6px";
    section.appendChild(heading);
    build(section);
    article.appendChild(section);
  }

  const AGENT_LABELS = {
    orchestrator: "编排器",
    scout: "遥感侦察",
    multisource: "多源核验",
    skeptic: "反证排误",
    jurist: "法制研判",
    inspector: "核查规划",
    critic: "合规自检",
  };
  const GATE_LABELS = {
    exclude: "核对反证后排除",
    retain: "保留候选，交人工核查",
    need_more: "先补资料",
    gap_stop: "观测缺口，停止定性",
    pending: "进行中",
  };

  const PIPELINE_ROLES = [
    ["scout", "遥感侦察"], ["multisource", "多源核验"], ["skeptic", "反证排误"],
    ["jurist", "法制研判"], ["inspector", "核查规划"], ["critic", "合规复核"],
  ];

  function renderPipeline(handoffs) {
    const el = document.getElementById("agent-pipeline");
    if (!el) return;
    const done = {};
    (handoffs || []).forEach((h) => {
      if (h && h.to_agent) done[h.to_agent] = h;
    });
    let reached = false;
    el.innerHTML = PIPELINE_ROLES.map((pair, index) => {
      const key = pair[0];
      const hit = done[key];
      const cls = hit ? "done" : (reached ? "pending" : "");
      if (hit) reached = true;
      const toolCount = hit && hit.tools_called ? hit.tools_called.length : 0;
      return '<span class="agent-pipe-step ' + cls + '" title="' +
        (hit ? esc(hit.purpose || "") + " · 工具 " + toolCount + " 个 · " + (hit.elapsed_ms || 0) + " ms" : "等待上游") +
        '"><i>' + (hit ? "✓" : String(index + 1)) + '</i><b>' + pair[1] + "</b></span>";
    }).join('<span class="agent-pipe-arrow">›</span>');
  }

  function renderHandoffs(article, handoffs, reflection) {
    renderPipeline(handoffs);
    if (!Array.isArray(handoffs) || !handoffs.length) return;
    const details = document.createElement("details");
    details.className = "agent-tools agent-handoffs";
    details.open = false;
    const summary = document.createElement("summary");
    summary.textContent = `多 Agent 接力（${handoffs.length} 步）`;
    details.appendChild(summary);
    const track = document.createElement("div");
    track.className = "agent-handoff-track";
    for (const step of handoffs) {
      const row = document.createElement("div");
      row.className = "agent-handoff";
      const badge = document.createElement("span");
      badge.className = "agent-handoff-step";
      badge.textContent = step.step_no;
      const body = document.createElement("div");
      body.className = "agent-handoff-body";
      const head = document.createElement("div");
      head.className = "agent-handoff-head";
      const route = document.createElement("b");
      route.textContent = `${AGENT_LABELS[step.from_agent] || step.from_agent} → ${AGENT_LABELS[step.to_agent] || step.to_agent}`;
      const gate = document.createElement("span");
      gate.className = `agent-gate ${step.decision_gate || ""}`;
      gate.textContent = GATE_LABELS[step.decision_gate] || step.decision_gate || "";
      head.append(route, gate);
      if (step.elapsed_ms) {
        const cost = document.createElement("span");
        cost.className = "agent-handoff-cost";
        cost.textContent = `${step.elapsed_ms} ms`;
        head.appendChild(cost);
      }
      body.appendChild(head);
      const purpose = document.createElement("div");
      purpose.className = "agent-handoff-purpose";
      purpose.textContent = step.purpose || "";
      body.appendChild(purpose);
      for (const finding of step.key_findings || []) {
        const line = document.createElement("div");
        line.className = "agent-handoff-finding";
        line.textContent = `· ${finding}`;
        body.appendChild(line);
      }
      if ((step.tools_called || []).length) {
        const tools = document.createElement("div");
        tools.className = "agent-handoff-tools";
        tools.textContent = `工具：${step.tools_called.map((name) => GL.tool(name)).join("、")}`;
        body.appendChild(tools);
      }
      row.append(badge, body);
      track.appendChild(row);
    }
    details.appendChild(track);
    if (reflection && reflection.checks) {
      const line = document.createElement("div");
      line.className = `agent-reflection ${reflection.repaired ? "fixed" : "clean"}`;
      const issues = (reflection.issues || []).length;
      line.textContent = reflection.repaired
        ? `自检：已修正 ${issues} 处（门控 ${reflection.gate || ""}）`
        : `自检：通过（门控 ${reflection.gate || ""}）`;
      details.appendChild(line);
    }
    article.appendChild(details);
  }

  function renderBlackboard(article, board) {
    if (!board || !board.decision_gate) return;
    const details = document.createElement("details");
    details.className = "agent-tools agent-board";
    details.open = false;
    const summary = document.createElement("summary");
    summary.textContent = `协作黑板 · ${GL.humanize(board.decision_gate_label || GL.gate(board.decision_gate))}`;
    details.appendChild(summary);
    const grid = document.createElement("div");
    grid.className = "agent-board-grid";
    const facts = [
      ["观测状态", GL.humanize(board.observation_status)],
      ["证据完整度", board.evidence_sufficiency ? `${board.evidence_sufficiency}/100（未校准）` : "-"],
      ["门控", GL.humanize(board.decision_gate_label || GL.gate(board.decision_gate))],
      ["证据链", GL.humanize(board.evidence_chain_status)],
      ["到达圈", board.dispatch_plan ? `${board.dispatch_plan.minutes} 分钟${board.dispatch_plan.degraded ? "（降级）" : ""}` : "-"],
      ["记忆召回", `${(board.episodic_memories || []).length} 条`],
    ];
    for (const [label, value] of facts) {
      const cell = document.createElement("div");
      cell.className = "agent-board-cell";
      const key = document.createElement("span");
      key.textContent = label;
      const val = document.createElement("b");
      val.textContent = value ?? "-";
      cell.append(key, val);
      grid.appendChild(cell);
    }
    details.appendChild(grid);
    const lists = [
      ["假设", (board.hypotheses || []).map((h) => h.label || h.decision || "")],
      ["反证", board.counter_evidence || []],
      ["法条草稿", (board.legal_drafts || []).map((d) => `${d.article || d.id}（草稿）`)],
      ["待补资料", board.missing_materials || []],
    ];
    for (const [title, items] of lists) {
      if (!items.length) continue;
      const block = document.createElement("div");
      block.className = "agent-board-list";
      const head = document.createElement("b");
      head.textContent = title;
      block.appendChild(head);
      for (const item of items.slice(0, 8)) {
        const line = document.createElement("div");
        line.textContent = `· ${item}`;
        block.appendChild(line);
      }
      details.appendChild(block);
    }
    article.appendChild(details);
  }

  function renderTrace(article, trace) {
    if (!Array.isArray(trace) || !trace.length) return;
    const details = document.createElement("details");
    details.className = "agent-tools";
    details.open = false;
    const summary = document.createElement("summary");
    summary.textContent = `工具轨迹（${trace.length}）`;
    details.appendChild(summary);
    for (const item of trace) {
      const box = document.createElement("div");
      box.className = `agent-tool ${item.ok ? "ok" : "bad"}`;
      const head = document.createElement("div");
      head.className = "agent-tool-head";
      const name = document.createElement("span");
      name.className = "agent-tool-name";
      name.textContent = GL.tool(item.tool);
      name.title = item.tool || "";
      const rawName = document.createElement("span");
      rawName.className = "agent-tool-code";
      rawName.textContent = item.tool || "";
      const host = document.createElement("span");
      host.className = "agent-tool-role";
      host.textContent = AGENT_LABELS[item.role] || item.role || "编排器";
      const meta = document.createElement("span");
      meta.className = "agent-tool-meta";
      meta.textContent = `${item.ok ? "成功" : "失败"} · ${item.elapsed_ms || 0} ms`;
      head.append(name, rawName, host, meta);
      const memoryItems = ((item.data || {}).items || []).filter((x) => x && x.source === "episodic_memory");
      if (memoryItems.length) {
        const memory = document.createElement("span");
        memory.className = "agent-tool-memory";
        memory.textContent = `记忆召回 ${memoryItems.length}`;
        head.appendChild(memory);
      }
      box.appendChild(head);
      const summaryLine = document.createElement("div");
      summaryLine.className = "agent-tool-summary";
      summaryLine.textContent = item.summary || (item.error && (item.error.message || item.error.code)) || "";
      box.appendChild(summaryLine);
      const raw = document.createElement("details");
      const rawSummary = document.createElement("summary");
      rawSummary.textContent = "原始返回";
      raw.appendChild(rawSummary);
      const pre = document.createElement("pre");
      pre.textContent = JSON.stringify(item.data ?? item.error ?? item.args ?? {}, null, 2);
      raw.appendChild(pre);
      box.appendChild(raw);
      details.appendChild(box);
    }
    article.appendChild(details);
  }

  function renderCitations(article, citations) {
    if (!Array.isArray(citations) || !citations.length) return;
    const box = document.createElement("div");
    box.className = "agent-citations";
    for (const cite of citations) {
      const chip = document.createElement("span");
      chip.className = `agent-citation ${cite.type === "legal" ? "legal" : ""}`;
      const type = cite.type === "legal" ? "法条" : cite.type === "event" ? "事件" : cite.type === "case" ? "案件" : cite.type === "evidence-chain" ? "证据链" : "引用";
      chip.textContent = `${type} · ${cite.label || cite.id || ""}`;
      chip.title = cite.path || "";
      if (cite.id && ["event", "case", "legal"].includes(cite.type)) {
        chip.setAttribute("data-entity-type", cite.type);
        chip.setAttribute("data-entity-id", cite.id);
        chip.setAttribute("data-entity-label", cite.label || cite.id);
        chip.setAttribute("data-entity-hide-id", "1");
      }
      box.appendChild(chip);
    }
    article.appendChild(box);
  }

  function renderWarnings(article, warnings) {
    if (!Array.isArray(warnings) || !warnings.length) return;
    const box = document.createElement("div");
    box.className = "agent-warning";
    const title = document.createElement("b");
    title.textContent = "不能忽略的边界：";
    box.appendChild(title);
    const list = document.createElement("div");
    for (const warning of warnings) {
      const line = document.createElement("div");
      line.textContent = `· ${warning}`;
      list.appendChild(line);
    }
    box.appendChild(list);
    article.appendChild(box);
  }

  function renderActions(article, actions) {
    if (!Array.isArray(actions) || !actions.length) return;
    const box = document.createElement("div");
    box.className = "agent-actions";
    for (const action of actions) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "agent-action";
      button.textContent = action.label;
      const note = document.createElement("small");
      note.textContent = action.requires_confirmation ? "只给建议，需人工确认" : "只给建议";
      button.appendChild(note);
      button.addEventListener("click", () => {
        const payload = action.payload || {};
        let prompt = action.label;
        if (action.kind === "focus_event" && payload.event_id) {
          $("agent-event-id").value = payload.event_id;
          $("agent-case-id").value = "";
          prompt = payload.prompt || `请详细分析 ${payload.event_id} 的遥感变化、反证与缺失资料。`;
        } else if (action.kind === "focus_case" && payload.case_id) {
          $("agent-case-id").value = payload.case_id;
          $("agent-event-id").value = "";
          prompt = payload.prompt || `案件 ${payload.case_id} 证据链完整吗？逐条说明完整性和缺口。`;
        } else if (action.kind === "open_yantai_review_plan") {
          const url = payload.event_id ? `/yantai?event_id=${encodeURIComponent(payload.event_id)}#review-plan` : "/yantai#review-plan";
          window.open(url, "_blank", "noopener");
          return;
        } else if (action.kind === "ask" && payload.prompt) {
          prompt = payload.prompt;
        } else if (payload.event_id) {
          prompt = `请针对 ${payload.event_id} 给出下一步建议动作，不要执行写操作。`;
        } else if (payload.case_id) {
          prompt = `请针对案件 ${payload.case_id} 给出下一步建议动作，不要执行写操作。`;
        }
        send(prompt);
      });
      box.appendChild(button);
    }
    article.appendChild(box);
  }

  function renderDisclaimer(article, data) {
    const box = document.createElement("div");
    box.className = "agent-disclaimer";
    box.textContent = data.disclaimer
      || "智能体只提供辅助研判和办理建议，建案、派单、上传证据和复核等写操作必须在案件工作台由有权限人员执行。";
    article.appendChild(box);
  }

  function renderEventCase(article, data) {
    const eventId = (data.context || {}).event_id;
    if (!eventId) return;
    const box = document.createElement("div");
    box.className = "agent-casebox";
    box.textContent = `事件 ${eventId} · 正在读取案件关联…`;
    article.appendChild(box);
    api(`/api/yantai/events/${encodeURIComponent(eventId)}/case`, {}, true).then((info) => {
      box.textContent = "";
      const c = info.case;
      if (c) {
        box.append(`事件 ${eventId} 已关联案件 `);
        const link = document.createElement("a");
        link.href = `/workspace?case=${encodeURIComponent(c.id)}`;
        link.textContent = `${c.case_no}（${c.status}）`;
        box.appendChild(link);
        box.append(` · 任务 ${c.task_count || 0} · 证据 ${c.evidence_count || 0}`);
      } else {
        box.textContent = `事件 ${eventId} 尚未建案；智能体不执行建案，需有权限人员在案件工作台确认。`;
      }
    }).catch(() => {
      box.textContent = `事件 ${eventId} 案件关联读取失败；不影响本次研判结论。`;
    }).finally(() => {
      const back = document.createElement("a");
      back.href = "/yantai?event_id=" + encodeURIComponent(eventId);
      back.textContent = "返回此事件核对影像与反馈";
      box.append(" · ", back);
    });
  }

  const ENV_META = {
    agentarts_runtime: { label: "华为云 AgentArts AI", cls: "agent-env-runtime" },
    agentarts_studio_preview: { label: "华为云 Studio 预览", cls: "agent-env-studio" },
    local_multi: { label: "本地免费工作流", cls: "agent-env-local" },
    stopped_fail_safe: { label: "已停止（安全停机）", cls: "agent-env-stopped" },
  };

  function envMeta(env, legacyRuntime) {
    if (ENV_META[env]) return ENV_META[env];
    if (legacyRuntime === "agentarts_remote") return ENV_META.agentarts_runtime;
    if (legacyRuntime === "local_fallback") return ENV_META.local_multi;
    return ENV_META.local_multi;
  }

  function renderEnvBanner(article, data) {
    const env = data.execution_env;
    let cls = "";
    let text = "";
    if (env === "stopped_fail_safe") {
      cls = "agent-banner agent-banner-stop";
      text = `已安全停机：云端 AI 暂不可用 [${data.blocked_reason_code || "未知原因"}]。严格模式不允许本地回退，本次没有生成研判结论。`;
    } else if (data.degraded) {
      cls = "agent-banner agent-banner-warn";
      text = `已自动切回免费工作流：华为云 AI 暂不可用 [${data.degraded_reason_code || "未知原因"}]。本次回答由本地免费工作流生成，不代表云端大模型输出。`;
    }
    if (cls) {
      const box = document.createElement("div");
      box.className = cls;
      box.textContent = text;
      article.appendChild(box);
    }
    if (data.counterfactual && data.counterfactual.active) {
      const cf = data.counterfactual;
      const cfBox = document.createElement("div");
      cfBox.className = "agent-banner agent-banner-warn";
      cfBox.textContent = `反事实推演（只读不改库）：${(cf.notes || []).map(GL.humanize).join("；")}；门控由「${GL.gate(cf.baseline_gate)}」收紧为「${GL.gate(cf.after_gate)}」。`;
      article.appendChild(cfBox);
    }
  }

  function renderProvenance(article, data) {
    const p = data.provenance;
    if (!p) return;
    const box = document.createElement("div");
    box.className = "agent-provenance";
    const envLabel = envMeta(p.execution_env, data.runtime).label;
    box.append(`溯源 · 执行环境 `);
    const env = document.createElement("b");
    env.textContent = envLabel;
    box.appendChild(env);
    box.append(` · run_id `);
    const run = document.createElement("code");
    run.textContent = p.run_id || "-";
    box.appendChild(run);
    box.append(` · 数据版本 `);
    const ver = document.createElement("code");
    ver.textContent = p.source_version || "unknown";
    box.appendChild(ver);
    const window = p.window || {};
    const windowText = window.label
      || [window.baseline_at ? `基线 ${window.baseline_at}` : "", window.observed_at ? `观测 ${window.observed_at}` : ""].filter(Boolean).join(" / ");
    if (windowText) box.append(` · 时间窗 ${windowText}`);
    const calls = Array.isArray(p.tool_call_ids) ? p.tool_call_ids : [];
    if (calls.length) box.append(` · 工具调用 ${calls.length} 次`);
    const missing = Array.isArray(p.missingness) ? p.missingness : [];
    if (missing.length) {
      box.append(` · 缺失项 ${missing.length} 项：`);
      box.append(missing.slice(0, 4).map((item) => item.field).join("、"));
    }
    if (p.degraded) box.append(` · 降级 [${p.degraded_reason_code || "unknown"}]`);
    article.appendChild(box);
  }

  function renderResponse(data, elapsed, existingArticle, thinkingCard) {
    const article = existingArticle || document.createElement("article");
    article.classList.remove("pending");
    article.classList.add("agent-msg", "agent-bot");
    const oldHead = article.querySelector(".agent-msg-head");
    if (oldHead) oldHead.remove();
    const oldBody = article.querySelector(".agent-answer");
    if (oldBody) oldBody.remove();

    const head = document.createElement("div");
    head.className = "agent-msg-head";
    head.append(`智能体 · ${intentName(data.intent)}`);
    if (data.mode === "workflow+llm") head.append(" · 模型改写");
    const env = envMeta(data.execution_env, data.runtime);
    const pill = document.createElement("span");
    pill.className = `agent-env ${env.cls}`;
    pill.textContent = env.label;
    head.append(" · ", pill);
    head.append(` · ${elapsed.toFixed(1)}s`);
    article.prepend(head);

    renderEnvBanner(article, data);

    let card = thinkingCard || null;
    if (!card && Array.isArray(data.thinking_steps) && data.thinking_steps.length) {
      card = window.AgentThinking
        ? window.AgentThinking.staticCard(null, data.thinking_steps, {
            gate: data.blackboard && data.blackboard.decision_gate,
            elapsed_ms: data.timings && data.timings.total_latency_ms,
          })
        : null;
    }
    if (card && card.root) {
      const banners = article.querySelectorAll(".agent-banner");
      if (banners.length) banners[banners.length - 1].after(card.root);
      else article.appendChild(card.root);
    }

    const body = document.createElement("div");
    body.className = "agent-answer";
    body.textContent = data.answer_display || GL.humanize(data.answer || "（没有回答）");
    article.appendChild(body);

    renderAnalyticsStrip(article, data.panel && data.panel.analytics);

    let techHost = null;
    if (card && card.techBox) {
      techHost = card.techBox();
    } else {
      const tech = document.createElement("details");
      tech.className = "agent-tools agent-tech-audit";
      const summary = document.createElement("summary");
      summary.textContent = "技术审计详情（默认关闭）";
      tech.appendChild(summary);
      article.appendChild(tech);
      techHost = tech;
    }
    renderHandoffs(techHost, data.agent_handoffs, data.reflection);
    renderBlackboard(techHost, data.blackboard);
    renderTrace(techHost, data.tool_trace);
    renderProvenance(techHost, data);

    renderCitations(article, data.citations);
    renderEventCase(article, data);
    renderWarnings(article, data.uncertainty);
    renderDisclaimer(article, data);
    renderActions(article, data.suggested_actions);

    if (card && card.finish) card.finish(data);
    if (!existingArticle) $("agent-messages").appendChild(article);
    if (window.SiteEntityLink) {
      window.SiteEntityLink.prime(data.entities || []);
      window.SiteEntityLink.enhance(article);
    }
    renderPanel(data.panel || {}, data);
    $("agent-messages").scrollTop = $("agent-messages").scrollHeight;
    return article;
  }

  function renderAnalyticsStrip(article, analytics) {
    if (!analytics || typeof analytics !== "object") return;
    const strip = document.createElement("div");
    strip.className = "agent-analytics-strip";
    const cells = [
      ["分析范围", analytics.region || "全域"],
      ["激活预警线索", `${analytics.events_total ?? 0} 条`],
      ["可见案件", `${analytics.cases_total ?? 0} 个`],
      ["已测预警面积", `${analytics.area_known_ha ?? 0} ha`],
    ];
    for (const [k, v] of cells) {
      const cell = document.createElement("div");
      cell.className = "agent-analytics-cell";
      const s = document.createElement("span");
      s.textContent = k;
      const b = document.createElement("b");
      b.textContent = v;
      cell.append(s, b);
      strip.appendChild(cell);
    }
    article.appendChild(strip);
  }

  function intentName(intent) {
    return {
      analytics: "全域数据分析",
      search: "地区与线索检索",
      discovery: "线索发现",
      compliance: "合规研判",
      dispatch: "核查调度",
      evidence: "证据审核",
      overview: "平台总览",
      multisource: "多源监测",
      review_plan: "班次补查规划",
      safety: "安全拒答",
      knowledge: "知识库报告",
      tool: "工具直调",
    }[intent] || intent || "工作流";
  }

  async function send(rawText) {
    if (state.busy) return;
    const input = $("agent-input");
    const text = String(rawText || input.value || "").trim();
    if (!text) return;
    state.busy = true;
    input.value = "";
    addMessage("user", text);
    const pending = addPending();
    const pendingBody = pending.querySelector(".agent-answer");
    if (pendingBody) pendingBody.textContent = "";
    let card = null;
    if (window.AgentThinking && window.AgentThinking.Card) {
      card = new window.AgentThinking.Card(null, { title: "正在思考" });
      if (pendingBody) pending.insertBefore(card.root, pendingBody);
      else pending.appendChild(card.root);
    }
    setStatus("正在思考 · 意图识别");
    $("agent-send").disabled = true;
    const started = performance.now();
    try {
      const controller = new AbortController();
      const timer = window.setTimeout(() => controller.abort(), 50000);
      let data;
      try {
        const cfDrop = Boolean($("agent-cf-drop") && $("agent-cf-drop").checked);
        const cfConflict = Boolean($("agent-cf-conflict") && $("agent-cf-conflict").checked);
        const payload = {
          message: text,
          session_id: state.sessionId,
          case_id: ($("agent-case-id").value || "").trim() || null,
          event_id: ($("agent-event-id").value || "").trim() || null,
          runtime_mode: state.runtimeMode,
        };
        if (cfDrop || cfConflict) {
          payload.counterfactual = { drop_evidence: cfDrop, window_conflict: cfConflict };
        }
        if (window.AgentThinking && window.AgentThinking.stream) {
          data = await window.AgentThinking.stream(payload, (eventType, eventPayload) => {
            if (card) card.handle(eventType, eventPayload);
            if (eventType === "stage_start" && eventPayload && eventPayload.stage_label) {
              setStatus("正在思考 · " + eventPayload.stage_label);
            } else if (eventType === "gate" && eventPayload && eventPayload.gate_label) {
              setStatus("已完成研判 · " + eventPayload.gate_label);
            }
          }, { signal: controller.signal });
        } else {
          data = await api("/api/agent/chat", {
            method: "POST",
            signal: controller.signal,
            body: JSON.stringify(payload),
          });
        }
      } finally {
        window.clearTimeout(timer);
      }
      if (!data) throw new Error("空响应");
      state.sessionId = data.session_id || state.sessionId;
      const elapsed = (performance.now() - started) / 1000;
      renderResponse(data, elapsed, pending, card);
      loadSessions();
      setStatus(`完成 · ${elapsed.toFixed(1)}s`);
    } catch (err) {
      if (card) card.handle("error", { message: err.name === "AbortError" ? "请求超时" : err.message });
      const body = pending.querySelector(".agent-answer");
      if (body) {
        body.textContent = err.name === "AbortError"
          ? "请求超时：智能体没有在 50 秒内返回。请缩小问题范围或稍后重试。"
          : `本次没有完成：${err.message}`;
      }
      pending.classList.add("pending");
      setStatus("失败");
      toast(err.message || "请求失败", true);
    } finally {
      state.busy = false;
      $("agent-send").disabled = false;
      input.focus();
    }
  }

  function switchTab(name) {
    state.activeTab = name;
    for (const tab of document.querySelectorAll(".agent-tab")) {
      tab.classList.toggle("active", tab.dataset.tab === name);
    }
    for (const panel of document.querySelectorAll(".agent-panel")) {
      panel.classList.toggle("active", panel.id === `agent-panel-${name}`);
    }
    if (name === "map" && state.map) {
      window.setTimeout(() => state.map.invalidateSize(), 60);
    }
  }

  // 悬停实体时联动右栏：事件回地图定位，案件切案件卡，法条切法条页。
  window.AgentPanelLink = function (entity) {
    if (!entity || !entity.type) return;
    if (entity.type === "case") { switchTab("case"); return; }
    if (entity.type === "legal" || entity.type === "term") { switchTab("legal"); return; }
    if (entity.type === "event" || entity.type === "layer" || entity.type === "site") switchTab("map");
    if (entity.type !== "event" || !entity.id || state.hoverEventId === entity.id) return;
    state.hoverEventId = entity.id;
    api(`/api/yantai/events/${encodeURIComponent(entity.id)}`, {}, true).then((event) => {
      const center = event && event.center_lonlat;
      if (!center || center.length < 2) return;
      updateMap({
        markers: [{
          id: event.id,
          title: event.title,
          status: event.disposition_status || event.lifecycle || "",
          lon: center[0],
          lat: center[1],
        }],
      });
    }).catch(() => { /* 预览联动失败不影响主流程 */ });
  };

  function renderPanel(panel, response) {
    if (panel.map) updateMap(panel.map);
    if (panel.legal) renderLegal(panel.legal);
    if (panel.case) renderCase(panel.case);
    if (panel.evidence) renderEvidence(panel.evidence);
    if (panel.events) renderMapNote(panel.events, panel.map);
    if (Array.isArray(panel.legal) && panel.legal.length) switchTab("legal");
    else if (panel.evidence) switchTab("evidence");
    else if (panel.case) switchTab("case");
    else switchTab("map");
    if (response && response.intent === "evidence" && !panel.case) switchTab("evidence");
  }

  function initMap() {
    if (state.map) return true;
    if (!window.L) {
      $("agent-map-note").textContent = "地图组件没有加载；事件列表仍在文字回答和工具轨迹里。";
      return false;
    }
    state.map = window.L.map("agent-map", {
      zoomControl: true,
      attributionControl: false,
    }).setView([37.132, 120.222], 11);
    window.L.tileLayer("/api/tile/osm/{z}/{x}/{y}", {
      minZoom: 3,
      maxZoom: 18,
    }).addTo(state.map);
    state.markerLayer = window.L.layerGroup().addTo(state.map);
    state.arrivalLayer = window.L.layerGroup().addTo(state.map);
    return true;
  }

  function updateMap(panel) {
    if (!initMap()) return;
    state.markerLayer.clearLayers();
    state.arrivalLayer.clearLayers();
    const markers = Array.isArray(panel.markers) ? panel.markers : [];
    const bounds = [];
    for (const marker of markers) {
      if (!Number.isFinite(marker.lon) || !Number.isFinite(marker.lat)) continue;
      const status = String(marker.status || "");
      const color = status.includes("待排除") ? "#f59f00" : status.includes("待补资料") ? "#8a96a8" : "#206bc4";
      const circle = window.L.circleMarker([marker.lat, marker.lon], {
        radius: 8,
        color,
        weight: 2,
        fillColor: color,
        fillOpacity: 0.72,
      });
      const popup = document.createElement("div");
      const title = document.createElement("b");
      title.textContent = marker.title || marker.id || "事件";
      const line = document.createElement("div");
      line.textContent = `${marker.id || ""} · ${status || "状态未知"}`;
      popup.append(title, line);
      circle.bindPopup(popup);
      circle.addTo(state.markerLayer);
      bounds.push([marker.lat, marker.lon]);
    }
    const arrival = panel.arrival;
    if (arrival && arrival.polygon) {
      const layer = window.L.geoJSON(arrival.polygon, {
        style: { color: "#206bc4", weight: 2, fillColor: "#206bc4", fillOpacity: 0.08 },
      });
      layer.addTo(state.arrivalLayer);
    }
    if (bounds.length) {
      state.map.fitBounds(bounds, { padding: [30, 30], maxZoom: 14 });
    } else if (arrival && arrival.center && arrival.center.length >= 2) {
      state.map.setView([arrival.center[1], arrival.center[0]], 12);
    } else {
      state.map.setView([37.132, 120.222], 11);
    }
    let note = markers.length ? `已定位 ${markers.length} 个事件中心。` : "这次回答没有可定位的事件中心。";
    if (arrival) {
      note += `到达圈：${arrival.mode || "未知模式"}${arrival.degraded ? "，已降级" : ""}。`;
      if (arrival.radius_km) {
        note += ` 半径 ${arrival.radius_km.min ?? "—"}–${arrival.radius_km.max ?? "—"} km。`;
      }
    }
    note += " 观测缺口没有几何，不能定位。";
    $("agent-map-note").textContent = note;
    window.setTimeout(() => state.map.invalidateSize(), 80);
  }

  function renderMapNote(events, mapPanel) {
    if (!Array.isArray(events) || !events.length) return;
    const lines = events.map((event) => `${event.id}｜${event.title}｜${event.disposition_status || "状态未知"}`);
    if (!mapPanel || !(mapPanel.markers || []).length) {
      $("agent-map-note").textContent = lines.join("；");
    }
  }

  function emptyPanel(el, text) {
    el.textContent = "";
    const div = document.createElement("div");
    div.className = "agent-panel-empty";
    div.textContent = text;
    el.appendChild(div);
  }

  function renderCase(caseData) {
    const box = $("agent-case");
    if (!caseData || !caseData.id) {
      emptyPanel(box, "这次回答没有案件上下文。");
      return;
    }
    box.textContent = "";
    const card = document.createElement("div");
    card.className = "agent-card";
    const title = document.createElement("h3");
    title.textContent = caseData.title || caseData.case_no || caseData.id;
    card.appendChild(title);
    const dl = document.createElement("dl");
    dl.className = "agent-kv";
    const rows = [
      ["案件号", caseData.case_no || caseData.id],
      ["状态", caseData.status || "—"],
      ["优先级", caseData.priority || "—"],
      ["承办人", caseData.assignee_name || "未指派"],
      ["地点", caseData.location || "—"],
      ["创建时间", caseData.created_at || "—"],
      ["任务", `${(caseData.tasks || []).length} 个`],
      ["证据", `${(caseData.evidence || []).length} 份`],
      ["复核", caseData.verification ? caseData.verification.verdict : "未复核"],
    ];
    for (const [key, value] of rows) {
      const dt = document.createElement("dt");
      dt.textContent = key;
      const dd = document.createElement("dd");
      dd.textContent = String(value ?? "—");
      dl.append(dt, dd);
    }
    card.appendChild(dl);
    box.appendChild(card);
    if (caseData.verification) {
      const note = document.createElement("div");
      note.className = "agent-card";
      const h = document.createElement("h3");
      h.textContent = "复核结论";
      const p = document.createElement("p");
      p.textContent = `${caseData.verification.verdict} · ${caseData.verification.note || "无备注"} · ${caseData.verification.verified_by_name || "—"}`;
      note.append(h, p);
      box.appendChild(note);
    }
  }

  function renderLegal(items) {
    const box = $("agent-legal");
    if (!Array.isArray(items) || !items.length) {
      emptyPanel(box, "这次回答没有法条引用。");
      return;
    }
    box.textContent = "";
    const warning = document.createElement("div");
    warning.className = "agent-card";
    warning.style.borderColor = "rgba(245,159,0,.35)";
    const h = document.createElement("h3");
    h.textContent = "法条草稿（须法制复核）";
    const p = document.createElement("p");
    p.textContent = "以下是平台知识库的草稿摘要，不是正式法律意见；引用前必须核对官方文本并由法制部门复核。";
    warning.append(h, p);
    box.appendChild(warning);
    for (const item of items.slice(0, 8)) {
      const card = document.createElement("div");
      card.className = "agent-card";
      const title = document.createElement("h3");
      title.textContent = `${item.law || ""} ${item.article || ""}`;
      const heading = document.createElement("p");
      heading.textContent = item.heading || item.summary || "";
      const meta = document.createElement("div");
      meta.className = "agent-tag warn";
      meta.textContent = "草稿 · 需法制复核";
      card.append(title, heading, meta);
      if (item.match_reason) {
        const reason = document.createElement("p");
        reason.textContent = `匹配：${item.match_reason}`;
        card.appendChild(reason);
      }
      box.appendChild(card);
    }
  }

  function renderEvidence(chain) {
    const box = $("agent-evidence");
    if (!chain || typeof chain !== "object") {
      emptyPanel(box, "这次回答没有证据链结果。");
      return;
    }
    box.textContent = "";
    const card = document.createElement("div");
    card.className = "agent-card";
    const h = document.createElement("h3");
    h.textContent = "证据链校验";
    const p = document.createElement("p");
    const head = chain.chain && chain.chain.head ? String(chain.chain.head).slice(0, 16) + "…" : "—";
    p.textContent = `完整性${chain.valid ? "通过" : "未通过"} · ${chain.deep ? "逐文件深校" : "仅链头校验"} · 条数=${(chain.chain && chain.chain.count) || 0} · 链头=${head}`;
    card.append(h, p);
    box.appendChild(card);
    const items = Array.isArray(chain.items) ? chain.items : [];
    if (!items.length) {
      emptyPanel(box, "案件还没有证据文件。");
      return;
    }
    for (const item of items) {
      const row = document.createElement("div");
      row.className = "agent-card";
      const title = document.createElement("h3");
      title.textContent = item.filename || item.evidence_id || "证据";
      const status = document.createElement("span");
      status.className = `agent-tag ${item.file_ok === false ? "bad" : "ok"}`;
      status.textContent = item.file_ok === false ? "文件校验异常" : "文件校验通过";
      const p = document.createElement("p");
      p.textContent = item.file_error || `SHA-256 ${String(item.sha256 || "").slice(0, 16)}…`;
      row.append(title, status, p);
      box.appendChild(row);
    }
    const note = document.createElement("div");
    note.className = "agent-panel-note";
    note.textContent = "哈希链只证明登记后文件未改动，不证明拍摄时间/地点/内容真实，也不是法定电子签章。";
    box.appendChild(note);
  }

  function bind() {
    $("agent-new").addEventListener("click", () => {
      state.sessionId = null;
      $("agent-event-id").value = "";
      $("agent-case-id").value = "";
      $("agent-messages").textContent = "";
      addMessage("bot", "新会话（免编号全域模式）。直接问数据分析、找预警/案件或查特定地区，例如“分析当前全部预警和案件的统计分布”或“查一下横州郁江附近有哪些线索”。");
      setStatus(state.runtimeMode === "agentarts_primary" ? "就绪 · 华为云 AI" : "就绪 · 免费工作流");
    });
    const clearCtxBtn = $("agent-clear-ctx");
    if (clearCtxBtn) {
      clearCtxBtn.addEventListener("click", () => {
        $("agent-event-id").value = "";
        $("agent-case-id").value = "";
        setStatus("已清空聚焦 · 回到免编号全域查询");
        toast("已清空事件号与案件号，可直接全域提问");
      });
    }
    document.querySelectorAll("#agent-mode-switch [data-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        setRuntimeMode(btn.dataset.mode);
      });
    });
    const guideModal = $("agent-guide-modal");
    const openGuide = () => { if (guideModal) guideModal.hidden = false; };
    const closeGuide = () => { if (guideModal) guideModal.hidden = true; };
    if ($("agent-guide-btn")) $("agent-guide-btn").addEventListener("click", openGuide);
    if ($("agent-guide-btn-side")) $("agent-guide-btn-side").addEventListener("click", openGuide);
    if ($("agent-guide-close")) $("agent-guide-close").addEventListener("click", closeGuide);
    if (guideModal) {
      guideModal.addEventListener("click", (ev) => {
        if (ev.target === guideModal) closeGuide();
      });
      guideModal.querySelectorAll("[data-guide-prompt]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const prompt = btn.getAttribute("data-guide-prompt") || "";
          $("agent-event-id").value = "";
          $("agent-case-id").value = "";
          closeGuide();
          if (prompt) send(prompt);
        });
      });
    }
    $("agent-send").addEventListener("click", () => send());
    $("agent-input").addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        send();
      }
    });
    for (const tab of document.querySelectorAll(".agent-tab")) {
      tab.addEventListener("click", () => switchTab(tab.dataset.tab));
    }
    $("agent-case-id").addEventListener("change", () => setStatus("案件上下文已更新"));
    $("agent-event-id").addEventListener("change", () => setStatus("事件上下文已更新"));
    document.querySelectorAll("#agent-quick-tools [data-qtool]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const eid = $("agent-event-id").value.trim();
        const cid = $("agent-case-id").value.trim();
        const q = btn.dataset.qtool;
        if (q === "analytics") {
          $("agent-event-id").value = "";
          $("agent-case-id").value = "";
          send("分析当前全部预警和案件的统计分布");
        } else if (q === "search_pending") {
          $("agent-event-id").value = "";
          $("agent-case-id").value = "";
          send("找出所有待核查和高优先级的预警线索，并列出未归档案件");
        } else if (q === "assist") send(eid ? `请综合研判事件 ${eid} 的遥感变化与反证。` : "找出当前所有待核查和待排除的预警线索并说明反证情况。");
        else if (q === "legal") send(eid ? `事件 ${eid} 涉及哪些法条与取证清单？` : "非法采矿与河道采砂涉及哪些法条与取证清单？");
        else if (q === "review_plan") send(eid ? `围绕 ${eid} 按 1 景影像、30 分钟内业生成班次补查计划草案。` : "按 1 景影像、30 分钟内业生成烟台当前候选的班次补查计划草案。");
        else if (q === "arrival") send(eid ? `事件 ${eid} 30 分钟车行到达圈覆盖到哪里？` : "当前点 30 分钟能到哪？");
        else if (q === "evidence") send(cid ? `案件 ${cid} 证据链完整吗？逐条说明。` : "列出当前所有未归档的案件及状态。");
      });
    });
    const params = new URLSearchParams(window.location.search);
    const prefill = {
      event: (params.get("event_id") || "").trim(),
      caseId: (params.get("case_id") || "").trim(),
      region: (params.get("region") || "").trim(),
      prompt: (params.get("prompt") || "").trim(),
    };
    if (prefill.event) $("agent-event-id").value = prefill.event;
    if (prefill.caseId) $("agent-case-id").value = prefill.caseId;
    if (prefill.prompt) $("agent-input").value = prefill.prompt;
    state.prefill = prefill;
    if (prefill.event || prefill.caseId) {
      setStatus("已带入上下文" + (prefill.region ? " · " + prefill.region : ""));
    }
    renderPipeline([]);
    checkSession();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }
})();
