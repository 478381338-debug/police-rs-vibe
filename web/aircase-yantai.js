/* 空地协同：烟台真实两期观测 + 真实几何航线 + 链路推演辅助视图。 */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  window.SiteAssistContext = function () { return { event_id: state.selected && state.selected.id }; };
  var state = { items: [], regions: [], selected: null, route: null, map: null, layers: {} };

  function esc(v) {
    return String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function api(path, options) {
    var opt = Object.assign({ credentials: "same-origin", headers: { Accept: "application/json" } }, options || {});
    if (opt.body && typeof opt.body !== "string") {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(opt.body);
    }
    return fetch(path, opt).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        if (!res.ok) throw new Error((data && (data.detail || data.message)) || ("请求失败 " + res.status));
        return data;
      });
    });
  }

  function priorityLabel(code) {
    if (window.SiteGlossary && window.SiteGlossary.priority) return window.SiteGlossary.priority(code);
    return { P1: "一级高优", P2: "二级关注", P3: "三级常规", Q: "资料待补" }[code] || "资料待补";
  }

  function initMap() {
    var map = L.map("ac-map", { zoomControl: true, attributionControl: false }).setView([37.3, 120.2], 10);
    L.tileLayer("/api/tile/tdt/{z}/{x}/{y}", {
      maxZoom: 18, maxNativeZoom: 17,
      errorTileUrl: "/static/assets/tile-fallback.png",
    }).addTo(map);
    state.map = map;
    state.layers.event = L.layerGroup().addTo(map);
    state.layers.route = L.layerGroup().addTo(map);
    $("ac-fit").addEventListener("click", fitEvent);
    $("ac-map-toggle").addEventListener("click", function () {
      var compare = $("ac-compare");
      var stage = $("ac-stage");
      compare.hidden = !compare.hidden;
      stage.hidden = !compare.hidden;
      $("ac-fit").hidden = !compare.hidden;
      $("ac-map-toggle").textContent = compare.hidden ? "双期精查" : "方位态势";
      if (compare.hidden && state.map) setTimeout(function () { state.map.invalidateSize(); }, 60);
    });
  }

  function renderList() {
    var q = ($("ac-search").value || "").trim().toLowerCase();
    var items = state.items.filter(function (item) {
      if (!q) return true;
      return String(item.id || "").toLowerCase().indexOf(q) >= 0 ||
        String(item.title || "").toLowerCase().indexOf(q) >= 0;
    });
    $("ac-count").textContent = items.length + " 条";
    $("ac-list").innerHTML = items.map(function (item) {
      var p = String(item.priority || "Q").toLowerCase();
      var active = state.selected && state.selected.id === item.id ? " is-on" : "";
      return '<button type="button" class="ac-item' + active + '" data-id="' + esc(item.id) + '" role="option">' +
        '<span class="ac-item-head"><span class="ac-pri ' + p + '">' + esc(priorityLabel(item.priority)) + "</span>" +
        "<b>" + esc(item.title || item.id) + "</b></span>" +
        '<p><span class="ac-code">' + esc(item.id) + "</span></p></button>";
    }).join("") || '<p class="ac-empty">没有匹配的候选。</p>';
    Array.prototype.forEach.call($("ac-list").querySelectorAll(".ac-item"), function (btn) {
      btn.addEventListener("click", function () { select(btn.dataset.id); });
    });
  }

  function select(id) {
    var item = state.items.find(function (x) { return x.id === id; });
    if (!item) return;
    state.selected = item;
    state.route = null;
    renderList();
    renderInfo();
    drawEvent();
    renderCompare(item);
    $("ac-route-stats").innerHTML = "";
    $("ac-downloads").hidden = true;
    fitEvent();
  }

  function renderInfo() {
    var item = state.selected;
    if (!item) return;
    var center = item.center_lonlat || [];
    $("ac-info").innerHTML =
      "<p><b>" + esc(item.id) + "</b></p>" +
      "<p>" + esc(item.title || "") + "</p>" +
      "<p>优先级 <b>" + esc(priorityLabel(item.priority)) + "</b> · 面积 <b>" +
      (item.area_ha == null ? "—" : Number(item.area_ha).toFixed(2) + " ha") + "</b></p>" +
      "<p>中心 <b>" + (center.length === 2 ? Number(center[0]).toFixed(5) + "°E, " + Number(center[1]).toFixed(5) + "°N" : "—") + "</b></p>" +
      "<p>观测 <b>" + esc((item.dates || {}).base || item.baseline_at || "—") + " → " +
      esc((item.dates || {}).now || item.observed_at || "—") + "</b></p>" +
      "<p>状态 <b>" + esc(item.lifecycle || "—") + "</b></p>";
  }

  function drawEvent() {
    var item = state.selected;
    if (!item || !state.map) return;
    state.layers.event.clearLayers();
    state.layers.route.clearLayers();
    if (item.geometry) {
      L.geoJSON(item.geometry, {
        style: { color: "#ff6a48", weight: 2, fillColor: "#ff6a48", fillOpacity: .16, dashArray: "5 4" },
      }).addTo(state.layers.event);
    } else if (item.bbox && item.bbox.length === 4) {
      L.rectangle([[item.bbox[1], item.bbox[0]], [item.bbox[3], item.bbox[2]]], {
        color: "#ff6a48", weight: 2, fillColor: "#ff6a48", fillOpacity: .16, dashArray: "5 4",
      }).addTo(state.layers.event);
    }
  }

  function fitEvent() {
    var item = state.selected;
    if (!item || !state.map) return;
    var b = item.bbox;
    if (b && b.length === 4) {
      state.map.fitBounds([[b[1], b[0]], [b[3], b[2]]], { padding: [28, 28], maxZoom: 14 });
    } else if (item.center_lonlat) {
      state.map.setView([item.center_lonlat[1], item.center_lonlat[0]], 13);
    }
  }

  function renderCompare(item) {
    var images = item.images || {};
    var before = $("ac-img-before"), after = $("ac-img-after");
    if (!images.before || !images.after) {
      after.removeAttribute("src");
      before.removeAttribute("src");
      $("ac-compare-meta").textContent = "该候选没有成对观测影像；请使用地图与航线视图，缺测不按 0 处理。";
      return;
    }
    after.src = images.after;
    before.src = images.before;
    var d = item.dates || {};
    $("ac-tag-before").textContent = "基线 " + (d.base || item.baseline_at || "—");
    $("ac-tag-after").textContent = "当前 " + (d.now || item.observed_at || "—");
    $("ac-compare-meta").textContent =
      "真实观测：基线 " + (d.base || "—") + " / 当前 " + (d.now || "—") +
      " · 拖动滑块卷帘查看；图斑边界以地图为准。";
    setSplit(50);
  }

  function setSplit(v) {
    var stage = $("ac-compare-stage");
    if (!stage) return;
    stage.style.setProperty("--clip", v + "%");
    $("ac-split").value = v;
    var handle = stage.querySelector(".ac-split-handle");
    if (handle) handle.style.left = v + "%";
  }

  function planRoute() {
    var item = state.selected;
    if (!item) { $("ac-route-stats").textContent = "请先选择候选图斑。"; return; }
    var btn = $("ac-plan");
    btn.disabled = true;
    btn.textContent = "规划中…";
    api("/api/aircase/yantai/route", {
      method: "POST",
      body: { event_id: item.id, mode: $("ac-mode").value, rel_height_m: Number($("ac-height").value) },
    }).then(function (data) {
      state.route = data;
      var stats = (data.route && data.route.stats) || {};
      var wp = (data.route && data.route.waypoints) || [];
      $("ac-route-stats").innerHTML =
        "<div>模式 <b>" + esc(data.mode === "scene" ? "区域普查" : "同机位精查") + "</b></div>" +
        "<div>航点 <b>" + wp.length + "</b> · 航程 <b>" + esc(stats.distance_km == null ? "—" : stats.distance_km + " km") +
        "</b> · 预计 <b>" + esc(stats.flight_min == null ? "—" : stats.flight_min + " 分钟") + "</b></div>" +
        "<div>覆盖 <b>" + esc(data.route && data.route.size_km == null ? "—" : data.route.size_km + " km") +
        "</b> · 相对航高 <b>" + esc($("ac-height").value + " m") + "</b></div>" +
        "<div style='color:#7f97a7'>" + esc(data.note || "") + "</div>";
      $("ac-downloads").hidden = false;
      drawRoute(data.geojson);
    }).catch(function (err) {
      $("ac-route-stats").textContent = "航线规划失败：" + err.message;
    }).finally(function () {
      btn.disabled = false;
      btn.textContent = "按真实几何规划航线";
    });
  }

  function drawRoute(geojson) {
    if (!state.map || !geojson) return;
    state.layers.route.clearLayers();
    L.geoJSON(geojson, {
      style: { color: "#4fd8e8", weight: 2.5, opacity: .95 },
      pointToLayer: function (f, latlng) { return L.circleMarker(latlng, { radius: 2.5, color: "#4fd8e8", weight: 1 }); },
    }).addTo(state.layers.route);
  }

  function download(kind) {
    if (!state.route) return;
    var raw = state.route[kind];
    if (!raw) return;
    var text = typeof raw === "string" ? raw : JSON.stringify(raw, null, 2);
    var mime = kind === "geojson" ? "application/geo+json;charset=utf-8" : "text/plain;charset=utf-8";
    var blob = new Blob([text], { type: mime });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = (state.selected.id || "route") + "." + kind;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(a.href); }, 2000);
  }

  function setView(view) {
    var layer = $("ac-link-layer");
    Array.prototype.forEach.call(document.querySelectorAll(".ac-view-btn"), function (b) {
      b.classList.toggle("is-on", b.dataset.view === view);
    });
    if (view === "link") {
      var frame = $("ac-link-frame");
      if (!frame.getAttribute("src")) frame.setAttribute("src", "/static/sixg.html?embed=1");
      layer.hidden = false;
      var url = new URL(location.href);
      url.searchParams.set("view", "link");
      history.replaceState(null, "", url);
    } else {
      layer.hidden = true;
      var u = new URL(location.href);
      u.searchParams.delete("view");
      history.replaceState(null, "", u);
    }
  }

  function bind() {
    $("ac-search").addEventListener("input", renderList);
    $("ac-split").addEventListener("input", function (e) { setSplit(Number(e.target.value)); });
    $("ac-height").addEventListener("input", function (e) { $("ac-height-v").textContent = e.target.value + " m"; });
    $("ac-plan").addEventListener("click", planRoute);
    $("ac-link-open").addEventListener("click", function () { setView("link"); });
    Array.prototype.forEach.call(document.querySelectorAll(".ac-view-btn"), function (b) {
      b.addEventListener("click", function () { setView(b.dataset.view); });
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-dl]"), function (b) {
      b.addEventListener("click", function () { download(b.dataset.dl); });
    });
  }

  function load() {
    initMap();
    bind();
    var targetId = new URLSearchParams(location.search).get("event_id") || "";
    api("/api/aircase/yantai/overview?limit=60").then(function (data) {
      state.items = data.items || [];
      state.regions = data.regions || [];
      renderList();
      if (state.items.length) {
        var matched = targetId && state.items.find(function (x) { return x.id === targetId; });
        select((matched || state.items[0]).id);
      }
      else $("ac-info").innerHTML = '<p class="ac-empty">暂无可用的真实候选。</p>';
    }).catch(function (err) {
      $("ac-info").innerHTML = '<p class="ac-empty">读取候选失败：' + esc(err.message) + "</p>";
    });
    if (new URLSearchParams(location.search).get("view") === "link") setView("link");
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", load);
  else load();
})();