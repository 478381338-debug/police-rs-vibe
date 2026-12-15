(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const TOKEN_KEY = "qs_arrival_token";
  const CONTEXT_KEY = "qs_mobile_context";
  const LAST_CHECKIN_PREFIX = "qs_last_checkin:";
  const DB_NAME = "qs-mobile";
  const DB_VERSION = 1;
  const MAX_FILES = 8;
  const MAX_TOTAL = 45 * 1024 * 1024;
  const PRECHECK_KEY_PREFIX = "qs_precheck_job:";
  const PREVIEW_MAX_EDGE = 1024;
  const PREVIEW_MAX_BYTES = 250 * 1024;

  const state = {
    token: "",
    context: null,
    coords: null,
    files: [],
    queue: [],
    syncing: false,
    db: null,
    lastCheckinId: null,
    heading: null,
    precheck: {
      status: "idle", jobId: null, job: null, error: "", timer: null,
      lateTimer: null, expectedDigest: "", noted8: false, startedAt: 0,
    },
  };

  /* ---------------- 基础工具 ---------------- */
  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function toast(message, bad = false) {
    const el = $("#toast");
    el.textContent = message;
    el.classList.toggle("bad", !!bad);
    el.classList.add("show");
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => el.classList.remove("show"), 3600);
  }

  function fmtTime(value) {
    if (!value) return "未设置";
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return String(value);
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function fmtSize(bytes) {
    if (!bytes && bytes !== 0) return "";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  }

  function fmtDist(meters) {
    if (meters == null || !Number.isFinite(meters)) return "—";
    if (meters < 1000) return `${Math.round(meters)} m`;
    return `${(meters / 1000).toFixed(1)} km`;
  }

  function haversine(lon1, lat1, lon2, lat2) {
    const R = 6371000;
    const rad = Math.PI / 180;
    const dLat = (lat2 - lat1) * rad;
    const dLon = (lon2 - lon1) * rad;
    const a = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLon / 2) ** 2;
    return 2 * R * Math.asin(Math.min(1, Math.sqrt(a)));
  }

  function bearing(lon1, lat1, lon2, lat2) {
    const rad = Math.PI / 180;
    const y = Math.sin((lon2 - lon1) * rad) * Math.cos(lat2 * rad);
    const x = Math.cos(lat1 * rad) * Math.sin(lat2 * rad) -
      Math.sin(lat1 * rad) * Math.cos(lat2 * rad) * Math.cos((lon2 - lon1) * rad);
    return (Math.atan2(y, x) / rad + 360) % 360;
  }

  function deviceLabel() {
    const ua = String(navigator.userAgent || "").slice(0, 170);
    return ua;
  }

  async function sha256Hex(file) {
    if (!window.crypto || !crypto.subtle || file.size > 20 * 1024 * 1024) return "";
    const buf = await file.arrayBuffer();
    const digest = await crypto.subtle.digest("SHA-256", buf);
    return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
  }

  /* ---------------- 网络与令牌 ---------------- */
  async function api(path, options = {}) {
    const headers = Object.assign({ "X-Arrival-Token": state.token }, options.headers || {});
    const res = await fetch(path, Object.assign({}, options, { headers, cache: "no-store" }));
    let data = null;
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) {
      data = await res.json().catch(() => null);
    }
    if (!res.ok) {
      let msg = (data && (data.detail || data.message)) || `请求失败（HTTP ${res.status}）`;
      if (typeof msg !== "string") msg = JSON.stringify(msg);
      const err = new Error(msg);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  function tokenFromHash() {
    const m = String(location.hash || "").match(/(?:^#|&)t=([^&]+)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  function rememberCheckin(id) {
    state.lastCheckinId = id;
    const caseId = state.context && state.context.case && state.context.case.id;
    if (caseId) localStorage.setItem(LAST_CHECKIN_PREFIX + caseId, id);
  }

  function recallCheckin() {
    const caseId = state.context && state.context.case && state.context.case.id;
    if (!caseId) return state.lastCheckinId;
    return state.lastCheckinId || localStorage.getItem(LAST_CHECKIN_PREFIX + caseId) || null;
  }

  function clearToken() {
    state.token = "";
    state.context = null;
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(CONTEXT_KEY);
  }

  async function loadContext() {
    try {
      const data = await api("/api/mobile/context");
      state.context = data;
      localStorage.setItem(CONTEXT_KEY, JSON.stringify(data));
      state.lastCheckinId = recallCheckin();
      return data;
    } catch (err) {
      if (err.status === 401 || err.status === 403 || err.status === 404) {
        clearToken();
        throw err;
      }
      const cached = localStorage.getItem(CONTEXT_KEY);
      if (cached) {
        try {
          state.context = JSON.parse(cached);
          state.lastCheckinId = recallCheckin();
          toast("离线模式：显示上次缓存的案件信息", false);
          return state.context;
        } catch (_) {
          /* ignore */
        }
      }
      throw err;
    }
  }

  /* ---------------- 页面状态 ---------------- */
  function showGate(message) {
    $("#gate").hidden = false;
    $("#case-view").hidden = true;
    $("#gate-error").textContent = message || "";
  }

  function showCase() {
    $("#gate").hidden = true;
    $("#case-view").hidden = false;
    renderContext();
    refreshQueue();
  }

  function statusChip(status) {
    const el = $("#case-status");
    el.textContent = status || "—";
    el.className = "chip";
    if (status === "已归档") el.classList.add("ok");
    else if (status === "已复核" || status === "待复核") el.classList.add("warn");
    else if (status === "已退回") el.classList.add("bad");
  }

  function renderContext() {
    const ctx = state.context;
    if (!ctx) return;
    const c = ctx.case || {};
    statusChip(c.status);
    $("#case-no").textContent = c.case_no || "—";
    $("#case-title").textContent = c.title || "未命名案件";
    $("#case-due").textContent = c.due_at ? `截止 ${fmtTime(c.due_at)}` : "未设截止时间";
    const hazard = $("#case-hazard");
    if (c.dominant_hazard) {
      hazard.hidden = false;
      hazard.textContent = `主要疑似问题：${c.dominant_hazard}`;
    } else {
      hazard.hidden = true;
    }
    $("#m-priority").textContent = c.priority_score == null ? "—" : Number(c.priority_score).toFixed(1);
    $("#m-priority").title = c.priority_label || "";
    $("#m-danger").textContent = c.current_danger == null ? "—" : Number(c.current_danger).toFixed(1);
    $("#m-danger").title = c.current_danger_label || "";
    updateDistance();

    $("#case-summary").textContent = c.summary || "指挥中心未填写补充说明。";
    const advice = $("#case-advice");
    if (c.advice) {
      advice.hidden = false;
      advice.textContent = `处置建议：${c.advice}`;
    } else {
      advice.hidden = true;
    }
    $("#case-coords").textContent = (c.lon != null && c.lat != null)
      ? `${Number(c.lon).toFixed(6)}, ${Number(c.lat).toFixed(6)}` : "—";
    $("#case-police").textContent = c.nearest_police
      ? `${c.nearest_police}${c.dist_police_km != null ? ` · 直线 ${Number(c.dist_police_km).toFixed(1)} km` : ""}`
      : "未登记";
    $("#case-contact").textContent = ctx.contact || "—";

    const locked = $("#checkin-locked");
    if (ctx.can_checkin === false) {
      locked.hidden = false;
      locked.textContent = `案件当前为“${c.status || "未知"}”，已不能继续签到或上传证据。`;
      $("#checkin-btn").disabled = true;
    } else {
      locked.hidden = true;
      $("#checkin-btn").disabled = false;
    }
    $("#checkin-hint").textContent = ctx.remaining_uses == null
      ? "不限签到次数 · 联网即时上传，离线自动暂存"
      : `剩余 ${ctx.remaining_uses} 次可用 · 联网即时上传，离线自动暂存`;

    renderTasks(ctx.tasks || []);
    const last = recallCheckin();
    if (last) {
      $("#after-checkin").hidden = false;
      $("#last-checkin").textContent = last;
    } else {
      $("#after-checkin").hidden = true;
    }
    drawSketch();
    const currentTask = $("#task-select").value;
    if (currentTask && !state.precheck.job && !state.files.length) restorePrecheckForTask(currentTask);
  }

  function updateDistance() {
    const c = state.context && state.context.case;
    const coords = getCoords();
    if (!c || c.lon == null || c.lat == null || !coords) {
      $("#m-distance").textContent = "—";
      $("#m-distance").title = "";
      return;
    }
    const meters = haversine(coords.lon, coords.lat, Number(c.lon), Number(c.lat));
    $("#m-distance").textContent = fmtDist(meters);
    $("#m-distance").title = "现场 GPS 与案件点的直线距离，不是道路距离";
  }

  function renderTasks(tasks) {
    const list = $("#task-list");
    const select = $("#task-select");
    $("#task-count").textContent = tasks.length ? `${tasks.length} 项` : "无任务";
    list.innerHTML = tasks.length ? tasks.map((t) => `
      <div class="task">
        <div class="task-top"><b>${esc(t.title)}</b><span class="task-status ${esc(t.status)}">${esc(t.status)}</span></div>
        <div class="task-meta"><span class="mono">${esc(t.id)}</span>${t.due_at ? `<span>截止 ${esc(fmtTime(t.due_at))}</span>` : ""}</div>
      </div>`).join("") : `<p class="empty-small">暂未指派细分任务，可直接完成到场签到并上传现场情况。</p>`;

    const current = select.value;
    select.innerHTML = `<option value="">不关联任务</option>` + tasks.map((t) => {
      const suffix = t.status === "已完成" ? "（已完成）" : t.status === "已退回" ? "（已退回）" : "";
      const disabled = t.status === "已完成" || t.status === "已退回" ? " disabled" : "";
      return `<option value="${esc(t.id)}"${disabled}>${esc(t.title)}${suffix}</option>`;
    }).join("");
    if (current && tasks.some((t) => t.id === current)) select.value = current;
    else {
      const open = tasks.find((t) => t.status === "待接收" || t.status === "核查中");
      if (open) select.value = open.id;
    }
  }

  /* ---------------- 示意 canvas ---------------- */
  function drawSketch() {
    const el = $("#sketch");
    if (!el || typeof L === "undefined") return;
    const c = state.context && state.context.case;
    const coords = getCoords();
    if (!state.map) {
      state.map = L.map(el, { zoomControl: false, attributionControl: false }).setView([37.2, 120.3], 12);
      L.tileLayer("/api/tile/tdt/{z}/{x}/{y}", {
        maxZoom: 18, maxNativeZoom: 17, errorTileUrl: "/static/assets/tile-fallback.png",
      }).addTo(state.map);
      state.mapLayer = L.layerGroup().addTo(state.map);
    }
    const map = state.map;
    const layer = state.mapLayer;
    layer.clearLayers();
    const points = [];
    if (c && c.geometry) {
      const poly = L.geoJSON(c.geometry, {
        style: { color: "#ff5b52", weight: 2, fillColor: "#ff5b52", fillOpacity: .16, dashArray: "4 4" },
      }).addTo(layer);
      try {
        const b = poly.getBounds();
        if (b && b.isValid()) {
          points.push(b.getSouthWest(), b.getNorthEast());
        }
      } catch (_) {}
    } else if (c && Array.isArray(c.bbox) && c.bbox.length === 4) {
      const rect = L.rectangle([[Number(c.bbox[1]), Number(c.bbox[0])], [Number(c.bbox[3]), Number(c.bbox[2])]], {
        color: "#ff5b52", weight: 2, fillColor: "#ff5b52", fillOpacity: .16, dashArray: "4 4",
      }).addTo(layer);
      points.push(rect.getBounds().getSouthWest(), rect.getBounds().getNorthEast());
    }
    if (c && c.lon != null && c.lat != null) {
      const caseLL = [Number(c.lat), Number(c.lon)];
      L.circleMarker(caseLL, { radius: 7, color: "#ff5b52", weight: 2, fillColor: "#ff5b52", fillOpacity: .5 })
        .bindTooltip("案件点", { permanent: false }).addTo(layer);
      points.push(caseLL);
    }
    if (coords) {
      const gpsLL = [coords.lat, coords.lon];
      L.circleMarker(gpsLL, { radius: 7, color: "#38bdf8", weight: 2, fillColor: "#38bdf8", fillOpacity: .5 })
        .bindTooltip("当前位置", { permanent: false }).addTo(layer);
      points.push(gpsLL);
    }
    if (points.length > 1) L.polyline(points, { color: "#22d3ee", weight: 1.5, dashArray: "6 5" }).addTo(layer);
    if (points.length) {
      if (points.length === 1) map.setView(points[0], 13);
      else map.fitBounds(L.latLngBounds(points).pad(0.4), { maxZoom: 14 });
    } else if (c) {
      map.setView([37.2, 120.3], 11);
    }
    setTimeout(() => map.invalidateSize(), 60);
  }

  /* ---------------- GPS ---------------- */
  function setGpsStatus(kind, text) {
    const el = $("#gps-status");
    el.className = "gps-status" + (kind ? " " + kind : "");
    el.textContent = text;
  }

  function getCoords() {
    if (state.coords) return state.coords;
    const lon = Number($("#manual-lon").value);
    const lat = Number($("#manual-lat").value);
    if (Number.isFinite(lon) && Number.isFinite(lat) && lon >= -180 && lon <= 180 && lat >= -90 && lat <= 90 &&
        ($("#manual-lon").value !== "" && $("#manual-lat").value !== "")) {
      return { lon, lat, accuracy: null, manual: true };
    }
    return null;
  }

  function initGps() {
    const gpsBtn = $("#gps-btn");
    const setGpsBtnLabel = (text) => {
      const span = gpsBtn.querySelector("span");
      if (span) span.textContent = text;
      else gpsBtn.textContent = text;
    };
    gpsBtn.addEventListener("click", () => {
      if (!navigator.geolocation) {
        setGpsStatus("bad", "当前设备暂不支持自动定位，请展开下方手动填写经纬度。");
        return;
      }
      gpsBtn.disabled = true;
      setGpsBtnLabel("定位中…");
      setGpsStatus("", "正在获取当前位置，请保持页面开启…");
      navigator.geolocation.getCurrentPosition((pos) => {
        gpsBtn.disabled = false;
        setGpsBtnLabel("获取定位");
        const c = pos.coords;
        state.coords = { lon: c.longitude, lat: c.latitude, accuracy: c.accuracy };
        $("#manual-lon").value = c.longitude.toFixed(6);
        $("#manual-lat").value = c.latitude.toFixed(6);
        const d = distanceToCase();
        const far = d != null && d > 2000;
        setGpsStatus(far ? "warn" : "ok",
          `已定位：${c.longitude.toFixed(6)}, ${c.latitude.toFixed(6)} · 精度约 ±${Math.round(c.accuracy || 0)} m` +
          (d != null ? ` · 距目标点 ${fmtDist(d)}` : "") +
          (far ? "（距离目标点较远，请核对是否已到达现场）" : ""));
        updateDistance();
        drawSketch();
      }, (err) => {
        gpsBtn.disabled = false;
        setGpsBtnLabel("获取定位");
        const map = { 1: "定位权限未开启，请在系统设置中允许定位，或手动填写坐标。", 2: "暂时无法获取位置信号，请到开阔处重试。", 3: "定位超时，请重试或手动填写坐标。" };
        setGpsStatus("bad", map[err.code] || "定位失败，请手动填写经纬度。");
      }, { enableHighAccuracy: true, timeout: 20000, maximumAge: 0 });
    });

    $("#gps-clear").addEventListener("click", () => {
      state.coords = null;
      $("#manual-lon").value = "";
      $("#manual-lat").value = "";
      setGpsStatus("", "已清除定位。可重新获取，或手动填写经纬度。");
      updateDistance();
      drawSketch();
    });

    ["#manual-lon", "#manual-lat"].forEach((sel) => {
      $(sel).addEventListener("input", () => {
        state.coords = null;
        const c = getCoords();
        setGpsStatus(c ? "warn" : "", c
          ? `已使用手动坐标：${c.lon.toFixed(6)}, ${c.lat.toFixed(6)}`
          : "尚未定位。如林区或室内信号弱，可展开下方手动填写坐标。");
        updateDistance();
        drawSketch();
      });
    });
  }

  function distanceToCase() {
    const c = state.context && state.context.case;
    const coords = getCoords();
    if (!c || c.lon == null || c.lat == null || !coords) return null;
    return haversine(coords.lon, coords.lat, Number(c.lon), Number(c.lat));
  }

  /* ---------------- 照片选择 ---------------- */
  function addFiles(fileList) {
    const incoming = Array.from(fileList || []);
    if (!incoming.length) return;
    for (const file of incoming) {
      if (state.files.length >= MAX_FILES) {
        toast(`最多选择 ${MAX_FILES} 个文件`, true);
        break;
      }
      const total = state.files.reduce((sum, f) => sum + f.file.size, 0);
      if (total + file.size > MAX_TOTAL) {
        toast("所选文件总大小超过 45MB，请分批上传", true);
        break;
      }
      if ([...state.files].some((f) => f.file.name === file.name && f.file.size === file.size && f.file.lastModified === file.lastModified)) {
        continue;
      }
      const isImg = /^image\//i.test(file.type || "");
      const thumbUrl = isImg ? URL.createObjectURL(file) : "";
      state.files.push({ file, hash: "", thumbUrl });
    }
    renderFiles();
    refreshLocalAndPrecheck();
    state.files.forEach((item, index) => {
      if (item.hash || item.hashing) return;
      item.hashing = true;
      sha256Hex(item.file).then((h) => {
        item.hash = h;
        item.hashing = false;
        renderFiles();
      }).catch(() => { item.hashing = false; });
    });
  }

  function renderFiles() {
    const list = $("#photo-list");
    list.innerHTML = state.files.map((item, index) => {
      const thumb = item.thumbUrl
        ? `<div class="photo-thumb"><img src="${esc(item.thumbUrl)}" alt="${esc(item.file.name)}"></div>`
        : `<div class="photo-thumb" aria-hidden="true"><svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polygon points="5 3 19 12 5 21 5 3"/></svg></div>`;
      const hashBadge = item.hash
        ? `<span class="photo-hash" title="校验码 ${esc(item.hash.slice(0, 12))}">已校验</span>`
        : (item.hashing ? `<span class="photo-hash">校验中…</span>` : "");
      return `
      <div class="photo">
        ${thumb}
        <div class="photo-info">
          <span class="photo-name">${esc(item.file.name)}</span>
          <div class="photo-meta">
            <span class="photo-size">${esc(fmtSize(item.file.size))}</span>
            ${hashBadge}
          </div>
        </div>
        <button class="q-del" type="button" data-photo="${index}" aria-label="移除 ${esc(item.file.name)}">×</button>
      </div>`;
    }).join("");
    const total = state.files.reduce((sum, f) => sum + f.file.size, 0);
    $("#photo-total").textContent = state.files.length ? `已选 ${state.files.length} 个文件 · 合计 ${fmtSize(total)}` : "";
    $$("[data-photo]", list).forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.photo);
        const removed = state.files.splice(idx, 1)[0];
        if (removed && removed.thumbUrl) URL.revokeObjectURL(removed.thumbUrl);
        renderFiles();
        onPhotoSetChanged();
      });
    });
  }

/* ---------------- 离场前质检（方案 2） ---------------- */
  const PRECHECK_LABELS = {
    idle: "未开始", local: "本地已检", queued: "离线待检", pending: "智能核验中",
    suggested: "已有建议", manual: "待人工核对", failed: "自检未完成",
  };
  const RESULT_LABELS = { covered: "已覆盖", uncertain: "不确定", missing: "缺失", manual: "待人工" };
  const RESULT_CLASS = { covered: "res-ok", uncertain: "res-warn", missing: "res-bad", manual: "res-manual" };

  function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

  function setPrecheckStatus(status, message) {
    state.precheck.status = status;
    if (message) $("#precheck-note").textContent = message;
    renderPrecheckState();
  }

  function renderPrecheckState() {
    const chip = $("#precheck-state");
    if (!chip) return;
    const status = state.precheck.status;
    chip.textContent = PRECHECK_LABELS[status] || status;
    chip.className = "chip";
    if (status === "suggested" || status === "local") chip.classList.add("ok");
    else if (status === "pending" || status === "queued") chip.classList.add("warn");
    else if (status === "failed") chip.classList.add("bad");
  }

  async function sha256Text(text) {
    if (!window.crypto || !crypto.subtle) return "";
    const buf = new TextEncoder().encode(text);
    const digest = await crypto.subtle.digest("SHA-256", buf);
    return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
  }

  function canvasToBlob(canvas, quality) {
    return new Promise((resolve, reject) => {
      canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("无法生成压缩副本"))), "image/jpeg", quality);
    });
  }

  async function fileToBitmap(file) {
    if (typeof createImageBitmap === "function") {
      try {
        return await createImageBitmap(file, { imageOrientation: "from-image" });
      } catch (_) { /* 老浏览器退回 Image */ }
    }
    const url = URL.createObjectURL(file);
    try {
      const img = await new Promise((resolve, reject) => {
        const image = new Image();
        image.onload = () => resolve(image);
        image.onerror = () => reject(new Error("图片无法解码"));
        image.src = url;
      });
      return img;
    } finally {
      setTimeout(() => URL.revokeObjectURL(url), 2000);
    }
  }

  function drawToCanvas(source, width, height) {
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    ctx.drawImage(source, 0, 0, width, height);
    return canvas;
  }

  function sharpnessOf(canvas) {
    const width = 160;
    const height = Math.max(40, Math.round(width * canvas.height / Math.max(1, canvas.width)));
    const small = drawToCanvas(canvas, width, height);
    const ctx = small.getContext("2d", { willReadFrequently: true });
    const data = ctx.getImageData(0, 0, width, height).data;
    const gray = new Float32Array(width * height);
    for (let i = 0; i < width * height; i += 1) {
      gray[i] = 0.299 * data[i * 4] + 0.587 * data[i * 4 + 1] + 0.114 * data[i * 4 + 2];
    }
    let sum = 0;
    let sumSq = 0;
    let count = 0;
    for (let y = 1; y < height - 1; y += 1) {
      for (let x = 1; x < width - 1; x += 1) {
        const i = y * width + x;
        const lap = 4 * gray[i] - gray[i - 1] - gray[i + 1] - gray[i - width] - gray[i + width];
        sum += lap;
        sumSq += lap * lap;
        count += 1;
      }
    }
    if (!count) return 0;
    const mean = sum / count;
    return Math.max(0, sumSq / count - mean * mean);
  }

  function exifTimeFromBuffer(buffer) {
    const view = new DataView(buffer);
    if (view.byteLength < 4 || view.getUint16(0) !== 0xFFD8) return null;
    let offset = 2;
    while (offset + 4 < view.byteLength) {
      const marker = view.getUint16(offset);
      if ((marker & 0xFF00) !== 0xFF00) break;
      const size = view.getUint16(offset + 2);
      if (marker === 0xE1 && offset + 10 < view.byteLength) {
        const exif = offset + 4;
        if (view.getUint32(exif) === 0x45786966) {
          const tiff = exif + 6;
          const little = view.getUint16(tiff) === 0x4949;
          const u16 = (p) => view.getUint16(p, little);
          const u32 = (p) => view.getUint32(p, little);
          if (u16(tiff + 2) !== 0x002A) return null;
          const ifd0 = tiff + u32(tiff + 4);
          const readIfd = (base) => {
            if (base + 2 > view.byteLength) return {};
            const count = u16(base);
            const tags = {};
            for (let i = 0; i < count; i += 1) {
              const entry = base + 2 + i * 12;
              if (entry + 12 > view.byteLength) break;
              const tag = u16(entry);
              const type = u16(entry + 2);
              const num = u32(entry + 4);
              const valueOff = entry + 8;
              if (type === 2 && num >= 19) {
                const start = tiff + u32(valueOff);
                if (start + 19 <= view.byteLength) {
                  let text = "";
                  for (let k = 0; k < 19; k += 1) {
                    const code = view.getUint8(start + k);
                    if (code === 0) break;
                    text += String.fromCharCode(code);
                  }
                  tags[tag] = text;
                }
              }
            }
            return tags;
          };
          const tags = readIfd(ifd0);
          let text = tags[0x9003] || tags[0x0132] || null;
          if (!text) {
            const count = u16(ifd0);
            for (let i = 0; i < count; i += 1) {
              const entry = ifd0 + 2 + i * 12;
              if (entry + 12 > view.byteLength) break;
              if (u16(entry) === 0x8769) {
                const exifIfd = tiff + u32(entry + 8);
                const exifTags = readIfd(exifIfd);
                text = exifTags[0x9003] || exifTags[0x0132] || null;
                break;
              }
            }
          }
          const m = String(text || "").match(/^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})/);
          if (!m) return null;
          const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), Number(m[4]), Number(m[5]), Number(m[6]));
          return Number.isNaN(d.getTime()) ? null : d.toISOString();
        }
      }
      offset += 2 + size;
    }
    return null;
  }

  async function readExifTime(file) {
    if (!/\.(jpe?g)$/i.test(file.name) && !/^image\/jpe?g$/i.test(file.type)) return null;
    try {
      const buffer = await file.slice(0, 256 * 1024).arrayBuffer();
      return exifTimeFromBuffer(buffer);
    } catch (_) {
      return null;
    }
  }

  async function buildPreview(file) {
    if (!/^image\//.test(file.type) && !/\.(jpe?g|png|webp|heic|heif)$/i.test(file.name)) {
      throw new Error("非图片文件不参与语义预检");
    }
    const bitmap = await fileToBitmap(file);
    const sourceW = bitmap.width || bitmap.naturalWidth;
    const sourceH = bitmap.height || bitmap.naturalHeight;
    if (!sourceW || !sourceH) throw new Error("图片尺寸无效");
    const scale = Math.min(1, PREVIEW_MAX_EDGE / Math.max(sourceW, sourceH));
    let width = Math.max(1, Math.round(sourceW * scale));
    let height = Math.max(1, Math.round(sourceH * scale));
    let canvas = drawToCanvas(bitmap, width, height);
    const sharpness = sharpnessOf(canvas);
    let quality = 0.82;
    let blob = await canvasToBlob(canvas, quality);
    for (let i = 0; i < 6 && blob.size > PREVIEW_MAX_BYTES; i += 1) {
      quality = Math.max(0.45, quality - 0.1);
      if (quality === 0.45 && blob.size > PREVIEW_MAX_BYTES) {
        width = Math.max(480, Math.round(width * 0.82));
        height = Math.max(360, Math.round(height * 0.82));
        canvas = drawToCanvas(bitmap, width, height);
      }
      blob = await canvasToBlob(canvas, quality);
    }
    if (blob.size > PREVIEW_MAX_BYTES) throw new Error(`压缩后仍超过 ${PREVIEW_MAX_BYTES / 1024} KB`);
    if (bitmap.close) bitmap.close();
    return {
      blob, width, height, sharpness,
      sharpnessOk: sharpness >= 25,
      sha: await sha256Hex(blob),
      exifTime: await readExifTime(file),
    };
  }

  async function ensurePreviews() {
    for (const item of state.files) {
      while (item.previewing) await sleep(80);
      if (item.preview) continue;
      item.previewing = true;
      try {
        item.preview = await buildPreview(item.file);
        item.previewError = "";
      } catch (err) {
        item.previewError = err.message || "无法生成预检副本";
      }
      item.previewing = false;
    }
    renderPrecheckLocal();
  }

  function renderPrecheckLocal() {
    const box = $("#precheck-local");
    if (!box) return;
    const items = state.files;
    $("#precheck-card").hidden = !items.length && !state.precheck.job;
    box.innerHTML = items.map((item) => {
      if (item.previewError) {
        return `<div class="precheck-photo"><div class="pp-main"><b>${esc(item.file.name)}</b><small class="pp-bad">${esc(item.previewError)}</small></div></div>`;
      }
      if (!item.preview) {
        return `<div class="precheck-photo"><div class="pp-main"><b>${esc(item.file.name)}</b><small>端侧检查中…</small></div></div>`;
      }
      const p = item.preview;
      const flags = [];
      if (!p.sharpnessOk) flags.push("画面偏模糊，建议重新对焦补拍");
      if (!p.exifTime) flags.push("未读取到拍摄时间");
      return `<div class="precheck-photo"><div class="pp-main">
        <b>${esc(item.file.name)}</b>
        <small>${p.width}×${p.height} · ${fmtSize(p.blob.size)} · 清晰度${p.sharpnessOk ? "良好" : "偏低"}</small>
        ${flags.length ? `<small class="pp-flag">${esc(flags.join(" · "))}</small>` : ""}
      </div></div>`;
    }).join("");
    if (items.length && state.precheck.status === "idle") {
      setPrecheckStatus("local", "已完成本地清晰度检测，联网后自动补充要素核验。");
    }
  }

  function onPhotoSetChanged() {
    clearTimeout(state.precheck.timer);
    state.precheck.job = null;
    state.precheck.jobId = null;
    state.precheck.expectedDigest = "";
    state.precheck.error = "";
    state.precheck.noted8 = false;
    renderPrecheck();
    refreshLocalAndPrecheck();
  }

  async function refreshLocalAndPrecheck() {
    if (!state.files.length) {
      renderPrecheckLocal();
      return;
    }
    $("#precheck-card").hidden = false;
    await ensurePreviews();
    schedulePrecheck(250);
  }

  function schedulePrecheck(delay) {
    clearTimeout(state.precheck.timer);
    state.precheck.timer = setTimeout(runPrecheck, delay || 0);
  }

  function selectedTaskId() {
    return $("#task-select").value || "";
  }

  function precheckCacheKey(taskId) {
    const caseId = state.context && state.context.case ? state.context.case.id : "";
    return `${PRECHECK_KEY_PREFIX}${caseId}:${taskId}`;
  }

  function rememberJobId(taskId, jobId) {
    if (!taskId || !jobId) return;
    try { localStorage.setItem(precheckCacheKey(taskId), jobId); } catch (_) { /* ignore */ }
  }

  function forgetJobId(taskId) {
    if (!taskId) return;
    try { localStorage.removeItem(precheckCacheKey(taskId)); } catch (_) { /* ignore */ }
  }

  function headingPayload() {
    const raw = $("#heading-deg").value;
    const deg = Number(raw);
    const ref = $("#heading-ref").value || "unknown";
    if (raw === "" || !Number.isFinite(deg)) return { deg: null, ref };
    return { deg: ((deg % 360) + 360) % 360, ref };
  }

  async function runPrecheck() {
    if (!state.files.length) return;
    const taskId = selectedTaskId();
    if (!taskId) {
      setPrecheckStatus("local", "未关联核查任务：无法生成工单清单，请先选择任务再预检。");
      return;
    }
    if (!navigator.onLine) {
      setPrecheckStatus("queued", "当前离线：预检副本与结论已留在本机，联网后自动重试；不影响签到和原件队列。");
      window.setTimeout(() => { if (navigator.onLine) runPrecheck(); }, 15000);
      return;
    }
    await ensurePreviews();
    const seen = new Set();
    const chosen = state.files.filter((item) => {
      if (!item.preview || item.previewError) return false;
      if (seen.has(item.preview.sha)) return false;
      seen.add(item.preview.sha);
      return true;
    });
    if (!chosen.length) {
      setPrecheckStatus("local", "没有可预检的图片副本。");
      return;
    }
    const coords = getCoords();
    const heading = headingPayload();
    const metas = chosen.map((item, index) => ({
      photo_id: `P${index + 1}`,
      filename: item.file.name,
      orig_sha256: item.hash || "",
      preview_sha256: item.preview.sha,
      lon: coords ? coords.lon : null,
      lat: coords ? coords.lat : null,
      gps_accuracy_m: coords && coords.accuracy != null ? coords.accuracy : null,
      heading_deg: heading.deg,
      heading_ref: heading.ref,
      exif_time: item.preview.exifTime,
      device_time: item.file.lastModified ? new Date(item.file.lastModified).toISOString() : null,
    }));
    const digest = await sha256Text(metas.map((m) => `${m.photo_id}:${m.preview_sha256}`).sort().join(";"));
    state.precheck.expectedDigest = digest;
    state.precheck.noted8 = false;
    state.precheck.startedAt = Date.now();
    state.precheck.job = null;
    state.precheck.error = "";
    setPrecheckStatus("pending", "正在进行影像核验，通常数秒内完成；也可先直接提交签到。");
    renderPrecheck();

    const fd = new FormData();
    fd.append("task_id", taskId);
    fd.append("photos", JSON.stringify(metas));
    const last = recallCheckin();
    if (last) fd.append("checkin_id", last);
    chosen.forEach((item, index) => {
      fd.append("previews", item.preview.blob, `${metas[index].photo_id}.jpg`);
    });
    try {
      const res = await api("/api/mobile/evidence-precheck", { method: "POST", body: fd });
      const job = res.job || {};
      if (job.task_id !== taskId) return;
      state.precheck.jobId = job.job_id;
      rememberJobId(taskId, job.job_id);
      if (job.status === "done" || job.status === "failed") {
        handlePrecheckJob(job);
        return;
      }
      pollPrecheck(job.job_id, taskId);
    } catch (err) {
      state.precheck.error = err.message;
      setPrecheckStatus("failed", `预检请求失败：${err.message}。原件上传和离线队列不受影响。`);
    }
  }

  async function pollPrecheck(jobId, taskId) {
    const started = state.precheck.startedAt || Date.now();
    let interval = 700;
    while (Date.now() - started < 10000) {
      await sleep(interval);
      interval = 1200;
      if (state.precheck.jobId !== jobId) return;
      try {
        const data = await api(`/api/mobile/evidence-precheck/${encodeURIComponent(jobId)}`);
        const job = data.job || {};
        if (job.task_id !== taskId) return;
        if (job.status === "done" || job.status === "failed") {
          handlePrecheckJob(job);
          return;
        }
      } catch (err) {
        if (err.status === 401 || err.status === 403) {
          setPrecheckStatus("failed", err.message);
          return;
        }
      }
      if (!state.precheck.noted8 && Date.now() - started >= 8000) {
        state.precheck.noted8 = true;
        $("#precheck-note").textContent = "核验耗时较长，可先提交签到与原图，结果稍后自动更新。";
      }
    }
    setPrecheckStatus("manual", "核验响应超时，已转人工复核；稍后可点“刷新结果”查看。");
    startLatePolling(jobId, taskId);
  }

  function startLatePolling(jobId, taskId) {
    clearInterval(state.precheck.lateTimer);
    const until = Date.now() + 3 * 60 * 1000;
    state.precheck.lateTimer = setInterval(async () => {
      if (Date.now() > until || !navigator.onLine) {
        clearInterval(state.precheck.lateTimer);
        return;
      }
      try {
        const data = await api(`/api/mobile/evidence-precheck/${encodeURIComponent(jobId)}`);
        const job = data.job || {};
        if (job.task_id !== taskId) return;
        if (job.status === "done" || job.status === "failed") {
          clearInterval(state.precheck.lateTimer);
          handlePrecheckJob(job);
        }
      } catch (_) { /* 网络恢复后继续 */ }
    }, 5000);
  }

  function handlePrecheckJob(job) {
    if (!job || job.task_id !== selectedTaskId()) return;
    if (state.precheck.expectedDigest && job.photo_set_digest && job.photo_set_digest !== state.precheck.expectedDigest) {
      state.precheck.error = "回执与当前图片清单不一致，已拒绝显示旧结果。";
      setPrecheckStatus("manual", state.precheck.error);
      return;
    }
    state.precheck.job = job;
    state.precheck.jobId = job.job_id;
    rememberJobId(job.task_id, job.job_id);
    const result = job.result || null;
    if (job.status === "failed") {
      setPrecheckStatus("failed", `预检作业失败：${job.error || "未知错误"}。原件上传不受影响。`);
    } else if (result && result.degraded) {
      setPrecheckStatus("manual", "视觉语义服务未启用或不可用：已降级为人工核验；方向扇区与端侧质量结果仍有效。");
    } else if (result && result.manual_required) {
      setPrecheckStatus("manual", "预检发现缺项或不确定项：请按补拍建议补拍，或写说明交由内业核对。");
    } else if (result) {
      setPrecheckStatus("suggested", "");
    }
    renderPrecheck();
  }

  function renderPrecheck() {
    const card = $("#precheck-card");
    if (!card) return;
    const job = state.precheck.job;
    card.hidden = false;
    renderPrecheckState();
    if (!job || !job.result) {
      $("#precheck-items").innerHTML = "";
      $("#precheck-photos").innerHTML = "";
      return;
    }
    const result = job.result;
    const items = result.items || [];
    $("#precheck-items").innerHTML = items.map((item) => {
      const cls = RESULT_CLASS[item.result] || "res-manual";
      const refs = (item.photo_refs || []).join("、");
      const support = item.recapture_hint || "";
      const features = (item.visible_features || []).length ? `<div class="pi-feat">可见：${esc(item.visible_features.join("；"))}</div>` : "";
      const need = item.required ? "必填" : "选填";
      const actions = (item.result === "uncertain" || item.result === "missing" || item.result === "manual")
        ? `<div class="pi-actions"><button class="btn btn-ghost btn-sm" type="button" data-pc-note="${esc(item.item_id)}">写说明交内业</button><button class="btn btn-ghost btn-sm" type="button" data-pc-recapture="${esc(item.item_id)}">补拍本项</button></div>` : "";
      const meta = [refs ? `照片 ${refs}` : "", item.overridden_by ? `人工更正：${item.overridden_by} · ${item.override_reason || ""}` : ""].filter(Boolean).join(" · ");
      return `<div class="precheck-item">
        <div class="pi-top"><b>${esc(item.title || item.item_id)}</b><span class="chip ${cls}">${esc(RESULT_LABELS[item.result] || item.result)} · ${need}</span></div>
        <div class="pi-desc">${esc(item.acceptance_text || "")}</div>
        ${features}
        ${support ? `<div class="pi-hint">${esc(support)}</div>` : ""}
        ${actions}
        <div class="pi-meta">${esc(meta)}${item.field_notes && item.field_notes.length ? ` · 现场说明 ${item.field_notes.length} 条` : ""}</div>
      </div>`;
    }).join("");
    const photos = result.photos || [];
    $("#precheck-photos").innerHTML = photos.map((photo) => {
      const geom = photo.geometry || {};
      const labels = [];
      if (geom.label) labels.push(geom.label);
      if (photo.sharpness_ok === false) labels.push("清晰度偏低");
      (photo.reuse_flags || []).forEach((flag) => labels.push(flag));
      (photo.time_check && photo.time_check.flags ? photo.time_check.flags : []).forEach((flag) => labels.push(flag));
      return `<div class="precheck-photo"><div class="pp-main">
        <b>${esc(photo.photo_id)} · ${esc(photo.filename || "")}</b>
        <small>${esc(photo.width || "?")}×${esc(photo.height || "?")} · 清晰度 ${esc(photo.sharpness == null ? "—" : photo.sharpness)}</small>
        ${labels.map((label) => `<small class="pp-flag">${esc(label)}</small>`).join("")}
      </div></div>`;
    }).join("");
    $$("[data-pc-note]", $("#precheck-items")).forEach((btn) => {
      btn.addEventListener("click", () => addPrecheckNote(btn.dataset.pcNote));
    });
    $$("[data-pc-recapture]", $("#precheck-items")).forEach((btn) => {
      btn.addEventListener("click", () => {
        $("#photo-input").click();
        toast("请补拍缺失视角；新照片加入后会重新预检");
      });
    });
  }

  async function addPrecheckNote(itemId) {
    const job = state.precheck.job;
    if (!job) return;
    const note = window.prompt("说明该项无法补拍的原因或现场情况，将随预检结果交内业核对：");
    if (!note || !note.trim()) return;
    try {
      const res = await api(`/api/mobile/evidence-precheck/${encodeURIComponent(job.job_id)}/notes`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ item_id: itemId, note: note.trim() }),
      });
      state.precheck.job = res.job;
      renderPrecheck();
      toast("说明已提交，内业可核对");
    } catch (err) {
      toast(`说明提交失败：${err.message}`, true);
    }
  }

  async function restorePrecheckForTask(taskId) {
    if (!taskId) return;
    let jobId = "";
    try { jobId = localStorage.getItem(precheckCacheKey(taskId)) || ""; } catch (_) { jobId = ""; }
    if (!jobId) return;
    try {
      const data = await api(`/api/mobile/evidence-precheck/${encodeURIComponent(jobId)}`);
      const job = data.job || {};
      if (job.task_id !== taskId) return;
      if (state.files.length && state.precheck.expectedDigest && job.photo_set_digest !== state.precheck.expectedDigest) return;
      state.precheck.job = job;
      state.precheck.jobId = job.job_id;
      handlePrecheckJob(job);
    } catch (_) {
      forgetJobId(taskId);
    }
  }

  async function viewPrecheck() {
    const jobId = state.precheck.jobId;
    if (!jobId) return toast("暂无预检结果，请先选择照片", true);
    try {
      const data = await api(`/api/mobile/evidence-precheck/${encodeURIComponent(jobId)}`);
      handlePrecheckJob(data.job || {});
      if (data.job && data.job.status === "done") toast("预检结果已刷新");
    } catch (err) {
      toast(err.message, true);
    }
  }

  function resetPrecheck() {
    clearTimeout(state.precheck.timer);
    clearInterval(state.precheck.lateTimer);
    state.precheck.job = null;
    state.precheck.jobId = null;
    state.precheck.expectedDigest = "";
    state.precheck.error = "";
    state.precheck.noted8 = false;
    state.precheck.status = "idle";
    $("#precheck-card").hidden = true;
    $("#precheck-items").innerHTML = "";
    $("#precheck-photos").innerHTML = "";
    $("#precheck-local").innerHTML = "";
    $("#precheck-note").textContent = "";
    renderPrecheckState();
  }

  function initHeading() {
    $("#heading-btn").addEventListener("click", async () => {
      $("#heading-btn").disabled = true;
      $("#heading-status").textContent = "正在读取设备朝向…";
      try {
        if (typeof DeviceOrientationEvent !== "undefined" && typeof DeviceOrientationEvent.requestPermission === "function") {
          const permission = await DeviceOrientationEvent.requestPermission();
          if (permission !== "granted") throw new Error("未授权方向传感器");
        }
        const got = await new Promise((resolve) => {
          let done = false;
          const handler = (event) => {
            let deg = null;
            let ref = "unknown";
            if (typeof event.webkitCompassHeading === "number") {
              deg = event.webkitCompassHeading;
              ref = "magnetic";
            } else if (event.absolute && typeof event.alpha === "number") {
              deg = (360 - event.alpha) % 360;
              ref = "magnetic";
            }
            if (deg == null || done) return;
            done = true;
            window.removeEventListener("deviceorientationabsolute", handler, true);
            window.removeEventListener("deviceorientation", handler, true);
            resolve({ deg, ref });
          };
          window.addEventListener("deviceorientationabsolute", handler, true);
          window.addEventListener("deviceorientation", handler, true);
          setTimeout(() => {
            if (done) return;
            window.removeEventListener("deviceorientationabsolute", handler, true);
            window.removeEventListener("deviceorientation", handler, true);
            resolve(null);
          }, 4000);
        });
        if (!got) throw new Error("未读到方向数据，可手动填写");
        $("#heading-deg").value = Math.round(got.deg);
        $("#heading-ref").value = got.ref;
        state.heading = { deg: got.deg, ref: got.ref };
        $("#heading-status").textContent = got.ref === "magnetic"
          ? "已读取磁北朝向；服务端未配置磁偏角时会标“方向待核”，可改选真北并手动校准。"
          : "已读取设备绝对朝向。";
        schedulePrecheck(200);
      } catch (err) {
        $("#heading-status").textContent = `${err.message}。请手动填写 0-359° 并选择参考。`;
      } finally {
        $("#heading-btn").disabled = false;
      }
    });
    $("#heading-deg").addEventListener("input", () => { state.heading = null; schedulePrecheck(400); });
    $("#heading-ref").addEventListener("change", () => { state.heading = null; schedulePrecheck(200); });
    $("#heading-clear").addEventListener("click", () => {
      $("#heading-deg").value = "";
      $("#heading-ref").value = "unknown";
      state.heading = null;
      $("#heading-status").textContent = "已清除拍摄朝向。";
      schedulePrecheck(200);
    });
  }

  /* ---------------- 上传与队列 ---------------- */
  function buildFields() {
    const c = getCoords();
    const fields = {
      actor_name: $("#actor-name").value.trim(),
      note: $("#checkin-note").value.trim(),
      device: deviceLabel(),
      captured_at: new Date().toISOString(),
    };
    if (c) {
      fields.lon = String(c.lon);
      fields.lat = String(c.lat);
      if (c.accuracy != null) fields.accuracy = String(c.accuracy);
    }
    const task = $("#task-select").value;
    if (task) fields.task_id = task;
    return fields;
  }

  async function sendCheckin(fields, files = []) {
    const fd = new FormData();
    ["actor_name", "note", "device", "captured_at", "lon", "lat", "accuracy", "task_id"].forEach((k) => {
      if (fields[k] !== undefined && fields[k] !== null && fields[k] !== "") fd.append(k, fields[k]);
    });
    files.forEach((f) => fd.append("files", f, f.name));
    return api("/api/mobile/checkin", { method: "POST", body: fd });
  }

  async function sendEvidence(checkinId, file, fields) {
    const fd = new FormData();
    fd.append("checkin_id", checkinId);
    fd.append("file", file, file.name);
    ["task_id", "captured_at", "lon", "lat", "note"].forEach((k) => {
      if (fields[k] !== undefined && fields[k] !== null && fields[k] !== "") fd.append(k, fields[k]);
    });
    return api("/api/mobile/evidence", { method: "POST", body: fd });
  }

  async function submitCheckin(ev) {
    ev.preventDefault();
    if (state.context && state.context.can_checkin === false) {
      return toast("案件已复核或归档，不能继续签到", true);
    }
    const name = $("#actor-name").value.trim();
    if (!name) {
      $("#actor-name").focus();
      return toast("请填写核查人姓名", true);
    }
    const fields = buildFields();
    const files = state.files.map((f) => f.file);
    const btn = $("#checkin-btn");
    const setBtnText = (text) => {
      const span = btn.querySelector("span");
      if (span) span.textContent = text;
      else btn.textContent = text;
    };
    btn.disabled = true;
    setBtnText(files.length ? "正在提交签到与证据…" : "正在提交签到…");

    if (!navigator.onLine) {
      await enqueueCheckin(fields, files);
      toast("当前离线：已暂存到本机，联网后可一键同步");
      resetForm();
      btn.disabled = false;
      setBtnText("提交签到与证据");
      return;
    }

    let checkinId = null;
    let queued = 0;
    let failed = 0;
    try {
      const result = await sendCheckin(fields);
      checkinId = result.checkin_id;
      rememberCheckin(checkinId);
      for (let i = 0; i < files.length; i += 1) {
        setBtnText(`正在上传影像 ${i + 1}/${files.length}…`);
        try {
          await sendEvidence(checkinId, files[i], fields);
        } catch (err) {
          if (!err.status || err.status >= 500) {
            await enqueueEvidence(checkinId, files[i], fields);
            queued += 1;
          } else {
            failed += 1;
            toast(`${files[i].name} 上传失败：${err.message}`, true);
          }
        }
      }
      toast(`签到成功${queued ? `，${queued} 个文件已转入离线暂存` : ""}${failed ? `，${failed} 个文件上传失败` : ""}`, failed > 0);
      resetForm();
      await loadContext();
      renderContext();
      refreshQueue();
    } catch (err) {
      if (err.status && err.status < 500) {
        toast(err.message, true);
      } else {
        await enqueueCheckin(fields, files);
        toast("网络中断：签到与影像已暂存本机，联网后同步");
        resetForm();
      }
    } finally {
      btn.disabled = false;
      setBtnText("提交签到与证据");
    }
  }

  function resetForm() {
    resetPrecheck();
    state.files.forEach((item) => { if (item.thumbUrl) URL.revokeObjectURL(item.thumbUrl); });
    state.files = [];
    state.coords = null;
    state.heading = null;
    $("#heading-deg").value = "";
    $("#heading-ref").value = "unknown";
    $("#checkin-note").value = "";
    $("#photo-input").value = "";
    $("#manual-lon").value = "";
    $("#manual-lat").value = "";
    setGpsStatus("", "本次已提交，如需再次签到请重新定位。");
    renderFiles();
    updateDistance();
    drawSketch();
  }

  /* ---------------- IndexedDB 队列 ---------------- */
  function openDb() {
    if (state.db) return Promise.resolve(state.db);
    return new Promise((resolve, reject) => {
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains("queue")) db.createObjectStore("queue", { keyPath: "id" });
      };
      req.onsuccess = () => { state.db = req.result; resolve(state.db); };
      req.onerror = () => reject(req.error || new Error("无法打开本机数据库"));
    });
  }

  function dbTx(mode, fn) {
    return openDb().then((db) => new Promise((resolve, reject) => {
      const tx = db.transaction("queue", mode);
      const store = tx.objectStore("queue");
      let result;
      try { result = fn(store); } catch (err) { reject(err); return; }
      tx.oncomplete = () => resolve(result && result.result);
      tx.onerror = () => reject(tx.error || new Error("本机数据库写入失败"));
      tx.onabort = () => reject(tx.error || new Error("本机数据库事务中止"));
    }));
  }

  const dbPut = (item) => dbTx("readwrite", (s) => s.put(item));
  const dbDelete = (id) => dbTx("readwrite", (s) => s.delete(id));
  const dbAll = () => dbTx("readonly", (s) => s.getAll());
  const dbClear = () => dbTx("readwrite", (s) => s.clear());

  async function enqueueCheckin(fields, files) {
    const base = Date.now();
    const caseId = state.context && state.context.case ? state.context.case.id : "";
    await dbPut({ id: `q-${base}-0`, kind: "checkin", order: base, case_id: caseId, created_at: new Date().toISOString(), fields, status: "pending" });
    for (let i = 0; i < files.length; i += 1) {
      await dbPut({
        id: `q-${base}-${i + 1}`, kind: "evidence", order: base + i + 1, case_id: caseId,
        created_at: new Date().toISOString(), fields, status: "pending",
        blob: files[i], filename: files[i].name, mime: files[i].type,
      });
    }
    await refreshQueue();
  }

  async function enqueueEvidence(checkinId, file, fields) {
    const base = Date.now();
    const caseId = state.context && state.context.case ? state.context.case.id : "";
    await dbPut({
      id: `q-${base}-e`, kind: "evidence", order: base, case_id: caseId, created_at: new Date().toISOString(),
      fields, status: "pending", checkin_id: checkinId, blob: file, filename: file.name, mime: file.type,
    });
    await refreshQueue();
  }

  async function refreshQueue() {
    try {
      const items = await dbAll();
      const caseId = state.context && state.context.case ? state.context.case.id : "";
      state.queue = (items || [])
        .filter((item) => !item.case_id || item.case_id === caseId)
        .sort((a, b) => a.order - b.order);
      renderQueue();
    } catch (err) {
      $("#queue-list").innerHTML = `<p class="empty-small">读取本机队列失败：${esc(err.message)}</p>`;
    }
  }

  function renderQueue() {
    const list = $("#queue-list");
    $("#queue-count").textContent = String(state.queue.length);
    if (!state.queue.length) {
      list.innerHTML = `<p class="empty-small">暂无待同步内容</p>`;
      return;
    }
    list.innerHTML = state.queue.map((item) => {
      const isCheckin = item.kind === "checkin";
      const title = isCheckin ? `到场签到 · ${item.fields.actor_name || ""}` : `证据 · ${item.filename || "文件"}`;
      const meta = isCheckin
        ? `${fmtTime(item.created_at)} · 等待同步`
        : `${fmtTime(item.created_at)} · ${fmtSize(item.blob ? item.blob.size : 0)}${item.status === "error" ? ` · ${item.error || "失败"}` : ""}`;
      return `<div class="queue-item ${item.status === "error" ? "error" : ""}">
        <div class="q-main"><b>${esc(title)}</b><small>${esc(meta)}</small></div>
        <button class="q-del" type="button" data-queue="${esc(item.id)}" aria-label="移除">×</button>
      </div>`;
    }).join("");
    $$("[data-queue]", list).forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!window.confirm("从本机队列移除这一项？未上传的内容将丢失。")) return;
        await dbDelete(btn.dataset.queue);
        await refreshQueue();
      });
    });
  }

  async function syncQueue() {
    if (state.syncing) return;
    if (!navigator.onLine) return toast("当前没有网络，稍后再试", true);
    await refreshQueue();
    if (!state.queue.length) return toast("队列为空");
    state.syncing = true;
    $("#sync-btn").disabled = true;
    $("#sync-btn").textContent = "同步中…";
    let done = 0;
    let failed = 0;
    try {
      for (const item of state.queue) {
        if (item.kind === "checkin") {
          try {
            const r = await sendCheckin(item.fields);
            rememberCheckin(r.checkin_id);
            await dbDelete(item.id);
            done += 1;
          } catch (err) {
            if (err.status === 401 || err.status === 403 || !err.status || err.status >= 500) {
              toast(`同步暂停：${err.message}`, true);
              break;
            }
            item.status = "error";
            item.error = err.message;
            await dbPut(item);
            failed += 1;
          }
        } else {
          const cid = item.checkin_id || recallCheckin();
          if (!cid) {
            toast("同步暂停：缺少签到记录，请先完成签到", true);
            break;
          }
          try {
            await sendEvidence(cid, item.blob, item.fields);
            await dbDelete(item.id);
            done += 1;
          } catch (err) {
            if (err.status === 401 || err.status === 403 || !err.status || err.status >= 500) {
              toast(`同步暂停：${err.message}`, true);
              break;
            }
            item.status = "error";
            item.error = err.message;
            await dbPut(item);
            failed += 1;
          }
        }
        await refreshQueue();
      }
      toast(`同步完成：成功 ${done} 项${failed ? `，失败 ${failed} 项（请查看队列）` : ""}`, failed > 0);
    } finally {
      state.syncing = false;
      $("#sync-btn").disabled = false;
      $("#sync-btn").textContent = "立即同步";
      await refreshQueue();
    }
  }

  /* ---------------- 追加证据 ---------------- */
  async function addMoreEvidence() {
    const input = $("#more-photo");
    const files = Array.from(input.files || []);
    if (!files.length) return toast("请先选择文件", true);
    const cid = recallCheckin();
    if (!cid) return toast("没有可用的签到记录，请先签到", true);
    const fields = buildFields();
    const btn = $("#more-btn");
    btn.disabled = true;
    let ok = 0;
    let queued = 0;
    for (const file of files) {
      try {
        if (!navigator.onLine) {
          await enqueueEvidence(cid, file, fields);
          queued += 1;
          continue;
        }
        await sendEvidence(cid, file, fields);
        ok += 1;
      } catch (err) {
        if (!err.status || err.status >= 500) {
          await enqueueEvidence(cid, file, fields);
          queued += 1;
        } else {
          toast(`${file.name}：${err.message}`, true);
        }
      }
    }
    input.value = "";
    updateMorePhotoLabel();
    btn.disabled = false;
    toast(`追加完成：已上传 ${ok} 个${queued ? `，离线暂存 ${queued} 个` : ""}`);
    await loadContext();
    renderContext();
    refreshQueue();
  }

  function updateMorePhotoLabel() {
    const input = $("#more-photo");
    const title = $("#more-photo-title");
    const summary = $("#more-photo-summary");
    const zone = input ? input.closest(".upload-zone") : null;
    if (!input || !title || !summary) return;
    const files = Array.from(input.files || []);
    if (!files.length) {
      title.textContent = "选择补充照片或视频";
      summary.textContent = "支持多选，原图无损上传";
      if (zone) zone.classList.remove("has-files");
      return;
    }
    const total = files.reduce((sum, f) => sum + f.size, 0);
    title.textContent = `已选 ${files.length} 个文件（${fmtSize(total)}）`;
    summary.textContent = files.map((f) => f.name).join("、");
    if (zone) zone.classList.add("has-files");
  }

  /* ---------------- 网络与服务工作者 ---------------- */
  function updateNet() {
    const online = navigator.onLine;
    $("#net-pill").classList.toggle("offline", !online);
    $("#net-text").textContent = online ? "在线" : "离线";
  }

  function registerSw() {
    if (!("serviceWorker" in navigator)) return;
    if (location.protocol !== "https:" && location.hostname !== "localhost" && location.hostname !== "127.0.0.1") return;
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {
      /* 离线缓存不可用不影响在线核查 */
    });
  }

  /* ---------------- 事件绑定 ---------------- */
  function bind() {
    $("#token-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const token = $("#token-input").value.trim();
      if (!token) return;
      state.token = token;
      localStorage.setItem(TOKEN_KEY, token);
      $("#gate-error").textContent = "";
      try {
        await loadContext();
        history.replaceState(null, "", location.pathname + location.search);
        showCase();
      } catch (err) {
        showGate(err.message);
      }
    });

    $("#refresh-btn").addEventListener("click", async () => {
      if (!state.token) return;
      try {
        await loadContext();
        renderContext();
        toast("案件信息已刷新");
      } catch (err) {
        toast(err.message, true);
      }
    });

    $("#checkin-form").addEventListener("submit", submitCheckin);
    $("#gps-btn") && initGps();
    initHeading();
    $("#task-select").addEventListener("change", () => {
      state.precheck.job = null;
      state.precheck.jobId = null;
      state.precheck.expectedDigest = "";
      state.precheck.noted8 = false;
      renderPrecheck();
      const task = selectedTaskId();
      if (task) restorePrecheckForTask(task);
      if (state.files.length) schedulePrecheck(250);
    });
    $("#precheck-retry").addEventListener("click", () => {
      state.precheck.job = null;
      state.precheck.jobId = null;
      state.precheck.expectedDigest = "";
      renderPrecheck();
      runPrecheck();
    });
    $("#precheck-view").addEventListener("click", viewPrecheck);
    $("#photo-input").addEventListener("change", (ev) => {
      addFiles(ev.target.files);
      ev.target.value = "";
    });
    $("#more-photo").addEventListener("change", updateMorePhotoLabel);
    $("#more-btn").addEventListener("click", addMoreEvidence);
    $("#sync-btn").addEventListener("click", syncQueue);
    $("#clear-queue").addEventListener("click", async () => {
      if (!state.queue.length) return toast("队列为空");
      if (!window.confirm(`确认清空 ${state.queue.length} 项未同步内容？此操作不可恢复。`)) return;
      await dbClear();
      await refreshQueue();
      toast("本机队列已清空");
    });

    $("#copy-coords").addEventListener("click", async () => {
      const c = state.context && state.context.case;
      if (!c || c.lon == null) return;
      const text = `${Number(c.lon).toFixed(6)}, ${Number(c.lat).toFixed(6)}`;
      try {
        await navigator.clipboard.writeText(text);
        toast("坐标已复制");
      } catch (_) {
        toast(`坐标：${text}`, false);
      }
    });

    window.addEventListener("online", () => {
      updateNet();
      if (state.queue.length) {
        toast("网络已恢复，正在同步离线队列…");
        syncQueue();
      }
    });
    window.addEventListener("offline", updateNet);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && state.token && navigator.onLine) {
        loadContext().then(renderContext).catch(() => {});
      }
    });
  }

  /* ---------------- 启动 ---------------- */
  async function boot() {
    bind();
    updateNet();
    registerSw();
    finalize();
  }

  async function finalize() {
    const urlToken = tokenFromHash();
    const saved = localStorage.getItem(TOKEN_KEY) || "";
    state.token = urlToken || saved;
    if (urlToken) {
      localStorage.setItem(TOKEN_KEY, urlToken);
      history.replaceState(null, "", location.pathname + location.search);
    }
    if (!state.token) {
      showGate("");
      return;
    }
    try {
      await loadContext();
      if (!state.context) return showGate("");
      showCase();
    } catch (err) {
      showGate(err.message);
    }
  }

  boot();
})();
