(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const BOOT_STARTED = performance.now();
  let initialEvent = new URLSearchParams(location.search).get("event_id");
  let detailRequest = 0;
  const state = {
    data: null,
    event: null,
    events: [],
    user: null,
    map: null,
    layers: {},
    eventLayers: new Map(),
    split: 50,
    compareMode: "swipe",
    blinkTimer: null,
    filter: { region: "yantai", domain: "", priority: "", tier: "" },
    regions: [],
    region: null,
    regionId: null,
    regionError: null,
    riverTargets: [],
    riverTargetError: null,
    focusPatches: [],
    selectedPatch: null,
    showAllLabels: false,
    run: (() => {
      const r = new URLSearchParams(window.location.search).get("run");
      return !r || r === "all" ? "" : r;
    })(),
    release: null,
    releasePoll: null,
    updatingRuns: false,
    manualRunSwitch: false,
    autoRunFallbackTried: false,
    layerStatus: null,
    layerJobTimer: null,
    layerPreviews: new Map(),
    lastDiff: null,
    viewer: null,
    compareItem: null,
    comparePhase: null,
    manualRegion: false,
    businessRunId: "",
    runtimeRunId: "",
    pairId: "",
    pairVersion: "",
    selectionKey: "",
    singlePhase: false,
  };

  const DECISIONS = ["需补许可", "需高分复核", "需现场核查", "非采掘变化"];
  const assist = window.YantaiAssist({ esc, api, state });
  window.SiteAssistContext = () => ({ event_id: state.event && state.event.id, case_id: state.event && state.event.case_ref });
  const PRIORITY_LABEL = { P1: "一级高优", P2: "二级关注", P3: "三级常规", Q: "资料待补" };

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function num(value, digits) {
    if (value == null || Number.isNaN(Number(value))) return "—";
    return Number(value).toFixed(digits == null ? 2 : digits);
  }

  function pct(value) {
    if (value == null) return "—";
    return (Number(value) * 100).toFixed(1) + "%";
  }

  function toast(message) {
    const el = $("yw-toast");
    el.textContent = message;
    el.classList.add("show");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.remove("show"), 3200);
  }

  function api(path, options) {
    const opt = Object.assign({ credentials: "same-origin", headers: {} }, options || {});
    opt.headers = Object.assign({ Accept: "application/json" }, opt.headers || {});
    if (opt.body && typeof opt.body !== "string" &&
        !(typeof FormData !== "undefined" && opt.body instanceof FormData)) {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(opt.body);
    }
    return fetch(path, opt).then(async (res) => {
      let data = null;
      try { data = await res.json(); } catch (_) { /* ignore */ }
      if (!res.ok) {
        const msg = (data && (data.detail || data.message)) || (res.status === 401 ? "请先登录案件工作台" : "请求失败 " + res.status);
        const err = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
        err.status = res.status;
        throw err;
      }
      return data;
    });
  }

  function priorityClass(p) {
    return String(p || "Q").toLowerCase();
  }

  // ---------------- 当前选择：region + 业务批次 + event + pair + version ----------------
  // 晚到的响应只有与当前选择完全一致才能渲染；业务批次与云端运行号分开保存。
  function currentSelection() {
    return [
      state.regionId || "",
      state.businessRunId || state.run || "",
      state.event?.id || "",
      state.pairId || "",
      state.pairVersion || "",
    ].join("|");
  }

  function selectionToken() {
    state.selectionKey = currentSelection();
    return state.selectionKey;
  }

  function selectionStillCurrent(token) {
    return token === currentSelection();
  }

  function renderReviewBar(statusText, statusKind) {
    const scene = $("yw-rb-scene");
    if (scene) {
      const item = state.compareItem;
      const phases = (item && item.phases) || [];
      scene.textContent = item
        ? "场景：" + (item.label && item.label !== item.pair_id
            ? item.label + "（" + item.pair_id + "）" : (item.pair_id || "影像对")) +
          " · " + (phases[0]?.date || "日期未知") + " → " +
          (phases.length > 1 ? (phases[phases.length - 1]?.date || "日期未知") : "无第二期") +
          " · v" + (item.version_id || "未标注")
        : "场景：未选择";
    }
    const batch = $("yw-rb-batch");
    if (batch) {
      const businessRun = state.businessRunId || state.run || state.event?.run_id || "";
      batch.textContent = "业务批次：" + (businessRun || "未指定");
    }
    const runtime = $("yw-rb-runtime");
    if (runtime) {
      runtime.textContent = "云端运行：" + (state.runtimeRunId || "未发起");
    }
    const status = $("yw-rb-status");
    if (status) {
      status.textContent = statusText || (state.singlePhase ? "单期：禁用卷帘与差值" : "—");
      status.classList.toggle("warn", statusKind === "warn");
      status.classList.toggle("ok", statusKind === "ok");
    }
  }

  function syncOperationStatus(kind, text, tone) {
    const el = $(kind === "change" ? "yw-op-change" : kind === "revision" ? "yw-op-revision" : "yw-op-agent");
    if (!el) return;
    el.textContent = text;
    el.classList.toggle("warn", tone === "warn");
    el.classList.toggle("ok", tone === "ok");
  }

  function setSinglePhase(on) {
    state.singlePhase = !!on;
    const box = $("yw-compare");
    if (box) {
      box.classList.toggle("single-phase", state.singlePhase);
      box.classList.toggle("yw-single-phase", state.singlePhase);
    }
    const blink = document.querySelector('[data-cmode="blink"]');
    if (blink) blink.disabled = state.singlePhase;
    const range = $("yw-split");
    if (range) range.disabled = state.singlePhase;
    if (state.singlePhase) {
      ["yw-overlay-dndvi", "yw-overlay-dbsi"].forEach((id) => {
        const cb = $(id);
        if (cb) {
          cb.checked = false;
          cb.disabled = true;
        }
        if (state.viewer) state.viewer.setOverlay(id === "yw-overlay-dndvi" ? "dndvi" : "dbsi", false);
      });
    }
  }

  function toggleReviewFocus(force) {
    const shell = $("yw-shell");
    if (!shell) return;
    const btn = $("yw-review-focus");
    const on = force == null ? !shell.classList.contains("review-focus") : !!force;
    shell.classList.toggle("review-focus", on);
    if (btn) btn.setAttribute("aria-pressed", String(on));
    const exit = $("yw-review-exit");
    if (exit) exit.hidden = !on;
    if (on) {
      const evidence = document.querySelector(".yw-evidence");
      if (evidence && evidence.scrollIntoView) evidence.scrollIntoView({ block: "start" });
      setTimeout(() => { if (state.viewer) { state.viewer.resize(); layoutCompare(); } }, 80);
    } else {
      setTimeout(() => { if (state.viewer) { state.viewer.resize(); layoutCompare(); } }, 80);
    }
  }

  function stateTag(text, kind) {
    return '<span class="yw-tag ' + (kind || "") + '">' + esc(text) + "</span>";
  }

  function codeHint(text) {
    return '<span class="yw-code-hint">' + esc(text) + "</span>";
  }

  function entityLead(type, id, label) {
    return '<span data-entity-type="' + esc(type) + '" data-entity-id="' + esc(id) +
      '" data-entity-label="' + esc(label || "") + '"></span>';
  }

  function layerPill(slotId, label) {
    const meta = SLOT_SHORT[slotId] || {};
    const name = label || meta.label || "图层";
    return '<span class="ent-pill" data-entity-type="layer" data-entity-id="' + esc(slotId) +
      '" data-entity-label="' + esc(name) + '" data-ent-ready="1" data-entity-no-nav="1"><span class="ent-name">' +
      esc(name) + '</span><span class="ent-id">' + esc(meta.code || slotId) + "</span></span>";
  }

  function initMap() {
    const map = L.map("yw-map", {
      zoomControl: true,
      attributionControl: false,
      preferCanvas: true,
    }).setView([37.18, 120.32], 10);
    const baseLayer = L.tileLayer("/api/tile/tdt/{z}/{x}/{y}", {
      maxZoom: 18, maxNativeZoom: 17,
      errorTileUrl: "/static/assets/tile-fallback.png",
      attribution: "",
    });
    baseLayer.addTo(map);
    // 自有 Sentinel-2 真彩色底图（scripts/basemap_build.py 生成，按发布更新）
    fetch("/api/basemap/latest").then((r) => r.json()).then((d) => {
      if (!d || !d.available) return;
      const tileOpts = {
        minZoom: d.min_zoom || 10,
        maxZoom: 18,
        maxNativeZoom: d.max_zoom || 14,
        errorTileUrl: "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7",
        attribution: "",
      };
      // 只在建图 AOI 范围内铺瓦片：视野落在 AOI 间隙时不请求不存在的瓦片。
      const s2 = L.layerGroup().addTo(map);
      fetch(`/basemap/${d.date}/manifest.json`).then((r) => (r.ok ? r.json() : null)).then((m) => {
        const aois = (m && m.aois) || [];
        if (!aois.length) {
          L.tileLayer(d.tile_url, tileOpts).addTo(s2);
          return;
        }
        aois.forEach((a) => {
          const b = a.bbox || [];
          if (b.length !== 4) return;
          L.tileLayer(d.tile_url, Object.assign({}, tileOpts, {
            bounds: [[b[1], b[0]], [b[3], b[2]]],
          })).addTo(s2);
        });
      }).catch(() => {
        L.tileLayer(d.tile_url, tileOpts).addTo(s2);
      });
      if (d.tianditu) {
        // 天地图影像注记（村镇/道路名）：单独 pane，压在影像之上、业务图层之下
        if (!map.getPane("tdtLabels")) {
          map.createPane("tdtLabels");
          map.getPane("tdtLabels").style.zIndex = "350";
        }
        L.tileLayer("/api/tile/tdt_label/{z}/{x}/{y}", {
          pane: "tdtLabels",
          maxZoom: 18, maxNativeZoom: 17,
          attribution: "",
        }).addTo(map);
      }
      // 底图常驻，不参与互斥切换；自有影像作为可叠加层，切走只隐藏叠加、不会露出白底。
      L.control.layers(
        {},
        { "自有卫星影像": s2 },
        { position: "topright", collapsed: false }
      ).addTo(map);
      const legend = L.control({ position: "bottomright" });
      legend.onAdd = () => {
        const div = L.DomUtil.create("div", "yw-basemap-date");
        div.style.cssText = "background:rgba(17,24,39,.72);color:#e5e7eb;padding:2px 7px;border-radius:4px;font-size:11px";
        div.textContent = "自有影像可用";
        div.title = "影像日期 " + d.date;
        return div;
      };
      legend.addTo(map);
    }).catch(() => {});
    state.map = map;
    window.YantaiMapBridge = { getMap: () => state.map };
    window.dispatchEvent(new CustomEvent("yantai:map-ready", { detail: { map } }));
    state.layers = {
      events: L.layerGroup().addTo(map),
      resources: L.layerGroup().addTo(map),
      rivers: L.layerGroup().addTo(map),
      riverTargets: L.layerGroup().addTo(map),
      sites: L.layerGroup().addTo(map),
      gaps: L.layerGroup().addTo(map),
    };
    $("yw-layer-events").addEventListener("change", (e) => toggleLayer("events", e.target.checked));
    $("yw-layer-resources").addEventListener("change", (e) => toggleLayer("resources", e.target.checked));
    $("yw-layer-rivers").addEventListener("change", (e) => toggleLayer("rivers", e.target.checked));
    const riverTargetToggle = $("yw-layer-river-targets");
    if (riverTargetToggle) {
      riverTargetToggle.addEventListener("change", (e) => toggleLayer("riverTargets", e.target.checked));
    }
    $("yw-layer-sites").addEventListener("change", (e) => toggleLayer("sites", e.target.checked));
    $("yw-fit").addEventListener("click", fitAll);
  }

  function toggleLayer(name, visible) {
    if (!state.map || !state.layers[name]) return;
    if (visible) state.layers[name].addTo(state.map);
    else state.map.removeLayer(state.layers[name]);
  }

  function eventColor(priority) {
    if (priority === "P1") return "#b42318";
    if (priority === "P2") return "#b54708";
    if (priority === "P3") return "#175cd3";
    return "#667085";
  }

  function renderMap() {
    const map = state.map;
    if (!map) return;
    state.layers.events.clearLayers();
    state.layers.resources.clearLayers();
    state.layers.rivers.clearLayers();
    state.layers.riverTargets.clearLayers();
    state.layers.sites.clearLayers();
    state.eventLayers.clear();

    const siteKeys = new Set();
    (state.data.analysis_sites || []).forEach((site) => {
      const b = site.bbox_wgs84;
      if (!b || b.length !== 4) return;
      const key = b.map((v) => Number(v).toFixed(3)).join(",");
      if (siteKeys.has(key)) return;
      siteKeys.add(key);
      const annual = !site.region_id;
      L.rectangle([[b[1], b[0]], [b[3], b[2]]], {
        color: annual ? "#7a5af8" : "#0f766e",
        weight: 1.5,
        fill: false,
        dashArray: annual ? "6 4" : "2 3",
      }).bindTooltip(site.place + " · " + site.method + " · " + (site.date_from || "?") + "→" + (site.date_to || "?"), { sticky: true })
        .addTo(state.layers.sites);
    });

    (state.data.rivers || []).forEach((river) => {
      const coords = (river.coords || []).map((p) => [p[0], p[1]]);
      if (coords.length > 1) {
        L.polyline(coords, { color: "#2e90fa", weight: 2, opacity: 0.7 })
          .bindTooltip(river.name + " · " + num(river.length_km, 2) + " km · 河段中心线", { sticky: true })
          .addTo(state.layers.rivers);
      }
    });

    (state.riverTargets || []).forEach((feature) => {
      if (!feature || !feature.geometry) return;
      const props = feature.properties || {};
      const color = props.target === "sand" ? "#b42318"
        : props.target === "encroach" ? "#b54708" : "#0e7090";
      const label = props.target === "sand" ? "采砂"
        : props.target === "encroach" ? "侵占" : "水体异常";
      const compliance = (props.compliance || {}).status || "待核查合规性";
      L.geoJSON(feature, {
        style: { color: color, weight: 1.5, fillColor: color, fillOpacity: 0.22 },
      }).bindPopup(
        "<b>" + esc(props.id || "河道候选") + "</b><br>" +
        esc(label) + " · " + esc(props.subtype || "") + " · " + esc(props.tier || "") + "<br>" +
        "面积 " + num(props.area_ha, 3) + " ha · 排序分 " + num(props.rank_score, 1) + "<br>" +
        "<span style='color:#667085'>" + esc(compliance) + "<br>" +
        "排序分不是违法概率；需许可红线与现场核查。</span>"
      ).addTo(state.layers.riverTargets);
    });

    (state.data.resources || []).forEach((res) => {
      const icon = L.divIcon({
        className: "",
        html: '<span class="yw-res-icon ' + (res.id === "RS-Q-001" ? "rs" : "quarry") + '"></span>',
        iconSize: [10, 10], iconAnchor: [5, 5],
      });
      L.marker([res.lat, res.lon], { icon: icon })
        .bindPopup("<b>" + esc(res.name || res.id) + "</b><br>" + esc(res.type || "") + "<br>" + esc(res.status || "") + "<br><span style='color:#667085'>" + esc(res.note || "") + "</span>")
        .addTo(state.layers.resources);
    });

    (state.data.events || []).forEach((event) => {
      let layer = null;
      const color = eventColor(event.priority);
      if (event.geometry && event.geometry.type) {
        layer = L.geoJSON(event.geometry, {
          style: { color: color, weight: 2, fillColor: color, fillOpacity: 0.15, dashArray: event.priority === "Q" ? "4 3" : null },
        });
      } else if (event.center_lonlat) {
        const icon = L.divIcon({
          className: "",
          html: '<span class="yw-event-icon" style="background:' + color + '"></span>',
          iconSize: [18, 18], iconAnchor: [9, 9],
        });
        layer = L.marker([event.center_lonlat[1], event.center_lonlat[0]], { icon: icon });
      }
      if (!layer) return;
      layer.bindTooltip(event.title + " · " + PRIORITY_LABEL[event.priority], { sticky: true });
      layer.on("click", () => selectEvent(event.id, false));
      layer.addTo(state.layers.events);
      state.eventLayers.set(event.id, layer);
      if (event.center_lonlat) {
        const marker = L.circleMarker([event.center_lonlat[1], event.center_lonlat[0]], {
          radius: 6, color: "#fff", weight: 2, fillColor: color, fillOpacity: 0.95,
        }).addTo(state.layers.events);
        marker.bindTooltip(event.priority + " · " + event.title, { permanent: true, direction: "right", offset: [7, 0], className: "yw-map-label" });
        marker.on("click", () => selectEvent(event.id, false));
      }
    });
  }

  function fitAll() {
    if (!state.map) return;
    const bounds = L.latLngBounds([]);
    (state.data.events || []).forEach((event) => {
      if (event.bbox) bounds.extend([[event.bbox[1], event.bbox[0]], [event.bbox[3], event.bbox[2]]]);
      else if (event.center_lonlat) bounds.extend([event.center_lonlat[1], event.center_lonlat[0]]);
    });
    (state.data.resources || []).forEach((res) => bounds.extend([res.lat, res.lon]));
    (state.data.analysis_sites || []).forEach((site) => {
      const b = site.bbox_wgs84;
      if (b && b.length === 4) bounds.extend([[b[1], b[0]], [b[3], b[2]]]);
    });
    if (bounds.isValid()) state.map.fitBounds(bounds, { padding: [20, 20], maxZoom: 12 });
    else state.map.setView([37.18, 120.32], 9);
  }

  function selectEvent(id, fromMap, initial) {
    const event = state.events.find((e) => e.id === id);
    if (!event) return;
    const changed = state.event?.id !== id;
    state.event = event;
    state.businessRunId = event.run_id || state.run || "";
    if (changed) {
      // 切事件清空原点位、旧统计、旧答复与关联更正，避免串事件回填。
      state.runtimeRunId = "";
      state.pairId = "";
      state.pairVersion = "";
      state.selectedPatch = null;
      state.focusPatches = [];
      clearStats();
      materialState.change = "";
      hidePatchPopover();
    }
    selectionToken();
    renderReviewBar("", "");
    const url = new URL(location.href);
    if (url.searchParams.has("event_id")) {
      url.searchParams.set("event_id", id);
      history.replaceState({}, "", url);
    }
    document.querySelectorAll(".yw-event-card").forEach((el) => {
      el.classList.toggle("selected", el.dataset.id === id);
    });
    const layer = state.eventLayers.get(id);
    if (layer) {
      try {
        const maxZoom = initial ? 12 : 15;
        if (layer.getBounds) state.map.fitBounds(layer.getBounds(), { padding: [26, 26], maxZoom: maxZoom });
        else if (layer.getLatLng) state.map.setView(layer.getLatLng(), initial ? 12 : 14);
      } catch (_) { /* ignore */ }
    }
    if (state.user) {
      $("yw-detail").innerHTML = '<p class="yw-block" role="status">正在读取事件 ' + esc(id) + ' 的研判记录…</p>';
      refreshEvent(id).catch((err) => {
        if (state.event?.id !== id) return;
        $("yw-detail").innerHTML = '<div class="yw-block" role="alert">无法加载研判记录。' + esc(err.message) +
          ' <button class="yw-btn" id="yw-retry-detail">重新读取</button></div>';
        $("yw-retry-detail").onclick = () => selectEvent(id, true);
      });
    } else renderDetail();
    if (event.region_id && state.regions.length) {
      setRegion(event.region_id, { focus: event.focus_patches || [] });
    } else if (!event.region_id) {
      // 多源/河道事件无本地 Sentinel-2 静态对时，切到实时双瓦片卷帘比对（天地图影像 vs 高分卫星瓦片）。
      state.focusPatches = [];
      state.region = null;
      state.regionId = null;
      renderLiveCompare(event);
    } else {
      state.focusPatches = [];
      if (state.region) renderRegionEvidence();
    }
    if (!fromMap && window.innerWidth <= 900) switchView("detail");
  }

  function renderQueue() {
    const list = $("yw-event-list");
    const domain = state.filter.domain;
    const priority = state.filter.priority;
    const tier = state.filter.tier || "";
    const events = (state.data.events || []).filter((e) =>
      (!domain || e.domain === domain) && (!priority || e.priority === priority) &&
      (!tier || e.verification_tier === tier));
    state.events = events;
    $("yw-event-count").textContent = String(events.length);
    $("yw-queue-sub").textContent = events.length + " 条 · 按业务优先级排序";
    if (!events.length) {
      list.innerHTML = '<p style="padding:12px;color:#667085;font-size:11px">当前筛选没有事件；不把空列表当作“无异常”。</p>';
      return;
    }
    list.innerHTML = events.map((event) => {
      const tags = [
        stateTag(event.activity_status || "—", event.activity_status === "无法判断" ? "gray" : "warn"),
        stateTag(event.compliance_status || "—", /缺资料|暂不评估|许可待核/.test(event.compliance_status || "") ? "warn" : "gray"),
        stateTag(event.lifecycle || "—", event.lifecycle === "已排除" ? "ok" : "gray"),
        event.evidence_tier ? stateTag("证据 " + event.evidence_tier, evidenceTierKind(event.evidence_tier)) : "",
        event.rank_score_continuous == null ? "" :
          stateTag("细排 " + num(event.rank_score_continuous, 1) + " · 覆盖 " +
            Math.round(Number(event.evidence_coverage || 0) * 100) + "%", "gray"),
      ].join("");
      return '<button type="button" class="yw-event-card ' + priorityClass(event.priority) +
        (state.event?.id === event.id ? ' selected' : '') + '" data-id="' + esc(event.id) + '">' +
        '<div class="yw-event-top"><span class="yw-priority ' + priorityClass(event.priority) + '">' + esc(PRIORITY_LABEL[event.priority] || "资料待补") + codeHint(event.priority || "") + '</span>' +
        '<span class="yw-tag">' + esc(event.domain_label || "") + '</span></div>' +
        '<h3>' + entityLead("event", event.id, event.title) + '</h3>' +
        '<p>' + esc(event.subtitle || "") + '</p>' +
        '<div class="yw-event-tags">' + tags + '</div></button>';
    }).join("");
    list.querySelectorAll(".yw-event-card").forEach((el) => {
      el.addEventListener("click", () => selectEvent(el.dataset.id, false));
    });
  }

  const SLOT_SHORT = {
    L1_optical_change: { label: "光学影像变化", code: "L1" },
    L2_dynamic_lulc: { label: "动态农田识别", code: "L2" },
    L3_alphaearth_emb: { label: "多模态语义", code: "L3" },
    L4_sar_insar: { label: "雷达形变", code: "L4" },
    L5_terrain_dem: { label: "地形坡度", code: "L5" },
    L6_history_night: { label: "历史老坑夜光", code: "L6" },
    L7_highres_verify: { label: "高分复核", code: "L7" },
    L8_permits_boundary: { label: "许可红线", code: "L8" },
  };

  function renderSlotPills() {
    const box = $("yw-ds-slots");
    if (!box) return;
    const layers = ((state.layerStatus || (state.data && state.data.layers) || {}).layers) || [];
    if (!layers.length) {
      box.innerHTML = '<span class="yw-ds-slot pending">L1–L8 状态读取中…</span>';
      return;
    }
    box.innerHTML = layers.map((item) => {
      const status = item.status || "missing";
      const tip = (item.label || item.slot_id || "") + " · " + (item.status_label || "未接入") +
        (item.data_date ? " · 数据日期 " + item.data_date : "") +
        (item.active_version ? " · 版本 " + item.active_version : "") +
        ((item.files || []).length ? " · " + (item.files || []).length + " 个文件" : "");
      return '<button type="button" class="yw-ds-slot ' + esc(status) + '" data-slot="' + esc(item.slot_id) +
        '" title="' + esc(tip) + '">' + layerPill(item.slot_id, (SLOT_SHORT[item.slot_id] || {}).label) + "</button>";
    }).join("");
    box.querySelectorAll("[data-slot]").forEach((el) => {
      el.addEventListener("click", openLayerDrawer);
    });
  }

  function renderCoverage() {
    const cov = state.data.overview.coverage || {};
    const bcov = state.data.overview.behavior_coverage || null;
    const gaps = cov.gaps || [];
    const ratio = cov.valid_ratio == null ? null : Math.max(0, Math.min(1, Number(cov.valid_ratio)));
    const age = cov.observation_age_days == null ? "年龄未知" : cov.observation_age_days + " 天前";
    $("yw-covered").textContent = num(cov.valid_area_km2, 1) + " km²";
    $("yw-latest").textContent = cov.latest_observation || "—";
    $("yw-coverage").innerHTML =
      '<div class="yw-ds-bar-row"><span>有效观测覆盖率</span><b>' + pct(cov.valid_ratio) + "</b></div>" +
      '<div class="yw-ds-bar" role="img" aria-label="有效观测覆盖率 ' + pct(cov.valid_ratio) + '"><i style="width:' +
        (ratio == null ? 0 : (ratio * 100).toFixed(1)) + '%"></i></div>' +
      '<div class="yw-ds-kv">' +
        "<span>有效面积<b>" + num(cov.valid_area_km2, 1) + " / " + num(cov.monitored_area_km2, 1) + " km²</b></span>" +
        "<span>最近有效成像<b>" + esc(cov.latest_observation || "—") + "</b>（" + age + "）</span>" +
        "<span>基线<b>" + esc(cov.baseline || "—") + "</b></span>" +
        "<span>数据台账<b>" + ((state.data.catalog && state.data.catalog.scenes) || []).length + " 景</b> · 配准 " +
          esc(((state.data.catalog || {}).quality || {}).registration_error || "未评估") + "</span>" +
      "</div>" +
      '<p class="yw-ds-note">缺测像元不按 0 计；地图上淡红轮廓是最近历史实测补齐的缺测区，悬停可看补齐日期与原因。</p>';

    renderSlotPills();

    const detailParts = [];
    const ms = cov.multisource || {};
    const wide = ms.wide_10m;
    const insar = ms.insar_coherent;
    const hr = ms.hr_review;
    if (wide) detailParts.push("<div>· GEE 广域 10 m 初筛 <b>" + esc(wide.run_id || "") + "</b>：" +
      (wide.candidate_count == null ? "—" : wide.candidate_count) + " 个候选 / " +
      num(wide.candidate_area_km2, 3) + " km² 候选面积</div>");
    if (insar) detailParts.push("<div>· CDSE InSAR 相干覆盖 <b>" + esc(insar.run_id || "") + "</b>：" +
      num(insar.coherent_area_km2, 2) + " km²（相干比 " + pct(insar.coherent_ratio) + "）</div>");
    if (hr) detailParts.push("<div>· 高分复核 <b>" + esc(hr.run_id || "") + "</b>：" +
      (hr.patch_events || 0) + " 个图斑 / 已判读 " + (hr.reviewed_events || 0) +
      " 个 / 样本 " + (hr.verified_labels || 0) + " 条</div>");

    const boundary = $("yw-ds-boundary");
    if (boundary) {
      boundary.innerHTML = (bcov ? "可监测行为 <b>" + bcov.runnable + " / " + bcov.total + "</b> 类可运行" : "") +
        (bcov ? ' · <button type="button" class="yw-ds-link" id="yw-plan-inline">看分类型方法</button>' : "") +
        (gaps.length ? " · 已知资料缺口 <b>" + gaps.length + "</b> 项" : "") +
        '<span class="yw-ds-boundary-note">许可/水文台账未接入时，合规状态保持“待核”，不越权定性违法。</span>';
      const planBtn = $("yw-plan-inline");
      if (planBtn) planBtn.onclick = (e) => {
        e.preventDefault();
        if (window.SiteNav) window.SiteNav.about();
      };
    }

    const gapCount = $("yw-ds-gap-count");
    if (gapCount) gapCount.textContent = String(gaps.length);
    $("yw-ds-gaps").innerHTML =
      (gaps.length ? gaps.map((g) => '<div class="yw-ds-gap-item"><b>' + esc(g.area) + "</b><i>" +
        esc(g.status) + "</i><span>" + esc(g.reason) + "</span></div>").join("")
        : '<p class="yw-ds-note">后端未返回缺口清单。</p>') +
      (detailParts.length ? '<div class="yw-ds-ms">' + detailParts.join("") +
        "<span>三类覆盖口径不同，禁止相加。</span></div>" : "") +
      (cov.rule_candidate_note ? '<p class="yw-ds-note">' + esc(cov.rule_candidate_note) + "</p>" : "") +
      (cov.rule_candidates != null ? '<p class="yw-ds-note">规则候选 <b>' + (cov.rule_candidates || 0) +
        "</b> 个；异常像元面积 " + num(cov.rule_candidate_area_ha, 1) + " ha，图斑合计 " +
        (cov.patch_area_ha == null ? "—" : num(cov.patch_area_ha, 1)) + " ha；候选未独立验证。</p>" : "") +
      (cov.scope_note ? '<p class="yw-ds-note warn">' + esc(cov.scope_note) + "</p>" : "") +
      (cov.threshold_note ? '<p class="yw-ds-note warn">' + esc(cov.threshold_note) + "</p>" : "") +
      '<p><button type="button" class="yw-ds-link" id="yw-ds-open-layers">打开数据更新与图层管理</button></p>';
    const openLayers = $("yw-ds-open-layers");
    if (openLayers) openLayers.onclick = openLayerDrawer;

    renderFunnel();
  }

  function lifecycleCounts() {
    const out = {};
    ((state.data && state.data.events) || []).forEach((e) => {
      const key = e.lifecycle || "—";
      out[key] = (out[key] || 0) + 1;
    });
    return out;
  }

  function renderFunnel() {
    const cov = (state.data && state.data.overview && state.data.overview.coverage) || {};
    const counts = (state.data && state.data.overview && state.data.overview.counts) || {};
    if ($("ywf-obs")) {
      $("ywf-obs").textContent = num(cov.valid_area_km2, 1) + " km² · 有效 " + pct(cov.valid_ratio);
      $("ywf-obs-sub").textContent = "基线 " + (cov.baseline || "—") +
        " → 最近 " + (cov.latest_observation || "—");
    }
    if ($("ywf-supp")) {
      const rules = Number(cov.rule_candidates || 0);
      const note = String(cov.rule_candidate_note || "");
      const entered = Number((/只有\s*(\d+)\s*条/.exec(note) || [])[1] || 2);
      const suppressed = rules > entered ? Math.max(0, Math.round((1 - entered / rules) * 100)) : null;
      $("ywf-supp").textContent = suppressed == null ? "—" : "已过滤 " + suppressed + "%";
      $("ywf-supp-sub").textContent = "规则候选 " + rules + " → 农田/大棚/云影抑制后入队 " + entered + " 条";
    }
    if ($("ywf-level")) {
      $("ywf-level").textContent = "一级 " + (counts.p1 || 0) + " · 二级 " + (counts.p2 || 0) +
        " · 三级 " + (counts.p3 || 0);
    }
    document.querySelectorAll("#ywf-level-chips button").forEach((btn) => {
      const p = btn.dataset.priority;
      const b = btn.querySelector("b");
      if (b) b.textContent = counts[p.toLowerCase()] == null ? "—" : counts[p.toLowerCase()];
      btn.classList.toggle("active", state.filter.priority === p);
    });
    if ($("ywf-disp")) {
      const lc = lifecycleCounts();
      const pending = (lc["待复核"] || 0) + (lc["待研判"] || 0) + (lc["待核查"] || 0) +
        (lc["待补资料"] || 0) + (lc["待排除"] || 0);
      const excluded = lc["已排除"] || 0;
      const transferred = (state.data.events || []).filter((e) => e.case_ref).length;
      $("ywf-disp").textContent = "转办 " + transferred + " · 待处置 " + pending;
      $("ywf-disp-sub").textContent = "已排除误报 " + excluded;
    }
  }

  function daysBetween(from, to) {
    if (!from || !to) return null;
    const a = Date.parse(from + "T00:00:00Z");
    const b = Date.parse(to + "T00:00:00Z");
    if (Number.isNaN(a) || Number.isNaN(b)) return null;
    return Math.round((b - a) / 86400000);
  }

  function spanText(days) {
    if (days == null) return "间隔未知";
    return days + " 天 · " + (days / 365.25).toFixed(2) + " 年";
  }

  function renderObsSpan(items) {
    const el = $("yw-obs-span");
    if (!el) return;
    const obs = (items || []).filter((o) => o && o.acquired_at);
    if (obs.length < 2) {
      el.innerHTML = '<p class="yw-span-total">有效观测不足两期，算不出真实间隔；不填默认天数。</p>';
      return;
    }
    const segs = [];
    for (let i = 1; i < obs.length; i += 1) {
      const days = daysBetween(obs[i - 1].acquired_at, obs[i].acquired_at);
      if (days == null || days <= 0) continue;
      segs.push({ days, to: obs[i].acquired_at });
    }
    if (!segs.length) {
      el.innerHTML = '<p class="yw-span-total">观测日期无法解析，未计算间隔。</p>';
      return;
    }
    const first = obs[0].acquired_at;
    const last = obs[obs.length - 1].acquired_at;
    const total = daysBetween(first, last);
    const parts = ['<div class="yw-span-row"><span class="yw-span-node"><i></i>' + esc(first) + "</span>"];
    segs.forEach((s) => {
      parts.push('<span class="yw-span-seg" style="flex:' + s.days + '" title="' + esc(spanText(s.days)) + '"><b>' + esc(spanText(s.days)) + "</b></span>");
      parts.push('<span class="yw-span-node"><i></i>' + esc(s.to) + "</span>");
    });
    parts.push("</div>");
    parts.push('<p class="yw-span-total">共 <b>' + obs.length + "</b> 期有效观测，总跨度 <b>" + esc(spanText(total)) +
      "</b>；按真实观测日期逐段计算，下一期未排期时不推算天数。</p>");
    el.innerHTML = parts.join("");
  }

  function renderRiverMatrix(segments) {
    const allDates = [];
    segments.forEach((seg) => (seg.observations || []).forEach((obs) => {
      if (obs && obs.date && allDates.indexOf(obs.date) < 0) allDates.push(obs.date);
    }));
    allDates.sort();
    const shown = allDates.slice(-24);
    const omitted = allDates.length - shown.length;
    if (!shown.length) {
      $("yw-matrix-body").innerHTML = '<p class="yw-note">GEE 河道观测文件存在，但没有逐景日期；不补日期、不补 0。</p>';
      return;
    }
    const head = shown.map((d) => '<th title="' + esc(d) + '">' + esc(d.slice(5)) + "</th>").join("");
    const rows = segments.map((seg) => {
      const byDate = {};
      (seg.observations || []).forEach((obs) => { if (obs && obs.date) byDate[obs.date] = obs; });
      const cells = shown.map((d) => {
        const obs = byDate[d];
        if (!obs) return '<td class="gap" title="' + esc(d + " 缺测") + '">缺测</td>';
        const status = obs.status || "gap";
        const text = status === "valid" ? "有效" : (status === "degraded" ? "降级" : "缺测");
        const title = d + " · " + text +
          (obs.valid_ratio == null ? "" : " · 有效比 " + num(obs.valid_ratio, 2)) +
          (obs.cloud_pct == null ? "" : " · 云 " + num(obs.cloud_pct, 1) + "%") +
          (obs.scene_id ? " · " + obs.scene_id : "") + "；只表达观测有无";
        return '<td class="' + esc(status) + '" title="' + esc(title) + '">' + text + "</td>";
      }).join("");
      return "<tr><th>" + esc(seg.name || seg.id) + "</th>" + cells + "</tr>";
    }).join("");
    const summary = segments.map((seg) => esc(seg.name || seg.id) + " 有效 " +
      (seg.valid_days || 0) + " / 降级 " + (seg.degraded_days || 0) + " / 缺测 " +
      (seg.gap_days || 0) + (seg.max_gap_days == null ? "" : "，最长空窗 " + seg.max_gap_days + " 天")).join("；");
    $("yw-matrix-body").innerHTML =
      '<table class="yw-matrix-table"><thead><tr><th>河段</th>' + head + "</tr></thead><tbody>" +
      rows + "</tbody></table>" +
      '<p class="yw-matrix-note">绿=有效（有效像元比≥0.80）、黄=降级（0.30–0.80）、灰=缺测（<0.30 或无过境）。' +
      (omitted > 0 ? "仅显示最近 24 个日期，另有 " + omitted + " 个更早日期未展开。" : "") +
      summary + "。观测有无不等于存在/不存在采砂。</p>";
  }

  function renderObservations() {
    const track = $("yw-obs-track");
    const matrix = $("yw-matrix");
    const span = $("yw-obs-span");
    const isRiver = Boolean(state.event && state.event.domain === "river");
    const segments = (state.data && state.data.river_observations) || [];
    matrix.hidden = !isRiver && !segments.length;
    if (segments.length) {
      renderRiverMatrix(segments);
    }
    if (isRiver) {
      if (span) span.innerHTML = "";
      if (segments.length) {
        track.innerHTML = segments.map((seg) =>
          '<div class="yw-obs ' + (seg.valid_days ? "valid" : "gap") + '"><b>' +
          esc(seg.name || seg.id) + '</b><span>有效 ' + (seg.valid_days || 0) +
          " 期 · 降级 " + (seg.degraded_days || 0) + " 期 · 缺测 " + (seg.gap_days || 0) +
          '</span><em>最长空窗 ' + (seg.max_gap_days == null ? "未知" : seg.max_gap_days + " 天") +
          " · 观测有无不等于是否有采砂</em></div>").join("");
      } else {
        const dates = ["2023-11-02", "2025-11-21", "2026-11-11"];
        const rows = (state.data.rivers || []).map((river) =>
          "<tr><th>" + esc(river.name) + "</th>" +
          dates.map(() => '<td class="gap" title="未接入逐景观测">缺测</td>').join("") + "</tr>").join("");
        $("yw-matrix-body").innerHTML =
          '<table class="yw-matrix-table"><thead><tr><th>河段</th>' +
          dates.map((d) => "<th>" + esc(d) + "</th>").join("") + "</tr></thead><tbody>" + rows + "</tbody></table>" +
          '<p class="yw-note">矩阵只表达观测有无；尚未接入已验收的逐景观测，因此全部为缺测，不作为“无采砂”。</p>';
        track.innerHTML = '<div class="yw-obs gap"><b>未建立有效观测</b><span>大沽夹河监测段</span><em>未取得许可、水文与逐景影像；不计入采砂告警</em></div>' +
          '<div class="yw-obs gap"><b>缺水位/流量</b><span>无法排除洪水冲淤</span><em>未接入水文台账</em></div>' +
          '<div class="yw-obs gap"><b>缺管理范围</b><span>河段中心线非法定边界</span><em>不生成违法结论</em></div>' +
          '<div class="yw-obs gap"><b>能力边界</b><span>10 m 光学</span><em>窄河段/小船不可靠</em></div>';
      }
      return;
    }
    const items = state.data.observations || [];
    track.innerHTML = items.map((obs, i) => {
      const cls = i === 2 ? "valid" : (i === 1 ? "mid" : "valid");
      const tag = i === 0 ? " · 基线" : (i === 1 ? " · 严格阈值未检出" : " · 当前期");
      return '<div class="yw-obs ' + cls + '"><b>' + esc(obs.acquired_at) + tag + '</b>' +
        '<span>' + esc(obs.sensor) + " · " + esc(obs.status) + '</span>' +
        '<em>' + (obs.quality_note || "") + '</em></div>';
    }).join("");
    renderObsSpan(items);
  }

  function setCompareMode(mode) {
    state.compareMode = mode === "blink" ? "blink" : "swipe";
    document.querySelectorAll("[data-cmode]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.cmode === state.compareMode);
    });
    if (state.viewer) state.viewer.setMode(state.compareMode);
  }

  function setSplit(value) {
    state.split = Math.max(0, Math.min(100, Number(value)));
    if (state.viewer) state.viewer.setSplit(state.split);
  }

  function signed(value, digits) {
    if (value == null || Number.isNaN(Number(value))) return "—";
    const n = Number(value);
    return (n > 0 ? "+" : "") + n.toFixed(digits == null ? 3 : digits);
  }

  function isPriority(patch) {
    return Number(patch.rule_score) >= 0.7 || Number(patch.area_ha) >= 2;
  }

  function ringsToPath(rings) {
    return (rings || []).map((ring) => {
      if (!ring || !ring.length) return "";
      return "M" + ring.map((pt) => pt[0] + " " + pt[1]).join("L") + "Z";
    }).join("");
  }

  function renderRelease(status) {
    const chip = $("yw-release");
    if (!chip) return;
    const active = status && status.active_run_id;
    const manifest = (status && status.active_manifest) || {};
    chip.textContent = active
      ? active + (manifest.source_as_of ? " · " + manifest.source_as_of : "")
      : "—";
    const activeWarning = status && status.active_warning_run_id;
    const parts = [manifest.trigger ? ("触发：" + manifest.trigger) : "准实时版本"];
    if (active && activeWarning && active !== activeWarning) {
      parts.push("当前预警队列：" + activeWarning);
    }
    chip.title = parts.join("；");
  }

  function hideNrtNotice() {
    const el = $("yw-nrt-notice");
    if (el) el.hidden = true;
  }

  function showNrtNotice(status, previous) {
    const el = $("yw-nrt-notice");
    if (!el) return;
    const manifest = (status && status.active_manifest) || {};
    $("yw-nrt-text").textContent = "发现新数据版本 " +
      (status.active_run_id || "") +
      (manifest.source_as_of ? "（影像 " + manifest.source_as_of + "）" : "") +
      (previous && previous.active_run_id ? "；当前查看的是 " + previous.active_run_id : "");
    el.hidden = false;
  }

  async function fetchRelease(initial) {
    try {
      const status = await api("/api/yantai/releases");
      const previous = state.release;
      state.release = status;
      renderRelease(status);
      renderRuns();
      if (!initial && previous && status.active_run_id &&
          status.active_run_id !== previous.active_run_id) {
        showNrtNotice(status, previous);
      }
    } catch (_) {
      // 版本接口失败不阻断主页面；不显示“最新”。
    }
  }

  const SLOT_LABELS = {
    yantai_full_land: "全域监测",
    yantai_full_river: "河道监测",
    special_mining_belt: "矿带专项",
    special_verified_2025: "2025 核验",
  };

  function slotLabelsByRun() {
    const map = {};
    const slots = (state.release && state.release.slots) || {};
    Object.keys(slots).forEach((slot) => {
      const entry = slots[slot] || {};
      if (entry.active_run_id) map[entry.active_run_id] = SLOT_LABELS[slot] || slot;
    });
    return map;
  }

  function renderRuns() {
    const sel = $("yw-run");
    if (!sel) return;
    const pack = state.data.runs || {};
    const runs = pack.items || [];
    const bases = new Set(pack.base_runs || []);
    const slotOf = slotLabelsByRun();
    const seen = new Set(["all", "base"]);
    const opts = ['<option value="all">全部运行</option>',
      '<option value="base">P07 / 2025 v2（原版事件）</option>'];
    const slotOrder = ["全域监测", "矿带专项", "河道监测", "2025 核验"];
    const ordered = runs.slice().sort((a, b) => {
      const ia = slotOrder.indexOf(slotOf[a.run_id]);
      const ib = slotOrder.indexOf(slotOf[b.run_id]);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
    });
    ordered.forEach((run) => {
      const id = run.run_id;
      if (!id || seen.has(id) || bases.has(id)) return;
      if (run.kind !== "warning_events") return;
      seen.add(id);
      const slot = slotOf[id];
      const bits = [];
      if (slot) bits.push("【" + slot + "】");
      bits.push(id);
      if (run.source_as_of) bits.push(run.source_as_of);
      if (run.candidate_count != null) bits.push(run.candidate_count + " 条");
      opts.push('<option value="' + esc(id) + '">' + esc(bits.join(" · ")) + "</option>");
    });
    state.updatingRuns = true;
    sel.innerHTML = opts.join("");
    sel.value = state.run || "all";
    if (sel.value !== (state.run || "all")) sel.value = "all";
    sel.dataset.appliedRun = state.run || "all";
    setTimeout(() => { state.updatingRuns = false; }, 0);
  }

  function renderRegionOptions() {
    const sel = $("yw-region");
    if (!sel) return;
    if (!state.regions.length) {
      sel.innerHTML = '<option value="">无可用样区</option>';
      sel.disabled = true;
      return;
    }
    sel.disabled = false;
    sel.innerHTML = state.regions.map((region) => {
      const dates = region.dates || {};
      const range = dates.base && dates.now ? dates.base + "→" + dates.now : "日期未知";
      const span = region.span && region.span.days != null ? " · " + region.span.days + " 天" : "";
      return '<option value="' + esc(region.id) + '">' + esc(region.label) + " · " +
        esc(range) + span + "（" + (region.patch_count || 0) + " 图斑）</option>";
    }).join("");
    if (state.regionId) sel.value = state.regionId;
    sel.title = "只列出本地同时具备基线与当前影像的样区";
    renderSiteChips();
  }

  function renderSiteChips() {
    const box = $("yw-sites");
    if (!box) return;
    const sites = (state.data && state.data.analysis_sites) || [];
    if (!sites.length) { box.innerHTML = ""; return; }
    box.innerHTML = '<span class="yw-sites-label">已分析地点</span>' + sites.map((site) => {
      const active = site.region_id && site.region_id === state.regionId;
      const count = site.result_count == null ? "—" : site.result_count;
      const period = site.date_from && site.date_to
        ? site.date_from.slice(0, 7) + "→" + site.date_to.slice(0, 7)
        : "日期未知";
      const title = [site.place, site.role, site.method, period,
        site.span_days == null ? "间隔未知" : site.span_days + " 天",
        site.result_count + " 个候选",
        site.mine_candidate_count == null ? "" : "mine_candidate " + site.mine_candidate_count + " 个 / " + num(site.mine_candidate_area_ha, 2) + " ha",
        site.note || ""].filter(Boolean).join(" · ");
      return '<button type="button" class="yw-site-chip' + (active ? " active" : "") +
        (site.region_id ? "" : " annual") + '" data-site="' + esc(site.id) + '" title="' + esc(title) + '">' +
        esc(site.place) +
        (site.span_days == null ? "" : ' <span class="yw-chip-span">' + site.span_days + " 天</span>") +
        ' <b>' + esc(count) + "</b>" +
        (site.region_id ? "" : ' <i>年度</i>') + "</button>";
    }).join("");
    box.querySelectorAll(".yw-site-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        const site = sites.find((s) => s.id === btn.dataset.site);
        if (!site) return;
        if (site.region_id) {
          setRegion(site.region_id);
          return;
        }
        const open2025 = $("yw-2025-open");
        if (open2025) open2025.click();
        toast(site.place + " 为 2025 全年时序分析，没有成对真彩影像；已在“2025 全年分析”中打开候选。");
      });
    });
  }

  function setRegion(id, options) {
    const opts = options || {};
    if (opts.manual) state.manualRegion = true;
    let region = state.regions.find((r) => r.id === id);
    if (!region) region = state.regions[0];
    if (!region) return;
    state.region = region;
    state.regionId = region.id;
    state.focusPatches = (opts.focus || []).filter((pid) =>
      (region.patches || []).some((p) => p.id === pid));
    state.selectedPatch = null;
    state.showAllLabels = false;
    state.pairId = "";
    state.pairVersion = "";
    clearStats();
    selectionToken();
    const sel = $("yw-region");
    if (sel) sel.value = region.id;
    const showAll = $("yw-show-all");
    if (showAll) showAll.checked = false;
    togglePatchPanel(false);
    hidePatchPopover();
    renderRegionEvidence();
    renderSiteChips();
  }

  function togglePatchPanel(force) {
    const panel = $("yw-patch-panel");
    const btn = $("yw-toggle-list");
    if (!panel || !btn) return;
    const show = force == null ? panel.hidden : !!force;
    panel.hidden = !show;
    btn.setAttribute("aria-expanded", show ? "true" : "false");
    if (show) updatePatchRows();
  }

  // ---------------- 同步影像精查：统一清单 + 单视图 Canvas 卷帘 ----------------
  const pairCache = new Map();
  let pairSeq = 0;
  let statsSeq = 0;
  let statsAbort = null;

  const PAIR_STATUS_LABEL = {
    ready_pair: "双期就绪", preview_only: "旧预览（仅目视）", single_phase: "单期可用",
    geometry_only: "仅有位置", registration_failed: "配准未达标", low_coverage: "共同覆盖不足",
  };

  function ringsFromUtm(geometry) {
    if (!geometry) return [];
    const polygons = geometry.type === "Polygon"
      ? [geometry.coordinates] : (geometry.coordinates || []);
    const rings = [];
    polygons.forEach((poly) => (poly || []).forEach((ring) => {
      if (ring && ring.length >= 3) {
        rings.push(ring.map((pt) => [Number(pt[0]), Number(pt[1])]));
      }
    }));
    return rings;
  }

  function fetchPair(pairId) {
    if (!pairId) return Promise.resolve(null);
    if (!pairCache.has(pairId)) {
      pairCache.set(pairId, api("/api/yantai/imagery/pairs/" + encodeURIComponent(pairId))
        .catch((err) => {
          if (err && err.status === 404) return null;
          throw err;
        }));
    }
    return pairCache.get(pairId);
  }

  function pairScene(item, base, now) {
    const phases = item.phases || [];
    const first = base || phases[0];
    const last = now || phases[phases.length - 1];
    if (!first || !last) return null;
    const layers = item.layers || {};
    const spec = (phase) => ({
      role: phase.role,
      date: phase.date,
      sensor: phase.sensor || "S2",
      url: phase.image || (phase.role === "base" ? layers.before_rgb : layers.after_rgb),
      bounds: phase.bounds_utm || item.extent_bounds_utm,
      gsd: 10,
    });
    return {
      pairId: item.pair_id,
      label: item.label || item.pair_id,
      kind: item.kind,
      status: item.status,
      quantReady: !!item.quant_ready,
      singlePhase: phases.length < 2,
      versionId: item.version_id,
      gsd: 10,
      aoi: item.aoi_bounds_utm,
      extent: item.extent_bounds_utm,
      expanded: item.kind === "region_pair" && item.status === "ready_pair",
      phases: [spec(first), spec(last)],
      overlays: {
        d_ndvi: layers.d_ndvi || null,
        d_bsi: layers.d_bsi || null,
        mask_base: layers.mask_base || null,
        mask_now: layers.mask_now || null,
      },
    };
  }

  function patchSpec(region) {
    const patches = (region && region.patches) || [];
    const ranked = patches.slice().sort((a, b) =>
      Number(b.area_ha || 0) - Number(a.area_ha || 0));
    const labelled = new Set(ranked.slice(0, 8).map((patch) => patch.id));
    return patches.map((patch) => ({
      id: patch.id,
      rings_utm: ringsFromUtm(patch.geometry_utm),
      center_utm: patch.center_utm || null,
      priority: isPriority(patch),
      label: labelled.has(patch.id),
    }));
  }

  function applyOverlayAvailability(item) {
    const layers = (item && item.layers) || {};
    const single = !!item && (item.phases || []).length < 2;
    [["yw-overlay-dndvi", "d_ndvi"], ["yw-overlay-dbsi", "d_bsi"]].forEach(([id, key]) => {
      const box = $(id);
      if (!box) return;
      box.disabled = single || !layers[key];
      if (single || !layers[key]) {
        box.checked = false;
        if (state.viewer) state.viewer.setOverlay(key === "d_ndvi" ? "dndvi" : "dbsi", false);
      }
    });
    const mask = $("yw-overlay-mask");
    if (mask) {
      mask.disabled = !layers.mask_base;
      if (!layers.mask_base) mask.checked = false;
      if (state.viewer) state.viewer.setOverlay("mask", !!(layers.mask_base && mask.checked));
    }
  }

  function fillPhaseSelectors(item, base, now) {
    const baseSel = $("yw-phase-base");
    const nowSel = $("yw-phase-now");
    if (!baseSel || !nowSel) return;
    const phases = (item && item.phases) || [];
    const options = phases.map((phase) =>
      '<option value="' + esc(phase.role) + '">' + esc((phase.date || "日期未知") +
        " · " + (phase.sensor || "S2")) + "</option>").join("");
    baseSel.innerHTML = options;
    nowSel.innerHTML = options;
    if (base) baseSel.value = base.role;
    if (now) nowSel.value = now.role;
    const fixed = (item && item.kind === "region_pair") || phases.length <= 2;
    baseSel.disabled = phases.length <= 1;
    nowSel.disabled = phases.length <= 1;
    const wrap = baseSel.closest(".yw-phase-pick");
    if (wrap) wrap.classList.toggle("single", fixed);
  }

  async function loadMaskGaps(item) {
    if (!state.layers || !state.layers.gaps) return;
    state.layers.gaps.clearLayers();
    const url = item && item.layers && item.layers.mask_gaps;
    if (!url) return;
    try {
      const geo = await api(url);
      const colors = { 1: "#6b7280", 2: "#f2f4f7", 3: "#a855f7", 4: "#22d3ee" };
      L.geoJSON(geo, {
        style: (feature) => {
          const code = Number(feature.properties && feature.properties.code);
          const color = colors[code] || "#ef4444";
          return { color, weight: 1, opacity: 0.7, fillColor: color, fillOpacity: 0.08,
                   dashArray: "4 3" };
        },
        onEachFeature: (feature, layer) => {
          const props = feature.properties || {};
          layer.bindTooltip("缺测：" + (props.label || "未知") + "（按 SCL 与 DN=0）",
                            { sticky: true });
        },
      }).addTo(state.layers.gaps);
    } catch (_) { /* 缺测矢量失败不阻断主视图 */ }
  }

  function loadScene(item, options) {
    const opts = options || {};
    state.compareItem = item;
    state.pairId = (item && item.pair_id) || "";
    state.pairVersion = (item && item.version_id) || "";
    const phases = (item && item.phases) || [];
    const base = opts.base || phases[0];
    const now = opts.now || phases[phases.length - 1];
    state.comparePhase = { base: base && base.role, now: now && now.role };
    const scene = item ? pairScene(item, base, now) : null;
    const single = !!item && phases.length < 2;
    if (state.viewer) state.viewer.setScene(scene);
    setSinglePhase(single);
    if (scene) {
      state.viewer.setPatches(opts.patches || [], {
        show: $("yw-show-patches") ? $("yw-show-patches").checked : true,
        labels: true,
        showAll: state.showAllLabels,
        focus: state.focusPatches,
        selected: state.selectedPatch,
      });
    }
    const hasPatches = !!(opts.patches && opts.patches.length);
    if (state.viewer && !hasPatches && scene && scene.quantReady) {
      // 0 候选时点击任意位置即可点查，拖动仍可平移。
      state.viewer.setSelectMode("point");
      document.querySelectorAll("[data-vselect]").forEach((btn) =>
        btn.setAttribute("aria-pressed", String(btn.dataset.vselect === "point")));
    }
    fillPhaseSelectors(item, base, now);
    applyOverlayAvailability(item);
    loadMaskGaps(item);
    refreshSpanMeta();
    selectionToken();
    renderReviewBar(single ? "单期证据包：卷帘与差值已禁用" : "", single ? "warn" : "");
    syncOperationStatus("change", single
      ? "当前仅一期真实影像：可查看该期与质量码，不能算两期变化"
      : "当前视图可操作", single ? "warn" : "ok");
    return scene;
  }

  function refreshSpanMeta() {
    const el = document.querySelector('#yw-img-meta [data-meta=\"span\"]');
    if (!el) return;
    const phases = (state.compareItem && state.compareItem.phases) || [];
    const active = state.comparePhase || {};
    const base = phases.find((phase) => phase.role === active.base);
    const now = phases.find((phase) => phase.role === active.now);
    let text = "日期未知";
    if (base && now && base.date && now.date) {
      const days = Math.round((new Date(now.date) - new Date(base.date)) / 86400000);
      text = days + " 天（" + num(days / 365.25, 2) + " 年）";
    }
    el.textContent = "观测间隔：" + text;
  }

  function changePhase() {
    const item = state.compareItem;
    if (!item || !state.viewer) return;
    const baseSel = $("yw-phase-base");
    const nowSel = $("yw-phase-now");
    if (!baseSel || !nowSel) return;
    if (baseSel.value === nowSel.value) {
      toast("基线期与当前期不能相同");
      return;
    }
    const phases = item.phases || [];
    const base = phases.find((p) => p.role === baseSel.value) || phases[0];
    const now = phases.find((p) => p.role === nowSel.value) || phases[phases.length - 1];
    const view = state.viewer.getView();
    state.compareItem = item;
    state.comparePhase = { base: base.role, now: now.role };
    state.viewer.setScene(pairScene(item, base, now));
    state.viewer.setView(view);
    refreshSpanMeta();
    selectionToken();
    renderReviewBar("已切换基线/当前期", "");
    clearStats();
  }

  function clearStats() {
    const box = $("yw-stats");
    if (box) {
      box.hidden = true;
      box.innerHTML = "";
    }
    if (statsAbort) {
      statsAbort.abort();
      statsAbort = null;
    }
  }

  function statCell(label, value, sub) {
    return "<div><b>" + esc(value) + "</b><span>" + esc(label) +
      (sub ? " · " + esc(sub) : "") + "</span></div>";
  }

  function fmtMetric(value, digits) {
    if (value == null || Number.isNaN(Number(value))) return "—";
    return Number(value).toFixed(digits == null ? 3 : digits);
  }

  function renderStats(res, mode) {
    const box = $("yw-stats");
    if (!box) return;
    const phases = (res.phases || []).map((p) => p.date || "日期未知").join(" → ");
    const head = "<h4>" + (mode === "point" ? "点查结果" : "选区统计") +
      " <em>" + esc(res.pair_id) + (res.version_id ? " · " + esc(res.version_id) : "") +
      " · " + esc(phases) + " · 10 m NDVI / 20 m BSI</em>" +
      '<button type="button" class="yw-stats-close" id="yw-stats-close" aria-label="关闭">×</button></h4>';
    const cells = [];
    const notes = (res.notes || []).slice();
    const deltaPaused = res.registration_passed === false;
    if (deltaPaused) notes.push("配准未达标，差值暂停发布。");
    if (mode === "point") {
      const nd = res.ndvi || {};
      const bs = res.bsi || {};
      cells.push(statCell("NDVI 前期", fmtMetric(nd.base), "10 m"));
      cells.push(statCell("NDVI 当前", fmtMetric(nd.now),
                          deltaPaused ? "Δ 暂停（配准未达标）" : "Δ " + signed(nd.delta, 3)));
      cells.push(statCell("BSI 前期", fmtMetric(bs.base), "20 m"));
      cells.push(statCell("BSI 当前", fmtMetric(bs.now),
                          deltaPaused ? "Δ 暂停（配准未达标）" : "Δ " + signed(bs.delta, 3)));
      if (res.mask) {
        cells.push(statCell("质量码", res.mask.base_label + " / " + res.mask.now_label,
                            "10 m 格网"));
      }
      cells.push(statCell("共同有效", res.valid ? "是" : "否",
                          "10 m 点 " + (res.pixel && res.pixel.g10
                            ? res.pixel.g10.col + "," + res.pixel.g10.row : "—")));
      if (res.reason) notes.push(res.reason);
    } else {
      const nd = res.ndvi || {};
      const bs = res.bsi || {};
      cells.push(statCell("几何面积", num(res.area_ha_geom, 2) + " ha",
                          "10 m 像元 " + Number(nd.total_pixels || 0)));
      cells.push(statCell("NDVI 共同有效率", pct(nd.common_ratio),
                          "≥80% 门槛：" + (nd.meets_coverage_gate ? "通过" : "未通过")));
      cells.push(statCell("ΔNDVI 中位数",
                          deltaPaused ? "暂停" : signed(nd.diff_median, 3),
                          "前 " + fmtMetric(nd.base_median) + " → 后 " + fmtMetric(nd.now_median)));
      cells.push(statCell("BSI 共同有效率", pct(bs.common_ratio),
                          "≥80% 门槛：" + (bs.meets_coverage_gate ? "通过" : "未通过")));
      cells.push(statCell("ΔBSI 中位数",
                          deltaPaused ? "暂停" : signed(bs.diff_median, 3),
                          "前 " + fmtMetric(bs.base_median) + " → 后 " + fmtMetric(bs.now_median)));
      if (res.mask_breakdown) {
        const nowMask = res.mask_breakdown.now_10m || {};
        const gaps = ["1", "2", "3", "4"].reduce((sum, code) => sum + Number(nowMask[code] || 0), 0);
        cells.push(statCell("当前期缺测像元", String(gaps), "云/云影/冰雪/无覆盖"));
      }
      if (!deltaPaused && res.ndvi && res.ndvi.meets_coverage_gate === false) {
        notes.push("NDVI 共同覆盖率低于 80% 门槛，差值不作为定量结论。");
      }
      if (!deltaPaused && res.bsi && res.bsi.meets_coverage_gate === false) {
        notes.push("BSI 共同覆盖率低于 80% 门槛，差值不作为定量结论。");
      }
    }
    box.innerHTML = head + '<div class="yw-stats-grid">' + cells.join("") + "</div>" +
      notes.filter(Boolean).map((note) => '<p class="yw-stats-note">' + esc(note) + "</p>").join("");
    box.hidden = false;
    const close = $("yw-stats-close");
    if (close) close.addEventListener("click", clearStats);
  }

  function showStatsMessage(message) {
    const box = $("yw-stats");
    if (!box) return;
    box.innerHTML = '<h4>定量统计 <em>未生成</em></h4><p class="yw-stats-note">' +
      esc(message) + "</p>";
    box.hidden = false;
  }

  async function runStats(geometry, mode) {
    const item = state.compareItem;
    if (!item) {
      showStatsMessage("当前没有可统计的影像对。");
      return;
    }
    if ((item.phases || []).length < 2) {
      showStatsMessage("单期证据包只有一期有效观测，不生成两期差值；可查看该期影像与质量码。");
      return;
    }
    if (!item.quant_ready) {
      showStatsMessage(item.status === "preview_only"
        ? "该样区仍是旧 PNG 预览，定量网格尚未生成；可目视对比，不发布差值。"
        : "该对象未通过双期定量门槛（" + (PAIR_STATUS_LABEL[item.status] || item.status) + "）。");
      return;
    }
    const seq = ++statsSeq;
    const token = currentSelection();
    if (statsAbort) statsAbort.abort();
    statsAbort = new AbortController();
    renderReviewBar("正在读取点查/选区统计…", "");
    const body = {
      version_id: item.version_id,
      mode,
      geometry,
      crs: "EPSG:32651",
      scope: "extent",
    };
    if (item.kind === "event_pack" && state.comparePhase) {
      body.base_phase = state.comparePhase.base;
      body.now_phase = state.comparePhase.now;
    }
    try {
      const res = await api("/api/yantai/imagery/" + encodeURIComponent(item.pair_id) + "/stats", {
        method: "POST", body, signal: statsAbort.signal,
      });
      if (seq !== statsSeq || !selectionStillCurrent(token)) return;
      renderStats(res, mode);
      renderReviewBar("统计完成 · " + (mode === "point" ? "点查" : "框选"), "ok");
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (!selectionStillCurrent(token)) return;
      showStatsMessage(err.message || "统计失败");
      renderReviewBar("统计未完成：" + (err.message || "请求失败"), "warn");
    }
  }

  async function renderLiveCompare(event) {
    const seq = ++pairSeq;
    const token = currentSelection();
    clearStats();
    if (!event || (!event.geometry && !event.bbox && !event.center_lonlat)) {
      if (state.viewer) state.viewer.setScene(null);
      state.pairId = "";
      state.pairVersion = "";
      setSinglePhase(false);
      $("yw-patch-summary").textContent = "";
      $("yw-img-meta").innerHTML = '<span class="yw-caveat">该事件缺少空间坐标与成对影像；缺测不按 0 处理。</span>';
      renderReviewBar("该事件缺少空间坐标与成对影像", "warn");
      return;
    }
    let item = null;
    try {
      const payload = await api("/api/yantai/imagery/pairs?event_id=" +
        encodeURIComponent(event.id));
      item = ((payload && payload.items) || [])[0] || null;
    } catch (_) { item = null; }
    if (seq !== pairSeq || !selectionStillCurrent(token)) return;
    if (!item) {
      if (state.viewer) state.viewer.setScene(null);
      state.pairId = "";
      state.pairVersion = "";
      setSinglePhase(false);
      const before = $("yw-tag-before"), after = $("yw-tag-after");
      if (before) before.textContent = "仅有位置";
      if (after) after.textContent = "无定年影像";
      $("yw-patch-summary").textContent = event.area_ha != null
        ? ("事件面积 " + num(event.area_ha, 2) + " ha") : "仅有位置";
      $("yw-img-meta").innerHTML =
        '<span class="yw-caveat">该事件暂无同范围定年影像；仅有位置与几何。' +
        "未接入的观测不能当作排除依据，缺测不按 0 处理。</span>";
      renderPatchPanel(null);
      renderReviewBar("该事件无同范围定年影像；仅位置，不当作排除依据", "warn");
      return;
    }
    loadScene(item, { patches: [] });
    $("yw-patch-summary").textContent = event.area_ha != null
      ? ("事件面积 " + num(event.area_ha, 2) + " ha") : "定年证据包";
    $("yw-img-meta").innerHTML =
      "<span>来源：" + esc(item.kind === "event_pack" ? "年度定年证据包" : "样区影像对") + "</span>" +
      "<span>版本：" + esc(item.version_id || "—") + "</span>" +
      "<span>状态：" + esc(PAIR_STATUS_LABEL[item.status] || item.status) + "</span>" +
      (event.window ? "<span>观测窗口：" + esc(event.window) + "</span>" : "") +
      '<span class="yw-caveat">年度证据包未做配准评估；差值只在共同有效像元上计算。</span>';
    renderPatchPanel(null);
  }

  async function renderRegionEvidence() {
    const region = state.region;
    const seq = ++pairSeq;
    const token = currentSelection();
    clearStats();
    if (!region) {
      if (state.viewer) state.viewer.setScene(null);
      state.pairId = "";
      state.pairVersion = "";
      setSinglePhase(false);
      $("yw-patch-summary").textContent = "";
      $("yw-img-meta").innerHTML = '<span class="yw-caveat">样区影像未加载；缺测不显示“0 异常”。</span>';
      const empty = $("yw-patch-empty");
      if (empty) { empty.hidden = true; empty.textContent = ""; }
      renderPatchPanel(null);
      renderReviewBar("未选择样区", "warn");
      return;
    }
    let item = null;
    let error = null;
    try { item = await fetchPair(region.id); } catch (err) { error = err; }
    if (seq !== pairSeq || !selectionStillCurrent(token)) return;
    loadScene(item, { patches: patchSpec(region) });
    const dates = region.dates || {};
    if (!item) {
      $("yw-tag-before").textContent = "基线 " + (dates.base || "日期未知");
      $("yw-tag-after").textContent = "当前 " + (dates.now || "日期未知");
      renderReviewBar("该样区没有可读取的版本化影像清单", "warn");
    }
    const patchCount = region.patch_count || 0;
    const empty = $("yw-patch-empty");
    if (empty) {
      empty.hidden = patchCount > 0;
      empty.textContent = patchCount > 0 ? "" :
        (region.zero_note || "本次规则阈值下 0 个规则候选；0 不等于无采矿。");
    }
    $("yw-patch-summary").innerHTML = patchCount
      ? "<b>" + patchCount + "</b> 个规则候选 / " + num(region.patch_area_ha, 1) + " ha"
      : "<b>0</b> 个规则候选";
    const toggle = $("yw-toggle-list");
    toggle.textContent = "图斑清单 " + patchCount;
    toggle.disabled = patchCount === 0;
    const status = item ? (PAIR_STATUS_LABEL[item.status] || item.status) : "影像清单不可用";
    const g10 = item && item.grids && item.grids.g10;
    const aoi = item && item.aoi_bounds_utm;
    const extent = item && item.extent_bounds_utm;
    const widthPx = g10 ? g10.width : region.width;
    const heightPx = g10 ? g10.height : region.height;
    const areaKm2 = aoi ? (aoi[2] - aoi[0]) * (aoi[3] - aoi[1]) / 1e6 : region.window_km2;
    const extentKm = extent ? (extent[2] - extent[0]) / 1000 : null;
    const registration = item && item.registration;
    const registrationText = registration && registration.passed != null
      ? (registration.passed ? "通过" : "未达标") +
        (registration.rmse_m != null ? "（RMSE " + num(registration.rmse_m, 1) + " m）" : "")
      : "未评估";
    const event = state.event;
    let eventNote = "";
    if (region.data_state === "event_pack") {
      eventNote = "";
    } else if (event && !event.region_id) {
      eventNote = "当前事件没有可用影像对；此处为样区影像浏览，不代表该事件。";
    } else if (event && event.region_id && event.region_id !== region.id) {
      eventNote = "当前事件影像不属于该样区；此处为样区影像浏览。";
    } else if (state.focusPatches.length) {
      eventNote = "已关联事件图斑：" + state.focusPatches.join("、") + "。";
    }
    $("yw-img-meta").innerHTML =
      "<span>范围：" + esc(region.label) + " · " + widthPx + "×" + heightPx +
      " 像元 / " + num(areaKm2, 1) + " km²" +
      (extentKm ? "（外扩后 " + num(extentKm, 1) + " km 宽）" : "") + "</span>" +
      "<span data-meta=\"span\">观测间隔：" + (() => {
        const phases = (item && item.phases) || [];
        const active = state.comparePhase || {};
        const base = phases.find((phase) => phase.role === active.base);
        const now = phases.find((phase) => phase.role === active.now);
        if (base && now && base.date && now.date) {
          const days = Math.round((new Date(now.date) - new Date(base.date)) / 86400000);
          return days + " 天（" + num(days / 365.25, 2) + " 年）";
        }
        return region.span && region.span.days != null
          ? region.span.days + " 天（" + num(region.span.years, 2) + " 年）" : "日期未知";
      })() + "</span>" +
      "<span>分辨率：10 m（SWIR 原生 20 m）</span>" +
      "<span>" + (region.data_state === "event_pack" ? "首期有效率：" : "共同有效率：") +
      pct(item && item.stretch && item.stretch.common_valid_ratio_10m != null
        ? item.stretch.common_valid_ratio_10m : region.valid_ratio) + "</span>" +
      "<span>图斑合计：" + patchCount + " 个 / " + num(region.patch_area_ha, 1) + " ha</span>" +
      "<span>清单：" + esc(status) + " · 配准 " + esc(registrationText) + "</span>" +
      (error ? "<span>清单读取失败：" + esc(error.message) + "</span>" : "") +
      '<span class="yw-caveat">' + esc([eventNote, region.zero_note, region.caveat,
        "规则证据分未校准，仅用于排序。"].filter(Boolean).join(" ")) + "</span>";
    renderPatchOverlay(region);
    renderPatchPanel(region);
  }


  function renderPatchOverlay(region) {
    if (!state.viewer) return;
    state.viewer.setPatches(patchSpec(region || state.region), {
      show: $("yw-show-patches") ? $("yw-show-patches").checked : true,
      labels: true,
      showAll: state.showAllLabels,
      focus: state.focusPatches,
      selected: state.selectedPatch,
    });
  }

  function renderPatchShapes(region) {
    renderPatchOverlay(region);
  }

  function renderPatchLabels(region) {
    renderPatchOverlay(region);
  }

  function renderPatchPanel(region) {
    const rows = $("yw-patch-rows");
    const title = $("yw-patch-panel-title");
    const legend = $("yw-patch-legend");
    const showAll = $("yw-show-all");
    if (!rows || !title || !legend) return;
    const patches = (region && region.patches) || [];
    title.textContent = "图斑清单" + (patches.length ? " · " + patches.length : "");
    if (showAll) {
      showAll.checked = state.showAllLabels;
      showAll.disabled = !patches.length;
    }
    if (!patches.length) {
      legend.innerHTML = "";
      rows.innerHTML = '<p class="yw-patch-empty">' + esc(
        (region && region.zero_note) ||
        "本次规则阈值下 0 个规则候选；0 不等于无采矿，未接入的观测不能当作排除依据。") + "</p>";
      return;
    }
    legend.innerHTML = '<span><i style="background:#ff6b3d"></i>优先查看（评分≥0.70 或 ≥2 ha）</span>' +
      '<span><i style="background:#ffd166"></i>其他规则候选</span>';
    rows.innerHTML = patches.map((patch) => {
      const focus = state.focusPatches.includes(patch.id);
      return '<button type="button" class="yw-patch-row' +
        (isPriority(patch) ? " priority" : "") +
        (focus ? " focus" : "") +
        (state.selectedPatch === patch.id ? " selected" : "") +
        '" data-pid="' + esc(patch.id) + '">' +
        "<b>" + esc(patch.id) + (focus ? ' <i class="yw-focus-tag">事件</i>' : "") + "</b>" +
        "<span>" + num(patch.area_ha, 2) + " ha · 评分 " + (patch.rule_score == null ? "—" : num(patch.rule_score, 2)) + "</span>" +
        '<em>' + (patch.center_lonlat ? patch.center_lonlat.map((v) => num(v, 5)).join(", ") : "中心坐标缺失") + "</em>" +
        "</button>";
    }).join("");
    rows.querySelectorAll(".yw-patch-row").forEach((row) => {
      row.addEventListener("click", () => togglePatch(row.dataset.pid));
    });
  }

  function togglePatch(id) {
    const region = state.region;
    if (!region) return;
    const patch = (region.patches || []).find((p) => p.id === id);
    if (!patch) return;
    state.selectedPatch = state.selectedPatch === id ? null : id;
    renderPatchShapes(region);
    updatePatchRows();
    if (state.selectedPatch) {
      const rings = ringsFromUtm(patch.geometry_utm);
      if (rings.length && state.viewer) {
        let minE = Infinity, minN = Infinity, maxE = -Infinity, maxN = -Infinity;
        rings.forEach((ring) => ring.forEach(([e, n]) => {
          minE = Math.min(minE, e); maxE = Math.max(maxE, e);
          minN = Math.min(minN, n); maxN = Math.max(maxN, n);
        }));
        state.viewer.fitBounds([minE, minN, maxE, maxN], 0.45);
      }
      showPatchPopover(id);
    } else hidePatchPopover();
  }

  function updatePatchRows() {
    const rows = $("yw-patch-rows");
    if (!rows) return;
    rows.querySelectorAll(".yw-patch-row").forEach((row) => {
      row.classList.toggle("selected", row.dataset.pid === state.selectedPatch);
    });
    const active = rows.querySelector(".yw-patch-row.selected");
    if (active) {
      try { active.scrollIntoView({ block: "nearest" }); } catch (_) { /* ignore */ }
    }
  }

  function showPatchPopover(id) {
    const region = state.region;
    const patch = region && (region.patches || []).find((p) => p.id === id);
    const pop = $("yw-patch-pop");
    if (!patch || !pop || !patch.center_utm) { hidePatchPopover(); return; }
    pop.hidden = false;
    pop.innerHTML =
      '<div class="yw-pop-head"><b>' + esc(patch.id) + " · " + num(patch.area_ha, 2) + ' ha</b>' +
      '<button type="button" class="yw-pop-close" id="yw-pop-close" aria-label="关闭">×</button></div>' +
      "<dl>" +
      "<dt>中心</dt><dd>" + (patch.center_lonlat ? patch.center_lonlat.map((v) => num(v, 5)).join(", ") : "—") + "</dd>" +
      "<dt>dBSI</dt><dd>" + signed(patch.d_bsi, 3) + "</dd>" +
      "<dt>dNDVI</dt><dd>" + signed(patch.d_ndvi, 3) + "</dd>" +
      "<dt>规则证据分</dt><dd>" + (patch.rule_score == null ? "—" : num(patch.rule_score, 2) + "（未校准）") + "</dd>" +
      "</dl>" +
      "<p>疑似地表扰动图斑，仅用于排查；不是违法认定，也不能仅凭 10 m 影像区分合法采掘、修复或施工。</p>";
    const close = $("yw-pop-close");
    if (close) close.addEventListener("click", (e) => { e.stopPropagation(); togglePatch(id); });
    positionPatchPopover(patch);
  }

  function positionPatchPopover(patch) {
    const compare = $("yw-compare");
    const stage = $("yw-compare-stage");
    const pop = $("yw-patch-pop");
    const panel = $("yw-patch-panel");
    if (!compare || !stage || !pop || !patch || !patch.center_utm || !state.viewer) return;
    const cr = compare.getBoundingClientRect();
    const sr = stage.getBoundingClientRect();
    const [sx, sy] = state.viewer.worldToScreen(patch.center_utm[0], patch.center_utm[1]);
    const cx = sr.left - cr.left + sx;
    const cy = sr.top - cr.top + sy;
    const pw = pop.offsetWidth;
    const ph = pop.offsetHeight;
    if (!pw) return;
    const panelOpen = panel && !panel.hidden;
    let x = cx + 12;
    if (x + pw > compare.clientWidth - 6) x = cx - pw - 12;
    x = Math.max(6, Math.min(x, compare.clientWidth - pw - 6));
    if (panelOpen) x = Math.max(6, Math.min(cx - pw - 12, compare.clientWidth - pw - 6));
    const y = Math.max(6, Math.min(cy - ph / 2, compare.clientHeight - ph - 34));
    pop.style.left = Math.round(x) + "px";
    pop.style.top = Math.round(y) + "px";
  }

  function hidePatchPopover() {
    const pop = $("yw-patch-pop");
    if (!pop) return;
    pop.hidden = true;
    pop.innerHTML = "";
  }

  function layoutCompare() {
    if (state.viewer) state.viewer.resize();
  }

  const EVIDENCE_FAMILIES = [
    ["O", "光学", "光学变化"], ["S", "结构", "结构与设施"], ["L", "物流", "物流与目标"],
    ["D", "形变", "形变/SAR"], ["T", "夜间", "时序/夜间"], ["C", "合规", "合规与行政"],
    ["H", "人工", "人工核验"],
  ];

  // 情景权重镜像自 config_yantai_evidence.yaml；改配置时这里要同步。
  const SCENARIO_WEIGHTS = {
    S1: { O: 0.30, S: 0.30, L: 0.10, D: 0.05, T: 0.03, C: 0.17, H: 0.05 },
    S2: { O: 0.10, S: 0.25, L: 0.05, D: 0.30, T: 0.05, C: 0.20, H: 0.05 },
    S3: { O: 0.10, S: 0.45, L: 0.05, D: 0.00, T: 0.02, C: 0.28, H: 0.10 },
    S4: { O: 0.05, S: 0.15, L: 0.40, D: 0.00, T: 0.05, C: 0.25, H: 0.10 },
    S5: { O: 0.25, S: 0.25, L: 0.10, D: 0.00, T: 0.03, C: 0.27, H: 0.10 },
    S6: { O: 0.15, S: 0.25, L: 0.05, D: 0.25, T: 0.02, C: 0.18, H: 0.10 },
    S7: { O: 0.20, S: 0.25, L: 0.10, D: 0.10, T: 0.05, C: 0.20, H: 0.10 },
  };

  const FACTOR_FAMILY = {
    F01: "O", F02: "S", F03: "S", F04: "S", F05: "S", F06: "S", F07: "L", F08: "L",
    F09: "T", F10: "D", F11: "O", F12: "O", F13: "C", F14: "C", F15: "C", F16: "C",
    F17: "H", F18: "L",
  };

  function evidenceTierKind(tier) {
    if (tier === "A") return "ok";
    if (tier === "B") return "warn";
    return "gray";
  }

  function familyBarClass(value) {
    if (value >= 0.67) return "is-strong";
    if (value >= 0.33) return "is-mid";
    if (value > 0) return "is-low";
    return "is-missing";
  }

  // "N01 物候解释（0.33）" → {id, name, strength}
  function parseCounterToken(text) {
    const m = String(text || "").match(/^(N\d{2})\s*(.+?)（([\d.]+)）\s*$/);
    if (!m) return null;
    return { id: m[1], name: m[2], strength: Number(m[3]) };
  }

  function scenarioWeights(event) {
    const id = (event.scenario && event.scenario.primary) || "S1";
    return SCENARIO_WEIGHTS[id] || SCENARIO_WEIGHTS.S1;
  }

  function renderFamilyMatrix(corr) {
    const scores = corr.family_scores || {};
    const weights = scenarioWeights(state.event || {});
    const rows = EVIDENCE_FAMILIES.map(([id, short, full]) => {
      const value = Number(scores[id] || 0);
      const cls = familyBarClass(value);
      const pctWidth = Math.max(0, Math.min(100, value * 100)).toFixed(1);
      const w = weights[id] == null ? null : Number(weights[id]);
      return '<div class="yw-mx-row ' + cls + '" title="' + esc(id + " " + full + " · 得分 " + value.toFixed(2) + (w == null ? "" : " · 情景权重 " + w.toFixed(2))) + '">' +
        '<span class="yw-mx-k">' + esc(id) + "</span>" +
        '<span class="yw-mx-name">' + esc(short) + "</span>" +
        '<span class="yw-mx-track">' + (value > 0
          ? '<i style="width:' + pctWidth + '%"></i>'
          : '<i class="yw-mx-none">缺</i>') + "</span>" +
        '<b class="yw-mx-v">' + (value > 0 ? num(value, 2) : "—") + "</b>" +
        '<span class="yw-mx-w">' + (w == null ? "—" : w.toFixed(2)) + "</span>" +
        "</div>";
    }).join("");
    return '<div class="yw-mx"><div class="yw-mx-head"><span>族</span><span></span><span>归一化证据</span><span>分</span><span>权重</span></div>' +
      rows + "</div>";
  }

  function renderCompeting(event, corr) {
    const primary = event.scenario || {};
    const scores = corr.family_scores || {};
    const topFamily = Math.max.apply(null, Object.keys(scores).map((k) => Number(scores[k] || 0)).concat([0]));
    const supportN = EVIDENCE_FAMILIES.filter(([id]) => Number(scores[id] || 0) > 0).length;
    const alts = [];
    (corr.vetoes || []).forEach((v) => {
      alts.push({ id: v.id, name: v.name, strength: Number(v.strength || 0), note: v.note || "", veto: true });
    });
    (corr.top_counter || []).forEach((token) => {
      const parsed = parseCounterToken(token);
      if (!parsed) {
        alts.push({ id: "", name: String(token), strength: null, note: "", veto: false });
        return;
      }
      if (!alts.some((a) => a.id === parsed.id)) {
        alts.push({ id: parsed.id, name: parsed.name, strength: parsed.strength, note: "", veto: false });
      }
    });
    const vetoOn = alts.some((a) => a.veto && a.strength >= 1);
    const gate = corr.quality_gate;

    const primaryState = gate ? "未成立 · 无观测" : (vetoOn ? "被否决 · 保留为负样本" : "待核 · 不构成认定");
    const rows = [];
    rows.push('<div class="yw-alt-row is-primary">' +
      '<div class="yw-alt-name"><span class="yw-alt-tag">本假设</span>' + esc((primary.primary || "") + " " + (primary.label || "")) + "</div>" +
      '<div class="yw-alt-meter"><i style="width:' + Math.min(100, topFamily * 100).toFixed(0) + '%"></i></div>' +
      '<div class="yw-alt-state">' + esc(primaryState) + "</div>" +
      '<div class="yw-alt-sub">' + (gate ? "质量门 " + esc(gate.id || "") + " " + esc(gate.name || "") : supportN + " 族有信号 · 最高 " + num(topFamily, 2)) + "</div>" +
      "</div>");

    alts.forEach((a) => {
      const isVeto = a.veto;
      const state = a.strength == null ? "待核" : (a.strength >= 1 ? "优先按此解释" : a.strength >= 0.67 ? "已降级" : "未排除");
      rows.push('<div class="yw-alt-row ' + (isVeto ? "is-veto" : "") + '">' +
        '<div class="yw-alt-name"><span class="yw-alt-tag ' + (isVeto ? "warn" : "") + '">竞争</span>' +
        (a.id ? esc(a.id) + " " : "") + esc(a.name) + "</div>" +
        '<div class="yw-alt-meter"><i style="width:' + (a.strength == null ? 0 : Math.min(100, a.strength * 100).toFixed(0)) + '%"></i></div>' +
        '<div class="yw-alt-state">' + esc(state) + "</div>" +
        '<div class="yw-alt-sub">' + (a.strength == null ? "未量化，按反向证据处理" : "反证强度 " + num(a.strength, 2)) + "</div>" +
        "</div>");
    });

    // 未量化的反向证据：只保留与“活动解释”直接相关的句子
    const plain = (event.counter_evidence || []).filter((x) => !/^N\d{2}\s/.test(String(x))).slice(0, 4);
    const plainHtml = plain.length
      ? '<ul class="yw-alt-plain">' + plain.map((x) => "<li>" + esc(x) + "</li>").join("") + "</ul>"
      : "";
    return '<div class="yw-alt">' + rows.join("") + "</div>" + plainHtml;
  }

  function renderGates(event) {
    const comp = event.compliance_status || "待核";
    const compKind = /缺资料|暂不评估|许可待核/.test(comp) ? "warn" : "unknown";
    const items = [
      ["合规边界", comp, compKind,
        event.compliance_note || "未取得许可与边界图层，标记待核。"],
      ["时间语义", event.window || "未建立", "warn",
        event.time_note || "影像日期不是活动起始时间。"],
      ["统计口径", event.score_label || "未校准", "",
        (event.score_note || "") + (event.area_ha == null ? "" : " 面积 " + num(event.area_ha) + " ha 为变化像元聚类面积，不是测绘面积。")],
    ];
    return '<div class="yw-gates">' + items.map(([k, tag, cls, note]) =>
      '<div class="yw-gate ' + (cls || "") + '"><div class="yw-gate-top"><span>' + esc(k) +
      '</span><b class="' + esc(cls) + '">' + esc(tag) + "</b></div><p>" + esc(note) + "</p></div>"
    ).join("") + "</div>";
  }

  function renderNextSteps(event, corr) {
    const checks = event.next_checks || [];
    const missing = (corr.missing_notes && corr.missing_notes.length ? corr.missing_notes : event.missing || []);
    const groups = {};
    missing.forEach((text) => {
      const m = String(text).match(/^(F\d{2})\s*(.*)$/);
      if (!m) return;
      const fam = FACTOR_FAMILY[m[1]] || "?";
      (groups[fam] = groups[fam] || []).push(m[1] + " " + (m[2] || ""));
    });
    const chips = Object.keys(groups).map((fam) => {
      const label = (EVIDENCE_FAMILIES.find(([id]) => id === fam) || [fam, fam])[1];
      return '<span class="yw-gap-chip"><b>' + esc(fam) + " " + esc(label) + "</b>" +
        groups[fam].map((x) => "<em>" + esc(x) + "</em>").join("") + "</span>";
    }).join("");
    const actions = checks.length ? checks : (event.recommended_actions || []);
    return '<div class="yw-gap-groups">' + (chips || '<span class="yw-gap-chip"><b>关键因子已填</b><em>仍以现场核查为准</em></span>') + "</div>" +
      '<ol class="yw-next">' + actions.map((x) => "<li>" + esc(x) + "</li>").join("") + "</ol>";
  }

  function renderMultisource(event) {
    const sources = event.evidence_family_sources || {};
    const hr = event.hr_review;
    const preview = event.hr_preview;
    const insar = event.insar;
    const dw = event.dynamic_world;
    if (!Object.keys(sources).length && !hr && !preview && !insar && !dw) return "";
    const famChips = Object.keys(sources).map((fam) => {
      const label = (EVIDENCE_FAMILIES.find(([id]) => id === fam) || [fam, fam])[1];
      return "<span><b>" + esc(fam) + " " + esc(label) + "</b> · " + esc(sources[fam]) + "</span>";
    }).join("");
    let hrHtml = "";
    const hrData = hr || preview;
    if (hrData) {
      const patches = hrData.patches || {};
      const beforeUrl = patches["before_hr.png"] || "";
      const afterUrl = patches["after_hr.png"] || "";
      const preUrl = patches["preannotated.png"] || "";
      const sideUrl = patches["side_by_side.png"] || "";
      const beforeDate = hrData.capture_date_before || "日期未知";
      const afterDate = hrData.capture_date_after || hrData.capture_date || "日期未知";
      const reg = hrData.registration_error_px;
      const regBadge = reg == null
        ? '<span class="yw-hr-badge">配准未评估</span>'
        : (Number(reg) <= 1
          ? '<span class="yw-hr-badge ok">配准通过 ' + esc(reg) + ' px</span>'
          : '<span class="yw-hr-badge warn">Q01 配准超差 ' + esc(reg) + ' px · 高分因子降权</span>');
      const previewBadge = (!hr && preview)
        ? '<span class="yw-hr-badge preview">待复核预览 · 不计分</span>' : "";
      const preAnno = hrData.pre_annotations || {};
      const f02 = preAnno.f02_shadow || {};
      const f06 = preAnno.f06_road || {};
      const f07 = preAnno.f07_targets || {};
      const assist = [];
      if (f02.max_depth_m != null) assist.push("F02 阴影垂高中位 " + num(f02.median_depth_m, 1) + " / 最大 " + num(f02.max_depth_m, 1) + " m");
      if (f06.new_road_ratio != null) assist.push("F06 新增便道占比 " + pct(f06.new_road_ratio));
      if (f07.allowed && f07.box_count) assist.push("F07 预检框 " + f07.box_count + " 个（须人工确认）");
      if (f07.allowed === false) assist.push("F07 已禁用（GSD>1.0 m 或未知）");
      let compare = "";
      if (beforeUrl && afterUrl) {
        compare = '<div class="yw-hr-swipe" style="--split:50%">' +
          '<img class="yw-hr-after" src="' + esc(afterUrl) + '" alt="高分变化后切片" loading="lazy" data-after-url="' + esc(afterUrl) + '" data-pre-url="' + esc(preUrl) + '">' +
          '<img class="yw-hr-before" src="' + esc(beforeUrl) + '" alt="高分变化前切片" loading="lazy">' +
          '<input type="range" min="0" max="100" value="50" step="1" class="yw-hr-split" data-hr-split aria-label="高分前后卷帘对比">' +
          "</div>" +
          '<div class="yw-hr-caption"><span>变化前 · ' + esc(beforeDate) + "</span><span>变化后 · " + esc(afterDate) + "</span></div>";
      } else if (sideUrl) {
        compare = '<div class="yw-ms-hr"><figure style="grid-column:1/-1"><img src="' + esc(sideUrl) +
          '" alt="高分前后对比" loading="lazy"><figcaption>前后并排 · 前 ' + esc(beforeDate) + " / 后 " + esc(afterDate) + "</figcaption></figure></div>";
      }
      hrHtml = "<h4 class=\"yw-sub\">高分复核</h4>" +
        '<div class="yw-hr-head">' + previewBadge + regBadge +
        '<button type="button" class="yw-btn small" data-highres-open data-event-id="' +
        esc(event.id) + '" data-run-id="' + esc(hrData.run_id || "") + '">' +
        (hr ? "查看高分判读" : "进入高分判读") + "</button></div>" +
        '<div class="yw-ms-kv"><b>' + esc(hrData.sensor || "高分影像") + "</b> · " +
        (hrData.sensor_gsd_m == null ? "分辨率未知" : esc(hrData.sensor_gsd_m) + " m") +
        " · 前 " + esc(beforeDate) + " / 后 " + esc(afterDate) + "</div>" +
        (assist.length ? '<p class="yw-note">机器预标注：' + esc(assist.join(" · ")) + "</p>" : "") +
        (compare || (!beforeUrl && !sideUrl
          ? '<p class="yw-note">切片未就绪；证据链不引用无日期底图。</p>' : "")) +
        (preUrl ? '<label class="yw-hr-toggle"><input type="checkbox" data-hr-pre> 叠加机器预标注（阴影/便道/船机框）</label>' : "") +
        '<p class="yw-note">' + esc(hrData.note || "高分目视复核，不是现场核查。") + "</p>";
    }
    let insarHtml = "";
    if (insar) {
      insarHtml = "<h4 class=\"yw-sub\">InSAR 形变</h4>" +
        '<div class="yw-ms-kv">LOS <b>' + esc(insar.vel_mm_yr == null ? "null" : insar.vel_mm_yr) + "</b> " +
        esc(insar.unit || "mm/yr") + " · 相干性 <b>" + esc(insar.coherence == null ? "null" : insar.coherence) +
        "</b> · " + esc(insar.orbit_direction || "轨道未知") + " R" + esc(insar.relative_orbit == null ? "?" : insar.relative_orbit) +
        " · 参考日 " + esc(insar.reference_date || "未知") + "</div>" +
        '<p class="yw-note">' + esc(insar.caveat || "单轨 LOS 位移，非垂直沉降，不能单独证明地下开采。") + "</p>";
    }
    let dwHtml = "";
    if (dw) {
      dwHtml = "<h4 class=\"yw-sub\">Dynamic World 负样本</h4>" +
        '<div class="yw-ms-kv">耕地概率 p50 <b>' + esc(dw.crops_p50 == null ? "—" : num(dw.crops_p50, 2)) +
        "</b> · max <b>" + esc(dw.crops_max == null ? "—" : num(dw.crops_max, 2)) + "</b></div>" +
        '<p class="yw-note">' + esc(dw.note || "只做 N01/N02 软降权，不硬删除候选。") + "</p>";
    }
    return '<div class="yw-block yw-ms"><h3>多源佐证与高分复核</h3>' +
      (famChips ? '<div class="yw-ms-src">' + famChips + "</div>" : "") +
      hrHtml + insarHtml + dwHtml +
      '<p class="yw-note">不同平台覆盖口径不同：GEE 广域候选、CDSE InSAR 相干、高分复核不可相加；缺失写 null，不补 0。</p>' +
      "</div>";
  }

  function renderGeoBlock(event) {
    const isRiver = event.domain === "river";
    const region = isRiver ? "大沽夹河监测段" : (event.region_id === "p07_2023b" ? "P07 样区" : "样区");
    return '<div class="yw-block yw-geo">' +
      '<div class="yw-geo-head"><div><h3>三维预览</h3>' +
      '<p>30 m DSM · 10 m Sentinel-2 · 数据来源可追溯</p></div>' +
      '<div class="yw-geo-btns">' +
      '<button type="button" class="yw-geo-btn" data-geo-expand>放大</button>' +
      '<a class="yw-geo-btn" href="/yantai/p07" target="_blank" rel="noopener">三维沙盘</a>' +
      '<a class="yw-geo-btn" href="/yantai/p07?view=real" target="_blank" rel="noopener">实景模型（原型）</a>' +
      "</div></div>" +
      '<div class="yw-geo-stage is-loading" id="yw-geo-stage">' +
      '<div class="yw-geo-hud"><span class="yw-geo-dot"></span><span data-geo-hud>' + esc(region) + " · 载入中</span></div>" +
      '<div class="yw-geo-sites" data-geo-sites></div>' +
      '<div class="yw-geo-labels" data-geo-labels></div>' +
      '<div class="yw-geo-ctrl">' +
      '<button type="button" class="yw-geo-btn is-on" data-geo-preset="oblique">剖视</button>' +
      '<button type="button" class="yw-geo-btn" data-geo-preset="top">俯视</button>' +
      '<button type="button" class="yw-geo-btn" data-geo-spin>自转</button>' +
      "</div>" +
      '<div class="yw-geo-imagery" data-geo-imagery></div>' +
      '<div class="yw-geo-north">N</div>' +
      '<div class="yw-geo-tip" data-geo-tip></div>' +
      '<div class="yw-geo-loading">正在载入真实地形与影像…</div>' +
      '<button type="button" class="yw-geo-close" data-geo-close aria-label="关闭放大">×</button>' +
      '<div class="yw-geo-hint" title="拖拽旋转 · 滚轮缩放 · 双击复位">拖拽旋转 · 滚轮缩放</div>' +
      "</div>" +
      '<div class="yw-geo-legend" data-geo-legend>' +
      (isRiver
        ? '<span><i style="background:#7fe6ff"></i>河道中心线</span><span><i style="background:#ffc46b"></i>观测缺口</span>'
        : '<span><i style="background:#ff6a3c"></i>采动候选</span><span><i style="background:#ffb020"></i>变化图斑</span><span><i style="background:#eafcff"></i>采石场作业面</span>') +
      '<span class="yw-geo-legend-note">高程/面积按 30 m 源栅格与 UTM 米制计算，不随垂向倍率变化</span>' +
      "</div></div>";
  }

  function renderCorroboration(event) {
    if (event.evidence_error) {
      return '<div class="yw-block"><h3>多维佐证</h3><p style="color:#b54708">' +
        esc(event.evidence_error) + "</p></div>";
    }
    const corr = event.corroboration;
    if (!corr) return "";
    const scores = corr.family_scores || {};
    const active = EVIDENCE_FAMILIES.filter(([id]) => Number(scores[id] || 0) > 0).length;
    const direct = EVIDENCE_FAMILIES.filter(([id]) =>
      ["O", "S", "L", "D", "T"].indexOf(id) >= 0 && Number(scores[id] || 0) >= 0.67).length;
    const missingCount = (corr.missing || []).length;
    const gate = corr.quality_gate;
    const veto = (corr.vetoes || []).find((v) => Number(v.strength) >= 1);

    let verdict;
    if (gate) verdict = "质量门 " + (gate.id || "") + " " + (gate.name || "") + " 未通过：没有观测就不生成变化结论，本事件只登记资料缺口。";
    else if (veto) verdict = "否决已生效（" + (veto.id || "") + " " + (veto.name || "") + "）：本线索保留为困难负样本，不作为派单依据。";
    else if (corr.evidence_tier === "C") verdict = "等级 C 只表示存在信号，不构成活动或违法认定；补齐合规与物理证据后才具备复核 B 级的条件。";
    else verdict = "证据等级 " + (corr.evidence_tier || "—") + "；排序分只用于排序，不是概率。";

    const metrics = parseRuleMetrics(event.rule);
    const metricHtml = metrics.length
      ? '<div class="yw-metrics">' + metrics.map((m) =>
        '<div class="yw-metric"><span>' + esc(m.label) + "</span><b>" + esc(m.value) + "</b></div>").join("") + "</div>"
      : "";

    const chain = (event.evidence_chain || []).map((row) =>
      '<div class="yw-ev-chain"><b>' + esc(row.family) + " " + esc(row.label) +
      ' <span>' + num(row.score, 2) + "</span></b><p>" + esc(row.summary || "—") + "</p></div>"
    ).join("");
    const factors = (event.evidence_factors || []).map((f) =>
      "<tr><td>" + esc(f.id) + "</td><td>" + esc(f.strength) + "</td><td>" + esc(f.reliability) +
      "</td><td>" + esc(f.adjusted) + "</td><td>" + esc(f.source || "—") + "</td><td>" + esc(f.note || "—") + "</td></tr>"
    ).join("");

    return '<div class="yw-block yw-corro">' +
      '<div class="yw-corro-head"><div><h3>多维佐证</h3>' +
      '<p>' + esc((event.scenario && event.scenario.primary) || "") + " " + esc((event.scenario && event.scenario.label) || "") + "</p></div>" +
      '<div class="yw-corro-score"><b>' + (corr.score == null ? "—" : num(corr.score, 1)) + "</b><span>核查排序分 · 未校准</span>" +
      (corr.rank_score_continuous == null ? "" :
        "<span>细排 " + num(corr.rank_score_continuous, 1) +
        " · 覆盖 " + Math.round(Number(corr.evidence_coverage || 0) * 100) + "%</span>") +
      "</div></div>" +
      metricHtml +
      '<div class="yw-corro-stats">' +
      '<span>证据族 <b>' + active + "/7</b></span>" +
      '<span>直接族 ≥0.67 <b>' + direct + "/5</b></span>" +
      '<span>缺口 <b>' + missingCount + "</b> 项</span>" +
      (corr.coverage_label ? '<span>覆盖 <b>' + esc(corr.coverage_label) + "</b></span>" : "") +
      '<span class="' + evidenceTierKind(corr.evidence_tier) + '">等级 <b>' + esc(corr.evidence_tier || "—") + "</b></span>" +
      "</div>" +
      renderFamilyMatrix(corr) +
      '<p class="yw-mx-note">缺失按 0 计分，仅表示“没有这一族的证据”，不等于确认为 0；权重来自 ' + esc((event.scenario && event.scenario.primary) || "S1") + " 情景。</p>" +
      '<div class="yw-verdict"><span>结论边界</span><p>' + esc(verdict) + "</p></div>" +
      '<h4 class="yw-sub">竞争解释对照</h4>' +
      renderCompeting(event, corr) +
      '<h4 class="yw-sub">约束闸门</h4>' +
      renderGates(event) +
      '<h4 class="yw-sub">补证路径</h4>' +
      renderNextSteps(event, corr) +
      (chain ? '<details class="yw-ev-detail" open><summary>逐族证据链（' + (event.evidence_chain || []).length + "）</summary>" +
        '<div class="yw-ev-chain-list">' + chain + "</div></details>" : "") +
      (event.evidence_correction ? '<div class="yw-ev-correction">' + esc(event.evidence_correction) + "</div>" : "") +
      (factors ? '<details class="yw-ev-detail"><summary>因子明细（' + (event.evidence_factors || []).length + "）</summary>" +
        "<table><thead><tr><th>因子</th><th>强度</th><th>可靠性</th><th>调整值</th><th>来源</th><th>说明</th></tr></thead><tbody>" +
        factors + "</tbody></table></details>" : "") +
      '<details class="yw-ev-detail"><summary>原始说明（监管口径全文）</summary>' +
      '<div class="yw-raw"><b>为什么提示</b><p>' + esc(event.rule || "—") + "</p></div>" +
      '<div class="yw-raw"><b>活动解释</b><p>' + esc(event.activity_note || "—") + "</p></div>" +
      (event.recommended_actions && event.recommended_actions.length
        ? '<div class="yw-raw"><b>建议动作</b><p>' + esc(event.recommended_actions.join("；")) + "</p></div>" : "") +
      "</details>" +
      '<p class="yw-ev-note">' + esc(corr.note || "排序分不是概率；缺失族按 0 计分，只表示证据不足。") + "</p>" +
      "</div>";
  }

  // 从规则句里抽出可直接展示的指标，抽不到就不编
  function parseRuleMetrics(rule) {
    const text = String(rule || "");
    const out = [];
    // 方向词（上升/下降）决定正负，数字本身不带符号
    const signed = (re) => {
      const m = text.match(re);
      if (!m) return null;
      let v = Number(m[2]);
      if (!/^[+\-]/.test(m[2]) && /下降|减少|降低|缩小/.test(m[1] || "")) v = -Math.abs(v);
      return (v > 0 ? "+" : "") + v.toFixed(3);
    };
    const bsiVal = signed(/BSI([^0-9+\-]*)([+\-]?\d*\.?\d+)/i);
    if (bsiVal) out.push({ label: "ΔBSI", value: bsiVal });
    const ndviVal = signed(/NDVI([^0-9+\-]*)([+\-]?\d*\.?\d+)/i);
    if (ndviVal) out.push({ label: "ΔNDVI", value: ndviVal });
    const area = text.match(/([\d.]+)\s*公顷/);
    if (area) out.push({ label: "变化面积", value: Number(area[1]).toFixed(2) + " ha" });
    if (/坑缘/.test(text)) out.push({ label: "空间关系", value: "紧邻坑缘" });
    return out.slice(0, 4);
  }

  let geoSpinning = false;

  function toggleGeoExpand(force) {
    const stage = $("yw-geo-stage");
    if (!stage) return;
    const open = force === undefined ? !stage.classList.contains("is-expanded") : !!force;
    stage.classList.toggle("is-expanded", open);
    document.body.classList.toggle("yw-geo-expanded", open);
    let veil = $("yw-geo-veil");
    if (open && !veil) {
      veil = document.createElement("div");
      veil.id = "yw-geo-veil";
      veil.className = "yw-geo-veil";
      document.body.appendChild(veil);
      veil.addEventListener("click", () => toggleGeoExpand(false));
    } else if (!open && veil) {
      veil.remove();
    }
  }

  function mountGeoBlock(event) {
    const stage = $("yw-geo-stage");
    if (!stage) return;
    const btns = document.querySelectorAll("[data-geo-preset]");
    btns.forEach((btn) => btn.addEventListener("click", () => {
      btns.forEach((b) => b.classList.toggle("is-on", b === btn));
      if (window.YTGeo3D) window.YTGeo3D.setPreset(btn.dataset.geoPreset);
    }));
    const spinBtn = document.querySelector("[data-geo-spin]");
    if (spinBtn) spinBtn.addEventListener("click", () => {
      geoSpinning = !geoSpinning;
      spinBtn.classList.toggle("is-on", geoSpinning);
      if (window.YTGeo3D) window.YTGeo3D.setSpin(geoSpinning);
    });
    const expandBtn = document.querySelector("[data-geo-expand]");
    if (expandBtn) expandBtn.addEventListener("click", () => toggleGeoExpand(true));
    const closeBtn = document.querySelector("[data-geo-close]");
    if (closeBtn) closeBtn.addEventListener("click", () => toggleGeoExpand(false));
    if (!window.YTGeo3D) {
      stage.classList.remove("is-loading");
      stage.classList.add("is-error");
      const tip = document.createElement("div");
      tip.className = "yw-geo-fallback";
      tip.textContent = "三维组件未加载：请检查 /vendor/three.min.js 与 /static/yantai-geo3d.js";
      stage.appendChild(tip);
      return;
    }
    window.YTGeo3D.setSpin(geoSpinning);
    window.YTGeo3D.mount(stage, event);
  }

  const FEEDBACK_REASON_CODES = [
    "农田清表", "温室作业", "道路施工", "水利施工", "自然灾害",
    "云影或观测质量不足", "合法采掘", "疑似违法待核", "无法判定", "其他",
  ];

  function canReviewWarning() {
    return !!state.user && (state.user.role === "admin" || state.user.role === "reviewer");
  }

  function canDraftCase() {
    return !!state.user && (state.user.role === "admin" || state.user.role === "commander");
  }

  function caseBlock(event) {
    const c = event.case_ref;
    if (c) {
      return '<div class="yw-block"><h3>关联案件</h3><ul class="yw-list">' +
        '<li>案件号：' + esc(c.case_no) + ' · ' + esc(c.status) + '</li>' +
        '<li>任务 ' + (c.task_count || 0) + ' · 证据 ' + (c.evidence_count || 0) + ' · 复核 ' + (c.review_count || 0) + '</li>' +
        (c.verdict ? '<li>复核结论：' + esc(c.verdict) + '</li>' : '') +
        '</ul><div class="yw-review-actions"><a class="yw-btn" href="/workspace?case=' + encodeURIComponent(c.id) + '">打开案件工作台</a></div></div>';
    }
    const action = canDraftCase()
      ? '<div class="yw-review-actions"><button type="button" class="yw-btn" id="yw-case-draft">创建案件草稿</button></div>'
      : '<p class="yw-state-note">当前角色不能建案草稿，需指挥员或管理员确认。</p>';
    return '<div class="yw-block"><h3>关联案件</h3><p class="yw-state-note">尚未建案。智能体只提供研判建议，正式建案需有权限人员确认。</p>' + action + '</div>';
  }

  function feedbackBlock(event) {
    const items = event.feedback || [];
    const rows = items.map((f) => {
      const canCurate = canReviewWarning() && f.verdict !== "inconclusive" && Number(f.kb_candidate) === 1 && !f.curated_at;
      return '<li><b>' + esc(f.verdict) + '</b> · ' + esc(f.reason_code) +
        (f.note ? ' · ' + esc(f.note) : '') +
        (f.assist_run_id ? ' · ' + (f.assessment === 'helpful' ? '建议有帮助' : '建议需纠正') +
          '<details data-assist-history="' + esc(f.assist_run_id) + '"><summary>查看当时的建议</summary><p></p></details>' : '') +
        ' · ' + esc(f.reviewer_name || '审核员') +
        ' · ' + esc(String(f.reviewed_at || '').replace('T', ' ').slice(0, 19)) +
        (f.curated_at ? ' · 已策展 ' + esc(String(f.curated_at).replace('T', ' ').slice(0, 19)) : '') +
        (canCurate ? ' <button type="button" class="yw-btn small" data-curate="' + esc(f.id) + '">晋升为反证记忆</button>' : '') +
        '</li>';
    }).join("");
    const form = canReviewWarning()
      ? '<div class="yw-feedback-form">' +
        '<select aria-label="人工复核结论" id="yw-feedback-verdict">' +
        '<option value="">请选择人工复核结论</option><option value="confirmed">confirmed 属实</option>' +
        '<option value="excluded">excluded 排除</option>' +
        '<option value="inconclusive">inconclusive 无法判定</option>' +
        '</select>' +
        '<select aria-label="复核原因" id="yw-feedback-reason"><option value="">请选择复核原因</option>' + FEEDBACK_REASON_CODES.map((r) => '<option value="' + esc(r) + '">' + esc(r) + '</option>').join("") + '</select>' +
        '<label>对本次辅助判读的评价<select id="yw-assessment"' + (assist.referenceable(event) ? '' : ' disabled') +
        '><option value="">不关联建议</option><option value="helpful">建议有帮助</option><option value="needs_correction">建议需纠正</option></select></label>' +
        '<textarea id="yw-feedback-note" placeholder="反馈说明（可选）"></textarea>' +
        '<div class="yw-review-actions"><button type="button" class="yw-btn" id="yw-feedback-submit">提交复核反馈</button></div>' +
        '</div>'
      : '<p class="yw-state-note">反馈仅审核员/管理员可提交；这里只显示历史反馈。</p>';
    return '<div class="yw-block" id="yw-event-feedback"><h3>复核反馈</h3>' +
      (rows ? '<ul class="yw-list">' + rows + '</ul>' : '<p class="yw-state-note">尚无审核员反馈记录。</p>') +
      '<p class="yw-state-note">反馈只记录人工结论与原因，不会自动改写遥感活动判断或规则。</p>' + form + '</div>';
  }

  function timelineBlock() {
    return '<div class="yw-block" id="yw-timeline"><h3>事件时间线</h3>' +
      '<div class="yw-review-actions"><button type="button" class="yw-btn" id="yw-timeline-load">加载时间线</button></div></div>';
  }

  async function loadTimeline(eventId) {
    const box = $("yw-timeline");
    if (!box) return;
    try {
      const data = await api("/api/yantai/events/" + encodeURIComponent(eventId) + "/timeline");
      const rows = (data.items || []).map((it) =>
        '<li>' + esc(String(it.at || '').replace('T', ' ').slice(0, 19)) + ' · ' + esc(it.title || it.kind) +
        (it.detail ? ' · ' + esc(it.detail) : '') + (it.actor ? ' · ' + esc(it.actor) : '') + '</li>').join("");
      box.innerHTML = '<h3>事件时间线</h3>' + (rows ? '<ul class="yw-list">' + rows + '</ul>' : '<p class="yw-state-note">暂无记录。</p>');
    } catch (err) {
      box.innerHTML = '<h3>事件时间线</h3><p class="yw-state-note">加载失败：' + esc(err.message) + '</p>';
    }
  }

  async function refreshEvent(eventId) {
    const request = ++detailRequest;
    const event = await api("/api/yantai/events/" + encodeURIComponent(eventId));
    if (request !== detailRequest || state.event?.id !== eventId) return;
    state.event = event;
    const list = (state.data && state.data.events) || [];
    const index = list.findIndex((e) => e.id === eventId);
    if (index >= 0) list[index] = event;
    renderQueue();
    renderDetail();
  }

  async function submitCaseDraft(eventId) {
    try {
      const result = await api("/api/yantai/events/" + encodeURIComponent(eventId) + "/case-draft", { method: "POST", body: {} });
      toast("案件草稿已创建：" + result.case.case_no);
      if (state.event?.id === eventId) await refreshEvent(eventId);
    } catch (err) {
      toast(err.message + (err.status === 403 ? "（当前角色无权限）" : ""));
    }
  }

  async function submitFeedback(eventId) {
    const verdict = ($("yw-feedback-verdict") || {}).value || "";
    const reason = ($("yw-feedback-reason") || {}).value || "";
    const note = ($("yw-feedback-note") || {}).value || "";
    const assessment = $("yw-assessment")?.value;
    if (!verdict || !reason) { toast("请先选择人工结论和复核原因"); return; }
    if (assessment === "needs_correction" && !note.trim()) { toast("请在反馈说明中填写需要纠正之处"); return; }
    const submit = $("yw-feedback-submit");
    submit.disabled = true;
    try {
      await api("/api/yantai/events/" + encodeURIComponent(eventId) + "/feedback", {
        method: "POST", body: { verdict, reason_code: reason, note, kb_candidate: verdict !== "inconclusive",
          ...(assessment ? { assessment, assist_run_id: state.event.latest_assist.agent_run_id } : {}) },
      });
      toast(verdict === "inconclusive" ? "已记录无法判定，本次反馈不会进入反证库" : "反馈已保存，待审核员策展");
      if (state.event?.id === eventId) await refreshEvent(eventId);
    } catch (err) {
      toast(err.message + (err.status === 403 ? "（当前角色无权限）" : ""));
    } finally { submit.disabled = false; }
  }

  async function curateFeedback(feedbackId) {
    const eventId = state.event?.id;
    const item = ((state.event && state.event.feedback) || []).find((f) => f.id === feedbackId);
    if (!item) { toast("反馈记录已变化，请刷新后重试"); return; }
    if (!window.confirm("确认把这条人工反馈晋升为反证记忆？晋升后可被相似检索引用，也可按版本回滚。")) return;
    const title = window.prompt("记忆标题（可编辑）", item.reason_code || "人工复核反证");
    if (title === null) return;
    const rule = window.prompt("排除规则（可编辑，可留空）", item.note || item.reason_code || "");
    if (rule === null) return;
    try {
      await api("/api/yantai/feedback/" + encodeURIComponent(feedbackId) + "/curate", {
        method: "POST",
        body: { title: title.trim() || null, exclusion_rule: rule.trim() || null },
      });
      toast("已晋升为反证记忆；可在学习指标查看活跃记忆数");
      if (state.event?.id === eventId) await refreshEvent(eventId);
    } catch (err) {
      toast(err.message + (err.status === 403 ? "（当前角色无权限）" : ""));
    }
  }

  function bindHighresCompare(root) {
    if (!root) return;
    root.querySelectorAll("[data-hr-split]").forEach((input) => {
      const box = input.closest(".yw-hr-swipe");
      if (!box) return;
      const apply = () => box.style.setProperty("--split", input.value + "%");
      input.addEventListener("input", apply);
      apply();
    });
    root.querySelectorAll("[data-hr-pre]").forEach((box) => {
      box.addEventListener("change", () => {
        const img = root.querySelector(".yw-hr-after");
        if (!img) return;
        const after = img.dataset.afterUrl;
        const pre = img.dataset.preUrl;
        if (box.checked && pre) img.src = pre;
        else if (after) img.src = after;
      });
    });
  }


  async function loadVerifiedEvidence(event) {
    const box = $("yw-verified-evidence");
    if (!box) return;
    if (!event || !event.evidence_pack) { box.innerHTML = ""; return; }
    box.innerHTML = '<section class="yw-group"><div class="yw-group-head"><h3>2025–2026 实证对比</h3><span>四期 Sentinel-2 · 月度曲线 · 高分对照</span></div><p class="yw-verified-loading">证据包读取中…</p></section>';
    let pack = null;
    try {
      pack = await api(event.evidence_pack.replace("/api/yantai", "/api/yantai"));
    } catch (err) {
      box.innerHTML = '<section class="yw-group"><div class="yw-group-head"><h3>2025–2026 实证对比</h3></div><p class="yw-verified-loading">证据包读取失败：' + esc(err.message || "未知错误") + "</p></section>";
      return;
    }
    const phases = pack.phases || [];
    const byTag = {};
    phases.forEach((p) => { byTag[p.phase] = p; });
    const order = ["T0_2024_baseline", "T1_2025_summer", "T2_2025_autumn", "T3_2026_latest"];
    const labels = { T0_2024_baseline: "T0 2024 基线", T1_2025_summer: "T1 2025 春夏", T2_2025_autumn: "T2 2025 秋冬", T3_2026_latest: "T3 2026 最新" };
    const tiles = order.map((tag) => {
      const p = byTag[tag] || {};
      const src = p.truecolor ? "/api/yantai/evidence/" + encodeURIComponent(event.id) + "/" + p.truecolor : "";
      return '<figure class="yw-ev-tile">' + (src ? '<img loading="lazy" src="' + esc(src) + '" alt="' + esc(labels[tag]) + '">' : '<div class="yw-ev-missing">无有效景</div>') +
        "<figcaption><b>" + esc(labels[tag]) + "</b><span>" + esc(p.date || "—") + (p.cloud == null ? "" : " · 云 " + p.cloud + "%") + "</span></figcaption></figure>";
    }).join("");
    const v = pack.verification || {};
    const falseSrc = byTag.T3_2026_latest && byTag.T3_2026_latest.falsecolor
      ? "/api/yantai/evidence/" + encodeURIComponent(event.id) + "/" + byTag.T3_2026_latest.falsecolor : "";
    const series = pack.series || {};
    const seriesImg = series.png ? "/api/yantai/evidence/" + encodeURIComponent(event.id) + "/" + series.png : "";
    const highres = pack.highres && pack.highres.file
      ? "/api/yantai/evidence/" + encodeURIComponent(event.id) + "/" + pack.highres.file : "";
    box.innerHTML = '<section class="yw-group yw-verified"><div class="yw-group-head"><h3>2025–2026 实证对比</h3><span>' +
      esc(v.status || "待核") + " · " + esc(event.evidence_tier ? "证据 " + event.evidence_tier + " 级" : "") + "</span></div>" +
      '<div class="yw-ev-grid">' + tiles + "</div>" +
      '<p class="yw-ev-rule">' + esc(v.rule || "") +
        (v.t1_minus_t0_bsi == null ? "" : " · 2025−2024 BSI 增幅 " + num(v.t1_minus_t0_bsi, 3)) +
        (v.t3_bsi_patch == null ? "" : " · 2026 图斑 BSI " + num(v.t3_bsi_patch, 3)) + "</p>" +
      '<div class="yw-ev-secondary">' +
        (seriesImg ? '<figure class="yw-ev-wide"><img loading="lazy" src="' + esc(seriesImg) + '" alt="月度 BSI/NDVI 曲线"><figcaption>2024–2025 月度 BSI / NDVI（缓存栈）</figcaption></figure>' : "") +
        (falseSrc ? '<figure class="yw-ev-wide"><img loading="lazy" src="' + esc(falseSrc) + '" alt="SWIR 假彩"><figcaption>T3 2026 SWIR/NIR/Red 假彩</figcaption></figure>' : "") +
        (highres ? '<figure class="yw-ev-wide"><img loading="lazy" src="' + esc(highres) + '" alt="天地图对照"><figcaption>天地图最新影像（拍摄日期以平台为准）</figcaption></figure>' : "") +
      "</div>" +
      "</p>" +
      '<div id="yw-ev-wayback" class="yw-ev-secondary"></div>' +
      '<p class="yw-ev-links"><a href="' + esc(event.evidence_pack) + '" target="_blank" rel="noopener">证据包 JSON</a>' +
        (series.csv ? ' · <a href="/api/yantai/evidence/' + encodeURIComponent(event.id) + "/" + esc(series.csv) + '" target="_blank" rel="noopener">月度曲线 CSV</a>' : "") +
        ' · <a href="/api/yantai/evidence/' + encodeURIComponent(event.id) + '/geometry.geojson" target="_blank" rel="noopener">事件边界 GeoJSON</a>' +
      "</p></section>";
    try {
      const wp = await api("/api/yantai/evidence/" + encodeURIComponent(event.id) + "/wayback_pair.json");
      const st = (wp && wp.status) || {};
      const box2 = $("yw-ev-wayback");
      if (box2) {
        const figs = ["2024", "2026"].filter((k) => st[k] && st[k].ok).map((k) => {
          const src = "/api/yantai/evidence/" + encodeURIComponent(event.id) + "/wayback_" + k + "_crop.png";
          return '<figure class="yw-ev-wide"><img loading="lazy" src="' + esc(src) + '" alt="Wayback ' + k + '"><figcaption>Wayback ' + k + " · " + esc((wp.phases && wp.phases[k] && wp.phases[k].date) || "") + " · 释放版日期，拍摄日期以平台为准</figcaption></figure>";
        }).join("");
        box2.innerHTML = figs;
      }
    } catch (_) { /* 无 Wayback 包时静默跳过 */ }
  }

  // ------------------------------------------------ 资料更正影响（C08 工作台）
  const materialState = { change: "", busy: false, ackKeys: {}, summary: null, judgement: "", abort: null };

  function materialImpactBlock() {
    return '<div class="yw-block" id="yw-material-impact"><h3>资料更正影响</h3>' +
      '<p class="yw-state-note" id="yw-mi-scope">当前范围：加载中…</p>' +
      '<div id="yw-mi-body"><p class="yw-state-note">加载中…</p></div></div>';
  }

  function materialStatusLabel(status) {
    return {
      ok: "已生效", duplicate_ignored: "重复投递（已忽略）",
      wait_predecessor: "等待上一版本", version_conflict: "版本冲突（待核）",
      insufficient_mask: "有效区不足", quarantined: "已隔离",
    }[status] || status || "—";
  }

  function materialAssessmentLabel(status) {
    return {
      needs_review: "需复核", referenced_unaffected: "已引用但未受影响",
      unreferenced: "未引用", missing_basis: "待补依据", recompute_only: "仅需重算",
      support_changed: "需复核（支撑变化）", support_lost: "需复核（依据失效）",
      reusable: "可沿用", undetermined: "待补依据",
    }[status] || status || "—";
  }

  function materialJudgementText(judgement, summary) {
    const s = summary || {};
    return {
      has_review: "有需复核对象",
      referenced_unaffected: "已引用但未受影响",
      unreferenced: "未引用",
      missing_basis: "待补依据",
      recompute_only: "仅需重算",
      alerts_only: "仅有告警记录",
      no_rows: "没有可判定的影响记录",
    }[judgement] || "待人工核对";
  }

  function updateMaterialGlance(text, tone) {
    const el = $("yw-glance-material");
    if (!el) return;
    el.textContent = text;
    el.classList.toggle("warn", tone === "warn");
    const card = el.closest(".yw-glance-card");
    if (card) card.classList.toggle("warn", tone === "warn");
  }

  async function loadMaterialImpact(event) {
    const box = $("yw-mi-body");
    const scopeBox = $("yw-mi-scope");
    if (!box || !event) return;
    const token = selectionToken();
    const runId = event.run_id || "";
    try {
      const data = await api("/api/yantai/material-revisions?run_id=" +
        encodeURIComponent(runId));
      if (!selectionStillCurrent(token)) return;
      const scope = data.scope || {};
      if (scopeBox) {
        scopeBox.textContent = "当前范围：批次 " + (scope.business_run_id || "当前队列") +
          " · 发布版本 " + (scope.release_id || "—") + " · 变更 " + (data.total || 0) + " 条";
      }
      if (data.material && data.material.connected === false) {
        box.innerHTML = '<p class="yw-state-note">更正资料未接入：' +
          esc(data.material.reason || "真实更正资料源未配置。") +
          " 未取得真实更正单时不显示“更正前/后”，也不把空结果当作可沿用。</p>";
        syncOperationStatus("revision", "未接入真实更正资料源", "warn");
        updateMaterialGlance("未接入真实更正资料源", "warn");
        return;
      }
      if (!data.total) {
        box.innerHTML = '<p class="yw-state-note">当前范围没有可读取的更正记录；未取得真实更正单时不显示“更正前/后”。</p>';
        syncOperationStatus("revision", "未取得真实更正单", "warn");
        updateMaterialGlance("未取得真实更正单", "warn");
        return;
      }
      syncOperationStatus("revision", data.total + " 条可读更正记录", "ok");
      updateMaterialGlance(data.total + " 条更正记录，需逐条查看影响", "");
      box.innerHTML = '<ul class="yw-list">' + data.items.map((item) => {
        const counts = [];
        if (item.needs_review_count != null) counts.push("需复核 " + item.needs_review_count);
        if (item.unaffected_count != null) counts.push("未受影响 " + item.unaffected_count);
        if (item.missing_count != null) counts.push("待补 " + item.missing_count);
        if (item.judgement) counts.push(materialJudgementText(item.judgement, item.summary));
        return '<li><b>' + esc(item.change_id) + '</b> · ' + esc(item.asset_alias || "") +
        ' v' + esc(item.from_version) + ' → v' + esc(item.to_version) +
        ' · ' + esc(materialStatusLabel(item.status)) +
        (counts.length ? ' · ' + esc(counts.join(" · ")) : ' · 影响 ' + esc(item.visible_event_count) + ' 条') +
        ' · ' + esc(String(item.available_at || "").replace("T", " ").slice(0, 19)) +
        ' <button type="button" class="yw-btn small" data-mi-impact="' + esc(item.change_id) + '">查看影响</button>' +
        '</li>';
      }).join("") + '</ul>';
      box.querySelectorAll("[data-mi-impact]").forEach((btn) => {
        btn.addEventListener("click", () => loadMaterialImpactDetail(btn.dataset.miImpact, event));
      });
    } catch (err) {
      const msg = String((err && err.message) || "");
      const needAuthOrEmpty = /登录|401|未接入|口令|not_connected/i.test(msg);
      const label = needAuthOrEmpty ? "暂无可读取更正单（需登录或未接入）" : "更正影响读取失败";
      box.innerHTML = '<p class="yw-state-note">' + esc(label) + (needAuthOrEmpty ? "" : "：" + esc(msg)) + '</p>';
      updateMaterialGlance(needAuthOrEmpty ? "未接入或需登录" : "更正影响读取失败", needAuthOrEmpty ? "" : "warn");
    }
  }

  function materialObjectRow(item, data) {
    const status = item.assessment || item.support_status || "missing_basis";
    const meta = [];
    if (status !== "unreferenced") meta.push("原事实 " + (item.fact_id || "未提供"));
    if (item.used_version != null) meta.push("所引 v" + item.used_version);
    if (status !== "unreferenced" && item.affected_cell_count != null) {
      meta.push("交集像元 " + item.affected_cell_count);
    }
    if (item.missing && item.missing.length) meta.push("缺项 " + item.missing.join("、"));
    if (item.reason) meta.push(item.reason);
    const actions = [];
    if (status === "needs_review" || status === "missing_basis") {
      actions.push('<button type="button" class="yw-btn small" data-mi-locate="' + esc(item.event_id || "") +
        '" data-mi-patch="' + esc(item.patch_id || "") + '" data-mi-pair="' + esc(item.pair_id || "") +
        '" data-mi-version="' + esc(item.version_id || "") + '">定位</button>');
      actions.push('<button type="button" class="yw-btn small" data-mi-plan="' + esc(item.event_id || "") +
        '" data-mi-gap="' + esc(item.gap_id || "") + '">加入补查草案</button>');
    }
    return '<li class="yw-mi-item"><div><b>' + esc(item.event_id || "未提供") + '</b> · ' +
      esc(materialAssessmentLabel(status)) +
      (item.allowed_action ? " · 允许操作 " + esc(item.allowed_action) : "") +
      '<div class="yw-mi-meta">' + esc(meta.join(" · ")) + '</div></div>' +
      '<div class="yw-mi-actions">' + actions.join("") + '</div></li>';
  }

  async function loadMaterialImpactDetail(changeId, event) {
    if (materialState.busy) return;
    materialState.busy = true;
    materialState.change = changeId;
    const box = $("yw-mi-body");
    const token = selectionToken();
    if (box) {
      // 先撤下旧卡片与旧签收入口，等待期间不把上一笔结论留在屏上。
      box.setAttribute("aria-busy", "true");
      box.innerHTML = '<p class="yw-state-note">正在核对原引用与更正范围…</p>';
    }
    if (materialState.abort) {
      try { materialState.abort.abort(); } catch (_) { /* ignore */ }
    }
    materialState.abort = new AbortController();
    try {
      const data = await api("/api/yantai/material-revisions/" +
        encodeURIComponent(changeId) + "/impact?run_id=" +
        encodeURIComponent(event.run_id || ""), { signal: materialState.abort.signal });
      if (!selectionStillCurrent(token)) return;
      if (data.found === false && data.material && data.material.connected === false) {
        box.innerHTML = '<div class="yw-block"><h3>更正 ' + esc(changeId) + "</h3>" +
          '<p class="yw-state-note yw-mi-empty">更正资料未接入：' +
          esc(data.material.reason || "真实更正资料源未配置。") +
          " 未取得真实更正单时不显示“更正前/后”，空结果不得当作可沿用。</p></div>";
        updateMaterialGlance("未接入真实更正资料源", "warn");
        return;
      }
      const acks = (data.acks || []).filter((ack) => ack.event_id === event.id);
      const nextVersion = acks.reduce((max, ack) => Math.max(max, Number(ack.version || 0)), 0);
      const assessmentOf = (status) => ({
        support_changed: "needs_review", support_lost: "needs_review",
        undetermined: "missing_basis", blocked: "missing_basis",
        recompute_candidate: "recompute_only", reusable: "referenced_unaffected",
        unrelated: "unreferenced",
      }[status] || "missing_basis");
      const rawObjects = [];
      (data.decisions || []).forEach((decision) => {
        if (decision.event_id && decision.event_id !== event.id) return;
        const facts = (decision.fact_decisions && decision.fact_decisions.length)
          ? decision.fact_decisions : [decision];
        facts.forEach((fact) => {
          rawObjects.push({
            event_id: decision.event_id,
            fact_id: (fact.fact_ids || [])[0] || fact.fact_id,
            assessment: assessmentOf(fact.assessment),
            support_status: fact.assessment,
            used_version: data.from_version,
            affected_cell_count: fact.affected_count,
            missing: fact.missing || [],
            allowed_action: (fact.allowed_actions || [])[0] ||
              (decision.allowed_actions || [])[0],
            reason: fact.reason || decision.reason,
            card_id: decision.card_id || fact.card_id,
            gap_id: decision.gap_id || fact.gap_id,
            plan_id: decision.plan_id || fact.plan_id,
          });
        });
      });
      if (!rawObjects.length) {
        (data.items || []).forEach((item) => {
          if (item.event_id && item.event_id !== event.id) return;
          rawObjects.push({
            event_id: item.event_id,
            fact_id: (item.fact_ids || [])[0] || item.fact_id,
            assessment: assessmentOf(item.support_status || item.assessment),
            support_status: item.support_status || item.assessment,
            used_version: data.from_version,
            affected_cell_count: (item.affected_cells || []).length ||
              item.affected_cell_count,
            missing: item.missing || [],
            allowed_action: item.allowed_action,
            card_id: item.card_id, gap_id: item.gap_id, plan_id: item.plan_id,
          });
        });
      }
      const objects = rawObjects;
      const summary = {
        needs_review: objects.filter((item) => (item.assessment || "") === "needs_review").length,
        missing_basis: objects.filter((item) => (item.assessment || "") === "missing_basis").length,
        recompute_only: objects.filter((item) => (item.assessment || "") === "recompute_only").length,
        referenced_unaffected: objects.filter((item) => (item.assessment || "") === "referenced_unaffected").length,
        unreferenced: objects.filter((item) => (item.assessment || "") === "unreferenced").length,
      };
      const judgement = objects.length
        ? (summary.needs_review ? "needs_review"
          : summary.missing_basis ? "missing_basis"
          : summary.recompute_only ? "recompute_only"
          : summary.referenced_unaffected ? "referenced_unaffected" : "unreferenced")
        : (data.degraded === "alerts_only" ? "alerts_only" : "no_rows");
      materialState.summary = summary;
      materialState.judgement = judgement;
      updateMaterialGlance(materialJudgementText(judgement, summary) +
        (summary.needs_review ? "（" + summary.needs_review + " 项）" : ""),
        judgement === "needs_review" || judgement === "missing_basis" ? "warn" : "");
      const groups = ["needs_review", "missing_basis", "recompute_only", "referenced_unaffected", "unreferenced"];
      const rows = groups.map((group) => {
        const items = objects.filter((item) => (item.assessment || item.support_status) === group);
        if (!items.length) return "";
        return '<li><b>' + esc(materialAssessmentLabel(group)) + "（" + items.length + "）</b>" +
          '<ul class="yw-list">' + items.map((item) => materialObjectRow(item, data)).join("") + "</ul></li>";
      }).join("");
      const emptyText = data.empty_reason === "alerts_only"
        ? "没有可判定的影响记录：本次仅有告警行，未返回逐对象依据；缺行可能来自未引用或缺索引，不能视为可沿用。"
        : "没有可判定的影响记录：本次更正未返回该事件的已引用对象；未引用、缺索引和仅告警必须分别核对，不得默认沿用。";
      const lastAck = acks.length ? acks[acks.length - 1] : null;
      const canReuse = Number(summary.referenced_unaffected || 0) > 0 &&
        !Number(summary.needs_review || 0) && !Number(summary.missing_basis || 0);
      const canAck = !!state.user &&
        ["admin", "commander", "reviewer"].includes(state.user.role);
      box.innerHTML =
        '<div class="yw-block"><h3>更正 ' + esc(changeId) + '</h3>' +
        '<p class="yw-state-note">资产 ' + esc(data.asset_alias || "") + " · " +
        esc(materialStatusLabel(data.status)) + " · 上次依据 v" + esc(data.from_version) +
        " · 当前依据 v" + esc(data.to_version) +
        (data.source ? " · 来源 " + esc(data.source) : "") + "</p>" +
        '<ul class="yw-list">' + (rows || '<li class="yw-mi-empty">' + esc(emptyText) + "</li>") + "</ul>" +
        (data.notes && data.notes.length
          ? '<p class="yw-state-note">核对提示：' + esc(data.notes.join("；")) + "</p>" : "") +
        '<details><summary>查看原始资料引用</summary><p class="yw-state-note">' +
        "掩膜引用：" + esc(data.mask_ref || "未提供") +
        "<br>图层引用：" + esc(data.layer_ref || "未提供") +
        "<br>对象键：" + esc(data.object_key ? "已登记" : "未提供（本地导入）") +
        "<br>空间层：" + esc(data.spatial && data.spatial.available
          ? "有受控几何，可按事件与事实读取" :
          "未提供（" + ((data.spatial || {}).reason || "no_authorized_layer") + "），只列格号") +
        "<br>失效像元：" + esc(String((data.removed_cells || []).length)) + " 个" +
        ((data.removed_cells || []).length
          ? "（前 10：" + esc(data.removed_cells.slice(0, 10).join("、")) + "）" : "") +
        "<br>新增有效像元：" + esc(String((data.added_cells || []).length)) + " 个" +
        "。未提供空间图层时只列记录，不画推测轮廓。</p></details>" +
        (lastAck ? '<p class="yw-state-note">人工记录：' + esc(lastAck.decision) +
          " · v" + esc(lastAck.version) + " · " + esc(lastAck.actor_name || "") + "</p>" : "") +
        '<div class="yw-review-actions">' +
        (canAck
          ? '<button type="button" class="yw-btn" data-mi-ack="request_review">申请人工复核</button>' +
            '<button type="button" class="yw-btn" data-mi-ack="reuse"' + (canReuse ? "" : " disabled") +
            ' title="' + (canReuse ? "仅逐对象明确可沿用且依据完整时可用" : "没有明确 reusable 且依据完整时不可沿用") + '">沿用原判断</button>'
          : '<p class="yw-state-note">当前角色只读：签收与沿用入口已隐藏。</p>') +
        '<label class="yw-mi-exec">执行方式<select data-mi-exec>' +
        '<option value="auto">自动（有云端走云端）</option>' +
        '<option value="cloud">严格云端</option>' +
        '<option value="local">本地参考</option>' +
        '</select></label>' +
        '<button type="button" class="yw-btn" data-mi-agent="' + esc(changeId) +
        '">用智能体追溯</button>' +
        "</div>" +
        '<div class="yw-mi-agent" id="yw-mi-agent-out" role="status"></div></div>';
      box.querySelectorAll("[data-mi-ack]").forEach((btn) => {
        btn.addEventListener("click", () => submitMaterialAck(changeId, event, btn.dataset.miAck,
          nextVersion, btn));
      });
      box.querySelectorAll("[data-mi-locate]").forEach((btn) => {
        btn.addEventListener("click", () => locateMaterialObject(btn.dataset.miLocate, {
          patch: btn.dataset.miPatch, pair: btn.dataset.miPair, version: btn.dataset.miVersion,
        }));
      });
      box.querySelectorAll("[data-mi-plan]").forEach((btn) => {
        btn.addEventListener("click", () => openPlanDrawer({ focusEventId: btn.dataset.miPlan,
          gapId: btn.dataset.miGap }));
      });
      box.querySelectorAll("[data-mi-agent]").forEach((btn) => {
        btn.addEventListener("click", () => requestAgentRevisionReview(
          btn.dataset.miAgent, event, btn));
      });
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (!selectionStillCurrent(token)) return;
      const status = err.status || 0;
      const reason = status === 401 ? "登录或权限已失效，旧影响详情不可继续使用。"
        : status === 403 ? "当前角色无权读取该更正影响。"
        : status === 404 ? "没有该更正记录或不属于当前范围。"
        : status === 409 ? "更正版本冲突或版本链未衔接，需刷新后重选。"
        : status >= 500 ? "服务异常，影响详情未核对；不是“未受影响”。"
        : "影响详情读取失败：" ;
      box.innerHTML = '<p class="yw-state-note yw-mi-empty">' + esc(reason) +
        (status >= 500 || !status ? esc(err.message) : "") + "</p>";
      updateMaterialGlance("影响详情未核对", "warn");
    } finally {
      if (box) box.removeAttribute("aria-busy");
      materialState.busy = false;
    }
  }

  function locateMaterialObject(eventId, refs) {
    const ref = refs || {};
    if (!eventId) {
      toast("该对象未提供事件号，只能查看字段，不能定位图像。");
      return;
    }
    if (ref.pair && ref.pair !== state.pairId) {
      toast("该事实对应的影像版本与当前视图不一致；请先切换到对应版本再定位。");
      return;
    }
    if (ref.version && state.pairVersion && ref.version !== state.pairVersion) {
      toast("该事实引用的影像版本与当前视图不一致；不能把跨版本几何当作原依据。");
      return;
    }
    if (state.event?.id !== eventId) selectEvent(eventId, false);
    if (ref.patch) {
      const region = state.region;
      if (region && (region.patches || []).some((p) => p.id === ref.patch)) togglePatch(ref.patch);
      else toast("该图斑不在当前样区清单；缺少同版本几何，仅显示字段。");
      return;
    }
    toast("已定位到事件；该对象没有同版本图斑几何，仅显示字段。");
  }

  async function requestAgentRevisionReview(changeId, event, btn) {
    const out = $("yw-mi-agent-out");
    if (!out) return;
    if (!state.user) {
      out.innerHTML = '<p class="yw-state-note">请先登录后再向智能体追溯。</p>';
      return;
    }
    if (btn && btn.disabled) return;
    if (btn) btn.disabled = true;
    const token = selectionToken();
    out.innerHTML = '<p class="yw-state-note">正在签发范围并提交追溯；云端是否执行以回执为准。</p>';
    try {
      const issued = await api("/api/agent/scope", {
        method: "POST",
        body: { region: state.regionId ? state.regionId : "yantai",
                run_id: event.run_id || state.run || null,
                event_ids: [event.id], ttl_s: 600 },
      });
      if (!selectionStillCurrent(token)) return;
      const res = await api("/api/agent/revision-review", {
        method: "POST",
        body: {
          message: "这次更正影响了哪些已经给出的建议，为什么？",
          scope_ref: issued.scope_ref,
          change_ref: changeId,
          session_id: "yw-" + state.event.id + "-" + changeId,
          execution: (document.querySelector("[data-mi-exec]") || {}).value || "auto",
        },
      });
      if (!selectionStillCurrent(token)) return;
      const verification = res.verification || {};
      const items = (res.items || []).map((item) =>
        "<li><b>" + esc(item.event_id || "未提供") + "</b> · " +
        esc(materialAssessmentLabel(item.assessment)) +
        " · 受影响像元 " + esc(item.affected_cell_count == null ? "—" : item.affected_cell_count) +
        (item.fact_ids && item.fact_ids.length ? " · 事实 " + esc(item.fact_ids.join("、")) : "") +
        "</li>").join("");
      const bad = (verification.violations || []).map((v) => esc(v)).join("；");
      out.innerHTML =
        '<p class="yw-state-note"><b>' + esc(res.path === "cloud" ? "云端追溯" : "本地参考实现") +
        "</b> · " + esc(res.status || "未标注") +
        (res.path === "cloud"
          ? " · " + esc(verification.ok ? "工具回执与业务端计算一致" : "未通过核对：" + (bad || "工具未执行"))
          : " · 不计入云端成功") +
        "</p>" +
        (res.answer ? '<p class="yw-state-note">' + esc(res.answer) + "</p>" : "") +
        (items ? '<ul class="yw-list">' + items + "</ul>" : "") +
        '<p class="yw-state-note">业务批次 ' + esc((res.scope || {}).business_run_id || "—") +
        " · 执行 " + esc(res.execution_id || "未标注") +
        " · 核对 " + esc(String((res.items || []).length)) + " 项</p>";
    } catch (err) {
      if (!selectionStillCurrent(token)) return;
      out.innerHTML = '<p class="yw-state-note yw-mi-empty">追溯未完成：' + esc(err.message) +
        "；未使用本地静默补答。</p>";
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function submitMaterialAck(changeId, event, decision, expectedVersion, btn) {
    if (btn && btn.disabled) return;
    if (btn) btn.disabled = true;
    // 同一前置版本的同一操作复用同一幂等键：超时重发返回原回执，不新增行。
    const slot = changeId + "|" + event.id + "|" + decision + "|" + expectedVersion;
    const key = materialState.ackKeys[slot] ||
      ("mi-" + Date.now() + "-" + Math.random().toString(36).slice(2, 8));
    materialState.ackKeys[slot] = key;
    try {
      const res = await api("/api/yantai/material-revisions/" +
        encodeURIComponent(changeId) + "/acks?run_id=" +
        encodeURIComponent(event.run_id || ""), {
        method: "POST",
        body: {
          event_id: event.id,
          decision: decision,
          expected_version: expectedVersion,
          idempotency_key: key,
        },
      });
      delete materialState.ackKeys[slot];
      toast(res.created ? "已记录人工结论（v" + res.ack.version + "）" : "重复提交已忽略");
      loadMaterialImpactDetail(changeId, event);
    } catch (err) {
      toast(err.message);
      loadMaterialImpactDetail(changeId, event);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function syncAssistGlance(event) {
    const brief = event && event.latest_assist;
    state.runtimeRunId = (brief && brief.agent_run_id) || state.runtimeRunId || "";
    const el = $("yw-glance-assist");
    if (el) el.textContent = assist.summary(event).text;
    const card = el && el.closest(".yw-glance-card");
    if (card) card.classList.toggle("warn", assist.summary(event).tone === "warn");
    const env = brief && brief.execution_env;
    syncOperationStatus("agent",
      brief
        ? (env === "agentarts_runtime" ? "云端已返回（运行 " + (brief.agent_run_id || "未标注") + "）"
          : env === "agentarts_studio_preview" ? "控制台预览，不计云端成功"
          : "本地判读（非云端返回）")
        : "尚未发起",
      brief ? (env === "agentarts_runtime" ? "ok" : "warn") : "");
    renderReviewBar("", "");
  }

  function bindAssistFactLocate() {
    $("yw-detail").querySelectorAll(".yw-assist-facts li[data-fact-field]").forEach((li) => {
      li.style.cursor = "pointer";
      li.title = "点击定位：有同版本几何则定位图斑，否则只定位字段";
      li.addEventListener("click", () => {
        const patch = li.dataset.factPatch || "";
        const pair = li.dataset.factPair || "";
        const version = li.dataset.factVersion || "";
        const phase = li.dataset.factPhase || "";
        if (pair && state.pairId && pair !== state.pairId) {
          toast("该事实引用的影像对与当前视图不一致；不跨版本定位。");
          return;
        }
        if (version && state.pairVersion && version !== state.pairVersion) {
          toast("该事实引用的影像版本与当前视图不一致；不跨版本定位。");
          return;
        }
        if (phase) {
          const sel = $("yw-phase-base");
          if (sel && Array.prototype.some.call(sel.options, (opt) => opt.value === phase)) {
            sel.value = phase;
            changePhase();
            toast("已定位到事实对应的成像期：" + phase);
            return;
          }
        }
        if (patch && state.region && (state.region.patches || []).some((p) => p.id === patch)) {
          togglePatch(patch);
          return;
        }
        toast(patch
          ? "该图斑缺少同版本几何，只能定位字段：" + (li.dataset.factField || "未标注")
          : "该事实为字段值，无空间几何；已定位到判读卡字段。");
      });
    });
  }

  function renderDetail() {
    const event = state.event;
    if (!event) return;
    // 换事件前先释放上一块三维画布，避免 WebGL 上下文累积
    toggleGeoExpand(false);
    if (window.YTGeo3D) window.YTGeo3D.unmount();
    const q = event.quality || {};
    const facts = [
      ["面积", event.area_ha == null ? "—" : num(event.area_ha) + " ha"],
      ["中心", event.center_lonlat ? event.center_lonlat.map((v) => num(v, 5)).join(", ") : "—"],
      ["观测窗口", event.window || "—"],
      ["规则证据分", event.rule_score == null ? "不评分" : num(event.rule_score) + "（未校准）"],
      ["影像", "Sentinel-2 10 m"],
      ["有效像元", q.valid_ratio != null ? pct(q.valid_ratio) : "未提供"],
    ].map(([k, v]) => '<div class="yw-fact"><span>' + esc(k) + '</span><b>' + esc(v) + '</b></div>').join("");

    const reviewButtons = DECISIONS.map((d) =>
      '<button type="button" class="yw-btn" data-decision="' + esc(d) + '">' + esc(d) + '</button>').join("");
    const history = (event.review_history || []).slice().reverse().map((r) =>
      '<div class="yw-history-item"><b>' + esc(r.decision) + "</b> · " + esc(r.reviewer || "—") +
      '<span>' + esc((r.reviewed_at || "").replace("T", " ").slice(0, 19)) + (r.note ? " · " + esc(r.note) : "") + "</span></div>").join("");

    $("yw-detail").innerHTML =
      '<div class="yw-detail-head"><span class="yw-tag">预警详情</span><h2>' + entityLead("event", event.id, event.title) + '</h2><p>' + esc(event.subtitle || "") + "</p>" +
      '<div class="yw-detail-tags">' + stateTag(event.domain_label || "", "") +
      stateTag(PRIORITY_LABEL[event.priority] || "资料待补", event.priority === "P2" ? "warn" : "") + codeHint(event.priority || "") +
      stateTag(event.lifecycle || "", event.lifecycle === "已排除" ? "ok" : "gray") + "</div></div>" +
      '<div class="yw-detail-body">' +
      '<div class="yw-glance" aria-label="协办摘要与更正提示">' +
      '<div class="yw-glance-card"><b>智能协办</b><span id="yw-glance-assist">' + esc(assist.summary(event).text) +
      '</span><a href="#yw-group-assist">判读依据</a></div>' +
      '<div class="yw-glance-card"><b>资料更正</b><span id="yw-glance-material">读取中…</span>' +
      '<a href="#yw-material-impact">更正影响</a></div></div>' +
      '<section class="yw-group" id="yw-group-evidence">' +
      '<div class="yw-group-head"><h3>预警研判依据</h3><span>光谱 · 地形 · 多源与三维</span></div>' +
      '<div class="yw-block"><h3>四类状态</h3><div class="yw-state-grid">' +
      '<div class="yw-state"><span>观测质量</span><b>' + (q.valid_ratio != null ? pct(q.valid_ratio) + " 有效" :
        (event.observation_status === "gap" ? "观测缺口" : "有效比例未提供")) + '</b></div>' +
      '<div class="yw-state"><span>活动判断</span><b>' + esc(event.activity_status) + '</b></div>' +
      '<div class="yw-state"><span>合规判断</span><b>' + esc(event.compliance_status) + '</b></div>' +
      '<div class="yw-state"><span>处置状态</span><b>' + esc(event.disposition_status || event.lifecycle) + '</b></div>' +
      '</div><p class="yw-state-note">不适用=该合规问题不成立；缺资料/暂不评估=资料未取得，尚不能判断。</p></div>' +
      '<div id="yw-verified-evidence"></div>' +
      renderCorroboration(event) +
      renderMultisource(event) +
      renderGeoBlock(event) +
      '<details class="yw-block yw-ev-detail"><summary>事实与统计口径</summary><div class="yw-facts" style="margin-top:8px">' + facts + "</div>" +
      '<ul class="yw-list" style="margin-top:8px">' +
      "<li>面积为变化像元聚类面积，不是现场测绘面积，也不是违法认定面积。</li>" +
      "<li>规则证据分未校准，不能当作概率、置信度或 F1 分数。</li>" +
      "<li>观测日期是影像成像日期，不是活动起始时间；缺测不等于无异常。</li>" +
      "<li>当前可运行方法只对应 BC1（露天坡面裸化）；BC2—BC6（堆场、硐口、河道采砂、厂区、便道）未建模，不能用同一阈值解释。</li>" +
      "</ul></details>" +
      "</section>" +
      '<section class="yw-group" id="yw-group-assist">' +
      '<div class="yw-group-head"><h3>一键智能协办</h3><span>6 智能体协同 · 自动带入当前事件</span></div>' +
      assist.block(event) +
      "</section>" +
      '<section class="yw-group" id="yw-group-dispose">' +
      '<div class="yw-group-head"><h3>研判处置</h3><span>人工定性 · 转办建案 · 核查反馈</span></div>' +
      '<div class="yw-review" id="yw-human-review"><h3>人工研判</h3>' +
      (state.user ? '<p style="font-size:10px;color:#667085">当前：' + esc(state.user.display_name || state.user.username) + "（" + esc(state.user.role) + '）</p>' :
        '<p style="font-size:10px;color:#b54708">研判需案件办理账号（管理员/指挥员/审核员）。<a href="/workspace">去登录</a></p>') +
      '<textarea id="yw-review-note" placeholder="补充依据、核查建议或排除理由（可选）"></textarea>' +
      '<textarea id="yw-review-basis" placeholder="依据（文号/影像日期/现场记录，可选）" style="min-height:34px"></textarea>' +
      '<div class="yw-review-actions">' + reviewButtons + "</div>" +
      (history ? '<div class="yw-history"><h3>历史意见</h3>' + history + "</div>" : "") +
      "</div>" + materialImpactBlock() + caseBlock(event) + feedbackBlock(event) + timelineBlock() +
      "</section></div>";

    loadVerifiedEvidence(event);
    loadMaterialImpact(event);
    const buttons = $("yw-detail").querySelectorAll("[data-decision]");
    assist.bind();
    syncAssistGlance(event);
    window.__ywSyncAssistGlance = syncAssistGlance;
    bindAssistFactLocate();
    $("yw-detail").querySelectorAll("[data-assist-history]").forEach((el) => {
      el.ontoggle = async () => {
        if (!el.open || el.dataset.loaded) return;
        const out = el.querySelector("p");
        out.textContent = "读取中…";
        try {
          const b = await api("/api/yantai/events/" + encodeURIComponent(event.id) + "/assists/" + encodeURIComponent(el.dataset.assistHistory));
          const actions = b.gate === "gap_stop" ? [] : (b.actions || []);
          out.textContent = [b.reason, ...actions, "分析批次 " + b.source_run_id, "运行 " + b.agent_run_id].join(" · ");
          el.dataset.loaded = "1";
        } catch (err) { out.textContent = "未能读取原建议，可折叠后重试。" + err.message; }
      };
    });
    buttons.forEach((btn) => {
      btn.disabled = !(canDraftCase() || canReviewWarning());
      btn.addEventListener("click", () => submitReview(event.id, btn.dataset.decision));
    });
    const draftBtn = $("yw-case-draft");
    if (draftBtn) draftBtn.addEventListener("click", () => submitCaseDraft(event.id));
    const feedbackBtn = $("yw-feedback-submit");
    if (feedbackBtn) feedbackBtn.addEventListener("click", () => submitFeedback(event.id));
    $("yw-detail").querySelectorAll("[data-curate]").forEach((btn) => {
      btn.addEventListener("click", () => curateFeedback(btn.dataset.curate));
    });
    const timelineBtn = $("yw-timeline-load");
    if (timelineBtn) timelineBtn.addEventListener("click", () => loadTimeline(event.id));
    bindHighresCompare($("yw-detail"));
    renderObservations();
    mountGeoBlock(event);
  }

  async function submitReview(eventId, decision) {
    if (!state.user) { toast("请先在案件工作台登录，再写入研判"); return; }
    const note = ($("yw-review-note") || {}).value || "";
    const basis = ($("yw-review-basis") || {}).value || "";
    try {
      const res = await api("/api/yantai/events/" + encodeURIComponent(eventId) + "/review", {
        method: "POST", body: { decision, note, basis },
      });
      if (state.event?.id !== eventId) return;
      const index = state.data.events.findIndex((e) => e.id === eventId);
      if (index >= 0) state.data.events[index] = res.event;
      state.event = res.event;
      renderQueue();
      renderDetail();
      toast("研判已写入：" + decision + "；历史意见保留");
    } catch (err) {
      toast(err.message + (err.status === 403 ? "（当前角色无权限）" : ""));
    }
  }

  async function checkLocal() {
    try {
      const res = await api("/api/yantai/check", { method: "POST" });
      toast("已检查本地试点文件；数据指纹变化：" + (res.data_changed ? "是" : "否") + "；未查询卫星新影像，新增事件固定为 0，不能读作“无异常”");
      await load();
    } catch (err) {
      toast(err.message);
    }
  }

  function switchView(view) {
    document.querySelectorAll(".yw-mobile-tabs button").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
    document.querySelectorAll("[data-view]").forEach((el) => {
      if (["queue", "map", "detail"].includes(el.dataset.view) && el.classList.contains("yw-queue") || el.classList.contains("yw-main") || el.classList.contains("yw-detail")) {
        el.classList.toggle("active", el.dataset.view === view);
      }
    });
    if (view === "map" && state.map) setTimeout(() => { state.map.invalidateSize(); layoutCompare(); }, 60);
    if (view === "detail") setTimeout(layoutCompare, 60);
  }

  async function augmentRegionsWithPacks() {
    let payload = null;
    try { payload = await api("/api/yantai/imagery/pairs"); } catch (_) { return; }
    const packs = ((payload && payload.items) || []).filter((item) => item.kind === "event_pack");
    if (!packs.length) return;
    const existing = new Set(state.regions.map((region) => region.id));
    packs.forEach((item) => {
      if (existing.has(item.pair_id)) return;
      const phases = item.phases || [];
      const extent = item.extent_bounds_utm || [0, 0, 1, 1];
      const first = phases[0] || {};
      const last = phases[phases.length - 1] || {};
      const days = first.date && last.date
        ? Math.round((new Date(last.date) - new Date(first.date)) / 86400000) : null;
      state.regions.push({
        id: item.pair_id,
        label: "年度事件 " + item.pair_id + "（" + phases.length + " 期）",
        role: "年度定年证据包",
        caveat: "年度证据包未做配准评估；差值只在共同有效像元上计算。",
        bbox_wgs84: null,
        dates: { base: first.date || null, now: last.date || null },
        span: days == null ? null : { days, years: days / 365.25 },
        width: first.width || 125,
        height: first.height || 125,
        window_km2: Math.abs((extent[2] - extent[0]) * (extent[3] - extent[1])) / 1e6,
        resolution_m: 10,
        swir_m: 20,
        valid_pixels: null,
        valid_ratio: first.valid_ratio == null ? null : first.valid_ratio,
        patch_count: 0,
        patch_area_ha: 0,
        patches: [],
        zero_note: "年度事件包不含规则候选图斑；影像仅用于目视与点查/框选统计。",
        data_state: "event_pack",
      });
    });
  }

  function initCompareViewer() {
    if (state.viewer || !window.YantaiCompareViewer) return;
    state.viewer = new window.YantaiCompareViewer($("yw-compare"), {
      onPatchClick: (id) => {
        if (state.region && (state.region.patches || []).some((p) => p.id === id)) {
          togglePatch(id);
        }
      },
      onSelect: (geometry, mode) => runStats(geometry, mode),
      onView: () => {
        if (!state.selectedPatch || !state.region) return;
        const patch = (state.region.patches || []).find((p) => p.id === state.selectedPatch);
        if (patch) positionPatchPopover(patch);
      },
    });
    state.viewer.resize();
    window.__cmpViewer = state.viewer;
    if (window.__cmpViewer) $("yw-compare").__viewer = state.viewer;
  }

  function bind() {
    const planOpen = $("yw-plan-open");
    if (planOpen) planOpen.addEventListener("click", openPlanDrawer);
    const reviewFocus = $("yw-review-focus");
    if (reviewFocus) reviewFocus.addEventListener("click", () => toggleReviewFocus());
    const reviewExit = $("yw-review-exit");
    if (reviewExit) reviewExit.addEventListener("click", () => toggleReviewFocus(false));
    const planClose = $("ywr-close");
    if (planClose) planClose.addEventListener("click", closePlanDrawer);
    const planSelectAll = $("ywr-select-all");
    if (planSelectAll) planSelectAll.addEventListener("click", () => {
      const events = planState.events || [];
      if (planState.ids.size >= events.length) planState.ids.clear();
      else planState.ids = new Set(events.slice(0, 60).map((event) => event.id));
      renderPlanCandidates();
    });
    const planCreate = $("ywr-create");
    if (planCreate) planCreate.addEventListener("click", createPlan);
    const planConfirm = $("ywr-confirm");
    if (planConfirm) planConfirm.addEventListener("click", confirmPlan);
    const planReplay = $("ywr-replay");
    if (planReplay) planReplay.addEventListener("click", replayPlan);
    let resizeTimer = null;
    $("yw-filter-domain").addEventListener("change", (e) => { state.filter.domain = e.target.value; renderQueue(); });
    $("yw-filter-priority").addEventListener("change", (e) => { state.filter.priority = e.target.value; renderQueue(); });
    const tierSel = $("yw-filter-tier");
    if (tierSel) tierSel.addEventListener("change", (e) => { state.filter.tier = e.target.value; renderQueue(); });
    document.querySelectorAll("#ywf-level-chips button").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = btn.dataset.priority;
        state.filter.priority = state.filter.priority === p ? "" : p;
        $("yw-filter-priority").value = state.filter.priority;
        renderQueue();
        renderFunnel();
      });
    });
    const regionFilter = $("yw-filter-region");
    if (regionFilter) {
      regionFilter.addEventListener("change", (e) => {
        applyRegionFilter(e.target.value).catch((err) => toast(err.message));
      });
    }
    const nrtLoad = $("yw-nrt-load");
    if (nrtLoad) {
      nrtLoad.addEventListener("click", async () => {
        const active = state.release && state.release.active_run_id;
        if (!active) { hideNrtNotice(); return; }
        state.run = active;
        state.event = null;
        state.selectedPatch = null;
        state.businessRunId = active;
        state.runtimeRunId = "";
        state.pairId = "";
        state.pairVersion = "";
        state.focusPatches = [];
        clearStats();
        renderReviewBar("已切换业务批次，旧点位与旧答复已清空", "warn");
        hideNrtNotice();
        const url = new URL(window.location.href);
        url.searchParams.set("run", active);
        window.history.replaceState({}, "", url);
        try { await load(); } catch (err) { toast(err.message); }
      });
    }
    const nrtDismiss = $("yw-nrt-dismiss");
    if (nrtDismiss) nrtDismiss.addEventListener("click", hideNrtNotice);
    const runSel = $("yw-run");
    if (runSel) {
      runSel.addEventListener("change", async (e) => {
        const applied = e.target.dataset.appliedRun || "all";
        if (state.updatingRuns || e.target.value === applied) return;
        const next = e.target.value === "all" ? "" : e.target.value;
        if (next === (state.run || "")) return;
        state.manualRunSwitch = true;
        state.manualRegion = false;
        state.run = next;
        state.event = null;
        state.selectedPatch = null;
        state.businessRunId = next;
        state.runtimeRunId = "";
        state.pairId = "";
        state.pairVersion = "";
        state.focusPatches = [];
        clearStats();
        renderReviewBar("已切换业务批次，旧点位与旧答复已清空", "warn");
        const url = new URL(window.location.href);
        if (state.run) url.searchParams.set("run", state.run);
        else url.searchParams.delete("run");
        window.history.replaceState({}, "", url);
        try { await load(); } catch (err) { toast(err.message); }
      });
    }
    $("yw-split").addEventListener("input", (e) => setSplit(e.target.value));
    document.querySelectorAll("[data-vzoom]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (state.viewer) state.viewer.zoomBy(btn.dataset.vzoom === "in" ? 1.35 : 1 / 1.35);
      });
    });
    const vfit = document.querySelector("[data-vfit]");
    if (vfit) vfit.addEventListener("click", () => { if (state.viewer) state.viewer.fitAll(); });
    document.querySelectorAll("[data-vselect]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!state.viewer) return;
        const next = state.viewer.selectMode === btn.dataset.vselect ? null : btn.dataset.vselect;
        state.viewer.setSelectMode(next);
        document.querySelectorAll("[data-vselect]").forEach((other) =>
          other.setAttribute("aria-pressed", String(other.dataset.vselect === next)));
      });
    });
    const vfull = document.querySelector("[data-vfull]");
    if (vfull) vfull.addEventListener("click", () => {
      const box = $("yw-compare");
      if (!box) return;
      const on = !box.classList.contains("is-fullscreen");
      box.classList.toggle("is-fullscreen", on);
      vfull.setAttribute("aria-pressed", String(on));
      if (state.viewer) {
        state.viewer.resize();
        const scene = state.viewer.scene;
        if (scene && scene.expanded) state.viewer.fitCover();
        else state.viewer.fitAll();
      }
    });
    [["yw-overlay-mask", "mask"], ["yw-overlay-dndvi", "dndvi"],
     ["yw-overlay-dbsi", "dbsi"], ["yw-overlay-grid", "grid"]].forEach(([id, key]) => {
      const box = $(id);
      if (box) box.addEventListener("change", () => {
        if (state.viewer) state.viewer.setOverlay(key, box.checked);
      });
    });
    ["yw-phase-base", "yw-phase-now"].forEach((id) => {
      const sel = $(id);
      if (sel) sel.addEventListener("change", changePhase);
    });
    const regionSel = $("yw-region");
    if (regionSel) regionSel.addEventListener("change", (e) => setRegion(e.target.value, { manual: true }));
    const patchesToggle = $("yw-show-patches");
    if (patchesToggle) patchesToggle.addEventListener("change", (e) => {
      $("yw-compare").classList.toggle("patches-off", !e.target.checked);
      if (state.viewer) state.viewer.setShowPatches(e.target.checked);
    });
    const listToggle = $("yw-toggle-list");
    if (listToggle) listToggle.addEventListener("click", () => togglePatchPanel());
    const showAll = $("yw-show-all");
    if (showAll) showAll.addEventListener("change", (e) => {
      state.showAllLabels = e.target.checked;
      renderPatchLabels(state.region);
    });
    const panelClose = $("yw-patch-close");
    if (panelClose) panelClose.addEventListener("click", () => togglePatchPanel(false));
    const stage = $("yw-compare-stage");
    if (stage) stage.addEventListener("click", (e) => {
      const target = e.target;
      if (!target || !target.closest) return;
      if (target.closest(".yw-patch-label, .yw-patch-pop, .yw-patch-panel, input[type=range], .yw-patch-hit, .yw-patch-labelg")) return;
      if (state.selectedPatch) togglePatch(state.selectedPatch);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if (state.viewer && state.viewer.selectMode) {
        state.viewer.setSelectMode(null);
        document.querySelectorAll("[data-vselect]").forEach((btn) =>
          btn.setAttribute("aria-pressed", "false"));
        return;
      }
      const compareBox = $("yw-compare");
      if (compareBox && compareBox.classList.contains("is-fullscreen")) {
        compareBox.classList.remove("is-fullscreen");
        const fullBtn = document.querySelector("[data-vfull]");
        if (fullBtn) fullBtn.setAttribute("aria-pressed", "false");
        if (state.viewer) state.viewer.resize();
        return;
      }
      if (document.body.classList.contains("yw-geo-expanded")) { toggleGeoExpand(false); return; }
      if (state.selectedPatch) togglePatch(state.selectedPatch);
    });
    document.querySelectorAll("[data-cmode]").forEach((btn) => {
      btn.addEventListener("click", () => setCompareMode(btn.dataset.cmode));
    });
    $("yw-check").addEventListener("click", checkLocal);
    const layersOpen = $("yw-layers-open");
    if (layersOpen) layersOpen.addEventListener("click", openLayerDrawer);
    const layersClose = $("ywl-close");
    if (layersClose) layersClose.addEventListener("click", () => { $("ywl-overlay").hidden = true; });
    const layersOverlay = $("ywl-overlay");
    if (layersOverlay) layersOverlay.addEventListener("click", (e) => {
      if (e.target === layersOverlay) layersOverlay.hidden = true;
    });
    const layerStatusBtn = $("ywl-refresh-status");
    if (layerStatusBtn) layerStatusBtn.addEventListener("click", () => {
      loadLayerStatus().catch((err) => toast(err.message));
    });
    const layerRefreshBtn = $("ywl-refresh-go");
    if (layerRefreshBtn) layerRefreshBtn.addEventListener("click", startLayerRefresh);
    const layerUploadBtn = $("ywl-upload-go");
    if (layerUploadBtn) layerUploadBtn.addEventListener("click", startLayerUpload);
    const procurementBtn = $("ywl-procurement");
    if (procurementBtn) procurementBtn.addEventListener("click", () => {
      window.location.href = "/api/yantai/layers/procurement.zip";
    });
    const rollbackBtn = $("ywl-rollback");
    if (rollbackBtn) rollbackBtn.addEventListener("click", rollbackLayerDiff);
    const memoryOpen = $("yw-memory-open");
    if (memoryOpen) memoryOpen.addEventListener("click", openMemoryDrawer);
    const memoryClose = $("ywm-close");
    if (memoryClose) memoryClose.addEventListener("click", () => { $("ywm-overlay").hidden = true; });
    const memoryOverlay = $("ywm-overlay");
    if (memoryOverlay) memoryOverlay.addEventListener("click", (e) => {
      if (e.target === memoryOverlay) memoryOverlay.hidden = true;
    });
    const memoryRefresh = $("ywm-refresh");
    if (memoryRefresh) memoryRefresh.addEventListener("click", () => {
      loadMemoryMetrics().catch((err) => toast(err.message));
    });
    const fbPreview = $("ywm-preview");
    if (fbPreview) fbPreview.addEventListener("click", previewFeedback);
    const fbExport = $("ywm-export");
    if (fbExport) fbExport.addEventListener("click", exportFeedback);
    const menuBtn = $("yw-layer-menu-btn");
    const menu = $("yw-layer-menu");
    if (menuBtn && menu) {
      menuBtn.addEventListener("click", () => {
        menu.hidden = !menu.hidden;
        menuBtn.setAttribute("aria-expanded", String(!menu.hidden));
      });
      document.addEventListener("click", (e) => {
        if (!menu.hidden && e.target && e.target.closest &&
            !e.target.closest(".yw-layer-multi")) menu.hidden = true;
      });
    }
    const nrtDiff = $("yw-nrt-diff");
    if (nrtDiff) nrtDiff.addEventListener("click", openActiveDiff);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && layersOverlay && !layersOverlay.hidden) {
        layersOverlay.hidden = true;
      }
      const mem = $("ywm-overlay");
      if (e.key === "Escape" && mem && !mem.hidden) mem.hidden = true;
    });
    const covEl = $("yw-coverage");
    if (covEl) {
      covEl.addEventListener("click", (e) => {
        if (e.target && e.target.id === "yw-plan-inline") {
          e.preventDefault();
          if (window.SiteNav) window.SiteNav.about();
        }
      });
    }
    const gapToggle = $("yw-ds-gaps-toggle");
    if (gapToggle) gapToggle.addEventListener("click", () => {
      const box = $("yw-ds-gaps");
      if (!box) return;
      box.hidden = !box.hidden;
      gapToggle.setAttribute("aria-expanded", String(!box.hidden));
    });
    document.querySelectorAll(".yw-mobile-tabs button").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });
    window.addEventListener("resize", () => {
      if (state.map) state.map.invalidateSize();
      if (window.innerWidth > 900) {
        document.querySelectorAll(".yw-queue, .yw-main, .yw-detail").forEach((el) => el.classList.remove("active"));
      }
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(layoutCompare, 90);
    });
  }

  async function applyRegionFilter(region, preferredId) {
    state.manualRegion = false;
    state.filter.region = region;
    const params = new URLSearchParams({ region, include_geometry: "1" });
    // 横州/全部区域没有当前烟台运行批次的事件；切区时不用烟台 run 过滤，避免误显示 0 条。
    if (state.run && region === "yantai") params.set("run", state.run);
    const payload = await api("/api/yantai/events?" + params.toString());
    state.data.events = payload.items || [];
    state.event = null;
    state.selectedPatch = null;
    state.focusPatches = [];
    state.pairId = "";
    state.pairVersion = "";
    state.runtimeRunId = "";
    clearStats();
    renderQueue();
    renderMap();
    renderCoverage();
    fitAll();
    selectInitial(preferredId);
    toast("已切换样区：" + ({ yantai: "烟台", hengzhou: "横州", all: "全部" }[region] || region) +
      "，共 " + state.data.events.length + " 条事件");
  }

  function selectInitial(id) {
    if (!id && state.manualRegion) return;
    const item = id ? state.events.find(e => e.id === id) : state.events[0];
    if (item) selectEvent(item.id, !id, true);
    else $("yw-detail").innerHTML = '<p class="yw-block" role="status">' +
      (id ? '当前范围内没有事件 ' + esc(id) + '。请核对事件号或切换批次。' : '当前范围内没有可查看的事件。') + '</p>';
  }

  async function load() {
    const qs = state.run ? "?run=" + encodeURIComponent(state.run) : "";
    const [data, me, regionData, riverData] = await Promise.all([
      api("/api/yantai/workspace" + qs),
      api("/api/auth/me").catch(() => ({ authenticated: false, user: null })),
      api("/api/yantai/regions").catch((err) => ({ items: [], error: err.message })),
      api("/api/river/candidates?limit=200").catch((err) => ({ items: [], error: err.message })),
    ]);
    state.data = data;
    state.businessRunId = state.run || "";
    const loadedEvents = Array.isArray(data && data.events) ? data.events : [];
    if (state.event && !loadedEvents.some((ev) => ev.id === state.event.id)) {
      state.event = null;
      state.selectedPatch = null;
    }
    if (!state.manualRunSwitch && !state.autoRunFallbackTried && state.run && loadedEvents.length === 0) {
      const pack = (data && data.runs) || {};
      const runs = pack.items || [];
      const bases = new Set(pack.base_runs || []);
      const fallback = runs.find((r) =>
        r.run_id && r.run_id !== state.run && !bases.has(r.run_id) &&
        r.kind === "warning_events" && Number(r.candidate_count || 0) > 0
      );
      state.autoRunFallbackTried = true;
      state.run = (fallback && fallback.run_id) || "";
      const url = new URL(window.location.href);
      if (state.run) url.searchParams.set("run", state.run);
      else url.searchParams.delete("run");
      window.history.replaceState({}, "", url);
      return load();
    }
    state.user = me.authenticated ? me.user : null;
    state.regions = (regionData && regionData.items) || [];
    await augmentRegionsWithPacks();
    state.regionError = (regionData && regionData.error) || null;
    state.riverTargets = (riverData && riverData.items) || [];
    state.riverTargetError = (riverData && riverData.error) || null;
    renderRuns();
    if (state.data.layers) {
      state.layerStatus = state.data.layers;
      renderLayerCards(state.data.layers.layers || []);
      renderMultiLayerToggles(state.data.layers.layers || []);
    }
    renderRegionOptions();
    renderQueue();
    renderMap();
    renderCoverage();
    fetchRelease(!state.release);
    if (!state.regions.length) {
      $("yw-patch-summary").textContent = "";
      $("yw-toggle-list").disabled = true;
      $("yw-img-meta").innerHTML = '<span class="yw-caveat">样区影像列表加载失败：' +
        esc(state.regionError || "无可用样区") + "。缺测不显示“0 异常”。</span>";
    }
    if (initialEvent) {
      const target = initialEvent;
      initialEvent = null;
      if (target.toUpperCase().startsWith("HZ")) {
        $("yw-filter-region").value = "hengzhou";
        await applyRegionFilter("hengzhou", target);
      } else selectInitial(target);
      return;
    }
    if (!state.event && state.data.events.length) selectInitial();
    else if (state.event) {
      renderDetail();
      if (state.region) renderRegionEvidence();
    } else {
      if ($("yw-detail")) {
        $("yw-detail").innerHTML = '<p class="yw-block" role="status">当前筛选/批次暂无事件。</p>';
      }
      renderObservations();
      if (state.regions.length) setRegion(state.regions[0].id);
      else fitAll();
    }
    // 页面初次加载与切区可能并发：加载完成后按当前样区再收敛一次，避免被烟台全量覆盖。
    if (state.filter.region !== "yantai") await applyRegionFilter(state.filter.region);
    selectionToken();
    renderReviewBar("", "");
  }

  // ---------------------------------------------------- 数据更新与图层管理
  const SLOT_COLORS = {
    L2_dynamic_lulc: "#12b76a",
    L3_alphaearth_emb: "#7a5af8",
    L4_sar_insar: "#0e9384",
    L5_terrain_dem: "#b54708",
    L6_history_night: "#eaaa08",
    L7_highres_verify: "#d92d20",
  };

  function slotsFromInput(value) {
    return String(value || "").split(",").map((s) => s.trim()).filter(Boolean);
  }

  function openLayerDrawer() {
    const el = $("ywl-overlay");
    if (!el) return;
    el.hidden = false;
    const canWrite = !!state.user && ["admin", "commander"].includes(state.user.role);
    ["ywl-refresh-go", "ywl-upload-go", "ywl-rollback"].forEach((id) => {
      const btn = $(id);
      if (btn) btn.disabled = !canWrite;
    });
    if (!canWrite) toast("当前角色只读；数据替换需要管理员/指挥员");
    loadLayerStatus().catch((err) => toast(err.message));
  }

  function applyDeepLink() {
    const params = new URLSearchParams(location.search);
    if (params.get("open") !== "layers") return;
    openLayerDrawer();
    const slot = (params.get("slot") || "").trim();
    if (!slot) return;
    setTimeout(() => {
      const cards = Array.prototype.slice.call(document.querySelectorAll("#ywl-slots .ywl-slot"));
      const target = cards.find((el) => el.dataset.slot === slot);
      if (!target) return;
      target.classList.add("is-deep");
      target.scrollIntoView({ block: "center", behavior: "smooth" });
      setTimeout(() => target.classList.remove("is-deep"), 4200);
    }, 900);
  }

  async function loadLayerStatus() {
    const data = await api("/api/yantai/layers");
    state.layerStatus = data;
    renderLayerCards(data.layers || []);
    renderMultiLayerToggles(data.layers || []);
    renderSlotPills();
  }

  // ---------------------------------------------------- 经验记忆库
  function openMemoryDrawer() {
    const el = $("ywm-overlay");
    if (!el) return;
    document.querySelectorAll(".yw-menu[open]").forEach((item) => { item.open = false; });
    el.hidden = false;
    loadMemoryMetrics().catch((err) => toast(err.message));
  }

  function csvCell(value) {
    const s = value == null ? "" : String(value);
    return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  }

  function feedbackCsv(items) {
    const head = ["反馈ID", "事件号", "结论", "原因码", "复核说明", "复核时间", "分析批次", "判读运行", "评价"];
    const lines = [head.map(csvCell).join(",")].concat((items || []).map((it) => [
      it.feedback_id, it.event_id, it.verdict, it.reason_code, it.note, it.reviewed_at,
      it.source_run_id, it.assist_run_id, it.assessment,
    ].map(csvCell).join(",")));
    return "\ufeff" + lines.join("\r\n");
  }

  function feedbackQuery(limit) {
    const params = new URLSearchParams({ limit: String(limit) });
    if ($("ywm-since") && $("ywm-since").value) params.set("since", $("ywm-since").value);
    if ($("ywm-until") && $("ywm-until").value) params.set("until", $("ywm-until").value);
    return params.toString();
  }

  async function loadMemoryMetrics() {
    const box = $("ywm-metrics");
    if (!box) return;
    let data;
    try {
      data = await api("/api/yantai/learning/metrics");
    } catch (err) {
      box.innerHTML = '<p class="ywl-note">' +
        (err.status === 401 ? "请先登录后再查看经验记忆库。" : "读取失败：" + esc(err.message)) + "</p>";
      return;
    }
    const regions = Object.entries(data.by_region || {}).map(([k, v]) => esc(k) + " " + v).join(" · ") || "—";
    const verdicts = Object.entries(data.by_verdict || {}).map(([k, v]) =>
      esc(k === "confirmed" ? "属实" : k === "excluded" ? "排除" : k) + " " + v).join(" · ") || "—";
    box.innerHTML =
      '<div class="ywm-kpis">' +
        '<div><b>' + (data.memory_active || 0) + '</b><span>已沉淀有效经验</span></div>' +
        '<div><b>' + (data.pending_curation || 0) + '</b><span>待审核沉淀反馈</span></div>' +
        '<div><b>' + (data.feedback_total || 0) + '</b><span>累计人工复核</span></div>' +
      '</div>' +
      '<p class="ywl-note">区域分布：' + regions + '｜结论分布：' + verdicts + '</p>' +
      '<p class="ywl-note">' + esc(data.activation_rule || "") +
        (data.last_curated_at ? " · 最近沉淀 " + esc(data.last_curated_at) : "") + "</p>";
    const canManage = !!state.user && ["admin", "reviewer"].includes(state.user.role);
    const versions = data.versions || [];
    $("ywm-versions").innerHTML = versions.length ? versions.map((v) =>
      '<div class="ywm-ver"><div><b>' + esc(v.version) + '</b><span>' + (v.count || 0) +
        ' 条 · 最近 ' + esc(v.last_at || "—") + '</span></div>' +
      (canManage ? '<button type="button" class="yw-btn small danger" data-deactivate="' +
        esc(v.version) + '">停用该批经验</button>' : "") + "</div>").join("")
      : '<p class="ywl-note">暂无激活经验版本；民警核实反馈经策展后进入这里。</p>';
    $("ywm-versions").querySelectorAll("[data-deactivate]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const version = btn.dataset.deactivate;
        if (!window.confirm("停用版本 " + version + " 的全部经验？只影响后续检索，历史判读卡不变。")) return;
        btn.disabled = true;
        try {
          const res = await api("/api/yantai/learning/memory/" + encodeURIComponent(version) + "/deactivate",
            { method: "POST" });
          toast("已停用 " + (res.deactivated || 0) + " 条经验（" + version + "）");
          await loadMemoryMetrics();
        } catch (err) {
          btn.disabled = false;
          toast(err.status === 403 ? "当前角色无停用权限" : "停用失败：" + err.message);
        }
      });
    });
  }

  async function previewFeedback() {
    const box = $("ywm-export-preview");
    if (!box) return;
    box.innerHTML = '<p class="ywl-note">正在读取待复盘清单…</p>';
    try {
      const data = await api("/api/yantai/learning/feedback-export?" + feedbackQuery(20));
      const items = data.items || [];
      box.innerHTML = items.length ? '<div class="ywm-feedback">' + items.map((it) =>
        "<div><b>" + esc(it.event_id || "—") + "</b><span>" + esc(it.verdict || "") +
        " · " + esc(it.reason_code || "") + " · " + esc(it.reviewed_at || "") + "</span><i>" +
        esc(it.note || "无说明") + "</i></div>").join("") + "</div>"
        : '<p class="ywl-note">所选时间范围内没有需复盘的脱敏反馈。</p>';
    } catch (err) {
      box.innerHTML = '<p class="ywl-note">' +
        (err.status === 403 ? "当前角色无导出权限（需审核员/管理员）。" : "读取失败：" + esc(err.message)) + "</p>";
    }
  }

  async function exportFeedback() {
    const box = $("ywm-export-preview");
    try {
      const data = await api("/api/yantai/learning/feedback-export?" + feedbackQuery(2000));
      const items = data.items || [];
      if (!items.length) { toast("所选时间范围内没有可导出的复盘记录"); return; }
      const blob = new Blob([feedbackCsv(items)], { type: "text/csv;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "经验复盘_" + new Date().toISOString().slice(0, 10) + ".csv";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(() => URL.revokeObjectURL(url), 2000);
      if (box) box.innerHTML = '<p class="ywl-note">已导出 ' + items.length + " 条脱敏记录。</p>";
    } catch (err) {
      if (box) box.innerHTML = '<p class="ywl-note">' +
        (err.status === 403 ? "当前角色无导出权限（需审核员/管理员）。" : "导出失败：" + esc(err.message)) + "</p>";
    }
  }

  function renderLayerCards(items) {
    const box = $("ywl-slots");
    if (!box) return;
    box.innerHTML = items.map((item) => {
      const status = item.status || "missing";
      return '<div class="ywl-slot" data-slot="' + esc(item.slot_id) + '">' +
        '<div style="display:flex;justify-content:space-between;gap:6px;align-items:center">' +
        "<b>" + layerPill(item.slot_id, item.label || "图层") + "</b>" +
        '<span class="st ' + esc(status) + '">' + esc(item.status_label || "未接入") + "</span></div>" +
        "<span>用途：" + esc(item.role || "—") + "</span>" +
        "<span>版本：" + esc(item.active_version || "—") + " · 日期：" + esc(item.data_date || "—") + "</span>" +
        "<span>来源：" + esc(item.source || "—") + " · 分辨率：" + esc(item.resolution || "—") + "</span>" +
        "<span>文件：" + esc((item.files || []).length) + "</span>" +
        "</div>";
    }).join("") || '<p class="ywl-note">暂无槽位信息。</p>';
  }

  function renderMultiLayerToggles(items) {
    document.querySelectorAll("[data-layer-slot]").forEach((input) => {
      const slot = input.dataset.layerSlot;
      const item = items.find((x) => x.slot_id === slot);
      const label = input.closest("label");
      const enabled = !!(item && item.status === "active" && item.has_preview);
      input.disabled = !enabled;
      if (label) {
        label.classList.toggle("disabled", !enabled);
        label.title = !item || item.status !== "active"
          ? "数据未接入"
          : ("来源 " + (item.source || "—") + "；分辨率 " + (item.resolution || "—") +
             "；版本 " + (item.active_version || "—") +
             "；数据日期 " + (item.data_date || "—") +
             (item.has_preview ? "；预览为 L1 候选叠加该槽位属性" : "；无可预览矢量"));
      }
      if (!enabled && input.checked) {
        input.checked = false;
        removeMultiLayer(slot);
      }
      if (!input.dataset.bound) {
        input.dataset.bound = "1";
        input.addEventListener("change", () => toggleMultiLayer(slot, input));
      }
    });
  }

  async function loadHighresPointLayer(input) {
    const data = await api("/api/yantai/highres/queue");
    const features = (data.items || []).filter((item) => Array.isArray(item.center_lonlat))
      .map((item) => ({
        type: "Feature",
        geometry: { type: "Point", coordinates: item.center_lonlat },
        properties: item,
      }));
    if (!features.length) {
      input.checked = false;
      toast("暂无已生成切片的高分复核事件");
      return;
    }
    const colorOf = (props) => {
      if (props.label === "confirmed") return "#d92d20";
      if (props.label === "excluded") return "#12b76a";
      return "#98a2b3";
    };
    const layer = L.geoJSON({ type: "FeatureCollection", features }, {
      pointToLayer: (feature, latlng) => {
        const color = colorOf(feature.properties || {});
        return L.circleMarker(latlng, {
          radius: 7, color: color, fillColor: color, fillOpacity: 0.85, weight: 2,
        });
      },
      onEachFeature: (feature, target) => {
        const props = feature.properties || {};
        const label = props.label === "confirmed" ? "确认采掘/采砂"
          : props.label === "excluded" ? "已排除误报"
            : (props.label === "inconclusive" ? "无法判定" : "待复核");
        target.bindPopup('<b>' + esc(props.event_id || "") + "</b><br>" +
          esc(props.domain === "river" ? "河道采砂" : "露天采矿") + " · " +
          esc(props.sensor || "传感器未知") + " · " +
          (props.sensor_gsd_m == null ? "GSD 未知" : esc(props.sensor_gsd_m) + " m") +
          "<br>" + esc(label) + " · " + esc(props.status || "") +
          '<br><button type="button" class="yw-btn small" data-highres-open data-event-id="' +
          esc(props.event_id || "") + '" data-run-id="' + esc(props.run_id || "") +
          '">打开高分判读</button>');
      },
    }).addTo(state.map);
    state.layerPreviews.set("L7_highres_verify", layer);
  }

  function removeMultiLayer(slot) {
    const layer = state.layerPreviews.get(slot);
    if (layer && state.map) state.map.removeLayer(layer);
    state.layerPreviews.delete(slot);
  }

  async function toggleMultiLayer(slot, input) {
    if (!input.checked) { removeMultiLayer(slot); return; }
    if (!state.map) return;
    if (slot === "L7_highres_verify") {
      try { await loadHighresPointLayer(input); }
      catch (err) { input.checked = false; toast("高分图层加载失败：" + err.message); }
      return;
    }
    try {
      const data = await api("/api/yantai/layers/" + encodeURIComponent(slot) + "/preview");
      const color = SLOT_COLORS[slot] || "#7a5af8";
      const layer = L.geoJSON(data, {
        style: () => ({ color: color, weight: 1, fillColor: color, fillOpacity: 0.16 }),
        pointToLayer: (feature, latlng) => L.circleMarker(latlng, {
          radius: 5, color: color, fillColor: color, fillOpacity: 0.75, weight: 1,
        }),
        onEachFeature: (feature, target) => {
          const props = feature.properties || {};
          const attr = props._preview_attribute;
          target.bindPopup("<b>" + esc(props.id || props.event_id || "") + "</b><br>" +
            esc(attr || "属性") + "：" + esc(attr ? props[attr] : "—") +
            "<br><span style='color:#667085'>" + esc(data.preview_note || "") + "</span>");
        },
      }).addTo(state.map);
      state.layerPreviews.set(slot, layer);
    } catch (err) {
      input.checked = false;
      toast("图层预览失败：" + err.message);
    }
  }

  function renderJobProgress(job) {
    const box = $("ywl-progress");
    if (!box) return;
    const lines = (job.progress || []).map((item) =>
      "<li>" + esc(item.message || item.stage || "") +
      ' <span class="ywl-mono">' + esc(String(item.at || "").slice(11, 19)) + "</span></li>");
    const error = job.result && job.result.error;
    if (error) lines.push('<li class="failed">' + esc(error) + "</li>");
    box.innerHTML = lines.join("") || "<li>等待开始…</li>";
    const jobId = $("ywl-job-id");
    if (jobId) jobId.textContent = job.job_id || "";
  }

  function startLayerJobPolling(jobId) {
    if (!jobId) return;
    if (state.layerJobTimer) clearInterval(state.layerJobTimer);
    const tick = async () => {
      try {
        const job = await api("/api/yantai/layers/jobs/" + encodeURIComponent(jobId));
        renderJobProgress(job);
        if (job.status === "running") return;
        clearInterval(state.layerJobTimer);
        state.layerJobTimer = null;
        if (job.status === "succeeded") {
          toast("图层任务完成");
          await loadLayerStatus();
          if (job.result && job.result.diff) showLayerDiff(job.result.diff);
          await fetchRelease(false);
          try { await load(); } catch (_) { /* 主页面刷新失败不阻断 */ }
        } else {
          toast("图层任务失败：" + ((job.result || {}).error || "未知错误"));
        }
      } catch (err) {
        clearInterval(state.layerJobTimer);
        state.layerJobTimer = null;
        toast(err.message);
      }
    };
    $("ywl-progress").innerHTML = "<li>任务已提交，等待进度…</li>";
    tick();
    state.layerJobTimer = setInterval(tick, 1500);
  }

  async function startLayerRefresh() {
    const source = $("ywl-source").value;
    const slots = slotsFromInput($("ywl-refresh-slots").value);
    const body = { source: source };
    if (slots.length) body.slots = slots;
    if ($("ywl-date-from").value) body.date_from = $("ywl-date-from").value;
    if ($("ywl-date-to").value) body.date_to = $("ywl-date-to").value;
    try {
      const res = await api("/api/yantai/layers/refresh", { method: "POST", body: body });
      startLayerJobPolling(res.job && res.job.job_id);
    } catch (err) {
      toast(err.message);
    }
  }

  async function startLayerUpload() {
    const input = $("ywl-files");
    const localDir = ($("ywl-local-dir") || {}).value || "";
    const hasFiles = input && input.files && input.files.length;
    if (!hasFiles && !localDir) { toast("请选择文件/zip，或填写工作区内的本机路径"); return; }
    const slot = $("ywl-slot").value || "auto";
    const form = new FormData();
    if (hasFiles) {
      Array.prototype.forEach.call(input.files, (file) => form.append("files", file));
    } else {
      form.append("local_dir", localDir.trim());
    }
    form.append("source", hasFiles ? "upload" : "local");
    form.append("reanalyze", "true");
    if ($("ywl-data-date").value) form.append("data_date", $("ywl-data-date").value);
    try {
      const res = await fetch("/api/yantai/layers/" + encodeURIComponent(slot) + "/replace", {
        method: "POST", body: form, credentials: "same-origin",
      });
      let data = null;
      try { data = await res.json(); } catch (_) { /* ignore */ }
      if (!res.ok) {
        throw new Error((data && (data.detail || data.message)) || ("上传失败 " + res.status));
      }
      startLayerJobPolling(data.job && data.job.job_id);
    } catch (err) {
      toast(err.message);
    }
  }

  function releaseAvailable(runId) {
    if (!runId) return false;
    const history = (state.release && state.release.history) || [];
    const item = history.find((entry) => entry.run_id === runId);
    return !item || item.available !== false;
  }

  function showLayerDiff(diff) {
    if (!diff) return;
    state.lastDiff = diff;
    const sec = $("ywl-diff-sec");
    if (!sec) return;
    sec.hidden = false;
    const counts = diff.counts || {};
    const cards = [
      ["上一版本事件", counts.prev_events],
      ["本版本事件", counts.events],
      ["新增", counts.added],
      ["移除", counts.removed],
      ["等级上升", counts.tier_up],
      ["等级下降", counts.tier_down],
      ["农田压制", counts.farmland_suppressed],
      ["质量门", counts.quality_gated_total],
    ].map(([label, value]) =>
      "<div><span>" + esc(label) + "</span><b>" + esc(value == null ? "—" : value) + "</b></div>").join("");
    const changes = (diff.tier_changes || []).slice(0, 8).map((item) =>
      "<li>" + esc(item.id) + "：" + esc(item.from) + " → " + esc(item.to) + "</li>").join("");
    $("ywl-diff").innerHTML =
      '<div class="ywl-diff-grid">' + cards + "</div>" +
      (changes ? '<ul class="ywl-list"><b>等级变化（前 8 条）</b>' + changes + "</ul>" : "") +
      '<p class="ywl-note">' + esc(diff.note || "diff 只描述版本差异，不是精度验证。") + "</p>";
    const rollback = $("ywl-rollback");
    if (rollback) {
      const canWrite = !!state.user && ["admin", "commander"].includes(state.user.role);
      const prevOk = releaseAvailable(diff.prev_run_id);
      rollback.disabled = !prevOk || !canWrite;
      rollback.title = !diff.prev_run_id ? "没有可回滚的上一版本"
        : (prevOk ? ("回滚到 " + diff.prev_run_id) : "上一版本已清理，不能回滚");
    }
  }

  async function rollbackLayerDiff() {
    const diff = state.lastDiff;
    if (!diff || !diff.prev_run_id) { toast("没有可回滚的上一版本"); return; }
    if (!releaseAvailable(diff.prev_run_id)) { toast("上一版本已清理，不能回滚"); return; }
    if (!window.confirm("确认回滚到 " + diff.prev_run_id + "？只切换展示版本，不改数据库历史。")) return;
    try {
      await api("/api/yantai/releases/" + encodeURIComponent(diff.prev_run_id) + "/rollback",
        { method: "POST" });
      toast("已回滚到 " + diff.prev_run_id);
      await fetchRelease(false);
      await loadLayerStatus();
      try { await load(); } catch (_) { /* ignore */ }
      $("ywl-diff-sec").hidden = true;
    } catch (err) {
      toast(err.message + (err.status === 403 ? "（需要管理员角色）" : ""));
    }
  }

  async function openActiveDiff() {
    const active = state.release && state.release.active_run_id;
    if (!active) { toast("暂无激活版本"); return; }
    openLayerDrawer();
    try {
      const diff = await api("/api/yantai/releases/" + encodeURIComponent(active) + "/diff");
      showLayerDiff(diff);
    } catch (err) {
      toast(err.message);
    }
  }

  // ------------------------------------------------ 班次补查计划（review plan）
  const planState = { plan: null, ids: new Set(), busy: false, events: [], runId: "" };

  function planDefaultDeadline() {
    return new Date(Date.now() + 7 * 86400000).toISOString().slice(0, 10);
  }

  function openPlanDrawer(options) {
    const opts = options || {};
    const el = $("ywr-overlay");
    if (!el) return;
    if (!state.user) { toast("请先在案件工作台登录，再制定补查计划"); return; }
    el.hidden = false;
    planState.plan = null;
    const all = state.events || [];
    let runId = state.run || "";
    let candidates = all;
    if (opts.focusEventId) {
      const focus = all.find((event) => event.id === opts.focusEventId);
      candidates = focus ? [focus] : [];
      runId = (focus && focus.run_id) || runId;
    } else if (!runId && all.length) {
      const counts = {};
      all.forEach((event) => {
        const key = event.run_id || "";
        counts[key] = (counts[key] || 0) + 1;
      });
      runId = Object.keys(counts).sort((a, b) => counts[b] - counts[a])[0] || "";
      candidates = runId ? all.filter((event) => event.run_id === runId) : all;
    }
    planState.runId = runId;
    planState.events = candidates;
    planState.ids = new Set(opts.focusEventId
      ? candidates.filter((event) => event.id === opts.focusEventId).map((event) => event.id)
      : candidates.slice(0, 60).map((event) => event.id));
    $("ywr-setup").hidden = false;
    $("ywr-result").hidden = true;
    $("ywr-msg").textContent = "";
    $("ywr-result-msg").textContent = "";
    $("ywr-deadline").value = planDefaultDeadline();
    $("ywr-sub").textContent = "批次 " + (runId || "当前筛选队列") +
      (opts.focusEventId ? "；已带入更正缺项事件 " + opts.focusEventId : "") +
      "；草案只排序补查动作，不认定违法、不自动派单。";
    renderPlanCandidates();
  }

  function closePlanDrawer() {
    const el = $("ywr-overlay");
    if (el) el.hidden = true;
  }

  function renderPlanCandidates() {
    const box = $("ywr-events");
    const events = planState.events || [];
    $("ywr-event-count").textContent = "（" + planState.ids.size + " / " + events.length + "）";
    if (!events.length) {
      box.innerHTML = '<p class="ywl-note">当前筛选没有事件。</p>';
      return;
    }
    box.innerHTML = events.slice(0, 60).map((event) =>
      '<label><input type="checkbox" value="' + esc(event.id) + '"' +
      (planState.ids.has(event.id) ? " checked" : "") + ">" +
      "<span>" + esc(event.priority || "") + " · " + esc(event.title || event.id) + "</span></label>"
    ).join("");
    box.querySelectorAll("input").forEach((cb) => {
      cb.addEventListener("change", () => {
        if (cb.checked) planState.ids.add(cb.value);
        else planState.ids.delete(cb.value);
        $("ywr-event-count").textContent =
          "（" + planState.ids.size + " / " + events.length + "）";
      });
    });
  }

  async function createPlan() {
    if (planState.busy) return;
    const ids = [...planState.ids];
    if (!ids.length) { $("ywr-msg").textContent = "请至少选择一条候选。"; return; }
    if (ids.length > 60) { $("ywr-msg").textContent = "单次最多 60 条候选。"; return; }
    planState.busy = true;
    $("ywr-msg").textContent = "正在生成草案…";
    try {
      const plan = await api("/api/yantai/review-plans", {
        method: "POST",
        body: {
          run_id: planState.runId || null,
          event_ids: ids,
          image_scenes: Number($("ywr-image").value || 0),
          analyst_minutes: Number($("ywr-minutes").value || 0),
          field_hours: Number($("ywr-field").value || 0),
          deadline: $("ywr-deadline").value || null,
        },
      });
      planState.plan = plan;
      $("ywr-setup").hidden = true;
      $("ywr-result").hidden = false;
      renderPlan();
    } catch (err) {
      $("ywr-msg").textContent = err.message;
    } finally {
      planState.busy = false;
    }
  }

  function planStatusLabel(status) {
    return {
      draft: "草案（待确认）", confirmed: "已确认", executing: "执行中",
      partial: "部分完成", closed: "已结项", cancelled: "已取消",
    }[status] || status || "—";
  }

  function planGapLabels(plan, gapIds) {
    return (gapIds || []).map((gapId) => {
      const gap = (plan.gaps || []).find((item) => item.gap_id === gapId);
      return gap ? gap.label : gapId;
    }).join("、");
  }

  function planActionCard(plan, action, kind) {
    const events = (action.event_ids || []).map((eventId) =>
      '<button type="button" data-plan-event="' + esc(eventId) + '">' + esc(eventId) + "</button>"
    ).join("");
    const quote = action.resource_quote || {};
    return '<div class="ywr-action ' + kind + '">' +
      "<b>" + esc(action.label || action.type) + "</b>" +
      '<div class="ywr-meta">' + esc(planStatusLabel(plan.current_status || plan.status)) +
      (action.selection_rank ? " · 序 " + action.selection_rank : "") +
      " · 影像 " + Number(quote.image_scenes || 0) + " 景" +
      " · 内业 " + Number(quote.analyst_minutes || 0) + " 分" +
      (Number(quote.field_hours || 0) ? " · 外业 " + Number(quote.field_hours).toFixed(1) + " 小时" : "") +
      " · 适配 " + Object.values(action.evidence_fit || {}).map((v) => Number(v).toFixed(2)).join("/") +
      "</div>" +
      '<div class="ywr-meta">疑点：' + esc(planGapLabels(plan, action.gap_links)) + "</div>" +
      (action.expected_finding ? '<div class="ywr-meta">验收：' + esc(action.expected_finding) + "</div>" : "") +
      (action.arrival_at ? '<div class="ywr-meta">可在 ' + esc(String(action.arrival_at).slice(0, 10)) + " 前获得</div>" : "") +
      '<div class="ywr-links">' + events + "</div></div>";
  }

  function renderPlan() {
    const plan = planState.plan;
    if (!plan) return;
    const ledger = plan.ledger || {};
    const coverage = plan.coverage || {};
    const reserved = ledger.reserved || {};
    const remaining = ledger.remaining || {};
    $("ywr-summary").innerHTML = '<div class="ywr-summary">' +
      "<div><span>状态</span><b>" + esc(planStatusLabel(plan.current_status || plan.status)) + "</b></div>" +
      "<div><span>版本 / 快照</span><b>v" + esc(plan.current_version || plan.version || 1) + " · " +
      esc(String(plan.snapshot_digest || "").slice(0, 12)) + "</b></div>" +
      "<div><span>预算占用量</span><b>" + Number(reserved.image_scenes || 0) + " 景 · " +
      Number(reserved.analyst_minutes || 0) + " 分 · " + Number(reserved.field_hours || 0).toFixed(1) + " 小时</b></div>" +
      "<div><span>疑点覆盖</span><b>" + Number(coverage.covered_total || 0) + " / " +
      Number(coverage.pending_total || 0) + " 个待查疑点</b></div>" +
      "</div>" +
      '<p class="ywl-note">剩余预算：' + Number(remaining.image_scenes || 0) + " 景 · " +
      Number(remaining.analyst_minutes || 0) + " 分 · " + Number(remaining.field_hours || 0).toFixed(1) +
      " 小时。适配分是专家档位，不是概率；高分报价为估计值。</p>";

    const selected = (plan.selected || []).map((action) =>
      planActionCard(plan, action, action.bundled ? "merge" : "first")).join("");
    const prerequisite = (plan.prerequisite || []).map((action) =>
      planActionCard(plan, action, "defer")).join("");
    const deferred = (plan.unscheduled || []).slice(0, 12).map((item) =>
      '<div class="ywr-action defer"><b>' + esc(item.label || item.action_id) + "</b>" +
      '<div class="ywr-meta">暂缓原因：' + esc((item.reason || []).join("、")) + "</div></div>"
    ).join("");
    const coverageTable = renderPlanCoverage(plan);
    $("ywr-groups").innerHTML =
      coverageTable +
      '<div class="ywr-group"><h3>先做 / 可合并（' + (plan.selected || []).length + "）</h3>" +
      (selected || '<p class="ywl-note">本预算内没有可执行的正收益动作。</p>') + "</div>" +
      (prerequisite ? '<div class="ywr-group"><h3>零成本前置登记（不占名额）</h3>' + prerequisite + "</div>" : "") +
      (deferred ? '<div class="ywr-group"><h3>暂缓（前 12 条）</h3>' + deferred + "</div>" : "");

    const canConfirm = (plan.current_status || plan.status) === "draft";
    $("ywr-confirm").disabled = !canConfirm;
    $("ywr-confirm").title = canConfirm ? "确认后按预留额度占用预算" : "当前状态不能确认";
    $("ywr-groups").querySelectorAll("[data-plan-event]").forEach((btn) => {
      btn.addEventListener("click", () => {
        closePlanDrawer();
        selectEvent(btn.dataset.planEvent, false);
      });
    });
    renderPlanReceipts(plan);
  }

  function renderPlanCoverage(plan) {
    const gaps = plan.gaps || [];
    if (!gaps.length) return "";
    const rows = (plan.coverage && plan.coverage.by_event) || (() => {
      const grouped = {};
      gaps.forEach((gap) => {
        const eventId = String(gap.event_id || "未提供");
        const row = grouped[eventId] || (grouped[eventId] = {
          event_id: eventId, gap_total: 0, resolved: 0, planned: 0, pending: 0,
        });
        row.gap_total += 1;
        if (gap.status === "resolved") row.resolved += 1;
        else if (gap.status === "blocked_gate") row.blocked += 1;
        else row.pending += 1;
      });
      return Object.values(grouped);
    })();
    const body = rows.map((row) => {
      const stateText = row.state_label || (row.resolved >= row.gap_total ? "已补齐"
        : row.resolved > 0 ? "部分补齐" : "仍缺");
      return "<tr><td>" + esc(row.event_id) + "</td><td>" + Number(row.gap_total || 0) +
        "</td><td>" + Number(row.resolved || 0) + "</td><td>" + Number(row.planned || 0) +
        "</td><td>" + Number(row.pending || 0) + "</td><td>" + esc(stateText) + "</td></tr>";
    }).join("");
    return '<div class="ywr-group ywr-coverage"><h3>影像覆盖：谁被覆盖、仍缺谁</h3>' +
      '<table><thead><tr><th>事件</th><th>疑点</th><th>已解决</th><th>本计划覆盖</th><th>仍缺</th><th>状态</th></tr></thead>' +
      "<tbody>" + body + "</tbody></table>" +
      '<p class="ywl-note">“已解决”只来自人工确认的回执；计划覆盖不等于已补齐。</p></div>';
  }

  function renderPlanReceipts(plan) {
    const box = $("ywr-receipts");
    const status = plan.current_status || plan.status;
    if (!["confirmed", "executing", "partial"].includes(status)) {
      box.innerHTML = "";
      return;
    }
    const selected = plan.selected || [];
    if (!selected.length) { box.innerHTML = ""; return; }
    box.innerHTML = '<div class="ywr-group"><h3>导入回执（逐疑点验收）</h3>' +
      selected.map((action, index) => {
        const quote = action.resource_quote || {};
        const outcomes = (action.gap_links || []).map((gapId) =>
          '<label><span>' + esc(planGapLabels(plan, [gapId])) + "</span>" +
          '<select data-gap="' + esc(gapId) + '">' +
          '<option value="resolved">已解决</option>' +
          '<option value="unresolved">仍未解决</option>' +
          '<option value="needs_review">待人工评审</option>' +
          "</select></label>"
        ).join("");
        return '<div class="ywr-receipt" data-action="' + esc(action.action_id) + '" data-index="' + index + '">' +
          "<h3>" + esc(action.label || action.type) + "</h3>" +
          '<div class="ywl-row">' +
          '<label>拍摄日期<input type="date" data-field="captured_at"></label>' +
          '<label>发布/到件日期<input type="date" data-field="provider_date"></label>' +
          '<label>来源类别<select data-field="source_class">' +
          ["historical_observation", "live_return", "public_register_excerpt", "controlled_fixture"]
            .map((value) => '<option value="' + value + '"' +
              (value === action.source_class ? " selected" : "") + ">" + value + "</option>").join("") +
          "</select></label>" +
          '<label>证据版本<input type="text" data-field="evidence_version" placeholder="如 img-20261210-v1"></label>' +
          '<label>实际影像（景）<input type="number" min="0" step="1" data-res="image_scenes" value="' +
          Number(quote.image_scenes || 0) + '"></label>' +
          '<label>实际内业（分）<input type="number" min="0" step="1" data-res="analyst_minutes" value="' +
          Number(quote.analyst_minutes || 0) + '"></label>' +
          "</div>" +
          '<div class="ywr-gap-outcomes">' + outcomes + "</div>" +
          '<label>备注<input type="text" data-field="note" placeholder="覆盖不足/云遮挡/证照版本等"></label>' +
          '<div class="ywr-actions-row"><button type="button" class="yw-btn small" data-receipt-submit="' +
          esc(action.action_id) + '">提交回执并重排</button>' +
          '<span class="ywl-note" data-receipt-msg></span></div></div>';
      }).join("") + "</div>";
    box.querySelectorAll("[data-receipt-submit]").forEach((btn) => {
      btn.addEventListener("click", () => submitPlanReceipt(btn.dataset.receiptSubmit));
    });
  }

  async function confirmPlan() {
    const plan = planState.plan;
    if (!plan || planState.busy) return;
    planState.busy = true;
    $("ywr-result-msg").textContent = "正在确认…";
    try {
      const key = (window.crypto && crypto.randomUUID)
        ? crypto.randomUUID()
        : "idem-" + Date.now() + "-" + Math.random().toString(16).slice(2);
      const res = await api("/api/yantai/review-plans/" + encodeURIComponent(plan.plan_id) + "/confirm", {
        method: "POST",
        body: { version: plan.current_version || plan.version, idempotency_key: key },
      });
      planState.plan = res.plan;
      renderPlan();
      $("ywr-result-msg").textContent = res.created
        ? "已确认 v" + (res.plan.current_version || res.plan.version) + "；预算已预留，可导入回执。"
        : "该确认键已处理过，返回原结果。";
    } catch (err) {
      $("ywr-result-msg").textContent = err.message;
    } finally {
      planState.busy = false;
    }
  }

  async function replayPlan() {
    const plan = planState.plan;
    if (!plan) return;
    try {
      const res = await api("/api/yantai/review-plans/" + encodeURIComponent(plan.plan_id) + "/replay");
      $("ywr-result-msg").textContent = res.match
        ? "重放一致：同一快照与规则得到相同选择（" + res.replayed_selected.length + " 项）。"
        : "重放不一致：请检查策略版本或快照（" + res.expected_selected.length + " vs " +
          res.replayed_selected.length + "）。";
    } catch (err) {
      $("ywr-result-msg").textContent = err.message;
    }
  }

  async function submitPlanReceipt(actionId) {
    const plan = planState.plan;
    if (!plan) return;
    const form = $("ywr-receipts").querySelector('[data-action="' + actionId + '"]');
    if (!form) return;
    const read = (selector) => {
      const el = form.querySelector(selector);
      return el ? el.value : "";
    };
    const outcomes = {};
    form.querySelectorAll("select[data-gap]").forEach((select) => {
      outcomes[select.dataset.gap] = select.value;
    });
    const actual = {};
    form.querySelectorAll("input[data-res]").forEach((input) => {
      actual[input.dataset.res] = Number(input.value || 0);
    });
    const body = {
      action_id: actionId,
      evidence_version: read('[data-field="evidence_version"]'),
      source_class: read('[data-field="source_class"]'),
      captured_at: read('[data-field="captured_at"]') || null,
      provider_date: read('[data-field="provider_date"]') || null,
      outcomes_by_gap: outcomes,
      actual_resources: actual,
      note: read('[data-field="note"]') || null,
    };
    const msg = form.querySelector("[data-receipt-msg]");
    if (msg) msg.textContent = "提交中…";
    try {
      const res = await api("/api/yantai/review-plans/" + encodeURIComponent(plan.plan_id) + "/receipts", {
        method: "POST", body,
      });
      planState.plan = res.plan;
      renderPlan();
      $("ywr-result-msg").textContent = res.created
        ? "回执已写入；计划更新为 v" + (res.plan.current_version || res.plan.version) +
          "（" + planStatusLabel(res.plan.current_status || res.plan.status) + "）。"
        : "该动作与证据版本的回执已存在，未重复写入。";
    } catch (err) {
      if (msg) msg.textContent = err.message;
    }
  }

  async function boot() {
    const bootGuard = setTimeout(() => {
      hideBoot();
    }, 18000);
    initMap();
    initCompareViewer();
    bind();
    setSplit(50);
    try {
      if (window.DemoSession) {
        try { await window.DemoSession.ensureSession(); } catch (_) { /* 匿名或非演示模式保持原鉴权边界 */ }
      }
      await load();
      applyDeepLink();
      if (!state.releasePoll) {
        state.releasePoll = setInterval(() => fetchRelease(false), 300000);
      }
    } catch (err) {
      $("yw-event-list").innerHTML = '<p style="padding:12px;color:#b42318;font-size:11px">加载失败：' + esc(err.message) + "。加载失败不显示“零异常”。</p>";
      $("yw-coverage").innerHTML = '<p style="color:#b42318">覆盖数据加载失败。</p>';
      toast(err.message);
    } finally {
      clearTimeout(bootGuard);
      hideBoot();
    }
  }

  function hideBoot() {
    const b = $("boot-screen");
    if (!b || b.dataset.leaving === "1") return;
    b.dataset.leaving = "1";
    const wait = Math.max(0, 1600 - (performance.now() - BOOT_STARTED));
    setTimeout(() => {
      b.classList.add("boot-leaving");
      setTimeout(() => b.remove(), 900);
    }, wait);
  }

  boot();
})();
