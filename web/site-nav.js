/* 全站统一顶栏：5 大模块 + 智能协办 + 系统说明。
 * 页面只需放置 <span data-site-nav></span>（或任意元素），脚本会自动填充；
 * 未放置时按 data-site-nav-auto 的 body 属性在现有顶栏内注入。 */
(function () {
  "use strict";

  var ITEMS = [
    { key: "yantai", label: "烟台预警", href: "/" },
    { key: "workspace", label: "案件办理", href: "/workspace" },
    { key: "aircase", label: "空地协同", href: "/aircase" },
    { key: "overview", label: "全域态势", href: "/overview" }
  ];

  function activeKey() {
    var p = (location.pathname || "/").replace(/\/+$/, "") || "/";
    if (p === "/" || p === "/yantai") return "yantai";
    if (p.indexOf("/workspace") === 0) return "workspace";
    if (p.indexOf("/aircase") === 0) return "aircase";
    if (p.indexOf("/overview") === 0) return "overview";
    if (p.indexOf("/agent") === 0) return "assist";
    return "";
  }

  function navHtml(active) {
    var links = ITEMS.map(function (item) {
      return '<a class="sn-link' + (item.key === active ? " active" : "") +
        '" href="' + item.href + '" data-nav="' + item.key + '">' + item.label + "</a>";
    }).join("");
    return '<span class="sn-links">' + links + "</span>" +
      '<button type="button" class="sn-link sn-assist" id="sn-assist-btn" title="自动带入当前预警/案件，启动 6 智能体协同研判">智能协办</button>' +
      '<button type="button" class="sn-link sn-about" id="sn-about-btn" title="平台说明、数据边界与云底座实况">' +
      '<i class="sn-dot" id="sn-about-dot" aria-hidden="true"></i>系统说明</button>';
  }

  function esc(v) {
    return String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function health() {
    return fetch("/api/health", { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) { return res.json(); })
      .catch(function () { return null; });
  }

  function probeDot() {
    health().then(function (data) {
      var dot = document.getElementById("sn-about-dot");
      if (!dot) return;
      dot.className = "sn-dot " + (!data ? "bad" : data.status === "ok" ? "ok" : "warn");
      dot.title = !data ? "状态读取失败" : data.status === "ok" ? "平台与云底座正常" : "部分组件降级";
    });
  }

  var ENV_LABELS = {
    agentarts_runtime: "华为云 AgentArts Runtime",
    agentarts_studio_preview: "AgentArts Studio 预览",
    local_multi: "本地多智能体"
  };

  function statusCard(label, value, sub, ok) {
    return '<div class="sn-card' + (ok === false ? " bad" : "") + '"><i>' + esc(label) + "</i><b>" +
      esc(value) + "</b><span>" + esc(sub) + "</span></div>";
  }

  function renderHealth(data) {
    var box = document.getElementById("sn-cards");
    if (!box) return;
    if (!data) {
      box.innerHTML = '<p class="sn-note">云底座状态读取失败；不伪造在线状态，请稍后重试。</p>';
      return;
    }
    var runtime = data.runtime || {};
    var budget = data.assist_budget || {};
    var dbBackend = String(data.db_backend || "");
    var cacheBackend = String((data.cache || {}).backend || "");
    var storageBackend = String((data.storage || {}).backend || "");
    var isRds = /postgres|rds/i.test(dbBackend);
    var isRedis = /redis/i.test(cacheBackend);
    var isObs = /obs/i.test(storageBackend);
    box.innerHTML =
      statusCard("智能体运行时", ENV_LABELS[runtime.execution_env] || runtime.mode || "未标注",
        "策略 " + (runtime.policy || "—") + " · 超时 " + (runtime.timeout_s || "—") + " s", true) +
      statusCard("案件数据库", isRds ? "华为云 RDS PostgreSQL 15" : "本地 SQLite",
        isRds ? "已接入 RDS" : "单机落库，可迁移 RDS", data.db === "ok") +
      statusCard("缓存与限流", isRedis ? "华为云 DCS Redis 6" : "本地内存",
        isRedis ? "已接入 DCS" : "无 Redis 时使用进程内缓存", (data.cache || {}).ok) +
      statusCard("证据存储", isObs ? "华为云私有 OBS" : "本地目录",
        isObs ? "不可变存储 + SHA-256/SM3" : "本地证据目录 + SHA-256/SM3", (data.storage || {}).ok) +
      statusCard("LTS 脱敏审计", (data.lts_audit || {}).enabled ? "已启用" : "未启用",
        "今日辅助判读 " + (budget.used || 0) + " / " + (budget.limit || "—"), true) +
      statusCard("只读 MCP 工具", (data.mcp_readonly_tools || 0) + " 个 · 0 写接口",
        "写操作只在案件办理中由人工确认", true);
  }

  function renderRuntimeStats() {
    var box = document.getElementById("sn-runtime-stats");
    if (!box) return;
    box.textContent = "正在读取近 7 天运行统计…";
    fetch("/api/yantai/learning/runtime-stats?days=7",
      { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) {
        if (!res.ok) throw new Error(res.status === 401 ? "需登录后查看" : "读取失败 " + res.status);
        return res.json();
      })
      .then(function (data) {
        var lat = data.latency_ms || {};
        box.innerHTML =
          '<div class="sn-stats">' +
            "<span>运行 <b>" + (data.total_runs || 0) + "</b> 次（云端 " + (data.cloud_runs || 0) +
              " / 本地 " + (data.local_runs || 0) + "）</span>" +
            "<span>回退 " + (data.degraded || 0) + " · 拦截 " + (data.blocked || 0) +
              " · 失败 " + (data.failed || 0) + "</span>" +
            "<span>工具调用 " + (data.tool_calls || 0) + " 次 · P50 " +
              (lat.p50 == null ? "—" : lat.p50 + " ms") + " · P95 " +
              (lat.p95 == null ? "—" : lat.p95 + " ms") + "</span>" +
          "</div>" +
          '<p class="sn-note">' + esc(data.note || "") + "</p>";
      })
      .catch(function (err) { box.textContent = "运行统计：" + err.message; });
  }

  function aboutModal() {
    var old = document.getElementById("sn-about-modal");
    if (old) { old.hidden = false; return; }
    var wrap = document.createElement("div");
    wrap.id = "sn-about-modal";
    wrap.className = "sn-modal";
    wrap.innerHTML =
      '<div class="sn-modal-card" role="dialog" aria-modal="true" aria-labelledby="sn-about-title">' +
      '<header><h2 id="sn-about-title">系统说明与云底座</h2><button type="button" class="sn-modal-close" aria-label="关闭">×</button></header>' +
      '<div class="sn-modal-body">' +
      "<p><b>定位：</b>生态警务遥感预警平台。以真实卫星观测与真实矢量数据驱动，完成“变化发现 → 误报抑制 → 分级预警 → 核查处置”的闭环。</p>" +
      "<p><b>产品怎么用：</b>① <b>烟台预警（/）</b>看遥感变化图斑与候选列表；② <b>智能协办（/agent 或右上角抽屉）</b>不用输案件号即可对话分析数据、找预警/案件、查地区、查法条与算到达圈（支持「免费工作流」与「华为云 AI」一键切换，默认免费）；③ <b>案件办理（/workspace）</b>做人工建案、派单、证据哈希存证与复核；④ <b>空地协同（/aircase）</b>规划无人机核查航线；⑤ <b>全域态势（/overview）</b>看全局态势。</p>" +
      "<p><b>数据口径：</b>可观测区域一律使用实时瓦片、真实观测栅格与矢量；本期无法观测（云、雪、无效像元）的区域，用最近一期真实历史观测补齐，并以淡红色轮廓圈出，悬停或点击可查看补齐日期与原因。</p>" +
      "<p><b>结论边界：</b>遥感只能发现地表活动迹象，不能独立认定违法；未取得许可、水文与现场材料时，一律标注“待核/无法判断”，不生成违法概率。</p>" +
      "<p><b>操作留痕：</b>研判、转办、核查与证据校验均记录操作者与时间，可按事件号追溯。</p>" +
      '<h3 class="sn-h3">云底座运行实况（按需查验）</h3>' +
      '<div class="sn-cards" id="sn-cards"><p class="sn-note">正在读取组件状态…</p></div>' +
      '<details class="sn-details" id="sn-runtime-details"><summary>近 7 天智能体运行统计</summary>' +
      '<div id="sn-runtime-stats"></div></details>' +
      '<p class="sn-note">本地环境如实显示本地组件；接入华为云生产环境后自动切换为 RDS / DCS / 私有 OBS / LTS 实况，不硬编码伪造云端状态。只读工具清单见 <a href="/openapi.json" target="_blank" rel="noopener">OpenAPI</a>。</p>' +
      "</div></div>";
    document.body.appendChild(wrap);
    wrap.addEventListener("click", function (e) {
      if (e.target === wrap || e.target.classList.contains("sn-modal-close")) wrap.hidden = true;
    });
    health().then(renderHealth);
    var details = document.getElementById("sn-runtime-details");
    if (details) details.addEventListener("toggle", function () {
      if (details.open) renderRuntimeStats();
    }, { once: true });
  }

  function mount() {
    var targets = document.querySelectorAll("[data-site-nav]");
    if (!targets.length) {
      var auto = document.querySelector("[data-site-nav-auto]");
      if (auto) targets = [auto];
    }
    var active = activeKey();
    Array.prototype.forEach.call(targets, function (el) {
      el.innerHTML = navHtml(active);
      el.classList.add("sn-nav");
    });
    bind();
  }

  function openAssist() {
    if (window.SiteAssist && typeof window.SiteAssist.open === "function") {
      window.SiteAssist.open({ source: "site-nav" });
      return;
    }
    var ev = new CustomEvent("site-assist-open", { detail: { source: "site-nav" } });
    document.dispatchEvent(ev);
    if (!ev.defaultPrevented) location.href = "/agent";
  }

  function bind() {
    var assist = document.getElementById("sn-assist-btn");
    if (assist) assist.addEventListener("click", openAssist);
    var about = document.getElementById("sn-about-btn");
    if (about) about.addEventListener("click", aboutModal);
    probeDot();
  }

  window.SiteNav = { mount: mount, openAssist: openAssist, about: aboutModal };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount);
  } else {
    mount();
  }
})();