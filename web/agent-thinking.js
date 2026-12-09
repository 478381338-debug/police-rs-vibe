/* 智能体思考过程组件：流式时间轴、7 阶段流水线、折叠汇总与技术审计。
 * 三端共用：/agent 全屏、右上角智能协办抽屉、烟台遥感判读助手。 */
(function () {
  "use strict";

  var STAGES = [
    ["intent", "意图识别"],
    ["scout", "遥感侦察"],
    ["multisource", "多源核验"],
    ["skeptic", "反证排误"],
    ["jurist", "法制研判"],
    ["inspector", "核查规划"],
    ["critic", "合规自检"]
  ];

  var STATUS_TEXT = {
    running: "进行中",
    done: "已完成",
    skipped: "已跳过",
    blocked: "已拦截",
    fallback: "已回退"
  };

  function humanize(text) {
    return window.SiteGlossary ? window.SiteGlossary.humanize(text) : String(text == null ? "" : text);
  }

  function fmtSeconds(ms) {
    return (Math.max(0, Number(ms) || 0) / 1000).toFixed(1) + "s";
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function Card(host, options) {
    this.host = host;
    this.options = options || {};
    this.steps = [];
    this.byId = {};
    this.currentStage = "";
    this.gate = "";
    this.gateLabel = "";
    this.startedAt = performance.now();
    this.finished = false;
    this.timer = null;
    this.build();
  }

  Card.prototype.build = function () {
    var root = el("section", "agent-thinking is-open");
    root.setAttribute("aria-label", "智能体思考过程");

    var head = el("div", "at-head");
    head.setAttribute("role", "button");
    head.setAttribute("tabindex", "0");
    this.pulse = el("span", "at-pulse");
    this.title = el("b", "at-title", this.options.title || "正在思考");
    this.meta = el("span", "at-meta", "准备中 · 0.0s");
    this.gateEl = el("span", "at-gate");
    this.toggle = el("span", "at-toggle", "收起");
    head.append(this.pulse, this.title, this.meta, this.gateEl, this.toggle);

    var pipeline = el("div", "at-pipeline");
    this.stageEls = {};
    STAGES.forEach(function (pair, index) {
      var node = el("span", "at-stage");
      node.setAttribute("data-stage", pair[0]);
      node.appendChild(el("i", "", String(index + 1)));
      node.appendChild(el("b", "", pair[1]));
      pipeline.appendChild(node);
      this.stageEls[pair[0]] = node;
    }, this);

    var body = el("div", "at-body");
    this.stepList = el("div", "at-steps");
    this.footer = el("div", "at-footer");
    body.append(this.stepList, this.footer);
    this.body = body;

    root.append(head, pipeline, body);
    var self = this;
    function toggle() {
      if (self.finished) {
        root.classList.toggle("is-open");
        self.toggle.textContent = root.classList.contains("is-open") ? "收起" : "展开";
      }
    }
    head.addEventListener("click", toggle);
    head.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); toggle(); }
    });
    this.root = root;
    if (this.host) this.host.appendChild(root);
    this.startTimer();
  };

  Card.prototype.startTimer = function () {
    var self = this;
    if (this.timer || this.finished) return;
    this.timer = setInterval(function () {
      if (self.finished) return;
      var stageLabel = "";
      STAGES.forEach(function (pair) { if (pair[0] === self.currentStage) stageLabel = pair[1]; });
      self.meta.textContent = (stageLabel ? stageLabel + " · " : "") + fmtSeconds(performance.now() - self.startedAt);
    }, 120);
  };

  Card.prototype.stopTimer = function () {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
  };

  Card.prototype.setStage = function (stage, status) {
    var node = this.stageEls[stage];
    if (!node) return;
    node.classList.remove("is-running", "is-done", "is-skipped", "is-blocked", "is-fallback");
    node.classList.add("is-" + (status || "running"));
    var icon = node.querySelector("i");
    if (icon) icon.textContent = status === "done" ? "✓" : status === "skipped" ? "–" : status === "blocked" ? "!" : status === "fallback" ? "↩" : String(STAGES.findIndex(function (p) { return p[0] === stage; }) + 1);
  };

  Card.prototype.upsertStep = function (step) {
    if (!step || !step.stage) return;
    var id = step.step_id || step.stage;
    var row = this.byId[id];
    if (!row) {
      row = el("div", "at-step");
      row.setAttribute("data-step-id", id);
      var head = el("div", "at-step-head");
      var dot = el("span", "at-step-dot");
      var stage = el("span", "at-step-stage", step.stage_label || step.stage);
      var title = el("b", "at-step-title", humanize(step.title || ""));
      var elapsed = el("span", "at-step-time", "");
      head.append(dot, stage, title, elapsed);
      var thought = el("p", "at-step-thought");
      var finding = el("p", "at-step-finding");
      var decision = el("p", "at-step-decision");
      var tools = el("div", "at-step-tools");
      row.append(head, thought, finding, decision, tools);
      this.stepList.appendChild(row);
      this.byId[id] = { row: row, dot: dot, title: title, elapsed: elapsed, thought: thought, finding: finding, decision: decision, tools: tools };
    }
    var refs = this.byId[id];
    var status = step.status || "running";
    refs.row.classList.remove("is-running", "is-done", "is-skipped", "is-blocked", "is-fallback");
    refs.row.classList.add("is-" + status);
    refs.row.setAttribute("data-status", status);
    refs.dot.textContent = status === "done" ? "✓" : status === "skipped" ? "–" : status === "blocked" ? "!" : status === "fallback" ? "↩" : "·";
    refs.title.textContent = humanize(step.title || "");
    refs.elapsed.textContent = STATUS_TEXT[status] + (step.elapsed_ms ? " · " + step.elapsed_ms + "ms" : "");
    refs.thought.textContent = humanize(step.thought || "");
    refs.thought.hidden = !step.thought;
    refs.finding.textContent = humanize(step.finding || "");
    refs.finding.hidden = !step.finding;
    refs.decision.textContent = step.decision ? "→ " + humanize(step.decision) : "";
    refs.decision.hidden = !step.decision;
    refs.tools.textContent = (step.tools || []).length ? "工具：" + step.tools.map(humanize).join(" · ") : "";
    refs.tools.hidden = !(step.tools || []).length;
    this.setStage(step.stage, status === "running" ? "running" : status);
    this.steps = this.steps.filter(function (item) { return (item.step_id || item.stage) !== id; });
    this.steps.push(step);
  };

  Card.prototype.handle = function (eventType, payload) {
    payload = payload || {};
    if (eventType === "stage_start") {
      this.currentStage = payload.stage || "";
      this.title.textContent = this.options.title || "正在思考";
      this.setStage(payload.stage, "running");
      if (payload.stage === "intent") {
        this.meta.textContent = "意图识别 · " + fmtSeconds(performance.now() - this.startedAt);
      }
      return;
    }
    if (eventType === "thought" && payload.step) {
      this.currentStage = payload.step.stage || this.currentStage;
      this.upsertStep(payload.step);
      return;
    }
    if (eventType === "gate") {
      this.gate = payload.gate || "";
      this.gateLabel = payload.gate_label || "";
      this.gateEl.textContent = this.gateLabel ? "门控：" + humanize(this.gateLabel) : "";
      return;
    }
    if (eventType === "reflection") {
      this.addFooter(payload);
      return;
    }
    if (eventType === "error") {
      this.addFooter({ error: payload.message || payload.code || "执行失败" });
    }
  };

  Card.prototype.addFooter = function (payload) {
    if (!this.footer) return;
    if (payload.error) {
      var err = el("div", "at-note is-blocked", "执行提示：" + humanize(payload.error));
      this.footer.appendChild(err);
      return;
    }
    if (payload.issues && payload.issues.length) {
      this.footer.appendChild(el("div", "at-note is-blocked",
        "自检已处理：" + payload.issues.map(humanize).join("；")));
    } else {
      this.footer.appendChild(el("div", "at-note is-done",
        "合规自检通过" + (payload.repaired ? "（已撤回越权表述）" : "")));
    }
  };

  Card.prototype.techBox = function () {
    if (this.techDetails) return this.techDetails;
    var details = el("details", "at-tech");
    var summary = el("summary", "", "技术审计详情（默认关闭）");
    var pre = el("pre", "at-tech-body");
    details.append(summary, pre);
    this.techPre = pre;
    this.techDetails = details;
    this.body.appendChild(details);
    return details;
  };

  Card.prototype.setTech = function (data) {
    var details = this.techBox();
    var snapshot = {
      execution_env: data.execution_env,
      runtime: data.runtime,
      runtime_mode: data.runtime_mode,
      agent_run_id: data.agent_run_id,
      run_id: data.provenance && data.provenance.run_id,
      source_version: data.provenance && data.provenance.source_version,
      tool_trace: (data.tool_trace || []).map(function (item) {
        return { tool: item.tool, role: item.role, ok: item.ok, elapsed_ms: item.elapsed_ms, summary: item.summary };
      }),
      entities: (data.entities || []).map(function (item) { return item.tech || { type: item.type, id: item.id }; })
    };
    this.techPre.textContent = JSON.stringify(snapshot, null, 2);
    details.hidden = false;
    return details;
  };

  Card.prototype.finish = function (data) {
    data = data || {};
    this.finished = true;
    this.stopTimer();
    if (data.thinking_steps && data.thinking_steps.length) {
      var seen = {};
      var self = this;
      this.stepList.textContent = "";
      this.byId = {};
      this.steps = [];
      data.thinking_steps.forEach(function (step) { self.upsertStep(step); seen[step.stage] = step.status; });
    }
    var elapsedMs = (data.timings && data.timings.total_latency_ms) || (performance.now() - this.startedAt);
    var count = this.steps.length || (data.thinking_steps || []).length;
    var gateLabel = this.gateLabel || (window.SiteGlossary ? window.SiteGlossary.gate(data.blackboard && data.blackboard.decision_gate) : "");
    this.title.textContent = "已完成思考";
    this.meta.textContent = "共 " + count + " 步 · 用时 " + fmtSeconds(elapsedMs);
    this.gateEl.textContent = gateLabel ? "门控：" + gateLabel : "";
    this.root.classList.remove("is-open");
    this.toggle.textContent = "展开";
    if (data.thinking_steps && data.thinking_steps.length) {
      var self2 = this;
      data.thinking_steps.forEach(function (step) { self2.setStage(step.stage, step.status); });
    }
    this.setTech(data);
  };

  Card.prototype.destroy = function () {
    this.stopTimer();
    if (this.root && this.root.parentNode) this.root.parentNode.removeChild(this.root);
  };

  function staticCard(host, steps, options) {
    options = options || {};
    var card = new Card(host, { title: "思考过程" });
    (steps || []).forEach(function (step) { card.upsertStep(step); });
    card.finished = true;
    card.stopTimer();
    card.title.textContent = "已完成思考";
    card.meta.textContent = "共 " + (steps || []).length + " 步" +
      (options.elapsed_ms ? " · 用时 " + fmtSeconds(options.elapsed_ms) : "");
    var gateLabel = options.gate_label || (window.SiteGlossary ? window.SiteGlossary.gate(options.gate) : "");
    card.gateEl.textContent = gateLabel ? "门控：" + gateLabel : "";
    card.root.classList.remove("is-open");
    card.toggle.textContent = "展开";
    return card;
  }

  // ---------------------------------------------------------------- SSE 流

  function readSSE(response, onEvent) {
    var reader = response.body.getReader();
    var decoder = new TextDecoder("utf-8");
    var buffer = "";
    var eventName = "message";
    var dataLines = [];
    var finalData = null;

    function dispatch() {
      if (!dataLines.length) {
        eventName = "message";
        return;
      }
      var raw = dataLines.join("\n");
      dataLines = [];
      var payload = {};
      try { payload = JSON.parse(raw); } catch (_) { payload = { raw: raw }; }
      var name = eventName;
      eventName = "message";
      if (name === "final") finalData = payload;
      try { onEvent(name, payload); } catch (_) { /* 单个事件渲染失败不阻断流 */ }
    }

    function processLine(line) {
      if (line === "") { dispatch(); return; }
      if (line.charAt(0) === ":") return;
      if (line.indexOf("event:") === 0) { eventName = line.slice(6).trim(); return; }
      if (line.indexOf("data:") === 0) { dataLines.push(line.slice(5).trim()); }
    }

    function pump() {
      return reader.read().then(function (result) {
        if (result.done) {
          buffer += decoder.decode();
          if (buffer) {
            buffer.split(/\r?\n/).forEach(processLine);
            buffer = "";
          }
          dispatch();
          return finalData;
        }
        buffer += decoder.decode(result.value, { stream: true });
        var lines = buffer.split(/\r?\n/);
        buffer = lines.pop();
        lines.forEach(processLine);
        return pump();
      });
    }
    return pump();
  }

  function stream(payload, onEvent, options) {
    options = options || {};
    var body = JSON.stringify(payload);
    var streamStarted = false;
    return fetch("/api/agent/chat/stream", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: body,
      signal: options.signal
    }).then(function (response) {
      if (!response.ok || !response.body) {
        var error = new Error("流式接口不可用（HTTP " + response.status + "）");
        error.status = response.status;
        throw error;
      }
      return readSSE(response, function (name, data) {
        streamStarted = true;
        if (onEvent) onEvent(name, data);
      }).then(function (finalData) {
        if (!finalData) throw new Error("流式响应缺少最终结果");
        return finalData;
      });
    }).catch(function (err) {
      if (streamStarted || options.noFallback ||
          (err && err.status && err.status >= 400 && err.status < 500)) throw err;
      // 兼容代理不支持 SSE：退回同步接口，思考过程仍可整体展示。
      return fetch("/api/agent/chat", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: body
      }).then(function (response) {
        if (!response.ok) throw new Error("请求失败（HTTP " + response.status + "）");
        return response.json();
      }).then(function (data) {
        if (onEvent) onEvent("final", data);
        return data;
      });
    });
  }

  window.AgentThinking = {
    Card: Card,
    staticCard: staticCard,
    stream: stream,
    STAGES: STAGES,
    STATUS_TEXT: STATUS_TEXT
  };
})();