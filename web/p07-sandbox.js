/* P07 动态三维沙盘：数据来自 /api/yantai/p07/sandbox，识别任务来自 /api/yantai/p07/detect */
(function () {
  "use strict";

  var API = "/api/yantai/p07";
  var state = {
    data: null,
    runId: null,
    selection: null,
    showChanges: true,
    jobId: null,
    jobTimer: null,
    loadSeq: 0
  };

  var el = {};

  function $(id) {
    return document.getElementById(id);
  }

  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function num(v, digits) {
    if (v == null || isNaN(Number(v))) return "—";
    return Number(v).toFixed(digits == null ? 2 : digits).replace(/\.0+$/, "");
  }

  function pct(v) {
    if (v == null || isNaN(Number(v))) return "—";
    return Math.round(Number(v) * 100) + "%";
  }

  function fmtDate(v) {
    if (!v) return "—";
    return String(v).slice(0, 10);
  }

  function getJSON(url, options) {
    return fetch(url, options).then(function (res) {
      return res.text().then(function (text) {
        var body = null;
        try {
          body = text ? JSON.parse(text) : null;
        } catch (e) {
          body = null;
        }
        if (!res.ok) {
          var detail = body && (body.detail || body.error);
          throw new Error(detail || ("HTTP " + res.status));
        }
        return body;
      });
    });
  }

  function findItem(kind, id) {
    if (!state.data) return null;
    var list = kind === "mining" ? state.data.mining_candidates : state.data.changes;
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === id) return list[i];
    }
    return null;
  }

  function selected() {
    if (!state.selection) return null;
    return findItem(state.selection.kind, state.selection.id);
  }

  function sourceLabel(src) {
    if (!src) return "—";
    if (src.kind === "baseline") return "基线运行";
    return "识别运行 " + src.id;
  }

  function renderSummary() {
    var d = state.data;
    var s = d.stats || {};
    var dates = (d.source && d.source.dates) || {};
    var retainedCnt = s.retained_change_count != null ? s.retained_change_count : (s.change_count || 0);
    var suppressedCnt = s.suppressed_change_count || 0;
    var suppressRate = s.suppression_rate_area != null ? "（抑制 " + Math.round(s.suppression_rate_area * 100) + "%）" : "";
    el.sub.textContent = [
      "AOI " + num(d.aoi.window_km2, 1) + " km²",
      "保留变化 " + retainedCnt + " / 已抑制农田大棚 " + suppressedCnt + suppressRate,
      "采动候选 " + (s.mining_count || 0),
      dates.base && dates.now ? "影像 " + fmtDate(dates.base) + " → " + fmtDate(dates.now) : ""
    ].filter(Boolean).join(" · ");

    el.runPill.textContent = sourceLabel(d.source) +
      (dates.now ? " · " + fmtDate(dates.base) + "→" + fmtDate(dates.now) : "");

    el.stats.innerHTML = [
      statHtml("is-change", retainedCnt + " / " + (s.change_count || 0), "保留候选 · " + num(s.retained_change_area_ha != null ? s.retained_change_area_ha : s.change_area_ha, 2) + " ha"),
      statHtml("", suppressedCnt, "已抑制农田/大棚 · " + num(s.suppressed_change_area_ha || 0, 2) + " ha"),
      statHtml("is-mining", s.mining_count || 0, "v2.1 采动候选 · " + num(s.mining_area_ha, 2) + " ha"),
      statHtml("", d.source && d.source.resolution_m ? d.source.resolution_m + " m" : "—", d.source && d.source.worldcover_applied ? "WorldCover+大棚抑制" : "识别分辨率")
    ].join("");

    el.miningCount.textContent = (s.mining_count || 0) + " 处";
    el.changeCount.textContent = (s.change_count || 0) + " 处";
    el.imageryDates.textContent = dates.now ? fmtDate(dates.base) + " → " + fmtDate(dates.now) : "";
    el.algorithm.textContent = (d.source && d.source.algorithm) || "";
  }

  function statHtml(cls, value, label) {
    return '<div class="p07-stat ' + cls + '"><b>' + esc(value) + "</b><span>" + esc(label) + "</span></div>";
  }

  function renderLists() {
    var d = state.data;
    var sel = state.selection;

    var mining = (d.mining_candidates || []).slice().sort(function (a, b) {
      if (!!a.priority !== !!b.priority) return a.priority ? -1 : 1;
      return (b.area_ha || 0) - (a.area_ha || 0);
    });

    el.miningList.innerHTML = mining.map(function (m) {
      var on = sel && sel.kind === "mining" && sel.id === m.id;
      return '<button type="button" class="p07-item' + (on ? " is-on" : "") + '" data-kind="mining" data-id="' + esc(m.id) + '">' +
        '<span class="p07-item-h"><b>' + esc(m.id) + '</b><em>' + num(m.area_ha, 2) + " ha</em></span>" +
        '<span class="p07-item-m">' +
        (m.priority ? '<span class="p07-badge">优先</span>' : '<span class="p07-badge is-amber">候选</span>') +
        "<span>CUSUM " + num(m.mean_max_cusum, 1) + "</span>" +
        (m.nearest_known ? "<span>" + esc(m.nearest_known) + " " + num(m.distance_known_m, 0) + " m</span>" : "") +
        "</span>" +
        "</button>";
    }).join("") || '<p class="p07-note">当前运行没有落在 P07 范围内的采动候选。</p>';

    var changes = (d.changes || []).slice().sort(function (a, b) {
      if (!!a.suppressed !== !!b.suppressed) return a.suppressed ? 1 : -1;
      return (b.area_ha || 0) - (a.area_ha || 0);
    });

    el.changeList.innerHTML = changes.map(function (c) {
      var on = sel && sel.kind === "change" && sel.id === c.id;
      var badge = c.suppressed
        ? '<span class="p07-badge" style="background:rgba(148,163,184,.18);color:#cbd5e1">已抑制</span>'
        : '<span class="p07-badge is-amber">保留</span>';
      return '<button type="button" class="p07-item is-chg' + (on ? " is-on" : "") + '" data-kind="change" data-id="' + esc(c.id) + '">' +
        '<span class="p07-item-h"><b>' + esc(c.id) + '</b><em>' + num(c.area_ha_utm || c.area_ha, 2) + " ha</em></span>" +
        '<span class="p07-item-m">' + badge + "<span>" + esc(c.label || "变化图斑") + "</span><span>dBSI " + num(c.d_bsi, 2) + "</span></span>" +
        "</button>";
    }).join("") || '<p class="p07-note">当前运行没有变化图斑。</p>';

    el.showChanges.checked = state.showChanges;
  }

  function renderDetail() {
    var item = selected();
    var d = state.data;
    if (!item) {
      var terrain = d.terrain || {};
      var brief = d.imagery_manifest || {};
      var stateLabel = {
        ok: "可对比",
        no_change: "有效观测 · 无变化图斑",
        missing_imagery: "缺当期影像",
        missing_data: "缺运行数据"
      }[d.data_state] || (d.data_state || "—");
      el.detail.innerHTML =
        '<h3>P07 采石群样区</h3>' +
        '<p class="p07-sub">动态沙盘 · 数据驱动</p>' +
        "<dl>" +
        "<dt>范围</dt><dd>" + d.aoi.bbox_wgs84.map(function (v) { return num(v, 3); }).join("–") + "</dd>" +
        "<dt>面积</dt><dd>" + num(d.aoi.window_km2, 1) + " km²</dd>" +
        "<dt>地形</dt><dd>" + (terrain.grid_resolution_m ? terrain.grid_resolution_m + " m DSM" : "旧版示意底模") +
        (brief.version ? " · " + esc(brief.version) : "") + "</dd>" +
        "<dt>影像</dt><dd>" + (brief.default_scene_id ? "Sentinel-2 · 默认 " + esc(brief.default_scene_id) : "无定时相光学底图") +
        (brief.joint_valid_ratio != null ? " · 共同有效 " + pct(brief.joint_valid_ratio) : "") + "</dd>" +
        "<dt>状态</dt><dd>" + esc(stateLabel) + "</dd>" +
        "<dt>生成日期</dt><dd>" + esc(fmtDate(brief.generated_at || d.source.generated_at)) + "</dd>" +
        "<dt>业务运行</dt><dd>" + esc(fmtDate(d.source.generated_at)) + " · " + esc(sourceLabel(d.source)) + "</dd>" +
        "<dt>图斑</dt><dd>变化 " + (d.stats.change_count || 0) + " · 采动 " + (d.stats.mining_count || 0) + "</dd>" +
        "<dt>说明</dt><dd>左侧点选候选或图斑，三维场景会聚焦到对象；面积取自事件几何在 UTM 下的重算值。</dd>" +
        "</dl>" +
        '<span class="p07-flag">高程与量测按 30 m 源栅格、EPSG:32651 计算</span>';
      return;
    }

    if (item.kind === "mining") {
      el.detail.innerHTML =
        "<h3>" + esc(item.id) + " · 采动候选</h3>" +
        '<p class="p07-sub">2025 全年 CUSUM 时序 · ' + (item.priority ? "优先复核" : "一般候选") + "</p>" +
        "<dl>" +
        "<dt>面积</dt><dd>" + num(item.area_ha, 2) + " ha</dd>" +
        "<dt>中心</dt><dd>" + item.center_lonlat.map(function (v) { return num(v, 5); }).join(", ") + "</dd>" +
        "<dt>ΔBSI</dt><dd>" + num(item.delta_bsi, 4) + "</dd>" +
        "<dt>CUSUM</dt><dd>" + num(item.mean_max_cusum, 2) + "</dd>" +
        "<dt>有效像元</dt><dd>" + pct(item.valid_frac) + "</dd>" +
        "<dt>首次告警</dt><dd>" + fmtDate(item.first_alarm) + "</dd>" +
        "<dt>末次告警</dt><dd>" + fmtDate(item.last_alarm) + "</dd>" +
        "<dt>最近已知</dt><dd>" + esc(item.nearest_known || "—") + (item.distance_known_m != null ? " · " + num(item.distance_known_m, 0) + " m" : "") + "</dd>" +
        "</dl>" +
        '<span class="p07-flag">候选不等于违法认定，需人工复核</span>';
      return;
    }

    el.detail.innerHTML =
      "<h3>" + esc(item.id) + " · 变化图斑</h3>" +
      '<p class="p07-sub">' + esc(item.label || "跨时相裸土/清表变化") + "</p>" +
      "<dl>" +
      "<dt>面积</dt><dd>" + num(item.area_ha_utm || item.area_ha, 2) + " ha · UTM 重算</dd>" +
      "<dt>中心</dt><dd>" + item.center_lonlat.map(function (v) { return num(v, 5); }).join(", ") + "</dd>" +
      "<dt>ΔBSI / ΔNDVI</dt><dd>" + num(item.d_bsi, 3) + " / " + num(item.d_ndvi, 3) + "</dd>" +
      "<dt>耕地先验</dt><dd>" + (item.cropland_frac != null ? pct(item.cropland_frac) : "—") + "</dd>" +
      "<dt>大棚形态</dt><dd>矩形度 " + num(item.rectangularity, 2) + " · 大棚分 " + num(item.greenhouse_score, 2) + "</dd>" +
      "<dt>分层判定</dt><dd>" + esc(item.layer_reason || item.label || "待复核") + "</dd>" +
      "</dl>" +
      '<span class="p07-flag">' + (item.suppressed ? "已由 WorldCover+大棚抑制规则剔除" : "保留待人工复核") + "</span>";
  }

  function renderRuns() {
    var d = state.data;
    var current = d.source && d.source.id;
    var runs = d.runs || [];
    el.runs.innerHTML = runs.map(function (r) {
      var on = r.id === current;
      var status = r.status === "running" ? "识别中" : r.status === "error" ? "失败" : (r.patch_count != null ? r.patch_count + " 图斑" : "");
      return '<button type="button" class="p07-run' + (on ? " is-on" : "") + '" data-run="' + esc(r.id) + '">' +
        "<span><b>" + (r.id === "baseline" ? "基线" : esc(r.id)) + "</b> " +
        "<small>" + ((r.dates && r.dates.now) ? fmtDate(r.dates.base) + "→" + fmtDate(r.dates.now) : "") + "</small></span>" +
        "<small>" + esc(status) + "</small>" +
        "</button>";
    }).join("");
  }

  function renderImagery() {
    var im = state.data.images || {};
    var items = [
      [im.before, "识别前"],
      [im.after, "识别后"],
      [im.overlay, "图斑叠加"],
      [im.diff, "BSI 差值"]
    ];
    el.imagery.innerHTML = items.filter(function (x) { return !!x[0]; }).map(function (x) {
      return '<a class="p07-img" href="' + esc(x[0]) + '" target="_blank" rel="noopener">' +
        '<img src="' + esc(x[0]) + '" alt="' + esc(x[1]) + '" loading="lazy">' +
        "<span>" + esc(x[1]) + "</span></a>";
    }).join("");
  }

  function renderLegend() {
    el.legend.innerHTML =
      '<span><i style="background:#ff4b2e"></i>采动候选 · 优先</span>' +
      '<span><i style="background:#ff8a45"></i>v2.1 采动候选</span>' +
      '<span><i style="background:#ffb020"></i>保留变化候选</span>' +
      '<span><i style="background:#94a3b8"></i>已抑制农田/大棚</span>' +
      '<span><i style="background:#eafcff"></i>采石场作业面</span>';
  }

  function render() {
    renderSummary();
    renderLists();
    renderDetail();
    renderRuns();
    renderImagery();
    renderLegend();
  }

  function sceneEvent() {
    var d = state.data;
    var sel = selected();
    var dates = (d.source && d.source.dates) || {};
    var patches = [];
    var changes = d.changes || [];

    if (!state.showChanges) {
      if (sel && sel.kind === "change") changes = [sel];
      else changes = [];
    }
    patches = changes.concat(d.mining_candidates || []);

    var event = {
      id: sel ? sel.id : "P07",
      sandbox: true,
      region_id: "p07_2023b",
      domain: "mine",
      label: sel ? sel.id : "P07 采石群",
      title: sel
        ? (sel.kind === "mining" ? "采动候选 " + sel.id : "变化图斑 " + sel.id)
        : "P07 采石群 · 动态沙盘",
      activity_status: sel
        ? (sel.kind === "mining" ? "采动候选" : "农田清表/裸化")
        : "动态沙盘",
      kind: sel ? sel.kind : "overview",
      priority: !!(sel && sel.priority),
      area_ha: sel ? (sel.area_ha_utm || sel.area_ha) : null,
      center_lonlat: sel ? sel.center_lonlat : d.aoi.center,
      focus_point: sel ? sel.center_lonlat : null,
      focus_zoom: sel ? 0.56 : 1,
      bbox: d.aoi.bbox_wgs84,
      terrain_manifest_url: d.terrain_manifest_url || (d.terrain && d.terrain.manifest_url) || null,
      terrain_brief: d.imagery_manifest || null,
      aoi_id: (d.terrain && d.terrain.manifest_url) ? "p07" : null,
      imagery: d.images && d.images.before ? {
        before: d.images.before,
        after: d.images.after || null,
        bbox: d.aoi.bbox_wgs84,
        dates: dates
      } : null,
      patches: patches,
      showAllPatches: true,
      hideSites: true,
      focus_patches: sel ? [sel.id] : [],
      exag: 1.0,
      imagery_source: "识别运行影像 · " + (dates.base ? fmtDate(dates.base) + "→" + fmtDate(dates.now) : "Sentinel-2")
    };
    return event;
  }

  function mountScene() {
    var stage = el.stage;
    if (!stage) return;
    if (!window.YTGeo3D || typeof window.YTGeo3D.mount !== "function") {
      stage.innerHTML = '<div class="yw-geo-fallback">三维渲染器未加载，请刷新页面或检查 /vendor/three.min.js。</div>';
      return;
    }
    try {
      window.YTGeo3D.mount(stage, sceneEvent());
    } catch (e) {
      stage.innerHTML = '<div class="yw-geo-fallback">三维场景生成失败：' + esc(e.message || e) + "</div>";
    }
  }

  function setBusy(busy, text) {
    var mask = el.stage.querySelector(".p07-loading-mask");
    if (busy) {
      if (!mask) {
        mask = document.createElement("div");
        mask.className = "p07-loading-mask";
        mask.innerHTML = '<span class="p07-loader"></span><span>' + esc(text || "正在生成三维场景…") + "</span>";
        el.stage.appendChild(mask);
      }
    } else if (mask) {
      mask.remove();
    }
  }

  function load(runId) {
    var seq = ++state.loadSeq;
    var url = API + "/sandbox" + (runId ? "?run=" + encodeURIComponent(runId) : "");
    setBusy(true, "正在读取识别结果…");
    return getJSON(url).then(function (data) {
      if (seq !== state.loadSeq) return; // 丢弃过期异步响应，防止旧运行覆盖新选择
      state.data = data;
      state.runId = data.source && data.source.id ? data.source.id : null;
      var active = data.detect && data.detect.job;
      if (active && active.status === "running" && !state.jobId) {
        state.jobId = active.id;
        el.detectBtn.disabled = true;
        el.detectBtn.textContent = "识别中…";
        el.job.hidden = false;
        showJob(active);
        pollJob(active.id);
      }
      if (state.selection && !findItem(state.selection.kind, state.selection.id)) {
        state.selection = null;
      }
      render();
      syncSelectionBar();
      setBusy(true, "正在生成三维场景…");
      requestAnimationFrame(function () {
        if (seq !== state.loadSeq) return;
        mountScene();
        setTimeout(function () { if (seq === state.loadSeq) setBusy(false); }, 350);
      });
    }).catch(function (err) {
      if (seq !== state.loadSeq) return;
      state.selection = null;
      syncSelectionBar();
      setBusy(false);
      el.sub.textContent = "读取失败：" + err.message;
      el.stage.innerHTML = '<div class="yw-geo-fallback">读取沙盘数据失败：' + esc(err.message) +
        ' <button type="button" id="p07-retry-inline" class="p07-btn">重试</button>' +
        ' <a class="p07-btn" href="/yantai">返回二维核对</a></div>';
      var retry = $("p07-retry-inline");
      if (retry) retry.addEventListener("click", function () { load(runId); });
    });
  }

  function setTab(tab) {
    document.querySelectorAll("[data-p07-tab]").forEach(function (b) {
      var on = b.getAttribute("data-p07-tab") === tab;
      b.classList.toggle("is-on", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    document.querySelectorAll("[data-p07-pane]").forEach(function (p) {
      p.hidden = p.getAttribute("data-p07-pane") !== tab;
    });
  }

  function syncSelectionBar() {
    var sel = selected();
    if (el.detailDot) el.detailDot.hidden = !sel;
    if (!el.selBar) return;
    if (!sel) {
      el.selBar.hidden = true;
      return;
    }
    el.selBar.hidden = false;
    var kind = sel.kind === "mining" ? "采动候选" : "变化图斑";
    el.selLabel.textContent = "已选 " + sel.id + " · " + kind;
  }

  function select(kind, id) {
    if (state.selection && state.selection.kind === kind && state.selection.id === id) return;
    if (kind === "change" && !state.showChanges) {
      state.showChanges = true;
      el.showChanges.checked = true;
    }
    state.selection = { kind: kind, id: id };
    renderLists();
    renderDetail();
    syncSelectionBar();
    setBusy(true, "正在聚焦 " + id + "…");
    requestAnimationFrame(function () {
      mountScene();
      setTimeout(function () { setBusy(false); }, 350);
    });
  }

  function clearSelection() {
    if (!state.selection) return;
    state.selection = null;
    render();
    syncSelectionBar();
    setBusy(true, "正在恢复全景…");
    requestAnimationFrame(function () {
      mountScene();
      setTimeout(function () { setBusy(false); }, 350);
    });
  }

  /* ------------------------------------------------------------ 识别任务 */
  function jobStatusText(job) {
    if (!job) return "等待任务…";
    if (job.status === "running") return "正在下载最新 Sentinel-2 影像并计算变化…";
    if (job.status === "done") return "识别完成 · " + (job.patch_count != null ? job.patch_count + " 个图斑" : "已生成结果");
    if (job.status === "error") return "识别失败：" + (job.error || "未知错误");
    return job.status || "未知状态";
  }

  function showJob(job) {
    el.job.hidden = false;
    el.jobState.textContent = jobStatusText(job);
    el.jobState.classList.toggle("is-error", !!job && job.status === "error");
    var log = job && job.log;
    if (Array.isArray(log)) log = log.join("\n");
    el.jobLog.textContent = log || "（日志准备中）";
    el.jobLog.scrollTop = el.jobLog.scrollHeight;
  }

  function stopPolling() {
    if (state.jobTimer) {
      clearTimeout(state.jobTimer);
      state.jobTimer = null;
    }
  }

  function pollJob(jobId) {
    getJSON(API + "/detect/" + encodeURIComponent(jobId)).then(function (res) {
      var job = res && (res.job || res);
      showJob(job);
      if (job && job.status === "running") {
        state.jobTimer = setTimeout(function () { pollJob(jobId); }, 2500);
        return;
      }
      state.jobId = null;
      el.detectBtn.disabled = false;
      el.detectBtn.textContent = "用最新影像重新识别";
      if (job && job.status === "done") {
        el.jobState.textContent = jobStatusText(job) + " · 正在载入新图层…";
        load(job.id).then(function () {
          el.jobState.textContent = jobStatusText(job) + " · 图层已更新";
          setTimeout(function () { el.job.hidden = true; }, 2600);
        });
      }
    }).catch(function (err) {
      state.jobTimer = setTimeout(function () { pollJob(jobId); }, 4000);
      el.jobState.textContent = "轮询失败，稍后重试：" + err.message;
      el.jobState.classList.add("is-error");
    });
  }

  function startDetect() {
    if (state.jobId) return;
    el.detectBtn.disabled = true;
    el.detectBtn.textContent = "识别中…";
    el.job.hidden = false;
    showJob({ status: "running", log: "正在提交任务…\n" });
    getJSON(API + "/detect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ now_item: "latest" })
    }).then(function (res) {
      var job = res.job;
      state.jobId = job.id;
      showJob(job);
      pollJob(job.id);
    }).catch(function (err) {
      el.detectBtn.disabled = false;
      el.detectBtn.textContent = "用最新影像重新识别";
      showJob({ status: "error", error: err.message, log: String(err.message) });
    });
  }

  function bind() {
    el.stage = $("p07-stage");
    el.sub = $("p07-sub");
    el.runPill = $("p07-run-pill");
    el.stats = $("p07-stats");
    el.miningList = $("p07-mining-list");
    el.changeList = $("p07-change-list");
    el.miningCount = $("p07-mining-count");
    el.changeCount = $("p07-change-count");
    el.showChanges = $("p07-show-changes");
    el.detail = $("p07-detail");
    el.params = $("p07-params");
    el.algorithm = $("p07-algorithm");
    el.runs = $("p07-runs");
    el.imagery = $("p07-imagery");
    el.imageryDates = $("p07-imagery-dates");
    el.legend = $("p07-legend");
    el.job = $("p07-job");
    el.jobState = $("p07-job-state");
    el.jobLog = $("p07-job-log");
    el.detectBtn = $("p07-detect");
    el.selBar = $("p07-sel-bar");
    el.selLabel = $("p07-sel-label");
    el.detailDot = $("p07-detail-dot");

    document.querySelectorAll("[data-p07-tab]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        setTab(btn.getAttribute("data-p07-tab"));
      });
    });
    if ($("p07-goto-detail")) {
      $("p07-goto-detail").addEventListener("click", function () { setTab("detail"); });
    }
    if ($("p07-quick-clear")) {
      $("p07-quick-clear").addEventListener("click", clearSelection);
    }

    el.params.innerHTML =
      "<dt>dBSI</dt><dd><code>&gt; 0.12</code></dd>" +
      "<dt>dNDVI</dt><dd><code>&lt; -0.10</code></dd>" +
      "<dt>亮度增量</dt><dd><code>&gt; 0.02</code></dd>" +
      "<dt>掩膜</dt><dd>SCL 云/水剔除 · 3×3 去噪</dd>" +
      "<dt>分辨率</dt><dd>10 m · EPSG:32651</dd>" +
      "<dt>最小图斑</dt><dd>1000 m²</dd>" +
      "<dt>基线</dt><dd>2023-11-02 × 最新可用景</dd>";

    $("p07-refresh").addEventListener("click", function () {
      load(state.runId);
    });
    $("p07-clear").addEventListener("click", clearSelection);
    el.showChanges.addEventListener("change", function () {
      state.showChanges = el.showChanges.checked;
      if (!state.showChanges && state.selection && state.selection.kind === "change") {
        state.selection = null;
      }
      renderLists();
      renderDetail();
      setBusy(true, "正在更新图斑图层…");
      requestAnimationFrame(function () {
        mountScene();
        setTimeout(function () { setBusy(false); }, 300);
      });
    });
    el.miningList.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-kind]");
      if (btn) select(btn.getAttribute("data-kind"), btn.getAttribute("data-id"));
    });
    el.changeList.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-kind]");
      if (btn) select(btn.getAttribute("data-kind"), btn.getAttribute("data-id"));
    });
    el.runs.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-run]");
      if (!btn) return;
      var id = btn.getAttribute("data-run");
      load(id);
    });
    el.detectBtn.addEventListener("click", startDetect);
    $("p07-job-hide").addEventListener("click", function () {
      el.job.hidden = true;
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") clearSelection();
    });
  }

  bind();
  load(null);
})();