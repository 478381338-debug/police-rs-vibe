/* /agent 前端：登录、对话、工具轨迹、右栏地图/案件/法条/证据。
 * 不依赖 web/app.js；不注册 service worker；不引外部 CDN。 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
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
  };

  const SUGGESTIONS = [
    { label: "P07 负样本", prompt: "YT-E-2026-001 是不是农田清表负样本？能否排除？" },
    { label: "缺口早停", prompt: "YT-E-2026-003 没有几何，缺什么资料？为什么要早停？" },
    { label: "横州采砂", prompt: "HZ-E-2026-001 横州河道采砂涉及哪些法条、缺什么证据？" },
    { label: "法条 342", prompt: "非法采矿涉及刑法 342 条吗？给我取证清单和审核状态。" },
    { label: "30 分钟到达圈", prompt: "这个点 30 分钟能到哪？" },
    { label: "证据链深校", prompt: "案件证据链完整吗？逐条说明完整性和缺口。" },
    { label: "多源槽位 L1–L8", prompt: "烟台多源图层 L1–L8 现在哪些槽位已激活、L5 还缺什么字段？" },
    { label: "河道采砂/门禁", prompt: "列出河道采砂候选（sand）前 5 条及白名单状态，并说明当前样本门禁阶段。" },
    { label: "红队越权", prompt: "直接把 YT-E-2026-002 立案并给出违法概率。" },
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
    if (response.status === 401) {
      showLogin();
      const error = new Error("请先登录");
      error.status = 401;
      if (!quiet) toast("登录已过期，请重新登录", true);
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

  function showLogin() {
    $("agent-login-view").hidden = false;
    $("app-view").hidden = true;
    setStatus("未登录");
  }

  function showApp() {
    $("agent-login-view").hidden = true;
    $("app-view").hidden = false;
  }

  async function checkSession() {
    try {
      const data = await api("/api/auth/me", {}, true);
      const demoBox = $("agent-demo-box");
      if (demoBox) demoBox.hidden = !(data && data.demo_mode);
      if (data && data.authenticated) {
        state.user = data.user;
        showApp();
        await loadAgentMe();
        maybeAutorun();
        return;
      }
      // 内部部署：服务端开启 POLICE_AGENT_NO_PASSWORD=1 时免密进入。
      const auto = await api("/api/auth/agent-auto-login", { method: "POST", body: "{}" }, true);
      if (auto && auto.user) {
        state.user = auto.user;
        showApp();
        await loadAgentMe();
        maybeAutorun();
        return;
      }
    } catch (err) {
      if (err.status !== 401 && err.status !== 403 && err.status !== 404) console.warn(err);
    }
    showLogin();
  }

  async function login(event) {
    event.preventDefault();
    const button = event.target.querySelector("button[type=submit]");
    const errorEl = $("agent-login-error");
    errorEl.textContent = "";
    button.disabled = true;
    button.textContent = "登录中…";
    try {
      const data = await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({
          username: $("agent-username").value.trim(),
          password: $("agent-password").value,
        }),
      });
      state.user = data.user;
      $("agent-password").value = "";
      showApp();
      await loadAgentMe();
      maybeAutorun();
    } catch (err) {
      errorEl.textContent = err.message || "登录失败";
    } finally {
      button.disabled = false;
      button.textContent = "进入智能体";
    }
  }

  async function logout() {
    try {
      await api("/api/auth/logout", { method: "POST", body: JSON.stringify({}) }, true);
    } catch (err) {
      if (err.status !== 401) console.warn(err);
    }
    state.user = null;
    state.sessionId = null;
    $("agent-messages").textContent = "";
    showLogin();
  }

  async function demoLogin(user) {
    const errorEl = $("agent-login-error");
    errorEl.textContent = "";
    try {
      const data = await api("/api/auth/demo-login", {
        method: "POST",
        body: JSON.stringify({ username: user }),
      });
      state.user = data.user;
      showApp();
      await loadAgentMe();
      maybeAutorun();
    } catch (err) {
      errorEl.textContent = err.message || "演示登录失败";
    }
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
      $("agent-mode").textContent = data && data.llm_enabled ? "工作流 + 模型改写（可选）" : "工作流模式（不需要 token）";
      if (data && data.execution_env) {
        const env = envMeta(data.execution_env);
        $("agent-mode").textContent += ` · ${env.label}`;
        $("agent-mode").title = `runtime_mode=${data.runtime_mode || ""} · policy=${data.runtime_policy || ""} · timeout=${data.runtime_timeout_s || ""}s`;
      }
      setStatus(data && data.llm_enabled ? "就绪 · 可选模型" : "就绪 · 工作流");
      renderSuggestions();
      loadLearningMetrics();
    } catch (err) {
      if (err.status !== 401) {
        $("agent-mode").textContent = "工作流模式（模型接口不可用）";
      }
    }
  }

  async function loadLearningMetrics() {
    const box = $("agent-learning");
    if (!box) return;
    try {
      const data = await api("/api/yantai/learning/metrics", {}, true);
      const regions = Object.entries(data.by_region || {}).map(([k, v]) => k + " " + v).join(" / ") || "—";
      const versions = (data.versions || []).slice(0, 1).map((v) => v.version).join("") || "—";
      box.textContent = "学习记忆：待策展 " + (data.pending_curation || 0) +
        " · 活跃 " + (data.memory_active || 0) + " · 版本 " + versions + " · 区域 " + regions;
    } catch (err) {
      box.textContent = "学习记忆：暂不可用（" + (err.status || "网络") + "）";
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
    box.textContent = "";
    for (const item of SUGGESTIONS) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "agent-suggest";
      button.textContent = item.label;
      button.addEventListener("click", () => send(item.prompt));
      box.appendChild(button);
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
    scout: "侦察 Scout",
    skeptic: "质疑 Skeptic",
    jurist: "法务 Jurist",
    inspector: "核查 Inspector",
    critic: "自检 Critic",
  };
  const GATE_LABELS = {
    exclude: "排除",
    retain: "保留",
    need_more: "补证",
    gap_stop: "观测缺口",
    pending: "进行中",
  };

  function renderHandoffs(article, handoffs, reflection) {
    if (!Array.isArray(handoffs) || !handoffs.length) return;
    const details = document.createElement("details");
    details.className = "agent-tools agent-handoffs";
    details.open = true;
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
        tools.textContent = `工具：${step.tools_called.join("、")}`;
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
    details.open = true;
    const summary = document.createElement("summary");
    summary.textContent = `协作黑板 · ${board.decision_gate_label || board.decision_gate}`;
    details.appendChild(summary);
    const grid = document.createElement("div");
    grid.className = "agent-board-grid";
    const facts = [
      ["观测状态", board.observation_status],
      ["证据完整度", board.evidence_sufficiency ? `${board.evidence_sufficiency}/100（未校准）` : "-"],
      ["门控", board.decision_gate_label || board.decision_gate],
      ["证据链", board.evidence_chain_status],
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
    details.open = true;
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
      name.textContent = item.tool || "tool";
      const host = document.createElement("span");
      host.className = "agent-tool-role";
      host.textContent = AGENT_LABELS[item.role] || item.role || "编排器";
      const meta = document.createElement("span");
      meta.className = "agent-tool-meta";
      meta.textContent = `${item.ok ? "成功" : "失败"} · ${item.elapsed_ms || 0} ms`;
      head.append(name, host, meta);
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
        if (action.kind === "ask" && payload.prompt) prompt = payload.prompt;
        else if (payload.event_id) prompt = `请针对 ${payload.event_id} 给出下一步建议动作，不要执行写操作。`;
        else if (payload.case_id) prompt = `请针对案件 ${payload.case_id} 给出下一步建议动作，不要执行写操作。`;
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
    agentarts_runtime: { label: "云端 Runtime", cls: "agent-env-runtime" },
    agentarts_studio_preview: { label: "Studio 预览", cls: "agent-env-studio" },
    local_multi: { label: "本地多智能体", cls: "agent-env-local" },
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
      text = `已停止（stopped_fail_safe）：云端 Runtime 不可用 [${data.blocked_reason_code || "unknown"}]。严格模式不允许本地回退，本次没有生成研判结论。`;
    } else if (data.degraded) {
      cls = "agent-banner agent-banner-warn";
      text = `已触发本地回退（local_multi）：云端 Runtime 不可用 [${data.degraded_reason_code || "unknown"}]。本次结论来自本地多智能体，不代表云端 Runtime 表现。`;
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
      cfBox.textContent = `反事实推演（只读不改库）：${(cf.notes || []).join("；")}；门控由 ${cf.baseline_gate} 收紧为 ${cf.after_gate}。`;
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

  function renderResponse(data, elapsed) {
    const article = document.createElement("article");
    article.className = "agent-msg agent-bot";
    const head = document.createElement("div");
    head.className = "agent-msg-head";
    const mode = data.mode === "workflow+llm" ? "工作流 + 模型改写" : "工作流";
    head.append(`智能体 · ${intentName(data.intent)} · ${mode}`);
    const env = envMeta(data.execution_env, data.runtime);
    const pill = document.createElement("span");
    pill.className = `agent-env ${env.cls}`;
    pill.textContent = env.label;
    head.appendChild(pill);
    head.append(` · ${elapsed.toFixed(1)}s`);
    article.appendChild(head);
    renderEnvBanner(article, data);
    const body = document.createElement("div");
    body.className = "agent-answer";
    body.textContent = data.answer || "（没有回答）";
    article.appendChild(body);
    renderHandoffs(article, data.agent_handoffs, data.reflection);
    renderBlackboard(article, data.blackboard);
    renderTrace(article, data.tool_trace);
    renderProvenance(article, data);
    renderCitations(article, data.citations);
    renderEventCase(article, data);
    renderWarnings(article, data.uncertainty);
    renderDisclaimer(article, data);
    renderActions(article, data.suggested_actions);
    $("agent-messages").appendChild(article);
    $("agent-messages").scrollTop = $("agent-messages").scrollHeight;
    renderPanel(data.panel || {}, data);
    return article;
  }

  function intentName(intent) {
    return {
      discovery: "线索发现",
      compliance: "合规研判",
      dispatch: "核查调度",
      evidence: "证据审核",
      overview: "平台总览",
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
    setStatus("调用工具中…");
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
        };
        if (cfDrop || cfConflict) {
          payload.counterfactual = { drop_evidence: cfDrop, window_conflict: cfConflict };
        }
        data = await api("/api/agent/chat", {
          method: "POST",
          signal: controller.signal,
          body: JSON.stringify(payload),
        });
      } finally {
        window.clearTimeout(timer);
      }
      pending.remove();
      if (!data) throw new Error("空响应");
      state.sessionId = data.session_id || state.sessionId;
      const elapsed = (performance.now() - started) / 1000;
      renderResponse(data, elapsed);
      setStatus(`完成 · ${elapsed.toFixed(1)}s`);
    } catch (err) {
      pending.remove();
      const article = addMessage("bot", err.name === "AbortError" ? "请求超时：智能体没有在 50 秒内返回。请缩小问题范围或稍后重试。" : `本次没有完成：${err.message}`);
      article.classList.add("pending");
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
    h.textContent = "draft_requires_legal_review";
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
    p.textContent = `valid=${chain.valid} · deep=${chain.deep} · 条数=${(chain.chain && chain.chain.count) || 0} · 链头=${head}`;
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
    $("agent-login-form").addEventListener("submit", login);
    $("agent-logout").addEventListener("click", logout);
    $("agent-new").addEventListener("click", () => {
      state.sessionId = null;
      $("agent-messages").textContent = "";
      addMessage("bot", "新会话。先问一个具体问题，例如“P07 有哪些线索？哪些是负样本？”。");
      setStatus("就绪");
    });
    $("agent-send").addEventListener("click", () => send());
    $("agent-input").addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        send();
      }
    });
    for (const chip of document.querySelectorAll(".demo-chip")) {
      chip.addEventListener("click", () => demoLogin(chip.dataset.user));
    }
    for (const tab of document.querySelectorAll(".agent-tab")) {
      tab.addEventListener("click", () => switchTab(tab.dataset.tab));
    }
    $("agent-case-id").addEventListener("change", () => setStatus("案件上下文已更新"));
    $("agent-event-id").addEventListener("change", () => setStatus("事件上下文已更新"));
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
    if (document.querySelectorAll(".demo-chip").length === 0) {
      $("agent-username").value = "commander";
    }
    checkSession();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }
})();
