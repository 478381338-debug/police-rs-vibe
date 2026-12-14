/* 全局「智能协办」抽屉：自动带入当前事件/案件，可视化 6 角色协同流水线与多工具直达结果。 */
(function () {
  "use strict";

  var ROLES = [
    { key: "scout", name: "遥感侦察", tools: ["get_yantai_event", "list_yantai_events", "get_yantai_overview", "get_case"] },
    { key: "multisource", name: "多源核验", tools: ["get_multisource_evidence", "evidence_family_sources", "get_yantai_region", "get_layer_slot_status"] },
    { key: "skeptic", name: "反证排误", tools: ["classify_disturbance", "score_evidence_sufficiency", "retrieve_similar_feedback_cases", "search_negative_cases"] },
    { key: "jurist", name: "法制研判", tools: ["search_legal", "get_legal_checklist"] },
    { key: "inspector", name: "核查规划", tools: ["plan_arrival_circle", "plan_drone_route", "yantai_route", "get_warning_event_timeline"] },
    { key: "critic", name: "合规复核", tools: ["get_evidence_chain", "get_warning_event_case_status"] }
  ];

  var GATES = {
    gap_stop: "先补有效观测",
    exclude: "核对反证后再排除",
    retain: "保留候选，交人工核查",
    need_more: "先补资料",
    unverified: "来源未核实",
    stopped: "本次已停止",
    pending: "进行中"
  };

  var ENVS = {
    agentarts_runtime: "华为云 AgentArts Runtime",
    agentarts_studio_preview: "AgentArts Studio 预览",
    local_multi: "本地多智能体",
    stopped_fail_safe: "严格模式停机"
  };

  var TOOL_LABELS = {
    get_yantai_event: "读取线索与影像状态",
    list_yantai_events: "检索线索列表",
    get_yantai_overview: "读取监测概况",
    get_case: "读取案件事实",
    get_multisource_evidence: "多源证据核验",
    evidence_family_sources: "证据来源族核对",
    get_yantai_region: "读取样区影像信息",
    get_layer_slot_status: "检查 L1–L8 数据槽位",
    classify_disturbance: "干扰排误诊断",
    score_evidence_sufficiency: "证据完备度评估",
    retrieve_similar_feedback_cases: "历史核实案例比对",
    search_negative_cases: "误报反证检索",
    search_legal: "适用法条检索",
    get_legal_checklist: "现场取证清单匹配",
    plan_arrival_circle: "30 分钟到达圈测算",
    plan_drone_route: "无人机核查航线规划",
    yantai_route: "按事件几何规划航线",
    get_warning_event_timeline: "事件时间线复核",
    get_evidence_chain: "证据链完整性深校",
    get_warning_event_case_status: "关联案件状态核对"
  };

  function toolLabel(name) {
    if (window.SiteGlossary && window.SiteGlossary.tool) return window.SiteGlossary.tool(name);
    return TOOL_LABELS[name] || "平台只读工具";
  }

  function copyText(text, button) {
    var done = function () {
      if (!button) return;
      button.textContent = "已复制";
      setTimeout(function () { button.textContent = "复制"; }, 1600);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(fallback);
    } else fallback();
    function fallback() {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); done(); } catch (_) { /* ignore */ }
      document.body.removeChild(ta);
    }
  }

  function downloadText(filename, text, mime) {
    var blob = new Blob([text], { type: mime || "text/plain;charset=utf-8" });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
  }

  var state = { open: false, eventId: "", caseId: "", brief: null, handoffs: [], toolHits: {}, runtimeMode: "local_multi", remoteConfigured: false };

  function $(id) { return document.getElementById(id); }
  function esc(v) {
    return String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function context() {
    var ctx = { event_id: "", case_id: "" };
    if (typeof window.SiteAssistContext === "function") {
      try { Object.assign(ctx, window.SiteAssistContext() || {}); } catch (_) { /* ignore */ }
    }
    var qs = new URLSearchParams(location.search);
    ctx.event_id = ctx.event_id || qs.get("event_id") || "";
    ctx.case_id = ctx.case_id || qs.get("case_id") || qs.get("case") || "";
    return ctx;
  }

  function shell() {
    if ($("sa-drawer")) return;
    var wrap = document.createElement("div");
    wrap.innerHTML =
      '<div class="sa-scrim" id="sa-scrim" hidden></div>' +
      '<aside class="sa-drawer" id="sa-drawer" hidden aria-label="智能协办">' +
      '<header class="sa-head"><div><h2>智能协办</h2><p>免输案件自由对话 · 6 智能体协同</p></div>' +
      '<button type="button" class="sa-close" id="sa-close" aria-label="关闭">×</button></header>' +
      '<div class="sa-body">' +
      '<div class="sa-chat-box">' +
      '<div class="sa-mode-row" role="group" aria-label="分析模式">' +
      '<button type="button" class="sa-mode-btn active" data-sa-mode="local_multi">工作流（免费）</button>' +
      '<button type="button" class="sa-mode-btn" data-sa-mode="agentarts_primary" id="sa-mode-cloud">华为云 AI（额度）</button>' +
      '</div>' +
      '<div class="sa-chat-row">' +
      '<input id="sa-chat-input" type="text" placeholder="免编号提问：分析全部数据 / 找待核查预警 / 查横州郁江…">' +
      '<button type="button" id="sa-chat-send">提问</button>' +
      '</div>' +
      '<p class="sa-chat-hint" id="sa-mode-hint">默认免费工作流（0 费用）；不用填编号也能查数据与地区。<a href="/agent">打开全屏与指南</a></p>' +
      '</div>' +
      '<div class="sa-ctx-row">' +
      '<label class="sa-field">事件号（选填）<input id="sa-event" placeholder="留空即全域查"></label>' +
      '<label class="sa-field">案件号（选填）<input id="sa-case" placeholder="留空即全域查"></label>' +
      '</div>' +
      '<div class="sa-actions">' +
      '<button type="button" data-act="assist" class="primary">全域分析 / 研判</button>' +
      '<button type="button" data-act="legal">法条与取证清单</button>' +
      '<button type="button" data-act="route">到达圈与核查路线</button>' +
      '<button type="button" data-act="evidence">证据链核验</button>' +
      '</div>' +
      '<section class="sa-revision" aria-label="资料更正追溯">' +
      '<h3>资料更正追溯</h3>' +
      '<p class="sa-rev-note">先填事件号并读取真实更正；未取得更正单时不显示“更正前/后”，空结果不得当作可沿用。</p>' +
      '<div class="sa-rev-row">' +
      '<label class="sa-field">更正记录<select id="sa-rev-change"><option value="">输入事件号后读取</option></select></label>' +
      '<button type="button" id="sa-rev-load">读取更正</button>' +
      '<select id="sa-rev-exec" aria-label="执行方式">' +
      '<option value="auto">自动</option><option value="cloud">云端</option>' +
      '<option value="local">本地</option></select>' +
      '<button type="button" id="sa-rev-run" class="primary">追溯影响</button>' +
      '</div>' +
      '<div class="sa-rev-result" id="sa-rev-result" role="status"></div>' +
      '</section>' +
      '<section class="sa-pipeline"><h3>协同流水线</h3><div id="sa-roles"></div></section>' +
      '<section class="sa-result" id="sa-result"><p class="sa-empty">可直接输入问题分析数据、找预警/案件或查地区，无需先填编号。</p></section>' +
      '<p class="sa-foot">写操作只在案件办理中由人工确认；本抽屉支持免编号自由检索与一键生成案件草稿，不自动立案或派单。</p>' +
      '</div></aside>';
    document.body.appendChild(wrap);
    $("sa-scrim").addEventListener("click", close);
    $("sa-close").addEventListener("click", close);
    Array.prototype.forEach.call(document.querySelectorAll(".sa-actions [data-act]"), function (btn) {
      btn.addEventListener("click", function () { act(btn.dataset.act); });
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-sa-mode]"), function (btn) {
      btn.addEventListener("click", function () {
        if (btn.disabled) return;
        setDrawerMode(btn.getAttribute("data-sa-mode"));
      });
    });
    $("sa-chat-send").addEventListener("click", function () { sendDrawerChat(); });
    $("sa-chat-input").addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); sendDrawerChat(); }
    });
    $("sa-event").addEventListener("input", function (e) {
      state.eventId = e.target.value.trim();
    });
    $("sa-case").addEventListener("input", function (e) {
      state.caseId = e.target.value.trim();
    });
    $("sa-rev-load").addEventListener("click", loadRevisionCandidates);
    $("sa-rev-run").addEventListener("click", runRevisionReview);
  }

  function revisionRegion(eventId) {
    return String(eventId || "").toUpperCase().startsWith("HZ") ? "hengzhou" : "yantai";
  }

  function revisionEventId() {
    return ($("sa-event").value || "").trim();
  }

  function loadRevisionCandidates() {
    var eventId = revisionEventId();
    var out = $("sa-rev-result");
    var select = $("sa-rev-change");
    if (!eventId) {
      out.innerHTML = '<p class="sa-warn">先填写事件号，再读取该事件的真实更正记录。</p>';
      return;
    }
    out.innerHTML = '<p>正在读取更正记录…</p>';
    var region = revisionRegion(eventId);
    api("/api/yantai/material-revisions?region=" + encodeURIComponent(region) +
        "&event_ids=" + encodeURIComponent(eventId))
      .then(function (data) {
        var items = (data && data.items) || [];
        if (data && data.material && data.material.connected === false) {
          select.innerHTML = '<option value="">未接入真实更正资料源</option>';
          out.innerHTML = '<p class="sa-warn">更正资料未接入：' +
            esc(data.material.reason || "真实更正资料源未配置。") +
            " 未取得更正单时不展示更正前后，也不把空结果当作可沿用。</p>";
          return;
        }
        if (!items.length) {
          select.innerHTML = '<option value="">没有可读取的更正记录</option>';
          out.innerHTML = "<p>当前范围没有可读取的更正记录；未取得真实更正单时不显示“更正前/后”。</p>";
          return;
        }
        select.innerHTML = items.map(function (item) {
          var counts = [];
          if (item.needs_review_count != null) counts.push("需复核 " + item.needs_review_count);
          if (item.unaffected_count != null) counts.push("未受影响 " + item.unaffected_count);
          if (item.missing_count != null) counts.push("待补 " + item.missing_count);
          return '<option value="' + esc(item.change_id) + '">' +
            esc(item.change_id) + " · " + esc(item.asset_alias || "") +
            " v" + esc(item.from_version) + " → v" + esc(item.to_version) +
            (counts.length ? " · " + esc(counts.join(" · ")) : "") + "</option>";
        }).join("");
        out.innerHTML = "<p>已读取 " + items.length + " 条更正；请选择后再点“追溯影响”。</p>";
      })
      .catch(function (err) {
        select.innerHTML = '<option value="">读取失败</option>';
        out.innerHTML = '<p class="sa-warn">更正记录读取失败：' + esc(err.message) + "</p>";
      });
  }

  function runRevisionReview() {
    var eventId = revisionEventId();
    var changeId = ($("sa-rev-change").value || "").trim();
    var out = $("sa-rev-result");
    if (!eventId || !changeId) {
      out.innerHTML = '<p class="sa-warn">先填事件号、读取更正，并选择一条更正记录。</p>';
      return;
    }
    var btn = $("sa-rev-run");
    if (btn.disabled) return;
    btn.disabled = true;
    out.innerHTML = "<p>正在签发范围并提交追溯；云端是否执行以回执为准。</p>";
    var region = revisionRegion(eventId);
    api("/api/agent/scope", { method: "POST", body: {
      region: region, event_ids: [eventId], ttl_s: 600 } })
      .then(function (issued) {
        return api("/api/agent/revision-review", { method: "POST", body: {
          message: "这次更正影响了哪些已经给出的建议，为什么？",
          scope_ref: issued.scope_ref, change_ref: changeId,
          session_id: "sa-" + eventId + "-" + changeId,
          execution: ($("sa-rev-exec") || {}).value || "auto" } });
      })
      .then(function (res) {
        var verification = res.verification || {};
        var items = (res.items || []).map(function (item) {
          return "<li><b>" + esc(item.event_id || "未提供") + "</b> · " +
            esc(item.assessment || "未标注") +
            (item.affected_cell_count == null ? "" : " · 受影响像元 " + esc(item.affected_cell_count)) +
            (item.fact_ids && item.fact_ids.length ? " · 事实 " + esc(item.fact_ids.join("、")) : "") +
            "</li>";
        }).join("");
        out.innerHTML =
          '<p class="sa-env">' +
          esc(res.path === "cloud" ? "云端追溯" : "本地参考实现") + " · " +
          esc(res.status || "未标注") +
          (res.path === "cloud"
            ? " · " + esc(verification.ok ? "工具回执与业务端计算一致"
              : "未通过核对：" + ((verification.violations || []).join("；") || "工具未执行"))
            : " · 不计入云端成功") + "</p>" +
          (res.answer ? "<p>" + esc(res.answer) + "</p>" : "") +
          (items ? "<ul>" + items + "</ul>" : "") +
          '<p class="sa-rev-note">业务批次 ' +
          esc((res.scope || {}).business_run_id || "—") + " · 执行 " +
          esc(res.execution_id || "未标注") + "</p>";
      })
      .catch(function (err) {
        out.innerHTML = '<p class="sa-warn">追溯未完成：' + esc(err.message) +
          "；未使用本地静默补答。</p>";
      })
      .then(function () { btn.disabled = false; });
  }

  function setDrawerMode(mode) {
    var next = mode === "agentarts_primary" && state.remoteConfigured ? "agentarts_primary" : "local_multi";
    state.runtimeMode = next;
    Array.prototype.forEach.call(document.querySelectorAll("[data-sa-mode]"), function (btn) {
      btn.classList.toggle("active", btn.getAttribute("data-sa-mode") === next);
    });
    var hint = $("sa-mode-hint");
    if (hint) {
      hint.innerHTML = (next === "agentarts_primary"
        ? "已切至华为云 AI（消耗额度，不可用时自动显式回退免费工作流）。"
        : "默认免费工作流（0 费用）；不用填编号也能查数据与地区。") +
        ' <a href="/agent">打开全屏与指南</a>';
    }
  }

  function syncDrawerCapabilities() {
    api("/api/agent/me").then(function (data) {
      state.remoteConfigured = Boolean(data && data.remote_configured);
      var cloudBtn = $("sa-mode-cloud");
      if (cloudBtn) {
        cloudBtn.disabled = !state.remoteConfigured;
        cloudBtn.title = state.remoteConfigured ? "切换到华为云 AI（消耗云端额度）" : "服务端未配置华为云 Runtime 凭据";
      }
      setDrawerMode("local_multi");
    }).catch(function () {
      setDrawerMode("local_multi");
    });
  }

  function sendDrawerChat(overridePrompt) {
    var input = $("sa-chat-input");
    var text = String(overridePrompt != null ? overridePrompt : (input ? input.value : "")).trim();
    if (!text) return;
    if (input && overridePrompt == null) input.value = "";
    var eventId = ($("sa-event").value || "").trim();
    var caseId = ($("sa-case").value || "").trim();
    var result = $("sa-result");
    result.innerHTML = "";
    var card = null;
    if (window.AgentThinking && window.AgentThinking.Card) {
      card = new window.AgentThinking.Card(result, { title: "正在思考" });
    } else {
      var hint = document.createElement("p");
      hint.className = "sa-empty";
      hint.textContent = "正在执行…";
      result.appendChild(hint);
    }
    var payload = {
      message: text,
      event_id: eventId || null,
      case_id: caseId || null,
      runtime_mode: state.runtimeMode
    };
    var request = window.AgentThinking && window.AgentThinking.stream
      ? window.AgentThinking.stream(payload, function (type, data) {
          if (card) card.handle(type, data);
        })
      : api("/api/agent/chat", { method: "POST", body: payload });
    request.then(function (res) {
      state.handoffs = res.agent_handoffs || res.handoffs || [];
      var tools = (res.tool_trace || []).map(function (t) { return t.tool; });
      renderRoles(tools, state.handoffs);
      if (card) card.finish(res);
      else if (window.AgentThinking && res.thinking_steps && res.thinking_steps.length) {
        window.AgentThinking.staticCard(result, res.thinking_steps, {
          gate: res.blackboard && res.blackboard.decision_gate,
          elapsed_ms: res.timings && res.timings.total_latency_ms
        });
      }
      var envLabel = ENVS[res.execution_env] || "免费工作流";
      var exec = document.createElement("div");
      exec.className = "sa-exec";
      exec.innerHTML = '<span class="sa-env' + (res.degraded ? " degraded" : "") + '">' +
        esc(envLabel) + "</span>" +
        (res.degraded ? '<span class="sa-warn">云端不可用，已自动切回免费工作流</span>' : "");
      var gate = document.createElement("div");
      gate.className = "sa-gate";
      gate.textContent = res.intent === "analytics" ? "全域数据分析"
        : res.intent === "search" ? "地区与线索检索" : "智能协同回复";
      var answer = document.createElement("div");
      answer.className = "sa-answer-pre";
      answer.textContent = res.answer_display || (res.answer || "");
      result.append(exec, gate, answer);
      result.insertAdjacentHTML("beforeend", actionLinksHtml(eventId, caseId) +
        '<div class="sa-links"><a href="/agent">进入全屏智能协办</a></div>');
      bindDraftButton(eventId);
      if (window.SiteEntityLink) {
        window.SiteEntityLink.prime(res.entities || []);
        window.SiteEntityLink.enhance(result);
      }
    }).catch(function (err) {
      if (card) card.handle("error", { message: err.message });
      showAuthFail(err);
    });
  }

  function renderRoles(tools, handoffs) {
    var el = $("sa-roles");
    if (!el) return;
    var byAgent = {};
    (handoffs || []).forEach(function (h) {
      if (h && h.to_agent) byAgent[h.to_agent] = h;
    });
    var toolList = tools || [];
    el.innerHTML = ROLES.map(function (role, index) {
      var pkt = byAgent[role.key] || (role.key === "multisource" ? byAgent.multi : null);
      var hit = state.toolHits[role.key];
      var used = pkt && pkt.tools_called && pkt.tools_called.length
        ? pkt.tools_called
        : role.tools.filter(function (t) { return toolList.indexOf(t) >= 0; });
      if (hit && hit.tools && hit.tools.length) used = hit.tools;
      var done = Boolean(pkt || hit || used.length);
      var meta = "";
      if (pkt && pkt.elapsed_ms != null) meta += pkt.elapsed_ms + " ms";
      if (pkt && pkt.decision_gate && GATES[pkt.decision_gate]) meta += (meta ? " · " : "") + GATES[pkt.decision_gate];
      if (!meta && hit && hit.meta) meta = hit.meta;
      var detail = pkt && pkt.key_findings && pkt.key_findings.length
        ? pkt.key_findings[0]
        : (hit && hit.summary ? hit.summary : (pkt && pkt.purpose ? pkt.purpose : ""));
      return '<div class="sa-role ' + (done ? "done" : "") + '">' +
        '<span class="sa-dot">' + (done ? "✓" : String(index + 1)) + "</span>" +
        '<div><b>' + role.name + (meta ? '<span class="sa-role-meta">' + esc(meta) + "</span>" : "") + "</b>" +
        "<i>" + (used.length ? esc(used.map(toolLabel).join(" · ")) : "本次未触发") + "</i>" +
        (detail ? '<p class="sa-role-detail">' + esc(detail) + "</p>" : "") +
        "</div></div>";
    }).join("");
  }

  function open(ctx) {
    shell();
    var c = Object.assign(context(), ctx || {});
    state.eventId = c.event_id || state.eventId || "";
    state.caseId = c.case_id || state.caseId || "";
    $("sa-event").value = state.eventId;
    $("sa-case").value = state.caseId;
    $("sa-drawer").hidden = false;
    $("sa-scrim").hidden = false;
    state.open = true;
    syncDrawerCapabilities();
    renderRoles(state.brief ? state.brief.tools || [] : [], state.handoffs);
  }

  function close() {
    if ($("sa-drawer")) $("sa-drawer").hidden = true;
    if ($("sa-scrim")) $("sa-scrim").hidden = true;
    state.open = false;
  }

  function api(path, options) {
    var opt = Object.assign({ credentials: "same-origin", headers: { Accept: "application/json" } }, options || {});
    if (opt.body && typeof opt.body !== "string") {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(opt.body);
    }
    return fetch(path, opt).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        if (!res.ok) {
          var err = new Error((data && (data.detail || data.message)) || ("请求失败 " + res.status));
          err.status = res.status;
          throw err;
        }
        return data;
      });
    });
  }

  function callTool(name, args) {
    return api("/api/agent/tools/" + encodeURIComponent(name), { method: "POST", body: args || {} })
      .then(function (res) {
        if (res && res.ok === false) {
          throw new Error((res.error && res.error.message) || "工具执行失败");
        }
        return (res && res.data) || res || {};
      });
  }

  function actionLinksHtml(eventId, caseId) {
    var links = [];
    if (eventId) {
      links.push('<button type="button" id="sa-draft-case">写入案件草稿</button>');
      links.push('<a href="/workspace?event_id=' + encodeURIComponent(eventId) + '">转入案件办理</a>');
      links.push('<a href="/agent?event_id=' + encodeURIComponent(eventId) + '">全屏智能协办</a>');
    } else if (caseId) {
      links.push('<a href="/workspace?case=' + encodeURIComponent(caseId) + '">打开案件办理</a>');
      links.push('<a href="/agent?case_id=' + encodeURIComponent(caseId) + '">全屏智能协办</a>');
    }
    return '<div class="sa-links">' + links.join("") + "</div>";
  }

  function bindDraftButton(eventId) {
    var btn = $("sa-draft-case");
    if (!btn || !eventId) return;
    btn.addEventListener("click", function () {
      btn.disabled = true;
      btn.textContent = "生成中…";
      api("/api/yantai/events/" + encodeURIComponent(eventId) + "/case-draft", { method: "POST", body: {} })
        .then(function (res) {
          var c = res.case || {};
          state.caseId = c.id || state.caseId;
          if ($("sa-case")) $("sa-case").value = state.caseId;
          btn.textContent = "已生成：" + (c.case_no || "草稿");
        })
        .catch(function (err) {
          btn.disabled = false;
          btn.textContent = err.status === 401 ? "需登录后生成" : "生成失败：" + err.message;
        });
    });
  }

  function renderBrief(brief) {
    state.brief = brief;
    state.handoffs = brief.handoffs || [];
    renderRoles(brief.tools || [], state.handoffs);
    var list = function (title, items) {
      return "<h4>" + title + "</h4>" + (items && items.length
        ? "<ul>" + items.map(function (v) { return "<li>" + esc(v) + "</li>"; }).join("") + "</ul>"
        : "<p>本次未返回。</p>");
    };
    var exec = '<div class="sa-exec"><span class="sa-env' + (brief.degraded ? " degraded" : "") + '">' +
      esc(ENVS[brief.execution_env] || "执行环境未标注") + "</span>" +
      (brief.degraded ? '<span class="sa-warn">云端失败后回退</span>' : "") +
      (brief.latency_ms != null ? "<span>耗时 " + esc(brief.latency_ms) + " ms</span>" : "") +
      (brief.agent_run_id ? '<span>运行号 <code>' + esc(brief.agent_run_id) + '</code> ' +
        '<button type="button" class="sa-copy" id="sa-copy-run">复制</button></span>' : "") + "</div>";
    var memories = (brief.memories || []).map(function (m) {
      return "<li>" + (m.source === "episodic_memory" ? "人工策展经验" : "静态反证库") +
        (m.version ? " · " + esc(m.version) : "") + " · " +
        (m.verdict === "confirmed" ? "属实" : m.verdict === "excluded" ? "排除" : "未标注") +
        " · " + esc(m.title || m.id || "") +
        (m.exclusion_rule ? "｜适用条件：" + esc(m.exclusion_rule) : "") + "</li>";
    });
    var result = $("sa-result");
    result.textContent = "";
    if (window.AgentThinking && brief.thinking_steps && brief.thinking_steps.length) {
      window.AgentThinking.staticCard(result, brief.thinking_steps, {
        gate: brief.gate,
        elapsed_ms: brief.latency_ms
      });
    }
    result.insertAdjacentHTML("beforeend",
      exec +
      '<div class="sa-gate">' + esc(GATES[brief.gate] || "需人工核对") + "</div>" +
      "<p>" + esc(brief.reason || "") + "</p>" +
      (brief.memory_conflict ? '<p class="sa-conflict">⚠ ' +
        esc(brief.memory_conflict_note || "历史案例结论冲突，须以本批次影像与现地材料为准。") + "</p>" : "") +
      list("为什么这样建议（排误反证）", brief.counter) + list("待补资料", brief.missing) +
      (brief.gate !== "gap_stop" ? list("建议核对事项", brief.actions) : "") +
      (memories.length ? "<h4>相似核实经验</h4><ul>" + memories.join("") + "</ul>" : "") +
      '<p class="sa-meta">观测窗口 ' + esc(brief.window || "未返回") +
      " · 分析批次 " + esc(brief.source_run_id || "—") + "</p>" +
      actionLinksHtml(brief.event_id || state.eventId, state.caseId));
    if (window.SiteEntityLink) window.SiteEntityLink.enhance(result);
    bindDraftButton(brief.event_id || state.eventId);
    var copyBtn = $("sa-copy-run");
    if (copyBtn) copyBtn.onclick = function () { copyText(brief.agent_run_id || "", copyBtn); };
  }

  function showAuthFail(err) {
    var target = state.caseId ? "/workspace?case=" + encodeURIComponent(state.caseId) : "/workspace?event_id=" + encodeURIComponent(state.eventId);
    $("sa-result").innerHTML = '<p class="sa-empty">' +
      (err.status === 401 ? "该操作需先登录案件办理账号。" : "执行失败：" + esc(err.message)) +
      '</p><div class="sa-links"><a href="' + target + '">去登录</a></div>';
  }

  function resolveContextFacts(eventId, caseId) {
    if (eventId) {
      return api("/api/yantai/events/" + encodeURIComponent(eventId)).then(function (ev) {
        return { event: ev, title: ev.title || "", domain: ev.domain || "", center: ev.center_lonlat };
      });
    }
    return callTool("get_case", { case_id: caseId }).then(function (c) {
      var caseObj = c.case || c;
      return {
        caseObj: caseObj,
        title: caseObj.title || caseObj.hazard || "",
        domain: caseObj.hazard || "",
        center: caseObj.lon != null && caseObj.lat != null ? [Number(caseObj.lon), Number(caseObj.lat)] : null
      };
    });
  }

  function act(kind) {
    var eventId = ($("sa-event").value || "").trim();
    var caseId = ($("sa-case").value || "").trim();
    state.eventId = eventId;
    state.caseId = caseId;
    if (!eventId && !caseId) {
      if (kind === "assist") {
        sendDrawerChat("分析当前全部预警和案件的统计分布");
        return;
      }
      if (kind === "legal") {
        sendDrawerChat("河道采砂和非法采矿涉及哪些法条、现场要采哪些证据？");
        return;
      }
      if (kind === "evidence") {
        sendDrawerChat("列出当前所有未归档的案件及状态");
        return;
      }
      $("sa-result").innerHTML = '<p class="sa-empty">计算到达圈/航线需要点位：请输入事件号/案件号，或在上方输入框里直接给经纬度。</p>';
      return;
    }

    if (kind === "assist") {
      $("sa-result").innerHTML = '<p class="sa-empty">正在协同 6 个角色核对事件、影像与反证…</p>';
      if (eventId) {
        api("/api/yantai/events/" + encodeURIComponent(eventId) + "/assist", { method: "POST" })
          .then(renderBrief)
          .catch(showAuthFail);
      } else {
        sendDrawerChat("请综合核查该案件的证据、法条与核查建议。");
      }
      return;
    }

    if (kind === "legal") {
      $("sa-result").innerHTML = '<p class="sa-empty">正在检索适用法条与取证清单…</p>';
      resolveContextFacts(eventId, caseId).then(function (ctx) {
        var hazard = ctx.domain === "river" ? "河道采砂" : "非法采矿";
        var q = (ctx.title + " " + hazard).trim().slice(0, 80) || hazard;
        return Promise.all([
          callTool("search_legal", { query: q, limit: 5 }),
          callTool("get_legal_checklist", { query: q, hazard: hazard, limit: 5 })
        ]).then(function (pair) {
          var laws = (pair[0].items || []).slice(0, 4);
          var checks = (pair[1].items || []).slice(0, 5);
          var checkText = [
            "【可能适用法条（草稿，需法制复核）】"
          ].concat(laws.map(function (l) {
            return "- " + (l.law || "") + " " + (l.article || "") + " " + (l.heading || l.summary || "");
          })).concat(["", "【现场必采证据清单】"]).concat(checks.map(function (c) {
            return "- " + (c.item || c.title || c.requirement || JSON.stringify(c));
          })).join("\n");
          state.checklistText = checkText;
          state.toolHits.jurist = {
            tools: ["search_legal", "get_legal_checklist"],
            meta: laws.length + " 条法条",
            summary: laws[0] ? (laws[0].law + " " + laws[0].article) : "已检索取证清单"
          };
          renderRoles([], state.handoffs);
          $("sa-result").innerHTML =
            '<div class="sa-gate">法制研判与取证清单（草稿）</div>' +
            (laws.length ? "<ul>" + laws.map(function (l) {
              return "<li><b>" + esc((l.law || "") + " " + (l.article || "")) + "</b> · " + esc(l.heading || l.summary || "") + "</li>";
            }).join("") + "</ul>" : "<p>未命中法条。</p>") +
            "<h4>取证清单</h4>" +
            (checks.length ? "<ul>" + checks.map(function (c) {
              return "<li>" + esc(c.item || c.title || c.requirement || JSON.stringify(c)) + "</li>";
            }).join("") + "</ul>" : "<p>暂无对应取证清单。</p>") +
            '<div class="sa-links"><button type="button" id="sa-copy-checklist">复制取证清单到派单备注</button></div>' +
            actionLinksHtml(eventId, caseId);
          bindDraftButton(eventId);
          var copyChecks = $("sa-copy-checklist");
          if (copyChecks) copyChecks.onclick = function () { copyText(state.checklistText || "", copyChecks); };
        });
      }).catch(showAuthFail);
      return;
    }

    if (kind === "route") {
      $("sa-result").innerHTML = '<p class="sa-empty">正在计算 30 分钟车行到达圈与无人机核查航线…</p>';
      resolveContextFacts(eventId, caseId).then(function (ctx) {
        if (!ctx.center || ctx.center.length < 2) throw new Error("当前对象缺少坐标，无法计算到达圈");
        var arrivalP = callTool("plan_arrival_circle", { lon: Number(ctx.center[0]), lat: Number(ctx.center[1]), minutes: 30 });
        var routeP = eventId
          ? api("/api/aircase/yantai/route", { method: "POST", body: { event_id: eventId, mode: "scene", rel_height_m: 120 } }).catch(function () { return null; })
          : api("/api/cases/" + encodeURIComponent(caseId) + "/drone-plan", { method: "POST", body: { mode: "scene", rel_height_m: 120 } }).catch(function () { return null; });
        return Promise.all([arrivalP, routeP]).then(function (res) {
          var arr = res[0] || {};
          var rt = res[1] || {};
          var rStats = (rt.route && rt.route.stats) || rt.stats || {};
          state.toolHits.inspector = {
            tools: ["plan_arrival_circle", rt.route ? "yantai_route" : "plan_drone_route"],
            meta: (arr.minutes || 30) + " 分钟到达圈",
            summary: (arr.degraded ? "已降级直线估算" : "OSRM 真实路网") + (rStats.distance_km != null ? " · 航程 " + rStats.distance_km + " km" : "")
          };
          renderRoles([], state.handoffs);
          var radius = arr.radius_km ? (arr.radius_km.min + "–" + arr.radius_km.max + " km") : "—";
          var routeReady = Boolean(rt && (rt.route || rt.stats));
          var files = routeReady ? '<div class="sa-links">' +
            (rt.kml ? '<button type="button" id="sa-dl-kml">下载 KML 航线</button>' : "") +
            (rt.geojson ? '<button type="button" id="sa-dl-geojson">下载 GeoJSON</button>' : "") +
            "</div>" : "";
          $("sa-result").innerHTML =
            '<div class="sa-gate">到达圈与核查路线</div>' +
            '<div class="sa-card"><b>30 分钟到达圈</b><p>路网模式：' + esc(arr.mode || "—") +
            (arr.degraded ? "（已降级：" + esc(arr.reason || "路网不可用") + "）" : "（真实路网可达范围）") +
            "</p><p>覆盖半径：" + esc(radius) + "</p></div>" +
            (routeReady ? '<div class="sa-card"><b>无人机核查航线</b><p>航程 ' +
              esc(rStats.distance_km == null ? "—" : rStats.distance_km + " km") + " · 预计 " +
              esc(rStats.flight_min == null ? "—" : rStats.flight_min + " 分钟") +
              (rStats.waypoints != null ? " · " + esc(rStats.waypoints) + " 个航点" : "") +
              "</p><p>航线仅按真实事件几何与相对航高计算；执飞前须空域审批与现场安全确认。</p></div>" : "") +
            files + actionLinksHtml(eventId, caseId);
          bindDraftButton(eventId);
          var baseName = "drone_route_" + (eventId || caseId || "case");
          var kmlBtn = $("sa-dl-kml");
          if (kmlBtn) kmlBtn.onclick = function () {
            downloadText(baseName + ".kml", rt.kml, "application/vnd.google-earth.kml+xml");
          };
          var gjBtn = $("sa-dl-geojson");
          if (gjBtn) gjBtn.onclick = function () {
            downloadText(baseName + ".geojson",
              typeof rt.geojson === "string" ? rt.geojson : JSON.stringify(rt.geojson, null, 2),
              "application/geo+json");
          };
        });
      }).catch(showAuthFail);
      return;
    }

    // evidence chain check
    $("sa-result").innerHTML = '<p class="sa-empty">正在执行证据链哈希深度校验…</p>';
    var resolveCaseId = caseId
      ? Promise.resolve(caseId)
      : api("/api/yantai/events/" + encodeURIComponent(eventId) + "/case").then(function (res) {
          if (!res || !res.case || !res.case.id) throw new Error("该事件尚未关联案件，请先写入案件草稿");
          state.caseId = res.case.id;
          if ($("sa-case")) $("sa-case").value = state.caseId;
          return state.caseId;
        });
    resolveCaseId.then(function (cid) {
      return callTool("get_evidence_chain", { case_id: cid, deep: true }).then(function (chain) {
        var items = chain.items || [];
        var bad = items.filter(function (it) { return it.file_ok === false; });
        state.toolHits.critic = {
          tools: ["get_evidence_chain"],
          meta: chain.valid ? "校验通过" : "存在异常",
          summary: "登记 " + items.length + " 份证据"
        };
        renderRoles([], state.handoffs);
        $("sa-result").innerHTML =
          '<div class="sa-gate">证据链核验：' + (chain.valid ? "完整有效" : "存在缺口/异常") + "</div>" +
          '<p>证据条数：<b>' + items.length + "</b> · 链头：<code>" +
          esc(chain.chain && chain.chain.head ? String(chain.chain.head).slice(0, 16) + "…" : "—") + "</code></p>" +
          (items.length ? "<ul>" + items.slice(0, 6).map(function (it) {
            return "<li>" + esc(it.filename || it.evidence_id) + " · " + (it.file_ok === false ? "文件异常" : "SHA-256 一致") + "</li>";
          }).join("") + "</ul>" : '<p class="sa-empty">该案件尚无已登记证据文件。</p>') +
          (bad.length ? '<p class="sa-warn">异常证据 ' + bad.length + " 份：" +
            esc(bad.slice(0, 3).map(function (it) { return it.filename || it.evidence_id; }).join("、")) +
            "；须弥补后再移送。</p>"
            : '<p class="sa-meta">未发现文件缺失或哈希异常；仍须核对证据与任务、地点、时间的对应关系。</p>') +
          actionLinksHtml(eventId, cid);
        bindDraftButton(eventId);
      });
    }).catch(showAuthFail);
  }

  document.addEventListener("site-assist-open", function (ev) {
    ev.preventDefault();
    open(ev.detail || {});
  });
  window.SiteAssist = { open: open, close: close };
})();
