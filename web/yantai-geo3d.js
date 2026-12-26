/* global THREE */
/*
 * 烟台遥感研判工作区 · 可追溯真实地表三维沙盘（P07 v2）
 * ------------------------------------------------------------------
 * 数据来源（全部为真实数据，不再程序化生成地表）：
 *   地形  /api/yantai/terrain/p07/<version>/dsm_utm30.f32
 *         Copernicus GLO-30，184×191 @ 30 m，EPSG:32651，EGM2008 正高
 *   影像  /api/yantai/terrain/p07/<version>/rgb_YYYYMMDD.webp
 *         三景 Sentinel-2 L2A，552×573 @ 10 m，SCL 云/云影透明掩膜
 *   图斑  /api/yantai/p07/sandbox（geometry_utm / rings）
 *   事件  /api/yantai/events/<id>（WGS84 geometry，前端按 UTM 投影）
 * 其他区域（P01 / 大沽夹河）没有 UTM 清单时回退旧版 Terrarium 底模：
 *   /assets/terrain/*.json 或 neutral_terrain 中性色降级，不拉在线 Esri。
 * ------------------------------------------------------------------
 * 对外 API：
 *   YTGeo3D.mount(stage, event) / unmount() / setPreset(name) / setSpin(on)
 *   isReady() / setExag(1.0|1.8) / setScene(id) / getScenes()
 *   setSwipe(v|null) / setPatchesVisible(on) / setProfileMode(on)
 *   clearProfile() / getProfile() / getState() / _verifyGridCoords()
 */
(function () {
  "use strict";

  if (!window.THREE) return;
  var THREE = window.THREE;

  var TERRAIN_FILES = {
    p07: "/assets/terrain/p07.json",
    p07_site: "/assets/terrain/p07_site.json",
    p01: "/assets/terrain/p01.json",
    dagujia: "/assets/terrain/dagujia.json",
    yt001: "/assets/terrain/yt001.json",
    yt002: "/assets/terrain/yt002.json",
    yt003: "/assets/terrain/yt003.json"
  };

  var P07_BBOX = [120.185, 37.125, 120.245, 37.175];

  // 2026 影像上提取的采石场作业面轮廓（P07 样区归一化坐标，u 自西、v 自北）
  var QUARRY_RING = [[0.8668, 0.55], [0.8786, 0.5561], [0.8768, 0.5702], [0.8814, 0.5746], [0.8914, 0.5561], [0.8987, 0.5544], [0.8932, 0.5614], [0.8951, 0.5719], [0.8878, 0.5754], [0.9015, 0.5833], [0.8987, 0.5877], [0.9142, 0.5956], [0.9261, 0.6105], [0.9224, 0.6193], [0.9261, 0.6281], [0.9197, 0.6237], [0.9151, 0.6281], [0.9206, 0.6421], [0.9252, 0.6465], [0.9398, 0.636], [0.9498, 0.6456], [0.9516, 0.6596], [0.9699, 0.6719], [0.9553, 0.686], [0.9617, 0.6956], [0.9726, 0.6921], [0.979, 0.6982], [0.9571, 0.7088], [0.9626, 0.7281], [0.9608, 0.7368], [0.9507, 0.743], [0.9425, 0.7368], [0.9535, 0.7281], [0.9425, 0.7193], [0.9462, 0.707], [0.9361, 0.7026], [0.9252, 0.7079], [0.9197, 0.6974], [0.9106, 0.7044], [0.9069, 0.7009], [0.8212, 0.7044], [0.8038, 0.7158], [0.8084, 0.7237], [0.7956, 0.7184], [0.7901, 0.7061], [0.781, 0.7114], [0.7673, 0.7088], [0.7637, 0.6895], [0.7792, 0.6851], [0.7874, 0.6719], [0.7765, 0.6614], [0.7801, 0.6509], [0.8057, 0.6193], [0.7984, 0.6088], [0.8093, 0.5982], [0.8057, 0.5877], [0.8157, 0.5851], [0.8449, 0.5605], [0.8558, 0.5588]];

  var C = {
    accent: 0x7fe6ff,
    amber: 0xffc46b,
    terrainRim: 0x9fe8ff,
    fog: 0x06121c,
    wallTop: 0x23313d,
    wallBottom: 0x121a22
  };

  // ---------------------------------------------------------------- 缓存
  var terrainCache = {};
  var imageCache = {};
  var manifestCache = {};
  var bufferCache = {};
  var regionsPromise = null;
  var riverPromise = null;
  var compassTex = null;
  var compassCanvas = null;
  var flowTex = null;

  // ---------------------------------------------------------------- 状态
  var state = {
    epoch: 0,
    stage: null,
    renderer: null,
    scene: null,
    camera: null,
    canvas: null,
    root: null,
    block: null,
    specs: [],
    activeKey: null,
    event: null,
    regions: null,
    sites: {},
    ready: false,
    loading: false,
    visible: true,
    spin: false,
    labels: [],
    beacons: [],
    terrainMesh: null,
    overlayGroup: null,
    overlayTexture: null,
    surfaceU: null,
    surfaceMat: null,
    patches: [],
    focusIds: {},
    focusPatches: [],
    sceneTextures: [],
    riverCore: null,
    river: null,
    riverCoords: null,
    assets: null,
    sceneList: [],
    activeScene: null,
    swipe: null,
    patchesVisible: true,
    profileMode: false,
    profilePoints: [],
    profileGroup: null,
    profileData: null,
    exag: 1.0,
    imgMode: "after",
    mixValue: 1,
    mixTarget: 1,
    mixAnim: null,
    source: "",
    dates: {},
    controls: null,
    preset: null,
    clock: null,
    raf: 0,
    renderUntil: 0,
    dirty: true,
    dragging: false,
    lastX: 0,
    lastY: 0,
    hoverPending: false,
    frame: 0,
    view: { az: 0.55, el: 0.47, dist: 420, target: new THREE.Vector3() },
    fit: 420
  };

  var chrome = {
    hud: null, sites: null, imagery: null, labels: null, tip: null, legend: null,
    hint: null, loading: null, card: null, compass: null, compassDial: null,
    tools: null, toolsButtons: {}, profile: null, profileCanvas: null, swipebar: null
  };

  // ---------------------------------------------------------------- 工具
  function clamp(v, a, b) { return v < a ? a : v > b ? b : v; }
  function lerp(a, b, t) { return a + (b - a) * t; }
  function fmt(v) { var n = Number(v); return isFinite(n) ? n.toFixed(2) : "—"; }
  function month(d) { return String(d || "").slice(0, 7); }

  function lerpAngle(a, b, t) {
    var d = ((b - a + Math.PI) % (Math.PI * 2)) - Math.PI;
    if (d < -Math.PI) d += Math.PI * 2;
    return a + d * t;
  }

  // WGS84 -> UTM 51N（标准横轴墨卡托级数，AOI 内厘米级）
  function utm51Forward(lon, lat) {
    var a = 6378137.0;
    var f = 1 / 298.257223563;
    var k0 = 0.9996;
    var e2 = f * (2 - f);
    var ep2 = e2 / (1 - e2);
    var lon0 = 123 * Math.PI / 180;
    var phi = lat * Math.PI / 180;
    var lam = lon * Math.PI / 180;
    var sinPhi = Math.sin(phi);
    var cosPhi = Math.cos(phi);
    var tanPhi = Math.tan(phi);
    var N = a / Math.sqrt(1 - e2 * sinPhi * sinPhi);
    var T = tanPhi * tanPhi;
    var Cc = ep2 * cosPhi * cosPhi;
    var A = cosPhi * (lam - lon0);
    var M = a * ((1 - e2 / 4 - 3 * e2 * e2 / 64 - 5 * e2 * e2 * e2 / 256) * phi
      - (3 * e2 / 8 + 3 * e2 * e2 / 32 + 45 * e2 * e2 * e2 / 1024) * Math.sin(2 * phi)
      + (15 * e2 * e2 / 256 + 45 * e2 * e2 * e2 / 1024) * Math.sin(4 * phi)
      - (35 * e2 * e2 * e2 / 3072) * Math.sin(6 * phi));
    var east = k0 * N * (A + (1 - T + Cc) * Math.pow(A, 3) / 6
      + (5 - 18 * T + T * T + 72 * Cc - 58 * ep2) * Math.pow(A, 5) / 120) + 500000.0;
    var north = k0 * (M + N * tanPhi * (A * A / 2
      + (5 - T + 9 * Cc + 4 * Cc * Cc) * Math.pow(A, 4) / 24
      + (61 - 58 * T + T * T + 600 * Cc - 330 * ep2) * Math.pow(A, 6) / 720));
    return [east, north];
  }

  // ---------------------------------------------------------------- 数据加载
  function loadTerrain(name) {
    var file = TERRAIN_FILES[name] || TERRAIN_FILES.p07_site;
    if (!terrainCache[file]) {
      terrainCache[file] = fetch(file, { cache: "force-cache" })
        .then(function (r) {
          if (!r.ok) throw new Error("地形底模 HTTP " + r.status);
          return r.json();
        })
        .then(function (json) {
          if (!json || !json.grid || !json.grid.length) throw new Error("地形底模缺少网格");
          return json;
        });
      terrainCache[file].catch(function () { delete terrainCache[file]; });
    }
    return terrainCache[file];
  }

  function loadManifest(url) {
    if (!url) return Promise.reject(new Error("缺少地形清单地址"));
    if (!manifestCache[url]) {
      manifestCache[url] = fetch(url, { cache: "no-store" })
        .then(function (r) {
          if (!r.ok) throw new Error("地形清单 HTTP " + r.status);
          return r.json();
        })
        .then(function (json) {
          if (!json || !json.dem || !json.crs) throw new Error("地形清单字段不完整");
          return json;
        });
      manifestCache[url].catch(function () { delete manifestCache[url]; });
    }
    return manifestCache[url];
  }

  function loadBuffer(manifest) {
    var url = manifest.dem.buffer_url;
    if (!bufferCache[url]) {
      bufferCache[url] = fetch(url, { cache: "force-cache" })
        .then(function (r) {
          if (!r.ok) throw new Error("高程缓冲 HTTP " + r.status);
          return r.arrayBuffer();
        })
        .then(function (buf) {
          var arr = new Float32Array(buf);
          var expect = Number(manifest.dem.width) * Number(manifest.dem.height);
          if (arr.length !== expect) {
            throw new Error("高程缓冲长度不符：期望 " + expect + "，实际 " + arr.length);
          }
          return arr;
        });
      bufferCache[url].catch(function () { delete bufferCache[url]; });
    }
    return bufferCache[url];
  }

  function loadImage(url) {
    if (!url) return Promise.reject(new Error("missing image"));
    if (imageCache[url]) return imageCache[url];
    var p = new Promise(function (resolve, reject) {
      var img = new Image();
      var done = false;
      var timer = setTimeout(function () {
        if (done) return;
        done = true;
        reject(new Error("影像超时"));
      }, 16000);
      img.onload = function () {
        if (done) return;
        done = true;
        clearTimeout(timer);
        resolve(img);
      };
      img.onerror = function () {
        if (done) return;
        done = true;
        clearTimeout(timer);
        reject(new Error("影像加载失败"));
      };
      img.decoding = "async";
      img.src = url;
    });
    imageCache[url] = p;
    p.catch(function () { delete imageCache[url]; });
    return p;
  }

  function loadRegions() {
    if (!regionsPromise) {
      regionsPromise = fetch("/api/yantai/regions", { cache: "no-store" })
        .then(function (r) {
          if (!r.ok) throw new Error("regions HTTP " + r.status);
          return r.json();
        })
        .then(function (json) {
          if (!json || !json.items) throw new Error("regions 数据为空");
          return json.items;
        });
      regionsPromise.catch(function () { regionsPromise = null; });
    }
    return regionsPromise;
  }

  function fallbackRegions() {
    return [
      {
        id: "p07_2023b", label: "P07 样区", bbox_wgs84: P07_BBOX,
        dates: { base: "2023-11-02", now: "2026-11-11" },
        images: {
          before: "/api/yantai/asset/p07_2023b/before.png",
          after: "/api/yantai/asset/p07_2023b/after.png"
        },
        patches: [], patch_count: 43, patch_area_ha: 22.36,
        terrain_manifest_url: "/api/yantai/terrain/p07/manifest"
      },
      {
        id: "p01", label: "P01 样区", bbox_wgs84: [120.07, 37.41, 120.12, 37.45],
        dates: { base: "2025-11-21", now: "2026-11-11" },
        images: {
          before: "/api/yantai/asset/p01/before.png",
          after: "/api/yantai/asset/p01/after.png"
        },
        patches: [], patch_count: 0, patch_area_ha: 0
      }
    ];
  }

  function loadRiverCenterline() {
    if (!riverPromise) {
      riverPromise = fetch("/api/yantai/workspace", { cache: "force-cache" })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          var list = (d && d.rivers) || [];
          var pick = null;
          for (var i = 0; i < list.length; i++) {
            if (/大沽夹/.test(list[i].name || "")) { pick = list[i]; break; }
          }
          if (!pick) pick = list[0] || null;
          return pick && pick.coords ? pick.coords : [];
        })
        .catch(function () { riverPromise = null; return []; });
    }
    return riverPromise;
  }

  // ---------------------------------------------------------------- 地区规格
  function getSite(id) {
    for (var i = 0; i < state.regions.length; i++) {
      if (state.regions[i].id === id) return state.regions[i];
    }
    return null;
  }

  function siteSpec(item) {
    if (!item) return null;
    var isP01 = item.id === "p01";
    var hasPair = !!(item.images && item.images.before);
    return {
      key: "site:" + item.id,
      id: item.id,
      label: item.label || item.id,
      short: isP01 ? "P01" : "P07",
      terrain: isP01 ? "p01" : "p07_site",
      manifestUrl: item.terrain_manifest_url || null,
      aoiId: item.aoi_id || null,
      dataState: item.data_state || null,
      siteBbox: item.bbox_wgs84 || (isP01 ? [120.07, 37.41, 120.12, 37.45] : P07_BBOX),
      imagery: hasPair ? {
        before: item.images.before,
        after: item.images.after,
        bbox: item.bbox_wgs84,
        dates: item.dates || {}
      } : null,
      basemap: null,
      patches: item.patches || [],
      mode: isP01 ? "gap" : "site",
      exag: isP01 ? 8.5 : 1.0,
      event: null,
      brief: item.terrain_brief || null
    };
  }

  function eventSpec(event) {
    if (!event) return null;
    var site = null;
    var regionId = event.region_id || "";
    if (regionId) site = getSite(regionId);
    if (!site && event.domain !== "river") site = getSite("p07_2023b");
    var manifestUrl = event.terrain_manifest_url || (site && site.terrain_manifest_url) || null;
    var terrain = event.terrain || (manifestUrl ? null : pickTerrain(event));
    var bbox = event.bbox || event.bbox_wgs84 || null;
    var imagery = null;
    if (event.imagery && event.imagery.before) {
      imagery = {
        before: event.imagery.before,
        after: event.imagery.after,
        bbox: event.imagery.bbox || (site ? site.bbox_wgs84 : bbox),
        dates: event.imagery.dates || (site ? site.dates : {}) || {}
      };
    }
    return {
      key: "event",
      id: event.id,
      label: event.label || "本事件",
      short: event.id || "事件",
      terrain: terrain,
      manifestUrl: manifestUrl,
      aoiId: event.aoi_id || (site && site.aoi_id) || null,
      siteBbox: event.sandbox ? (bbox || (site ? site.bbox_wgs84 : null)) : (site ? site.bbox_wgs84 : null),
      imagery: imagery,
      basemap: null,
      patches: event.patches || (site ? (site.patches || []) : []),
      showAllPatches: !!event.showAllPatches,
      hideSites: !!event.hideSites,
      mode: event.domain === "river" ? "river" : "event",
      exag: Number(event.exag) || 1.0,
      event: event,
      brief: event.terrain_brief || (site && site.terrain_brief) || null
    };
  }

  function riverSpec() {
    return {
      key: "dagujia",
      id: "dagujia",
      label: "大沽夹河",
      short: "大沽夹河",
      terrain: "dagujia",
      manifestUrl: "/api/yantai/terrain/dagujia/manifest",
      aoiId: "dagujia",
      siteBbox: null,
      imagery: null,
      basemap: null,
      patches: [],
      mode: "river",
      exag: 5.5,
      event: null
    };
  }

  // 仅在旧区域（无清单）保留按范围推断底模；P07 一律由后端清单驱动。
  function pickTerrain(event) {
    if (event && event.domain === "river") {
      var c = event.center_lonlat;
      if (c) {
        var d = Math.hypot((c[0] - 121.15) * 88, (c[1] - 37.12) * 111);
        if (d < 6) return "yt003";
        return "dagujia";
      }
      return "dagujia";
    }
    var cnt = event && event.center_lonlat;
    if (cnt) {
      var d7 = Math.hypot((cnt[0] - 120.215) * 88, (cnt[1] - 37.15) * 111);
      var dd = Math.hypot((cnt[0] - 121.15) * 88, (cnt[1] - 37.12) * 111);
      if (dd < d7) return dd < 6 ? "yt003" : "dagujia";
    }
    return "p07_site";
  }

  // ---------------------------------------------------------------- 纹理
  function maxAniso() {
    return state.renderer ? state.renderer.capabilities.getMaxAnisotropy() : 1;
  }

  function canvasTexture(cv, opts) {
    var t = new THREE.CanvasTexture(cv);
    t.encoding = THREE.sRGBEncoding;
    t.anisotropy = maxAniso();
    var pot = (cv.width & (cv.width - 1)) === 0 && (cv.height & (cv.height - 1)) === 0;
    t.generateMipmaps = pot;
    t.minFilter = pot ? THREE.LinearMipmapLinearFilter : THREE.LinearFilter;
    t.magFilter = THREE.LinearFilter;
    if (opts && opts.repeatS) {
      t.wrapS = THREE.RepeatWrapping;
      t.wrapT = THREE.ClampToEdgeWrapping;
    }
    t.needsUpdate = true;
    return t;
  }

  function imageTexture(img) {
    var t = new THREE.Texture(img);
    t.encoding = THREE.sRGBEncoding;
    t.anisotropy = maxAniso();
    // 552×573 非 2 的幂：关闭 mipmap，避免 WebGL1 下纹理不完整被采成透明
    t.generateMipmaps = false;
    t.minFilter = THREE.LinearFilter;
    t.magFilter = THREE.LinearFilter;
    t.wrapS = THREE.ClampToEdgeWrapping;
    t.wrapT = THREE.ClampToEdgeWrapping;
    t.format = THREE.RGBAFormat;
    t.needsUpdate = true;
    return t;
  }

  function placeholderTexture() {
    var data = new Uint8Array([0, 0, 0, 0]);
    var t = new THREE.DataTexture(data, 1, 1, THREE.RGBAFormat);
    t.needsUpdate = true;
    return t;
  }

  var PLACEHOLDER = placeholderTexture();

  function gradeImage(img) {
    var w = img.naturalWidth || img.width;
    var h = img.naturalHeight || img.height;
    var cv = document.createElement("canvas");
    cv.width = w;
    cv.height = h;
    var g = cv.getContext("2d");
    try {
      g.filter = "saturate(1.12) contrast(1.04) brightness(1.06)";
    } catch (e) { /* 老浏览器不支持滤镜 */ }
    g.drawImage(img, 0, 0);
    return cv;
  }

  function getCompassTexture() {
    if (compassTex) return compassTex;
    var S = 512;
    var cv = document.createElement("canvas");
    cv.width = S;
    cv.height = S;
    var g = cv.getContext("2d");
    g.clearRect(0, 0, S, S);
    var cx = S / 2;
    var cy = S / 2;
    g.strokeStyle = "rgba(120,210,235,0.55)";
    g.lineWidth = 2;
    g.beginPath();
    g.arc(cx, cy, S * 0.32, 0, Math.PI * 2);
    g.stroke();
    g.beginPath();
    g.arc(cx, cy, S * 0.20, 0, Math.PI * 2);
    g.stroke();
    for (var i = 0; i < 16; i++) {
      var a = i * Math.PI / 8;
      var r0 = S * 0.32;
      var r1 = S * (i % 4 === 0 ? 0.40 : 0.36);
      g.beginPath();
      g.moveTo(cx + Math.cos(a) * r0, cy + Math.sin(a) * r0);
      g.lineTo(cx + Math.cos(a) * r1, cy + Math.sin(a) * r1);
      g.strokeStyle = i % 4 === 0 ? "rgba(160,235,255,0.8)" : "rgba(120,210,235,0.35)";
      g.stroke();
    }
    compassCanvas = cv;
    compassTex = canvasTexture(cv);
    return compassTex;
  }

  function getFlowTexture() {
    if (flowTex) return flowTex;
    var cv = document.createElement("canvas");
    cv.width = 128;
    cv.height = 16;
    var g = cv.getContext("2d");
    g.clearRect(0, 0, 128, 16);
    var seed = 11;
    function rnd() { seed = (seed * 16807) % 2147483647; return seed / 2147483647; }
    for (var i = 0; i < 150; i++) {
      var x = rnd() * 128;
      var y = rnd() * 16;
      g.fillStyle = "rgba(200,250,255," + (0.10 + rnd() * 0.28) + ")";
      g.fillRect(x, y, 2 + rnd() * 8, 1);
    }
    flowTex = canvasTexture(cv);
    flowTex.wrapS = THREE.RepeatWrapping;
    flowTex.wrapT = THREE.ClampToEdgeWrapping;
    return flowTex;
  }

  // ---------------------------------------------------------------- 影像
  function uvRectFor(terrainBBox, imgBBox) {
    var w = imgBBox[0];
    var s = imgBBox[1];
    var e = imgBBox[2];
    var n = imgBBox[3];
    var sx = e - w;
    var sy = n - s;
    if (sx <= 0 || sy <= 0) return [0, 0, 1, 1];
    var u0 = clamp((terrainBBox[0] - w) / sx, 0, 1);
    var u1 = clamp((terrainBBox[2] - w) / sx, 0, 1);
    var vTop = clamp((n - terrainBBox[3]) / sy, 0, 1);
    var vBot = clamp((n - terrainBBox[1]) / sy, 0, 1);
    return [u0, 1 - vBot, u1, 1 - vTop];
  }

  function loadLegacyImagery(spec) {
    var pair = spec.imagery;
    if (pair && pair.before) {
      var imgBBox = pair.bbox || spec.siteBbox;
      return Promise.all([
        loadImage(pair.before).catch(function () { return null; }),
        pair.after && pair.after !== pair.before
          ? loadImage(pair.after).catch(function () { return null; })
          : Promise.resolve(null)
      ]).then(function (imgs) {
        var a = imgs[0];
        var b = imgs[1];
        var scenes = [];
        if (a) {
          scenes.push({ id: "before", role: "baseline", date: (pair.dates || {}).base,
            status: "available", texture: canvasTexture(gradeImage(a)) });
        } else {
          scenes.push({ id: "before", role: "baseline", date: (pair.dates || {}).base,
            status: "failed", texture: null });
        }
        if (b) {
          scenes.push({ id: "after", role: "current", date: (pair.dates || {}).now,
            status: "available", texture: canvasTexture(gradeImage(b)) });
        } else {
          scenes.push({ id: "after", role: "current", date: (pair.dates || {}).now,
            status: "failed", texture: null });
        }
        var rect = imgBBox ? uvRectFor(spec.siteBbox || imgBBox, imgBBox) : [0, 0, 1, 1];
        return { scenes: scenes, rect: rect, defaultId: "after", comparisonReady: false };
      });
    }
    return Promise.resolve({
      scenes: [
        { id: "before", role: "baseline", date: null, status: "failed", texture: null },
        { id: "after", role: "current", date: null, status: "failed", texture: null }
      ],
      rect: [0, 0, 1, 1],
      defaultId: "after",
      comparisonReady: false
    });
  }

  function loadUtmImagery(manifest) {
    var imagery = manifest.imagery || {};
    var list = imagery.scenes || [];
    var entries = list.map(function (s) {
      return {
        id: s.id,
        role: s.role,
        date: s.acquired_date || s.id,
        productId: s.product_id,
        status: "loading",
        texture: null
      };
    });
    var tasks = list.map(function (s, index) {
      return loadImage(s.url).then(function (img) {
        entries[index].status = "available";
        entries[index].texture = imageTexture(img);
      }).catch(function (err) {
        entries[index].status = "failed";
        console.warn("[geo3d] 影像不可用 " + s.id + "：" + (err && err.message));
      });
    });
    return Promise.all(tasks).then(function () {
      var defaultId = imagery.default_scene_id;
      var picked = null;
      for (var i = 0; i < entries.length; i++) {
        if (entries[i].id === defaultId && entries[i].status === "available") { picked = entries[i].id; break; }
      }
      if (!picked) {
        var order = ["current", "intermediate", "baseline"];
        for (var k = 0; k < order.length && !picked; k++) {
          for (var j = 0; j < entries.length; j++) {
            if (entries[j].role === order[k] && entries[j].status === "available") { picked = entries[j].id; break; }
          }
        }
      }
      if (!picked) {
        for (var m = 0; m < entries.length; m++) {
          if (entries[m].status === "available") { picked = entries[m].id; break; }
        }
      }
      return {
        scenes: entries,
        rect: [0, 0, 1, 1],
        defaultId: picked,
        comparisonReady: !!imagery.comparison_ready,
        fallbackMode: imagery.fallback_mode || "neutral_terrain"
      };
    });
  }

  // ---------------------------------------------------------------- 几何
  function makeUtmBlock(manifest, buffer, spec) {
    var dem = manifest.dem;
    var crs = manifest.crs || {};
    var ub = crs.utm_bounds;
    var origin = crs.local_origin_utm || [(ub[0] + ub[2]) / 2, (ub[1] + ub[3]) / 2];
    var a = dem.affine;
    var gw = Number(dem.width);
    var gh = Number(dem.height);
    var elevMin = Number(dem.elev_min_m);
    var elevMax = Number(dem.elev_max_m);
    var nodata = Number(dem.nodata);
    var exag = Number(spec.exag) || 1.0;
    var W = ub[2] - ub[0];
    var D = ub[3] - ub[1];
    var maxH = Math.max(0.5, (elevMax - elevMin) * exag);
    var wallDepth = clamp(maxH * 0.6 + 60, 80, 400);
    var baseY = -wallDepth;
    var grid = new Float32Array(buffer);

    function elevAt(row, col) {
      if (row < 0 || col < 0 || row >= gh || col >= gw) return null;
      var v = grid[row * gw + col];
      if (!isFinite(v) || v === nodata) return null;
      return v;
    }

    function xOf(col) { return a[2] + (col + 0.5) * a[0] - origin[0]; }
    function zOf(row) { return origin[1] - (a[5] + (row + 0.5) * a[4]); }
    function eastOf(col) { return a[2] + (col + 0.5) * a[0]; }
    function northOf(row) { return a[5] + (row + 0.5) * a[4]; }

    function sampleUTM(east, north) {
      var fc = (east - a[2]) / a[0] - 0.5;
      var fr = (north - a[5]) / a[4] - 0.5;
      var c0 = Math.floor(fc);
      var r0 = Math.floor(fr);
      if (c0 < 0 || r0 < 0 || c0 >= gw - 1 || r0 >= gh - 1) return null;
      var v00 = elevAt(r0, c0);
      var v10 = elevAt(r0, c0 + 1);
      var v01 = elevAt(r0 + 1, c0);
      var v11 = elevAt(r0 + 1, c0 + 1);
      if (v00 == null || v10 == null || v01 == null || v11 == null) return null;
      var tx = fc - c0;
      var ty = fr - r0;
      return lerp(lerp(v00, v10, tx), lerp(v01, v11, tx), ty);
    }

    function heightAt(x, z) {
      var east = x + origin[0];
      var north = origin[1] - z;
      var v = sampleUTM(east, north);
      if (v == null) return null;
      return (v - elevMin) * exag;
    }

    function lonlat(lon, lat) {
      var en = utm51Forward(lon, lat);
      var x = en[0] - origin[0];
      var z = origin[1] - en[1];
      var h = heightAt(x, z);
      if (h == null) h = 0;
      return new THREE.Vector3(x, h, z);
    }

    function normOfUTM(east, north) {
      return [(east - ub[0]) / (ub[2] - ub[0]), (ub[3] - north) / (ub[3] - ub[1])];
    }

    return {
      mode: "utm",
      manifest: manifest,
      bbox: crs.wgs84_bbox || spec.siteBbox,
      utmBounds: ub,
      origin: origin,
      W: W,
      D: D,
      exag: exag,
      hs: exag,
      maxH: maxH,
      baseY: baseY,
      wallDepth: wallDepth,
      elevMin: elevMin,
      elevMax: elevMax,
      gw: gw,
      gh: gh,
      grid: grid,
      nodata: nodata,
      spec: spec,
      centerY: (maxH + baseY) / 2,
      widthM: W,
      depthM: D,
      elevAt: elevAt,
      xOf: xOf,
      zOf: zOf,
      eastOf: eastOf,
      northOf: northOf,
      sampleUTM: sampleUTM,
      heightAt: heightAt,
      lonlat: lonlat,
      normOfUTM: normOfUTM
    };
  }

  function makeLegacyBlock(terrain, spec) {
    var bbox = terrain.bbox;
    var midLat = (bbox[1] + bbox[3]) / 2;
    var lonM = Math.max(1, (bbox[2] - bbox[0]) * 111320 * Math.cos(midLat * Math.PI / 180));
    var latM = Math.max(1, (bbox[3] - bbox[1]) * 110540);
    var W = 200;
    var D = W * latM / lonM;
    var exag = spec.exag || 3;
    var hs = W / lonM * exag;
    var maxH = Math.max(0.5, (terrain.elev_max - terrain.elev_min) * hs);
    var wallDepth = clamp(maxH * 0.75 + 18, 26, 66);
    var baseY = -wallDepth;
    var gw = terrain.width;
    var gh = terrain.height;
    var grid = terrain.grid;
    var elevMin = terrain.elev_min;

    function heightAt(x, z) {
      var fx = clamp((x + W / 2) / W, 0, 1) * (gw - 1);
      var fz = clamp((z + D / 2) / D, 0, 1) * (gh - 1);
      var ix = Math.floor(fx);
      var iz = Math.floor(fz);
      var ix1 = Math.min(gw - 1, ix + 1);
      var iz1 = Math.min(gh - 1, iz + 1);
      var tx = fx - ix;
      var tz = fz - iz;
      var v00 = grid[iz][ix];
      var v10 = grid[iz][ix1];
      var v01 = grid[iz1][ix];
      var v11 = grid[iz1][ix1];
      var v = lerp(lerp(v00, v10, tx), lerp(v01, v11, tx), tz);
      return (v - elevMin) * hs;
    }

    function lonToX(lon) { return (lon - bbox[0]) / (bbox[2] - bbox[0]) * W - W / 2; }
    function latToZ(lat) { return (bbox[3] - lat) / (bbox[3] - bbox[1]) * D - D / 2; }

    return {
      mode: "legacy",
      bbox: bbox,
      W: W,
      D: D,
      exag: exag,
      hs: hs,
      maxH: maxH,
      baseY: baseY,
      wallDepth: wallDepth,
      elevMin: elevMin,
      elevMax: terrain.elev_max,
      gw: gw,
      gh: gh,
      grid: grid,
      spec: spec,
      centerY: (maxH + baseY) / 2,
      heightAt: heightAt,
      lonToX: lonToX,
      latToZ: latToZ,
      elevAt: function (row, col) { return grid[row][col]; },
      xOf: function (col) { return -W / 2 + (col / (gw - 1)) * W; },
      zOf: function (row) { return -D / 2 + (row / (gh - 1)) * D; },
      lonlat: function (lon, lat) {
        var x = lonToX(lon);
        var z = latToZ(lat);
        return new THREE.Vector3(x, heightAt(x, z), z);
      }
    };
  }

  function surfaceMaterial(texA, texB) {
    var uniforms = {
      uMapA: { value: texA || PLACEHOLDER },
      uMapB: { value: texB || texA || PLACEHOLDER },
      uMix: { value: 1 },
      uSwipe: { value: -1 },
      uHasA: { value: texA ? 1 : 0 },
      uHasB: { value: (texB || texA) ? 1 : 0 },
      uNeutral: { value: new THREE.Color(0x8c8779) },
      uResolution: { value: new THREE.Vector2(1, 1) }
    };
    var mat = new THREE.MeshStandardMaterial({
      map: texA || PLACEHOLDER,
      vertexColors: true,
      roughness: 0.94,
      metalness: 0.01,
      color: 0xffffff
    });
    mat.userData.surfaceUniforms = uniforms;
    mat.onBeforeCompile = function (shader) {
      shader.uniforms.uMapA = uniforms.uMapA;
      shader.uniforms.uMapB = uniforms.uMapB;
      shader.uniforms.uMix = uniforms.uMix;
      shader.uniforms.uSwipe = uniforms.uSwipe;
      shader.uniforms.uHasA = uniforms.uHasA;
      shader.uniforms.uHasB = uniforms.uHasB;
      shader.uniforms.uNeutral = uniforms.uNeutral;
      shader.uniforms.uResolution = uniforms.uResolution;
      shader.fragmentShader = shader.fragmentShader
        .replace(
          "#include <map_pars_fragment>",
          "#include <map_pars_fragment>\n" +
          "uniform sampler2D uMapA;\n" +
          "uniform sampler2D uMapB;\n" +
          "uniform float uMix;\n" +
          "uniform float uSwipe;\n" +
          "uniform float uHasA;\n" +
          "uniform float uHasB;\n" +
          "uniform vec3 uNeutral;\n" +
          "uniform vec2 uResolution;\n"
        )
        .replace(
          "#include <map_fragment>",
          "#ifdef USE_MAP\n" +
          "  vec4 texelA = sRGBToLinear( texture2D( uMapA, vUv ) );\n" +
          "  vec4 texelB = sRGBToLinear( texture2D( uMapB, vUv ) );\n" +
          "  float factor = uMix;\n" +
          "  if ( uSwipe >= 0.0 ) factor = step( uSwipe, gl_FragCoord.x / max( uResolution.x, 1.0 ) );\n" +
          "  vec4 texel = mix( texelA, texelB, factor );\n" +
          "  float present = mix( uHasA, uHasB, factor );\n" +
          "  vec3 imageCol = mix( uNeutral, texel.rgb, clamp( texel.a * present, 0.0, 1.0 ) );\n" +
          "  diffuseColor.rgb *= imageCol;\n" +
          "#endif\n"
        );
    };
    mat.customProgramCacheKey = function () { return "yw-geo-surface-v4"; };
    return mat;
  }

  function buildTerrainMesh(block, manifest) {
    var gw = block.gw;
    var gh = block.gh;
    var count = gw * gh;
    var pos = new Float32Array(count * 3);
    var uv = new Float32Array(count * 2);
    var idx = [];
    var i, ix, iy;
    var isUtm = block.mode === "utm";
    var img = isUtm ? (manifest.imagery || {}) : null;
    var ia = img && img.affine ? img.affine : null;
    var imgW = img && img.width ? Number(img.width) : gw;
    var imgH = img && img.height ? Number(img.height) : gh;

    for (iy = 0; iy < gh; iy++) {
      for (ix = 0; ix < gw; ix++) {
        i = iy * gw + ix;
        var x = isUtm ? block.xOf(ix) : -block.W / 2 + (ix / (gw - 1)) * block.W;
        var z = isUtm ? block.zOf(iy) : -block.D / 2 + (iy / (gh - 1)) * block.D;
        var elev = block.elevAt(iy, ix);
        var y = elev == null ? 0 : (elev - block.elevMin) * block.exag;
        pos[i * 3] = x;
        pos[i * 3 + 1] = y;
        pos[i * 3 + 2] = z;
        if (isUtm && ia) {
          var east = block.eastOf(ix);
          var north = block.northOf(iy);
          uv[i * 2] = (east - ia[2]) / ia[0] / imgW;
          uv[i * 2 + 1] = 1 - (ia[5] - north) / Math.abs(ia[4]) / imgH;
        } else {
          uv[i * 2] = ix / (gw - 1);
          uv[i * 2 + 1] = 1 - iy / (gh - 1);
        }
      }
    }
    for (iy = 0; iy < gh - 1; iy++) {
      for (ix = 0; ix < gw - 1; ix++) {
        var a = iy * gw + ix;
        var b = a + 1;
        var c = a + gw;
        var d = c + 1;
        // NoData 像元不参与构面，不补最低值
        if (block.elevAt(iy, ix) == null || block.elevAt(iy, ix + 1) == null ||
            block.elevAt(iy + 1, ix) == null || block.elevAt(iy + 1, ix + 1) == null) continue;
        idx.push(a, c, b, b, c, d);
      }
    }
    var geo = new THREE.BufferGeometry();
    geo.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    geo.setAttribute("uv", new THREE.BufferAttribute(uv, 2));
    geo.setIndex(idx);
    geo.computeVertexNormals();

    // 顶点色：坡度明暗 + 微弱高程色偏，颜色仍以真实影像为准
    var normals = geo.attributes.normal;
    var colors = new Float32Array(count * 3);
    for (i = 0; i < count; i++) {
      var ny = normals.getY(i);
      var shade = 0.80 + 0.20 * clamp(ny, 0, 1);
      var row = Math.floor(i / gw);
      var col = i % gw;
      var ev = block.elevAt(row, col);
      var t = ev == null ? 0 : clamp((ev - block.elevMin) /
        Math.max(0.001, block.elevMax - block.elevMin), 0, 1);
      colors[i * 3] = shade * (0.94 + 0.05 * t);
      colors[i * 3 + 1] = shade * (0.95 + 0.03 * t);
      colors[i * 3 + 2] = shade * (1.0 - 0.04 * t);
    }
    geo.setAttribute("color", new THREE.BufferAttribute(colors, 3));

    var mat = surfaceMaterial(PLACEHOLDER, PLACEHOLDER);
    var mesh = new THREE.Mesh(geo, mat);
    mesh.receiveShadow = true;
    return { mesh: mesh, mat: mat, uniforms: mat.userData.surfaceUniforms, positions: pos, indices: idx, uv: uv };
  }

  function perimeter(W, D, n) {
    var pts = [];
    var i;
    for (i = 0; i <= n; i++) pts.push({ x: -W / 2 + (i / n) * W, z: D / 2, nx: 0, nz: 1 });
    for (i = 1; i <= n; i++) pts.push({ x: W / 2, z: D / 2 - (i / n) * D, nx: 1, nz: 0 });
    for (i = 1; i <= n; i++) pts.push({ x: W / 2 - (i / n) * W, z: -D / 2, nx: 0, nz: -1 });
    for (i = 1; i <= n; i++) pts.push({ x: -W / 2, z: -D / 2 + (i / n) * D, nx: -1, nz: 0 });
    return pts;
  }

  // 中性深灰蓝单色基座：不再程序化生成岩性层
  function buildWalls(block) {
    var isUtm = block.mode === "utm";
    var seg = isUtm ? Math.max(96, Math.round((block.W + block.D) / 60)) : 128;
    var pts = isUtm
      ? (function () {
        var out = [];
        var gw = block.gw;
        var gh = block.gh;
        var col, row;
        for (col = 0; col < gw; col++) out.push({ x: block.xOf(col), z: block.zOf(0), nx: 0, nz: 1 });
        for (row = 1; row < gh; row++) out.push({ x: block.xOf(gw - 1), z: block.zOf(row), nx: 1, nz: 0 });
        for (col = gw - 2; col >= 0; col--) out.push({ x: block.xOf(col), z: block.zOf(gh - 1), nx: 0, nz: -1 });
        for (row = gh - 2; row >= 1; row--) out.push({ x: block.xOf(0), z: block.zOf(row), nx: -1, nz: 0 });
        return out;
      })()
      : perimeter(block.W, block.D, seg);
    var total = pts.length;
    var pos = new Float32Array(total * 2 * 3);
    var col = new Float32Array(total * 2 * 3);
    var nor = new Float32Array(total * 2 * 3);
    var idx = [];
    var top = new THREE.Color(C.wallTop);
    var bottom = new THREE.Color(C.wallBottom);
    var i;
    for (i = 0; i < total; i++) {
      var p = pts[i];
      var h = block.heightAt(p.x, p.z);
      if (h == null) h = 0;
      var lo = block.baseY;
      var hi = Math.max(lo + 1, h);
      pos[i * 6] = p.x;
      pos[i * 6 + 1] = lo;
      pos[i * 6 + 2] = p.z;
      pos[i * 6 + 3] = p.x;
      pos[i * 6 + 4] = hi;
      pos[i * 6 + 5] = p.z;
      nor[i * 6] = p.nx;
      nor[i * 6 + 1] = 0;
      nor[i * 6 + 2] = p.nz;
      nor[i * 6 + 3] = p.nx;
      nor[i * 6 + 4] = 0;
      nor[i * 6 + 5] = p.nz;
      col[i * 6] = bottom.r;
      col[i * 6 + 1] = bottom.g;
      col[i * 6 + 2] = bottom.b;
      col[i * 6 + 3] = top.r;
      col[i * 6 + 4] = top.g;
      col[i * 6 + 5] = top.b;
    }
    for (i = 0; i < total; i++) {
      var j = (i + 1) % total;
      var bl = i * 2;
      var tl = i * 2 + 1;
      var br = j * 2;
      var tr = j * 2 + 1;
      idx.push(bl, br, tr, bl, tr, tl);
    }
    var geo = new THREE.BufferGeometry();
    geo.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    geo.setAttribute("normal", new THREE.BufferAttribute(nor, 3));
    geo.setAttribute("color", new THREE.BufferAttribute(col, 3));
    geo.setIndex(idx);
    var mat = new THREE.MeshStandardMaterial({
      vertexColors: true,
      roughness: 0.96,
      metalness: 0.02,
      side: THREE.DoubleSide,
      emissive: 0x08111a,
      emissiveIntensity: 0.24
    });
    var mesh = new THREE.Mesh(geo, mat);
    mesh.castShadow = true;
    mesh.receiveShadow = true;

    // 顶部发光边线
    var rimPos = [];
    for (i = 0; i < total; i++) {
      var q = pts[i];
      var y = block.heightAt(q.x, q.z);
      if (y == null) y = 0;
      rimPos.push(q.x + q.nx * 0.05, y + 0.4, q.z + q.nz * 0.05);
    }
    var rimGeo = new THREE.BufferGeometry();
    rimGeo.setAttribute("position", new THREE.Float32BufferAttribute(rimPos, 3));
    var rim = new THREE.LineLoop(rimGeo, new THREE.LineBasicMaterial({
      color: C.terrainRim,
      transparent: true,
      opacity: 0.22,
      blending: THREE.AdditiveBlending,
      depthWrite: false
    }));
    return { wall: mesh, rim: rim };
  }

  function buildContours(block, interval, indexEvery) {
    var pos = [];
    var posIndex = [];
    var gw = block.gw;
    var gh = block.gh;
    var maxE = block.elevMax;
    function inside(v) { return v > block.elevMin && v < maxE; }
    for (var iy = 0; iy < gh - 1; iy++) {
      for (var ix = 0; ix < gw - 1; ix++) {
        var h00 = block.elevAt(iy, ix);
        var h10 = block.elevAt(iy, ix + 1);
        var h01 = block.elevAt(iy + 1, ix);
        var h11 = block.elevAt(iy + 1, ix + 1);
        if (h00 == null || h10 == null || h01 == null || h11 == null) continue;
        var lmin = Math.min(h00, h10, h01, h11);
        var lmax = Math.max(h00, h10, h01, h11);
        var start = Math.ceil(lmin / interval) * interval;
        for (var lv = start; lv <= lmax; lv += interval) {
          if (!inside(lv)) continue;
          var hits = [];
          if ((h00 - lv) * (h10 - lv) < 0) hits.push([ix + (lv - h00) / (h10 - h00), iy]);
          if ((h10 - lv) * (h11 - lv) < 0) hits.push([ix + 1, iy + (lv - h10) / (h11 - h10)]);
          if ((h01 - lv) * (h11 - lv) < 0) hits.push([ix + (lv - h01) / (h11 - h01), iy + 1]);
          if ((h00 - lv) * (h01 - lv) < 0) hits.push([ix, iy + (lv - h00) / (h01 - h00)]);
          if (hits.length < 2) continue;
          var arr = (Math.round(lv / interval) % indexEvery === 0) ? posIndex : pos;
          var y = (lv - block.elevMin) * block.exag + 0.3;
          for (var h = 0; h < 2; h++) {
            var colf = hits[h][0];
            var rowf = hits[h][1];
            var c0 = Math.floor(colf);
            var r0 = Math.floor(rowf);
            var x0 = block.xOf(c0);
            var z0 = block.zOf(r0);
            var x1 = block.xOf(c0 + 1);
            var z1 = block.zOf(r0 + 1);
            arr.push(
              lerp(x0, x1, colf - c0),
              y,
              lerp(z0, z1, rowf - r0)
            );
          }
        }
      }
    }
    var group = new THREE.Group();
    var g1 = new THREE.BufferGeometry();
    g1.setAttribute("position", new THREE.Float32BufferAttribute(pos, 3));
    var m1 = new THREE.LineBasicMaterial({
      color: 0x9fe9ff, transparent: true, opacity: 0.10,
      blending: THREE.AdditiveBlending, depthWrite: false
    });
    group.add(new THREE.LineSegments(g1, m1));
    var g2 = new THREE.BufferGeometry();
    g2.setAttribute("position", new THREE.Float32BufferAttribute(posIndex, 3));
    var m2 = new THREE.LineBasicMaterial({
      color: 0xc8f6ff, transparent: true, opacity: 0.22,
      blending: THREE.AdditiveBlending, depthWrite: false
    });
    group.add(new THREE.LineSegments(g2, m2));
    group.renderOrder = 2;
    return group;
  }

  function buildBase(block) {
    var group = new THREE.Group();
    var planeGeo = new THREE.PlaneGeometry(block.W * 1.02, block.D * 1.02);
    var planeMat = new THREE.MeshStandardMaterial({
      color: 0x07111a, roughness: 1, metalness: 0, side: THREE.DoubleSide
    });
    var plane = new THREE.Mesh(planeGeo, planeMat);
    plane.rotation.x = -Math.PI / 2;
    plane.position.y = block.baseY;
    plane.receiveShadow = true;
    group.add(plane);

    // 比例尺与指北标记（基座平面，不随垂向倍率变形）
    var compass = new THREE.Mesh(
      new THREE.PlaneGeometry(block.W * 0.34, block.W * 0.34),
      new THREE.MeshBasicMaterial({
        map: getCompassTexture(),
        transparent: true,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
        opacity: 0.28,
        toneMapped: false
      })
    );
    compass.rotation.x = -Math.PI / 2;
    compass.position.set(block.W * 0.30, block.baseY - 0.4, block.D * 0.30);
    group.add(compass);
    return group;
  }

  // ---------------------------------------------------------------- 图斑点画
  function pointInRing(x, y, ring) {
    var inside = false;
    for (var i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      var xi = ring[i][0], yi = ring[i][1];
      var xj = ring[j][0], yj = ring[j][1];
      if (((yi > y) !== (yj > y)) && (x < (xj - xi) * (y - yi) / (yj - yi) + xi)) inside = !inside;
    }
    return inside;
  }

  function pointInRings(x, y, rings) {
    if (!rings) return false;
    for (var i = 0; i < rings.length; i++) {
      if (pointInRing(x, y, rings[i])) return true;
    }
    return false;
  }

  function drawRingPath(g, pts) {
    if (!pts.length) return;
    g.beginPath();
    g.moveTo(pts[0][0], pts[0][1]);
    for (var i = 1; i < pts.length; i++) g.lineTo(pts[i][0], pts[i][1]);
    g.closePath();
  }

  function geoJsonRings(geom) {
    if (!geom) return [];
    if (geom.type === "Polygon") return geom.coordinates || [];
    if (geom.type === "MultiPolygon") {
      var out = [];
      (geom.coordinates || []).forEach(function (poly) {
        (poly || []).forEach(function (ring) { out.push(ring); });
      });
      return out;
    }
    return [];
  }

  function isValidUtmBounds(ub) {
    return Array.isArray(ub) && ub.length === 4 &&
      isFinite(ub[0]) && isFinite(ub[1]) && isFinite(ub[2]) && isFinite(ub[3]) &&
      ub[2] > ub[0] && ub[3] > ub[1];
  }

  function buildOverlayTexture(spec, block, terrain) {
    var S = 1024;
    var cv = document.createElement("canvas");
    cv.width = S;
    cv.height = S;
    var g = cv.getContext("2d");
    g.clearRect(0, 0, S, S);
    var isUtm = block.mode === "utm";
    var hasValidUtm = isUtm && isValidUtmBounds(block.utmBounds);
    var tb = block.bbox || (terrain && terrain.bbox) || P07_BBOX;
    var sb = spec.siteBbox || tb;
    var isEvent = !!spec.event;
    var isP01 = spec.mode === "gap";
    var warnings = [];

    function mapUtm(east, north) {
      var ub = block.utmBounds;
      if (!isValidUtmBounds(ub) || !isFinite(east) || !isFinite(north)) return null;
      return [(east - ub[0]) / (ub[2] - ub[0]) * S,
        (ub[3] - north) / (ub[3] - ub[1]) * S];
    }
    function mapLonLat(lon, lat) {
      if (!isFinite(lon) || !isFinite(lat) || !tb || tb.length !== 4 || tb[2] <= tb[0] || tb[3] <= tb[1]) return null;
      return [(lon - tb[0]) / (tb[2] - tb[0]) * S, (tb[3] - lat) / (tb[3] - tb[1]) * S];
    }
    function pointOf(coord) {
      if (!Array.isArray(coord) || coord.length < 2) return null;
      if (isUtm) {
        if (!hasValidUtm) return null;
        if (coord.length >= 3 && Math.abs(coord[0]) > 1000) return mapUtm(coord[0], coord[1]);
        var en = utm51Forward(coord[0], coord[1]);
        return mapUtm(en[0], en[1]);
      }
      return mapLonLat(coord[0], coord[1]);
    }
    function normPt(u, v) {
      if (isUtm) {
        if (!hasValidUtm) return null;
        var ub = block.utmBounds;
        return mapUtm(ub[0] + u * (ub[2] - ub[0]), ub[3] - v * (ub[3] - ub[1]));
      }
      return mapLonLat(sb[0] + u * (sb[2] - sb[0]), sb[3] - v * (sb[3] - sb[1]));
    }
    function resolvePatchRing(p, ring) {
      if (!Array.isArray(ring) || !ring.length) return [];
      var out = [];
      var geomCrs = p.geometry_crs || (p.geometry_utm ? "EPSG:32651" : "EPSG:4326");
      if (p.geometry_utm) {
        if (isUtm && hasValidUtm) {
          for (var i = 0; i < ring.length; i++) {
            var c = ring[i];
            if (!Array.isArray(c) || c.length < 2 || !isFinite(c[0]) || !isFinite(c[1])) continue;
            var en = geomCrs === "EPSG:4326" ? utm51Forward(c[0], c[1]) : [c[0], c[1]];
            var pt = mapUtm(en[0], en[1]);
            if (pt) out.push(pt);
          }
          return out;
        }
        // legacy 分支缺少有效 UTM 范围时，不猜测或伪造范围，回退到显式经纬度几何或停止绘制该图层
        warnings.push("图斑 " + (p.id || "?") + " 为投影几何但当前底模无有效 UTM 范围，已跳过投影绘制");
        return [];
      }
      for (var j = 0; j < ring.length; j++) {
        var uv = ring[j];
        var npt = normPt(uv[0], uv[1]);
        if (npt) out.push(npt);
      }
      return out;
    }

    function ringPts(ring) {
      var out = [];
      for (var i = 0; i < ring.length; i++) {
        var pt = pointOf(ring[i]);
        if (pt) out.push(pt);
      }
      return out;
    }

    function drawPatch(p, focus) {
      var rings = null;
      var useWgsFallback = false;
      if (p.geometry_utm && isUtm && hasValidUtm) rings = geoJsonRings(p.geometry_utm);
      else if (p.geometry_utm && !isUtm && p.geometry) {
        rings = geoJsonRings(p.geometry);
        useWgsFallback = true;
      } else if (p.geometry_utm && !isUtm && p.rings) {
        rings = p.rings.map(function (ring) {
          return ring.map(function (uv) { return [uv[0], uv[1]]; });
        });
      } else if (p.geometry_utm) {
        warnings.push("图斑 " + (p.id || "?") + " 缺少可用投影或经纬度回退几何，已跳过绘制");
        return;
      } else if (p.rings) {
        rings = p.rings.map(function (ring) {
          return ring.map(function (uv) { return [uv[0], uv[1]]; });
        });
      }
      if (!rings || !rings.length) return;
      var mining = p.kind === "mining";
      var fill, stroke, glow, dot;
      if (mining) {
        fill = p.priority ? "rgba(255,64,44,0.30)" : "rgba(255,132,58,0.22)";
        stroke = p.priority ? "rgba(255,110,82,0.98)" : "rgba(255,170,96,0.95)";
        glow = p.priority ? "rgba(255,70,40,0.95)" : "rgba(255,140,60,0.8)";
        dot = p.priority ? "rgba(255,210,190,0.98)" : "rgba(255,200,150,0.98)";
      } else if (p.suppressed) {
        fill = focus ? "rgba(88,236,255,0.20)" : "rgba(148,163,184,0.10)";
        stroke = focus ? "rgba(150,250,255,0.95)" : "rgba(148,163,184,0.55)";
        glow = focus ? "rgba(90,240,255,0.9)" : "rgba(148,163,184,0.35)";
        dot = focus ? "rgba(190,253,255,0.98)" : "rgba(148,163,184,0.75)";
      } else {
        fill = focus ? "rgba(88,236,255,0.20)" : "rgba(255,182,52,0.22)";
        stroke = focus ? "rgba(150,250,255,0.95)" : "rgba(255,202,104,0.98)";
        glow = focus ? "rgba(90,240,255,0.9)" : "rgba(255,170,40,0.8)";
        dot = focus ? "rgba(190,253,255,0.98)" : "rgba(255,204,104,0.98)";
      }
      g.save();
      g.shadowColor = glow;
      g.shadowBlur = (focus || (mining && p.priority)) ? 12 : 9;
      g.lineWidth = (focus || (mining && p.priority)) ? 2.3 : 1.7;
      g.strokeStyle = stroke;
      g.fillStyle = fill;
      var cx = 0, cy = 0, cn = 0;
      for (var i = 0; i < rings.length; i++) {
        var pts = useWgsFallback
          ? rings[i].map(function (c) { return mapLonLat(c[0], c[1]); }).filter(Boolean)
          : resolvePatchRing(p, rings[i]);
        if (!pts.length) continue;
        drawRingPath(g, pts);
        g.fill();
        g.stroke();
        for (var q = 0; q < pts.length; q++) { cx += pts[q][0]; cy += pts[q][1]; cn++; }
      }
      g.restore();
      if (cn) {
        g.save();
        g.shadowColor = glow;
        g.shadowBlur = 7;
        g.fillStyle = dot;
        g.beginPath();
        g.arc(cx / cn, cy / cn, (focus || (mining && p.priority)) ? 5.6 : 3.6, 0, Math.PI * 2);
        g.fill();
        g.restore();
      }
    }

    // P01：监测空白网格
    if (isP01) {
      g.save();
      g.strokeStyle = "rgba(120,220,240,0.10)";
      g.lineWidth = 1;
      g.setLineDash([7, 9]);
      for (var gx = 1; gx < 8; gx++) {
        g.beginPath();
        g.moveTo((S / 8) * gx, 0);
        g.lineTo((S / 8) * gx, S);
        g.stroke();
        g.beginPath();
        g.moveTo(0, (S / 8) * gx);
        g.lineTo(S, (S / 8) * gx);
        g.stroke();
      }
      g.setLineDash([]);
      g.strokeStyle = "rgba(130,230,250,0.30)";
      g.lineWidth = 1.6;
      var br = 46;
      var pad = 26;
      [[pad, pad, 1, 1], [S - pad, pad, -1, 1], [pad, S - pad, 1, -1], [S - pad, S - pad, -1, -1]].forEach(function (c) {
        g.beginPath();
        g.moveTo(c[0], c[1] + c[3] * br);
        g.lineTo(c[0], c[1]);
        g.lineTo(c[0] + c[2] * br, c[1]);
        g.stroke();
      });
      g.restore();
    }

    // 样区图斑；沙盘在事件模式下也允许显示全部图斑
    if ((!isEvent || spec.showAllPatches) && spec.patches && spec.patches.length) {
      for (var i = 0; i < spec.patches.length; i++) {
        drawPatch(spec.patches[i], !!state.focusIds[spec.patches[i].id]);
      }
    }

    // 事件视图：焦点光晕 + 虚线搜索环
    if (isEvent && spec.event) {
      var ec = spec.event.center_lonlat || spec.event.center;
      if (ec) {
        var ep = pointOf(ec);
        var ex = ep[0];
        var ey = ep[1];
        var rr = isUtm ? 90 : 96;
        var grd = g.createRadialGradient(ex, ey, 0, ex, ey, rr);
        grd.addColorStop(0, "rgba(120,244,255,0.20)");
        grd.addColorStop(0.55, "rgba(90,230,255,0.07)");
        grd.addColorStop(1, "rgba(90,230,255,0)");
        g.save();
        g.fillStyle = grd;
        g.beginPath();
        g.arc(ex, ey, rr, 0, Math.PI * 2);
        g.fill();
        g.strokeStyle = "rgba(140,246,255,0.55)";
        g.lineWidth = 1.4;
        g.setLineDash([6, 7]);
        g.beginPath();
        g.arc(ex, ey, rr * 0.54, 0, Math.PI * 2);
        g.stroke();
        g.setLineDash([]);
        g.restore();
      }
    }

    // 事件视图：未开启全量图斑时，只画事件涉及的图斑
    if (isEvent && !spec.showAllPatches && state.focusPatches.length) {
      for (var f = 0; f < state.focusPatches.length; f++) drawPatch(state.focusPatches[f], true);
    }

    // P07 采石场作业面（真实轮廓）
    if ((!isEvent && spec.id === "p07_2023b") ||
        (isEvent && spec.event && spec.event.sandbox)) {
      g.save();
      g.shadowColor = "rgba(170,245,255,0.85)";
      g.shadowBlur = 14;
      g.strokeStyle = "rgba(236,253,255,0.92)";
      g.lineWidth = 2.2;
      g.fillStyle = "rgba(255,255,255,0.05)";
      var qPts = QUARRY_RING.map(function (uv) { return normPt(uv[0], uv[1]); });
      drawRingPath(g, qPts);
      g.fill();
      g.stroke();
      g.restore();
    }

    // 事件范围（真实 geometry；优先 UTM）
    if (isEvent && spec.event) {
      var rings2 = spec.event.geometry_utm
        ? geoJsonRings(spec.event.geometry_utm)
        : geoJsonRings(spec.event.geometry);
      if (rings2.length) {
        g.save();
        g.shadowColor = "rgba(255,190,90,0.9)";
        g.shadowBlur = 14;
        g.fillStyle = "rgba(255,178,52,0.18)";
        g.strokeStyle = "rgba(255,214,150,0.98)";
        g.lineWidth = 2.6;
        for (var r = 0; r < rings2.length; r++) {
          var pts2 = spec.event.geometry_utm
            ? rings2[r].map(function (c) { return mapUtm(c[0], c[1]); })
            : rings2[r].map(function (pt) { return mapLonLat(pt[0], pt[1]); });
          if (!pts2.length) continue;
          drawRingPath(g, pts2);
          g.fill();
          g.stroke();
        }
        g.restore();
      }
    }

    var tex = canvasTexture(cv);
    tex.minFilter = THREE.LinearFilter;
    return tex;
  }

  function buildOverlayMesh(block, terrainMesh, overlayTex) {
    var geo = terrainMesh.mesh.geometry.clone();
    var mat = new THREE.MeshBasicMaterial({
      map: overlayTex,
      transparent: true,
      depthWrite: false,
      polygonOffset: true,
      polygonOffsetFactor: -2,
      polygonOffsetUnits: -2,
      side: THREE.DoubleSide,
      toneMapped: false
    });
    var mesh = new THREE.Mesh(geo, mat);
    mesh.position.y = 0.35;
    mesh.renderOrder = 3;
    mesh.visible = state.patchesVisible;
    return mesh;
  }

  // ---------------------------------------------------------------- 标注
  function makeTag(text, cls, color, anchor, normal) {
    var el = document.createElement("div");
    el.className = "yw-geo-tag " + (cls || "");
    var span = document.createElement("span");
    if (color) {
      var dot = document.createElement("i");
      dot.style.background = color;
      span.appendChild(dot);
    }
    span.appendChild(document.createTextNode(text));
    el.appendChild(span);
    return { el: el, anchor: anchor.clone(), normal: normal ? normal.clone() : null };
  }

  function eventTagText(e) {
    if (!e) return "事件";
    if (e.domain === "river") return "观测缺口 · 不生成结论";
    if (e.sandbox) {
      var tag = e.id || "P07";
      if (e.kind === "mining") {
        tag += e.priority ? " · 采动候选 · 优先" : " · 采动候选";
      } else if (e.kind === "change") {
        tag += " · 农田清表/裸化";
      } else {
        tag = "P07 动态沙盘";
      }
      return tag + (e.area_ha != null ? " · " + fmt(e.area_ha) + " ha" : "");
    }
    var negative = /非采掘|农田|清表|裸化/.test((e.activity_status || "") + " " + (e.title || ""));
    if (negative) return "农田清表 · 待复核";
    return (e.id || "事件") + (e.area_ha != null ? " · " + fmt(e.area_ha) + " ha" : "");
  }

  function buildLabels(block, spec, terrain, built) {
    var labels = [];

    if (spec.key === "site:p07_2023b") {
      var qb = P07_BBOX;
      var qw = block.lonlat(qb[0] + 0.905 * (qb[2] - qb[0]), qb[3] - 0.60 * (qb[3] - qb[1]));
      labels.push(makeTag("采石场作业面 · 2026", "is-quarry", "#eafcff",
        qw.setY(qw.y + 3), null));
    }

    if (spec.mode === "gap") {
      var cw = block.lonlat((block.bbox[0] + block.bbox[2]) / 2, (block.bbox[1] + block.bbox[3]) / 2);
      labels.push(makeTag("0 图斑 · 监测空白", "is-focus", "#8ff6ff",
        cw.setY(cw.y + 3), null));
    }

    if (spec.event) {
      var e = spec.event;
      var center = e.center_lonlat;
      var eb = e.bbox || e.bbox_wgs84;
      if (!center && eb) center = [(eb[0] + eb[2]) / 2, (eb[1] + eb[3]) / 2];
      if (center) {
        var ground = block.lonlat(center[0], center[1]);
        var isNeg = /非采掘|农田|清表|裸化/.test((e.activity_status || "") + " " + (e.title || ""));
        var isGap = e.domain === "river";
        var isMining = e.sandbox && e.kind === "mining";
        var col = isGap ? "#8ff6ff" : isMining ? (e.priority ? "#ff8b6a" : "#ffbd82") : isNeg ? "#8ff6ff" : "#ffcf8a";
        var cls = isGap ? "is-focus" : isNeg && !isMining ? "is-focus" : "is-event";
        var lift = block.mode === "utm" ? 90 : 31;
        labels.push(makeTag(eventTagText(e), cls, col,
          new THREE.Vector3(ground.x, ground.y + lift, ground.z), null));
        built.beacons.push(makeBeacon(block, ground, isGap ? 0x7fe6ff : isMining ? (e.priority ? 0xff6a48 : 0xffa060) : isNeg ? 0x7fe6ff : 0xffc46b));
      }
    }

    if (built.riverMid) {
      labels.push(makeTag("大沽夹河 · 河段中心线", "is-river", "#7fe6ff",
        new THREE.Vector3(built.riverMid.x, built.riverMid.y + (block.mode === "utm" ? 60 : 16), built.riverMid.z), null));
    }
    return labels;
  }

  function makeBeacon(block, ground, color) {
    var group = new THREE.Group();
    var scale = block.mode === "utm" ? 2.6 : 1;
    var h = 28 * scale;
    var rodGeo = new THREE.CylinderGeometry(0.34 * scale, 0.34 * scale, h, 8, 1, true);
    var rodMat = new THREE.MeshBasicMaterial({
      color: color, transparent: true, opacity: 0.42,
      blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide, toneMapped: false
    });
    var rod = new THREE.Mesh(rodGeo, rodMat);
    rod.position.set(ground.x, ground.y + h / 2, ground.z);
    group.add(rod);

    var dotGeo = new THREE.SphereGeometry(1.45 * scale, 14, 10);
    var dotMat = new THREE.MeshBasicMaterial({
      color: color, transparent: true, opacity: 0.95,
      blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false
    });
    var dot = new THREE.Mesh(dotGeo, dotMat);
    dot.position.set(ground.x, ground.y + h, ground.z);
    group.add(dot);

    var ringGeo = new THREE.TorusGeometry(3.4 * scale, 0.16 * scale, 8, 48);
    var ringMat = new THREE.MeshBasicMaterial({
      color: color, transparent: true, opacity: 0.7,
      blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false
    });
    var ring = new THREE.Mesh(ringGeo, ringMat);
    ring.rotation.x = Math.PI / 2;
    ring.position.set(ground.x, ground.y + h, ground.z);
    group.add(ring);

    var groundRingGeo = new THREE.TorusGeometry(9.2 * scale, 0.14 * scale, 8, 72);
    var groundRingMat = new THREE.MeshBasicMaterial({
      color: color, transparent: true, opacity: 0.42,
      blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false
    });
    var groundRing = new THREE.Mesh(groundRingGeo, groundRingMat);
    groundRing.rotation.x = Math.PI / 2;
    groundRing.position.set(ground.x, ground.y + 0.7, ground.z);
    group.add(groundRing);

    return { group: group, dot: dot, ring: ring, groundRing: groundRing, phase: Math.random() * Math.PI * 2 };
  }

  // ---------------------------------------------------------------- 河道
  function clipSegment(lon0, lat0, lon1, lat1, bbox) {
    var dx = lon1 - lon0;
    var dy = lat1 - lat0;
    var t0 = 0;
    var t1 = 1;
    var p = [-dx, dx, -dy, dy];
    var q = [lon0 - bbox[0], bbox[2] - lon0, lat0 - bbox[1], bbox[3] - lat0];
    for (var i = 0; i < 4; i++) {
      if (Math.abs(p[i]) < 1e-12) {
        if (q[i] < 0) return null;
      } else {
        var r = q[i] / p[i];
        if (p[i] < 0) {
          if (r > t1) return null;
          if (r > t0) t0 = r;
        } else {
          if (r < t0) return null;
          if (r < t1) t1 = r;
        }
      }
    }
    return [t0, t1];
  }

  function clipRiver(coords, bbox) {
    var out = [];
    for (var i = 1; i < coords.length; i++) {
      var a = coords[i - 1];
      var b = coords[i];
      var seg = clipSegment(a[1], a[0], b[1], b[0], bbox);
      if (!seg) continue;
      var p0 = [a[1] + (b[1] - a[1]) * seg[0], a[0] + (b[0] - a[0]) * seg[0]];
      var p1 = [a[1] + (b[1] - a[1]) * seg[1], a[0] + (b[0] - a[0]) * seg[1]];
      if (!out.length || Math.hypot(out[out.length - 1][0] - p0[0], out[out.length - 1][1] - p0[1]) > 1e-9) out.push(p0);
      out.push(p1);
    }
    return out;
  }

  function buildRiver(block, coords, spec) {
    if (!coords || coords.length < 2) return null;
    var clipped = clipRiver(coords, block.bbox);
    if (clipped.length < 2) return null;
    var world = clipped.map(function (pt) { return block.lonlat(pt[0], pt[1]); });
    var group = new THREE.Group();
    var corrPos = [];
    var mid = null;
    var isUtm = block.mode === "utm";
    var wCorr = isUtm ? 120 : 20;
    for (var i = 0; i < world.length; i++) {
      var p = world[i];
      var prev = world[Math.max(0, i - 1)];
      var next = world[Math.min(world.length - 1, i + 1)];
      var tx = next.x - prev.x;
      var tz = next.z - prev.z;
      var tl = Math.hypot(tx, tz) || 1;
      var nx = -tz / tl;
      var nz = tx / tl;
      [0, 1].forEach(function (side) {
        var sgn = side === 0 ? -1 : 1;
        var ox = p.x + nx * wCorr * sgn;
        var oz = p.z + nz * wCorr * sgn;
        var hy = block.heightAt(ox, oz);
        corrPos.push(ox, (hy == null ? 0 : hy) + 0.6, oz);
      });
      if (i === Math.floor(world.length / 2)) mid = p;
    }
    var corrIdx = [];
    for (var j = 0; j < world.length - 1; j++) {
      var a = j * 2;
      var b = a + 1;
      var c = a + 2;
      var d = a + 3;
      corrIdx.push(a, c, b, b, c, d);
    }
    var curvePts = world.map(function (pt) {
      return new THREE.Vector3(pt.x, pt.y + (isUtm ? 1.2 : 0.8), pt.z);
    });
    var curve = new THREE.CatmullRomCurve3(curvePts);
    var tubeGeo = new THREE.TubeGeometry(curve, Math.max(48, world.length * 3),
      isUtm ? 7 : 1.5, 8, false);
    var coreMat = new THREE.MeshBasicMaterial({
      map: getFlowTexture(),
      transparent: true,
      opacity: 0.72,
      color: 0x7fe6ff,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      side: THREE.DoubleSide,
      toneMapped: false
    });
    var core = new THREE.Mesh(tubeGeo, coreMat);
    core.renderOrder = 4;
    group.add(core);

    var corrGeo = new THREE.BufferGeometry();
    corrGeo.setAttribute("position", new THREE.Float32BufferAttribute(corrPos, 3));
    corrGeo.setIndex(corrIdx);
    var corrMat = new THREE.MeshBasicMaterial({
      color: 0x2f8fa8,
      transparent: true,
      opacity: 0.15,
      depthWrite: false,
      side: THREE.DoubleSide,
      toneMapped: false
    });
    var corr = new THREE.Mesh(corrGeo, corrMat);
    corr.renderOrder = 2;
    group.add(corr);

    var gapCenter = null;
    if (spec.event) {
      var ec = spec.event.center_lonlat || spec.event.center;
      if (ec) gapCenter = block.lonlat(ec[0], ec[1]);
    } else if (spec.mode === "river" && mid) {
      gapCenter = mid;
    }
    if (gapCenter) {
      var ringPts = [];
      var c = gapCenter;
      var R = isUtm ? 220 : 20;
      for (var k = 0; k <= 72; k++) {
        var ang = (k / 72) * Math.PI * 2;
        var rx = c.x + Math.cos(ang) * R;
        var rz = c.z + Math.sin(ang) * R;
        var ry = block.heightAt(rx, rz);
        ringPts.push(new THREE.Vector3(rx, (ry == null ? 0 : ry) + 0.9, rz));
      }
      var ringGeo = new THREE.BufferGeometry().setFromPoints(ringPts);
      var ringMat = new THREE.LineDashedMaterial({
        color: 0xffc46b,
        dashSize: isUtm ? 24 : 2.2,
        gapSize: isUtm ? 20 : 1.8,
        transparent: true,
        opacity: 0.9,
        depthWrite: false
      });
      var ring = new THREE.Line(ringGeo, ringMat);
      ring.computeLineDistances();
      group.add(ring);
    }
    return { group: group, core: core, mid: mid };
  }

  // ---------------------------------------------------------------- 场景
  function loadAssets(spec, epoch, onProgress) {
    if (spec.manifestUrl) {
      var manifestP = loadManifest(spec.manifestUrl).catch(function (err) {
        // P07 必须走清单；其他 AOI 清单未就绪时回退旧底模，不阻塞页面
        if (spec.id === "p07_2023b" || !spec.terrain) throw err;
        console.warn("[geo3d] 清单不可用，回退旧版底模：" + (err && err.message));
        return null;
      });
      return manifestP.then(function (manifest) {
        if (!manifest) {
          return loadTerrain(spec.terrain).then(function (terrain) {
            return loadLegacyImagery(spec).then(function (im) {
              return { mode: "legacy", terrain: terrain, imagery: im };
            });
          });
        }
        if (epoch !== state.epoch) throw new Error("aborted");
        if (onProgress) onProgress("正在读取 30 m 真实地形…");
        return loadBuffer(manifest).then(function (buffer) {
          if (epoch !== state.epoch) throw new Error("aborted");
          if (onProgress) onProgress("正在载入 Sentinel-2 双期贴图…");
          return loadUtmImagery(manifest).then(function (im) {
            if (epoch !== state.epoch) throw new Error("aborted");
            return { mode: "utm", manifest: manifest, buffer: buffer, imagery: im };
          });
        });
      });
    }
    return loadTerrain(spec.terrain).then(function (terrain) {
      if (epoch !== state.epoch) throw new Error("aborted");
      if (onProgress) onProgress("正在载入本地影像…");
      return loadLegacyImagery(spec).then(function (im) {
        if (epoch !== state.epoch) throw new Error("aborted");
        return { mode: "legacy", terrain: terrain, imagery: im };
      });
    });
  }

  function buildSceneLocal(spec, assets) {
    var terrain = assets.mode === "utm" ? null : assets.terrain;
    var block = assets.mode === "utm"
      ? makeUtmBlock(assets.manifest, assets.buffer, spec)
      : makeLegacyBlock(terrain, spec);

    var focusIds = {};
    var focusPatches = [];
    if (spec.event && spec.event.focus_patches && spec.patches) {
      spec.event.focus_patches.forEach(function (id) { focusIds[id] = true; });
      focusPatches = spec.patches.filter(function (p) { return focusIds[p.id]; });
    }
    state.focusIds = focusIds;
    state.focusPatches = focusPatches;

    var root = new THREE.Group();
    var built = {
      root: root,
      block: block,
      spec: spec,
      terrain: terrain,
      labels: [],
      beacons: [],
      riverMid: null,
      textures: [],
      source: "",
      dates: {}
    };

    var tm = buildTerrainMesh(block, assets.manifest);
    root.add(tm.mesh);

    var overlayTex = buildOverlayTexture(spec, block, terrain);
    var overlay = buildOverlayMesh(block, tm, overlayTex);
    root.add(overlay);
    built.overlay = overlay;
    built.overlayTexture = overlayTex;

    var walls = buildWalls(block);
    root.add(walls.wall);
    root.add(walls.rim);

    var interval = 10;
    var indexEvery = 5;
    if (spec.id === "p01") { interval = 2; indexEvery = 5; }
    root.add(buildContours(block, interval, indexEvery));
    root.add(buildBase(block));

    built.riverCoords = assets.riverCoords || null;
    if (built.riverCoords) {
      var rv = buildRiver(block, built.riverCoords, spec);
      if (rv) {
        root.add(rv.group);
        built.river = rv.group;
        built.riverMid = rv.mid;
        built.riverCore = rv.core;
      }
    }

    built.labels = buildLabels(block, spec, terrain, built);
    built.beacons.forEach(function (b) { root.add(b.group); });

    // 材质贴图：A=基线期，B=当前选中期
    var scenes = assets.imagery.scenes || [];
    var baseline = null;
    var active = null;
    for (var i = 0; i < scenes.length; i++) {
      if (scenes[i].role === "baseline" && scenes[i].status === "available") baseline = scenes[i];
      if (scenes[i].id === assets.imagery.defaultId) active = scenes[i];
    }
    if (!active) {
      for (var j = 0; j < scenes.length; j++) {
        if (scenes[j].status === "available") { active = scenes[j]; break; }
      }
    }
    if (!baseline) baseline = active;
    var texA = baseline && baseline.texture ? baseline.texture : null;
    var texB = active && active.texture ? active.texture : null;
    tm.uniforms.uMapA.value = texA || PLACEHOLDER;
    tm.uniforms.uMapB.value = texB || texA || PLACEHOLDER;
    tm.uniforms.uHasA.value = texA ? 1 : 0;
    tm.uniforms.uHasB.value = texB ? 1 : 0;
    tm.uniforms.uMix.value = 1;

    built.surfaceU = tm.uniforms;
    built.surfaceMat = tm.mat;
    built.terrainMesh = tm.mesh;
    built.positions = tm.positions;
    built.sceneList = scenes.map(function (s) {
      return { id: s.id, role: s.role, date: s.date, status: s.status, productId: s.productId };
    });
    built.activeScene = active ? active.id : null;
    built.sceneTextures = scenes.map(function (s) { return s.texture; }).filter(Boolean);
    built.source = assets.mode === "utm"
      ? (texA || texB ? "sentinel" : "neutral")
      : (texA || texB ? "sentinel" : "neutral");
    built.dates = {};
    if (assets.mode === "utm") {
      (assets.manifest.imagery.scenes || []).forEach(function (s) {
        if (s.role === "baseline") built.dates.base = s.acquired_date;
        if (s.role === "current") built.dates.now = s.acquired_date;
      });
    } else if (spec.imagery && spec.imagery.dates) {
      built.dates = spec.imagery.dates;
    }
    return built;
  }

  // ---------------------------------------------------------------- 相机
  function fitDistance(block, spec, aspect, el, az) {
    var vFov = state.camera.fov * Math.PI / 180;
    var hFov = 2 * Math.atan(Math.tan(vFov / 2) * aspect);
    var w = block.W;
    var d = block.D;
    az = az == null ? 0.55 : az;
    var screenW = (w * Math.abs(Math.cos(az)) + d * Math.abs(Math.sin(az))) / 2;
    var vertical = block.maxH - block.baseY;
    var screenH = (d * Math.sin(el) + vertical * Math.cos(el)) / 2;
    var dh = screenW / Math.max(0.05, Math.tan(hFov / 2));
    var dv = screenH / Math.max(0.05, Math.tan(vFov / 2));
    var zoom = (spec && spec.event && Number(spec.event.focus_zoom)) || 1;
    return (Math.max(dh, dv) * 1.05 + block.W * 0.02) * zoom;
  }

  function focusOf(block, spec) {
    var p = spec && spec.event && spec.event.focus_point;
    if (p && p.length === 2) {
      var f = block.lonlat(p[0], p[1]);
      return new THREE.Vector3(f.x, f.y + block.maxH * 0.05, f.z);
    }
    return new THREE.Vector3(0, block.centerY, 0);
  }

  function cameraPosFor(el, az, dist, target) {
    return new THREE.Vector3(
      target.x + dist * Math.cos(el) * Math.sin(az),
      target.y + dist * Math.sin(el),
      target.z + dist * Math.cos(el) * Math.cos(az)
    );
  }

  function currentAz() {
    if (!state.camera || !state.controls) return 0.55;
    var t = state.controls.target;
    return Math.atan2(state.camera.position.x - t.x, state.camera.position.z - t.z);
  }

  function beginPreset(toPos, toTarget, dur) {
    if (!state.controls) return;
    state.preset = {
      from: state.camera.position.clone(),
      to: toPos.clone(),
      fromT: state.controls.target.clone(),
      toT: toTarget.clone(),
      start: performance.now(),
      dur: dur || 1.15
    };
    state.controls.enabled = false;
    state.controls.autoRotate = false;
    requestRender(1200);
  }

  function updatePreset(dt) {
    var a = state.preset;
    if (!a) return false;
    a.t = (performance.now() - a.start) / 1000;
    var k = clamp(a.t / a.dur, 0, 1);
    var e = k * k * (3 - 2 * k);
    state.camera.position.lerpVectors(a.from, a.to, e);
    state.controls.target.lerpVectors(a.fromT, a.toT, e);
    state.camera.lookAt(state.controls.target);
    if (k >= 1) {
      state.preset = null;
      state.controls.enabled = true;
      state.controls.autoRotate = state.spin;
      state.controls.update();
      return false;
    }
    return true;
  }

  function setPreset(name) {
    if (!state.block || !state.controls) return;
    var el = name === "top" ? 1.30 : name === "side" ? 0.18 : 0.47;
    var az = name === "top" ? currentAz() : name === "side" ? currentAz() - 0.7 : 0.55;
    var dist = fitDistance(state.block, state.block.spec, cameraAspect(), el, az) * (name === "top" ? 1.02 : 0.98);
    var target = focusOf(state.block, state.block.spec);
    beginPreset(cameraPosFor(el, az, dist, target), target, name === "top" ? 1.25 : 1.1);
  }

  function cameraAspect() {
    return state.camera ? state.camera.aspect : 1.6;
  }

  // ---------------------------------------------------------------- DOM
  function setLoading(text) {
    state.loading = true;
    if (!state.stage) return;
    state.stage.classList.add("is-loading");
    if (chrome.loading) chrome.loading.textContent = text || "正在载入…";
  }

  function clearLoading() {
    state.loading = false;
    if (state.stage) state.stage.classList.remove("is-loading");
  }

  function clearError() {
    if (!state.stage) return;
    var old = state.stage.querySelectorAll(".yw-geo-fallback");
    for (var i = 0; i < old.length; i++) old[i].remove();
    state.stage.classList.remove("is-error");
  }

  function showError(msg) {
    clearLoading();
    if (!state.stage) return;
    state.stage.classList.add("is-error");
    var el = document.createElement("div");
    el.className = "yw-geo-fallback";
    el.textContent = msg;
    state.stage.appendChild(el);
  }

  function ensureChrome(stage) {
    chrome.hud = stage.querySelector("[data-geo-hud]");
    if (!chrome.hud) {
      var hudBox = stage.querySelector(".yw-geo-hud");
      if (hudBox) {
        chrome.hud = document.createElement("span");
        chrome.hud.setAttribute("data-geo-hud", "");
        chrome.hud.textContent = "正在载入…";
        hudBox.appendChild(chrome.hud);
      }
    }
    chrome.sites = stage.querySelector("[data-geo-sites]");
    if (!chrome.sites) {
      chrome.sites = document.createElement("div");
      chrome.sites.className = "yw-geo-sites";
      stage.appendChild(chrome.sites);
    }
    chrome.labels = stage.querySelector("[data-geo-labels]");
    if (!chrome.labels) {
      chrome.labels = document.createElement("div");
      chrome.labels.className = "yw-geo-labels";
      chrome.labels.setAttribute("data-geo-labels", "");
      stage.appendChild(chrome.labels);
    }
    chrome.imagery = stage.querySelector("[data-geo-imagery]");
    if (!chrome.imagery) {
      chrome.imagery = document.createElement("div");
      chrome.imagery.className = "yw-geo-imagery";
      chrome.imagery.setAttribute("data-geo-imagery", "");
      stage.appendChild(chrome.imagery);
    }
    chrome.tip = stage.querySelector("[data-geo-tip]");
    if (!chrome.tip) {
      chrome.tip = document.createElement("div");
      chrome.tip.className = "yw-geo-tip";
      chrome.tip.setAttribute("data-geo-tip", "");
      stage.appendChild(chrome.tip);
    }
    chrome.card = stage.querySelector("[data-geo-card]");
    if (!chrome.card) {
      chrome.card = document.createElement("div");
      chrome.card.className = "yw-geo-card";
      chrome.card.setAttribute("data-geo-card", "");
      stage.appendChild(chrome.card);
    }
    chrome.compass = stage.querySelector("[data-geo-compass]");
    if (!chrome.compass) {
      chrome.compass = document.createElement("div");
      chrome.compass.className = "yw-geo-compass";
      chrome.compass.setAttribute("data-geo-compass", "");
      chrome.compass.innerHTML = '<div class="yw-geo-compass-dial"><span class="yw-geo-compass-n">N</span><span class="yw-geo-compass-e">E</span><span class="yw-geo-compass-s">S</span><span class="yw-geo-compass-w">W</span><i class="yw-geo-compass-needle"></i></div>';
      stage.appendChild(chrome.compass);
    }
    chrome.compassDial = chrome.compass.querySelector(".yw-geo-compass-dial");
    var oldNorth = stage.querySelector(".yw-geo-north");
    if (oldNorth) oldNorth.style.display = "none";
    chrome.loading = stage.querySelector(".yw-geo-loading");
    chrome.hint = stage.querySelector(".yw-geo-hint");
    chrome.legend = document.querySelector("[data-geo-legend]");
    if (!chrome.legend) {
      var blockEl = stage.closest(".yw-geo");
      chrome.legend = blockEl ? blockEl.querySelector(".yw-geo-legend") : null;
    }
    ensureTools(stage);
    ensureProfile(stage);
    ensureSwipeBar(stage);
  }

  function ensureTools(stage) {
    chrome.tools = stage.querySelector("[data-geo-tools]");
    if (!chrome.tools) {
      chrome.tools = document.createElement("div");
      chrome.tools.className = "yw-geo-tools";
      chrome.tools.setAttribute("data-geo-tools", "");
      stage.appendChild(chrome.tools);
    }
    chrome.tools.innerHTML =
      '<button type="button" class="yw-geo-btn is-on" data-geo-tool="patches">图斑</button>' +
      '<button type="button" class="yw-geo-btn" data-geo-tool="swipe">卷帘</button>' +
      '<button type="button" class="yw-geo-btn" data-geo-tool="profile">剖面</button>' +
      '<button type="button" class="yw-geo-btn" data-geo-tool="exag">1×</button>' +
      '<button type="button" class="yw-geo-btn" data-geo-tool="source">来源</button>';
    var btns = chrome.tools.querySelectorAll("[data-geo-tool]");
    for (var i = 0; i < btns.length; i++) {
      btns[i].addEventListener("click", function () {
        var tool = this.getAttribute("data-geo-tool");
        if (tool === "patches") {
          setPatchesVisible(!state.patchesVisible);
        } else if (tool === "swipe") {
          setSwipe(state.swipe == null ? 0.5 : null);
        } else if (tool === "profile") {
          setProfileMode(!state.profileMode);
        } else if (tool === "exag") {
          setExag(state.exag > 1.05 ? 1.0 : 1.8);
        } else if (tool === "source") {
          if (state.stage) state.stage.classList.toggle("yw-card-open");
        }
      });
    }
    chrome.toolsButtons = {
      patches: chrome.tools.querySelector('[data-geo-tool="patches"]'),
      swipe: chrome.tools.querySelector('[data-geo-tool="swipe"]'),
      profile: chrome.tools.querySelector('[data-geo-tool="profile"]'),
      exag: chrome.tools.querySelector('[data-geo-tool="exag"]'),
      source: chrome.tools.querySelector('[data-geo-tool="source"]')
    };
  }

  function ensureProfile(stage) {
    chrome.profile = stage.querySelector("[data-geo-profile]");
    if (!chrome.profile) {
      chrome.profile = document.createElement("div");
      chrome.profile.className = "yw-geo-profile";
      chrome.profile.setAttribute("data-geo-profile", "");
      chrome.profile.innerHTML = '<div class="yw-geo-profile-h"><b>A–B 地表高程剖面</b>' +
        '<span data-geo-profile-meta>依次点击地形上 A、B 两点</span>' +
        '<button type="button" data-geo-profile-close aria-label="关闭剖面">×</button></div>' +
        '<canvas></canvas>';
      stage.appendChild(chrome.profile);
      chrome.profile.querySelector("[data-geo-profile-close]").addEventListener("click", function () {
        setProfileMode(false);
      });
    }
    chrome.profileCanvas = chrome.profile.querySelector("canvas");
  }

  function ensureSwipeBar(stage) {
    chrome.swipebar = stage.querySelector("[data-geo-swipebar]");
    if (!chrome.swipebar) {
      chrome.swipebar = document.createElement("div");
      chrome.swipebar.className = "yw-geo-swipebar";
      chrome.swipebar.setAttribute("data-geo-swipebar", "");
      chrome.swipebar.innerHTML = '<i></i><em>A</em><em>B</em>';
      stage.appendChild(chrome.swipebar);
    }
  }

  function renderChips() {
    if (!chrome.sites) return;
    chrome.sites.innerHTML = "";
    state.specs.forEach(function (s) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "yw-geo-site" + (s.key === state.activeKey ? " is-on" : "");
      b.textContent = s.label;
      b.title = s.title || s.label;
      b.addEventListener("click", function () { switchRegion(s.key); });
      chrome.sites.appendChild(b);
    });
  }

  function sceneLabel(s) {
    if (s.date) return String(s.date).slice(5);
    return s.role === "baseline" ? "早期" : s.role === "intermediate" ? "复核" : "最新";
  }

  function renderImagery(spec) {
    if (!chrome.imagery) return;
    chrome.imagery.innerHTML = "";
    var list = state.sceneList || [];
    if (!list.length) {
      var span = document.createElement("span");
      span.className = "yw-geo-src";
      span.textContent = "无定时相光学底图 · 中性地形";
      chrome.imagery.appendChild(span);
      return;
    }
    list.forEach(function (s) {
      var b = document.createElement("button");
      b.type = "button";
      var failed = s.status !== "available";
      b.className = "yw-geo-imgbtn" + (state.activeScene === s.id ? " is-on" : "") + (failed ? " is-off" : "");
      b.disabled = failed;
      b.textContent = sceneLabel(s) + (failed ? " · 缺测" : "");
      b.title = failed ? "该期影像缺失或加载失败，不复制其他期影像" :
        (s.date || s.id) + (s.productId ? " · " + s.productId : "");
      b.addEventListener("click", function () { setScene(s.id); });
      chrome.imagery.appendChild(b);
    });
    var brief = spec && spec.brief;
    if (brief && brief.version) {
      var tag = document.createElement("span");
      tag.className = "yw-geo-src";
      tag.textContent = brief.version;
      chrome.imagery.appendChild(tag);
    }
  }

  function updateToolState() {
    if (!chrome.toolsButtons) return;
    chrome.toolsButtons.patches.classList.toggle("is-on", state.patchesVisible);
    chrome.toolsButtons.swipe.classList.toggle("is-on", state.swipe != null);
    chrome.toolsButtons.profile.classList.toggle("is-on", state.profileMode);
    chrome.toolsButtons.exag.textContent = state.exag > 1.05 ? "1.8×" : "1×";
    if (chrome.swipebar) chrome.swipebar.style.display = state.swipe != null ? "" : "none";
    if (chrome.swipebar && state.swipe != null) {
      chrome.swipebar.style.left = (state.swipe * 100).toFixed(2) + "%";
    }
  }

  function legendItems(spec) {
    var out = [];
    if (spec.event && spec.event.sandbox) {
      var sc = 0, sm = 0, sp = 0;
      (spec.patches || []).forEach(function (p) {
        if (p.kind === "mining") { sm += 1; if (p.priority) sp += 1; }
        else sc += 1;
      });
      out.push('<span><i style="background:#ff6a3c"></i>采动候选 ' + sm + (sp ? "（优先 " + sp + "）" : "") + "</span>");
      out.push('<span><i style="background:#ffb020"></i>变化图斑 ' + sc + '（农田/待复核）</span>');
      out.push('<span><i style="background:#eafcff"></i>采石场作业面</span>');
      return out.join("");
    }
    if (spec.mode === "site" || spec.id === "p07_2023b") {
      var n = (spec.patches || []).length;
      out.push('<span><i style="background:#ffb020"></i>变化图斑' + (n ? "（" + n + "）" : "") + "</span>");
      out.push('<span><i style="background:#eafcff"></i>采石场作业面</span>');
    } else if (spec.mode === "gap") {
      out.push('<span><i style="background:#5ad9ee"></i>监测空白</span>');
    } else if (spec.mode === "river" || spec.id === "dagujia") {
      out.push('<span><i style="background:#7fe6ff"></i>河道中心线</span>');
      out.push('<span><i style="background:#ffc46b"></i>观测缺口</span>');
    } else if (spec.event) {
      out.push('<span><i style="background:#ffc46b"></i>事件图斑</span>');
      var fl = spec.event.focus_patches || [];
      if (fl.length) out.push('<span><i style="background:#8ff6ff"></i>关联图斑</span>');
    }
    return out.join("");
  }

  function hudText(spec) {
    if (spec.event) {
      if (spec.event.sandbox) {
        var hm = 0, hc = 0;
        (spec.patches || []).forEach(function (p) { if (p.kind === "mining") hm += 1; else hc += 1; });
        return "P07 动态沙盘 · 采动候选 " + hm + " · 变化图斑 " + hc;
      }
      if (spec.event.domain === "river") return "大沽夹河 · 观测缺口";
      var area = spec.event.area_ha != null ? fmt(spec.event.area_ha) + " ha" : "局部";
      return spec.event.id + " · " + area;
    }
    if (spec.key === "site:p01") return "P01 样区 · 0 图斑 · 监测空白";
    if (spec.key === "site:p07_2023b") {
      var n = (spec.patches || []).length;
      return "P07 样区 · " + (n || "—") + " 图斑";
    }
    if (spec.key === "dagujia") return "大沽夹河 · 河谷";
    return spec.label;
  }

  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  function cardHtml(spec) {
    var b = state.block;
    var bbox = (b && b.bbox) || spec.siteBbox || P07_BBOX;
    var elev = b ? Math.round(b.elevMin) + "–" + Math.round(b.elevMax) + " m" : "—";
    var kind, area = "";
    if (spec.event && spec.event.sandbox) {
      if (spec.event.kind === "mining") {
        kind = spec.event.priority ? "采动候选 · 优先复核" : "采动候选";
      } else if (spec.event.kind === "change") {
        kind = "变化图斑 · 农田清表/裸化";
      } else {
        kind = "动态沙盘 · 识别结果";
        var mc = 0, pc = 0, cc = 0;
        (spec.patches || []).forEach(function (p) {
          if (p.kind === "mining") { mc += 1; if (p.priority) pc += 1; } else { cc += 1; }
        });
        area = " · 采动 " + mc + "（优先 " + pc + "） · 变化 " + cc;
      }
      if (spec.event.area_ha != null) area = " · " + fmt(spec.event.area_ha) + " ha";
    } else if (spec.mode === "site" || spec.id === "p07_2023b") {
      kind = "跨时相对比";
      area = " · " + (spec.patches || []).length + " 图斑";
    } else if (spec.event) {
      kind = spec.event.activity_status || spec.event.title || "监测事件";
      if (spec.event.area_ha != null) area = " · " + fmt(spec.event.area_ha) + " ha";
    } else if (spec.mode === "gap") {
      kind = "监测空白";
    } else if (spec.mode === "river") {
      kind = "河谷 · 观测缺口";
    } else {
      kind = "样区";
    }
    var src;
    if (state.source === "sentinel") src = "Sentinel-2 L2A 双期";
    else if (state.source === "neutral") src = "中性地形（无光学底图）";
    else src = "本地影像";
    if (spec.event && spec.event.sandbox) src = "Sentinel-2 L2A · SCL 掩膜";
    var exag = state.exag.toFixed(1);
    var brief = spec.brief || {};
    var demLine = b && b.mode === "utm"
      ? "30 m · " + b.gw + "×" + b.gh
      : (b ? b.gw + "×" + b.gh : "—");
    return '<div class="yw-geo-card-h"><b>' + esc(spec.label) + '</b><em>' + esc(kind) + area + '</em></div>' +
      '<div class="yw-geo-card-r"><span>经度</span><b>' + bbox[0].toFixed(3) + '–' + bbox[2].toFixed(3) + '°E</b></div>' +
      '<div class="yw-geo-card-r"><span>纬度</span><b>' + bbox[1].toFixed(3) + '–' + bbox[3].toFixed(3) + '°N</b></div>' +
      '<div class="yw-geo-card-r"><span>高程</span><b>' + elev + ' · EGM2008</b></div>' +
      '<div class="yw-geo-card-r"><span>地形</span><b>' + demLine + '</b></div>' +
      '<div class="yw-geo-card-r"><span>影像</span><b>' + src + '</b></div>' +
      '<div class="yw-geo-card-r"><span>垂向</span><b>×' + exag + (brief.version ? " · " + esc(brief.version) : "") + '</b></div>';
  }

  function updateCompass() {
    if (!chrome.compassDial || !state.camera) return;
    var t = state.controls ? state.controls.target : new THREE.Vector3(0, 0, 0);
    var az = Math.atan2(state.camera.position.x - t.x, state.camera.position.z - t.z);
    chrome.compassDial.style.transform = "rotate(" + az.toFixed(3) + "rad)";
  }

  function applyChrome(spec) {
    if (chrome.hud) chrome.hud.textContent = hudText(spec);
    if (chrome.hint) {
      chrome.hint.textContent = "拖拽旋转 · 滚轮缩放 · 垂向 ×" + state.exag.toFixed(1) + " · 读数按 30 m 源栅格";
    }
    if (chrome.card) chrome.card.innerHTML = cardHtml(spec);
    renderChips();
    if (chrome.sites) chrome.sites.style.display = spec.hideSites ? "none" : "";
    renderImagery(spec);
    if (chrome.legend) chrome.legend.innerHTML = legendItems(spec);
    updateToolState();
    updateCompass();
  }

  // ---------------------------------------------------------------- 渲染/标签更新
  function updateLabels() {
    if (!state.stage || !state.camera) return;
    var w = state.stage.clientWidth;
    var h = state.stage.clientHeight;
    for (var i = 0; i < state.labels.length; i++) {
      var item = state.labels[i];
      var el = item.el;
      if (item.normal) {
        var dir = item.anchor.clone().sub(state.camera.position);
        if (dir.dot(item.normal) >= 0) {
          el.classList.remove("is-on");
          continue;
        }
      }
      var p = item.anchor.clone().project(state.camera);
      if (p.z > 1) {
        el.classList.remove("is-on");
        continue;
      }
      var x = (p.x * 0.5 + 0.5) * w;
      var y = (-p.y * 0.5 + 0.5) * h;
      if (x < -30 || x > w + 30 || y < 14 || y > h - 12) {
        el.classList.remove("is-on");
        continue;
      }
      x = clamp(x, 42, w - 42);
      y = clamp(y, 78, h - 34);
      el.style.transform = "translate3d(" + x.toFixed(1) + "px," + y.toFixed(1) + "px,0) translate(-50%,-100%)";
      el.classList.add("is-on");
    }
  }

  function updateBeacons(t) {
    for (var i = 0; i < state.beacons.length; i++) {
      var b = state.beacons[i];
      var pulse = 0.5 + 0.5 * Math.sin(t * 2.3 + b.phase);
      b.dot.scale.setScalar(0.82 + pulse * 0.55);
      b.ring.scale.setScalar(0.9 + pulse * 0.5);
      b.ring.material.opacity = 0.3 + pulse * 0.45;
      if (b.groundRing) {
        b.groundRing.scale.setScalar(0.92 + pulse * 0.16);
        b.groundRing.material.opacity = 0.22 + pulse * 0.34;
      }
    }
  }

  // ---------------------------------------------------------------- 按需渲染
  function requestRender(ms) {
    if (!state.renderer) return;
    state.dirty = true;
    state.renderUntil = Math.max(state.renderUntil, performance.now() + (ms || 250));
    if (!state.raf) state.raf = requestAnimationFrame(tick);
  }

  function tick() {
    state.raf = 0;
    if (!state.renderer || !state.scene || !state.camera) return;
    var dt = Math.min(0.05, state.clock.getDelta());
    var t = performance.now() / 1000;
    var busy = false;

    if (state.controls) {
      if (state.preset) {
        busy = updatePreset(dt) || busy;
      } else {
        if (state.controls.update()) busy = true;
      }
    }

    if (state.mixAnim && state.surfaceU) {
      var a = state.mixAnim;
      a.t += dt;
      var kk = clamp(a.t / a.dur, 0, 1);
      var e = kk * kk * (3 - 2 * kk);
      state.mixValue = a.from + (a.to - a.from) * e;
      state.surfaceU.uMix.value = state.mixValue;
      busy = true;
      if (kk >= 1) {
        state.mixAnim = null;
        state.surfaceU.uMix.value = state.mixTarget;
      }
    }

    var activeWindow = state.spin || state.dragging ||
      performance.now() < state.renderUntil;
    if (activeWindow && state.visible) {
      if (state.riverCore && state.riverCore.material.map) {
        state.riverCore.material.map.offset.x = (t * 0.035) % 1;
      }
      if (state.beacons.length) updateBeacons(t);
    }

    state.renderer.render(state.scene, state.camera);
    updateLabels();
    updateCompass();
    state.frame++;

    var keep = busy || activeWindow || (state.profileData && state.profileMode && activeWindow);
    if (keep) {
      state.raf = requestAnimationFrame(tick);
    }
  }

  // ---------------------------------------------------------------- 交互
  function bindControls(stage) {
    var canvas = state.canvas;
    if (!canvas) return;

    function ndc(e) {
      var rect = stage.getBoundingClientRect();
      return {
        x: ((e.clientX - rect.left) / Math.max(1, rect.width)) * 2 - 1,
        y: -((e.clientY - rect.top) / Math.max(1, rect.height)) * 2 + 1,
        px: e.clientX - rect.left,
        py: e.clientY - rect.top
      };
    }

    function hideTip() {
      if (chrome.tip) chrome.tip.classList.remove("is-on");
    }

    canvas.addEventListener("pointermove", function (e) {
      if (!chrome.tip || !state.terrainMesh) return;
      var p = ndc(e);
      state.pointer = { x: p.x, y: p.y, px: p.px, py: p.py };
      if (state.hoverPending) return;
      state.hoverPending = true;
      requestAnimationFrame(function () {
        state.hoverPending = false;
        if (!state.pointer) return;
        hoverAt(state.pointer);
      });
    });

    canvas.addEventListener("pointerleave", function () {
      state.pointer = null;
      hideTip();
    });

    canvas.addEventListener("click", function (e) {
      if (!state.profileMode) return;
      var p = ndc(e);
      var ray = new THREE.Raycaster();
      ray.setFromCamera(new THREE.Vector2(p.x, p.y), state.camera);
      var hit = ray.intersectObject(state.terrainMesh, false)[0];
      if (!hit) return;
      var utm = localToUTM(hit.point.x, hit.point.z);
      if (!utm) return;
      addProfilePoint(utm);
      e.preventDefault();
      e.stopPropagation();
    });

    canvas.addEventListener("dblclick", function () {
      if (state.profileMode) return;
      setPreset("oblique");
    });

    // 卷帘滑块：拖动分隔线实时更新
    if (chrome.swipebar) {
      var swipeDrag = false;
      chrome.swipebar.addEventListener("pointerdown", function (e) {
        if (state.swipe == null) return;
        swipeDrag = true;
        chrome.swipebar.setPointerCapture(e.pointerId);
        e.preventDefault();
      });
      chrome.swipebar.addEventListener("pointermove", function (e) {
        if (!swipeDrag) return;
        var rect = stage.getBoundingClientRect();
        setSwipe((e.clientX - rect.left) / Math.max(1, rect.width));
      });
      var endSwipe = function () { swipeDrag = false; };
      chrome.swipebar.addEventListener("pointerup", endSwipe);
      chrome.swipebar.addEventListener("pointercancel", endSwipe);
    }
  }

  function localToUTM(x, z) {
    var b = state.block;
    if (!b) return null;
    if (b.mode === "utm") return [x + b.origin[0], b.origin[1] - z];
    // 旧底模：从局部坐标反算经纬度
    var lon = b.bbox[0] + (x + b.W / 2) / b.W * (b.bbox[2] - b.bbox[0]);
    var lat = b.bbox[3] - (z + b.D / 2) / b.D * (b.bbox[3] - b.bbox[1]);
    return [lon, lat];
  }

  function utmToLocal(utm) {
    var b = state.block;
    if (!b) return null;
    if (b.mode === "utm") return [utm[0] - b.origin[0], b.origin[1] - utm[1]];
    var en = utm51Forward(utm[0], utm[1]);
    var x = en[0] - b.origin[0];
    var z = b.origin[1] - en[1];
    return [x, z];
  }

  function hoverAt(p) {
    if (!state.terrainMesh || !chrome.tip) return;
    var ray = new THREE.Raycaster();
    ray.setFromCamera(new THREE.Vector2(p.x, p.y), state.camera);
    var hit = ray.intersectObject(state.terrainMesh, false)[0];
    if (!hit) {
      chrome.tip.classList.remove("is-on");
      return;
    }
    var block = state.block;
    var spec = block.spec;
    var label = null;
    var elev = null;
    var norm = null;
    if (block.mode === "utm") {
      var utm = localToUTM(hit.point.x, hit.point.z);
      elev = block.sampleUTM(utm[0], utm[1]);
      norm = block.normOfUTM(utm[0], utm[1]);
    } else {
      var u0 = (hit.point.x + block.W / 2) / block.W;
      var v0 = (hit.point.z + block.D / 2) / block.D;
      norm = [u0, v0];
      elev = block.elevMin + hit.point.y / block.hs;
    }
    var patch = null;
    if (spec.mode === "event" || spec.mode === "gap") {
      if (spec.event && state.focusPatches.length) {
        for (var i = 0; i < state.focusPatches.length; i++) {
          var fp = state.focusPatches[i];
          if (fp.rings && pointInRings(norm[0], norm[1], fp.rings)) { patch = fp; break; }
        }
      }
    } else if (spec.patches && spec.patches.length) {
      for (var j = 0; j < spec.patches.length; j++) {
        var pp = spec.patches[j];
        if (pp.rings && pointInRings(norm[0], norm[1], pp.rings)) { patch = pp; break; }
      }
    }
    var parts = [];
    if (elev != null) parts.push("高程 " + elev.toFixed(1) + " m");
    if (patch) parts.push(patch.id + " · " + fmt(patch.area_ha_utm || patch.area_ha) + " ha");
    if (block.mode === "utm" && norm) {
      parts.push("UTM " + Math.round(localToUTM(hit.point.x, hit.point.z)[0]) + "," +
        Math.round(localToUTM(hit.point.x, hit.point.z)[1]));
    }
    if (!parts.length) {
      chrome.tip.classList.remove("is-on");
      return;
    }
    chrome.tip.textContent = parts.join(" · ");
    chrome.tip.classList.add("is-on");
    var w = state.stage.clientWidth;
    chrome.tip.style.left = clamp(p.px + 12, 6, Math.max(6, w - 230)) + "px";
    chrome.tip.style.top = clamp(p.py - 10, 30, state.stage.clientHeight - 30) + "px";
  }

  function resize() {
    if (!state.renderer || !state.stage || !state.camera) return;
    var w = state.stage.clientWidth;
    var h = state.stage.clientHeight;
    if (!w || !h) return;
    state.renderer.setSize(w, h, false);
    state.camera.aspect = w / h;
    state.camera.updateProjectionMatrix();
    if (state.stage) state.stage.classList.toggle("is-compact", w < 420);
    if (state.surfaceU) {
      var pr = state.renderer.getPixelRatio();
      state.surfaceU.uResolution.value.set(Math.max(1, Math.round(w * pr)),
        Math.max(1, Math.round(h * pr)));
    }
    if (state.block) {
      state.fit = fitDistance(state.block, state.block.spec, state.camera.aspect, 0.47, 0.55);
    }
    if (state.controls) state.controls.update();
    requestRender(120);
  }

  // ---------------------------------------------------------------- 规格列表
  function buildSpecList() {
    var list = [];
    if (state.event) list.push({ key: "event", label: "本事件", title: state.event.id || "当前事件" });
    var p07 = siteSpec(getSite("p07_2023b"));
    var p01 = siteSpec(getSite("p01"));
    if (p07) list.push({ key: p07.key, label: "P07", title: p07.label });
    else list.push({ key: "site:p07_2023b", label: "P07", title: "P07 样区" });
    if (p01) list.push({ key: p01.key, label: "P01", title: p01.label + " · 监测空白" });
    else list.push({ key: "site:p01", label: "P01", title: "P01 样区" });
    if (!state.event || state.event.domain !== "river") {
      list.push({ key: "dagujia", label: "大沽夹河", title: "大沽夹河监测段 · 河段中心线" });
    }
    state.specs = list;
  }

  function specForKey(key) {
    if (key === "event") return eventSpec(state.event);
    if (key === "dagujia") return riverSpec();
    if (key === "site:p07_2023b") return siteSpec(getSite("p07_2023b"));
    if (key === "site:p01") return siteSpec(getSite("p01"));
    return null;
  }

  // ---------------------------------------------------------------- 切换地区
  function switchRegion(key, initial) {
    if (!state.renderer) return Promise.resolve();
    if (!initial && key === state.activeKey && state.ready) return Promise.resolve();
    var spec = specForKey(key);
    if (!spec) {
      showError("该地区暂无可用的三维底模");
      return Promise.resolve();
    }
    var epoch = ++state.epoch;
    clearError();
    setLoading(initial ? "正在载入真实地形…" : "正在切换地区…");
    return loadAssets(spec, epoch, function (text) {
      if (epoch === state.epoch) setLoading(text);
    }).then(function (assets) {
      if (epoch !== state.epoch) return;
      var riverP = (spec.mode === "river" || spec.key === "dagujia" ||
        (spec.event && spec.event.domain === "river")) ? loadRiverCenterline() : Promise.resolve(null);
      return riverP.then(function (riverCoords) {
        if (epoch !== state.epoch) return;
        assets.riverCoords = riverCoords;
        state.assets = assets;
        state.exag = Number(spec.exag) || 1.0;
        var built = buildSceneLocal(spec, assets);
        swapScene(built, initial);
      });
    }).catch(function (err) {
      if (epoch !== state.epoch) return;
      if (err && err.message === "aborted") return;
      console.warn("[geo3d] 场景构建失败", err);
      showError("三维底模加载失败：" + ((err && err.message) || "未知错误"));
    });
  }

  function swapScene(built, initial) {
    if (state.root) {
      state.scene.remove(state.root);
      disposeObject(state.root);
    }
    state.sceneTextures.forEach(function (t) { if (t && t.dispose) t.dispose(); });
    if (state.overlayTexture && state.overlayTexture.dispose) state.overlayTexture.dispose();
    state.sceneTextures = [];
    if (chrome.labels) chrome.labels.innerHTML = "";
    built.labels.forEach(function (l) { if (chrome.labels) chrome.labels.appendChild(l.el); });

    state.root = built.root;
    state.block = built.block;
    state.surfaceU = built.surfaceU;
    state.surfaceMat = built.surfaceMat;
    state.terrainMesh = built.terrainMesh;
    state.overlayGroup = built.overlay;
    state.overlayTexture = built.overlayTexture;
    state.labels = built.labels;
    state.beacons = built.beacons;
    state.patches = built.spec.patches || [];
    state.river = built.river || null;
    state.riverCore = built.riverCore || null;
    state.riverCoords = built.riverCoords || null;
    state.sceneList = built.sceneList || [];
    state.activeScene = built.activeScene || null;
    state.sceneTextures = built.sceneTextures || [];
    state.scene.add(built.root);
    state.activeKey = built.spec.key;
    state.ready = true;
    state.frame = 0;
    state.profilePoints = [];
    state.profileData = null;
    clearProfileGraphic();

    if (state.stage) {
      var vw = state.stage.clientWidth;
      var vh = state.stage.clientHeight;
      if (vw && vh) {
        state.renderer.setSize(vw, vh, false);
        state.camera.aspect = vw / vh;
        state.camera.updateProjectionMatrix();
        state.stage.classList.toggle("is-compact", vw < 420);
        if (state.surfaceU) {
          var pr2 = state.renderer.getPixelRatio();
          state.surfaceU.uResolution.value.set(Math.max(1, Math.round(vw * pr2)),
            Math.max(1, Math.round(vh * pr2)));
        }
      }
    }
    var aspect = cameraAspect();
    state.fit = fitDistance(built.block, built.spec, aspect, 0.47, 0.55);
    var target = focusOf(built.block, built.spec);
    if (state.controls) {
      state.controls.target.copy(target);
      state.camera.position.copy(cameraPosFor(0.36, 0.42, state.fit * 1.1, target));
      state.controls.update();
      beginPreset(cameraPosFor(0.47, 0.55, state.fit, target), target, initial ? 1.35 : 1.05);
    } else {
      state.camera.position.copy(cameraPosFor(0.47, 0.55, state.fit, target));
      state.camera.lookAt(target);
    }

    state.source = built.source || "";
    state.dates = built.dates || {};
    state.imgMode = "after";
    state.mixValue = 1;
    state.mixTarget = 1;
    state.mixAnim = null;
    if (state.surfaceU) {
      state.surfaceU.uMix.value = 1;
      state.surfaceU.uSwipe.value = state.swipe == null ? -1 : state.swipe;
    }

    clearLoading();
    applyChrome(built.spec);
    if (state.stage) state.stage.classList.add("is-ready");
    if (state.controls) state.controls.update();
    requestRender(1500);
  }

  function disposeObject(root) {
    root.traverse(function (o) {
      if (o.geometry) o.geometry.dispose();
      if (o.material) {
        var mats = Array.isArray(o.material) ? o.material : [o.material];
        mats.forEach(function (m) {
          if (m && m.dispose) m.dispose();
        });
      }
    });
  }

  // ---------------------------------------------------------------- 图层/量测控制
  function setScene(id) {
    if (!state.block || !state.assets) return false;
    var scenes = state.assets.imagery.scenes || [];
    var target = null;
    for (var i = 0; i < scenes.length; i++) {
      if (scenes[i].id === id && scenes[i].status === "available") { target = scenes[i]; break; }
    }
    if (!target) return false;
    var baseline = null;
    for (var j = 0; j < scenes.length; j++) {
      if (scenes[j].role === "baseline" && scenes[j].status === "available") { baseline = scenes[j]; break; }
    }
    var texA = baseline && baseline.texture ? baseline.texture : null;
    state.surfaceU.uMapA.value = texA || target.texture || PLACEHOLDER;
    state.surfaceU.uHasA.value = (texA || target.texture) ? 1 : 0;
    state.surfaceU.uMapB.value = target.texture || PLACEHOLDER;
    state.surfaceU.uHasB.value = target.texture ? 1 : 0;
    state.activeScene = id;
    state.mixValue = 1;
    state.mixTarget = 1;
    state.surfaceU.uMix.value = 1;
    renderImagery(state.block.spec);
    requestRender(400);
    return true;
  }

  function getScenes() {
    return (state.sceneList || []).map(function (s) {
      return { id: s.id, role: s.role, date: s.date, status: s.status, productId: s.productId };
    });
  }

  function setSwipe(value) {
    if (value == null) {
      state.swipe = null;
    } else {
      state.swipe = clamp(Number(value), 0, 1);
      // 卷帘必须同时具备基线期与当前期
      var scenes = state.assets ? state.assets.imagery.scenes || [] : [];
      var hasBaseline = scenes.some(function (s) { return s.role === "baseline" && s.status === "available"; });
      var hasCurrent = scenes.some(function (s) { return s.role === "current" && s.status === "available"; });
      if (!hasBaseline || !hasCurrent || (state.assets.imagery.comparisonReady === false && state.assets.mode === "utm")) {
        state.swipe = null;
        if (chrome.tip) {
          chrome.tip.textContent = "双期共同有效率不足或缺测，卷帘已禁用";
          chrome.tip.classList.add("is-on");
          chrome.tip.style.left = "50%";
          chrome.tip.style.top = "68px";
          setTimeout(function () { chrome.tip.classList.remove("is-on"); }, 2400);
        }
      }
    }
    if (state.surfaceU) state.surfaceU.uSwipe.value = state.swipe == null ? -1 : state.swipe;
    updateToolState();
    requestRender(400);
    return state.swipe;
  }

  function setPatchesVisible(on) {
    state.patchesVisible = !!on;
    if (state.overlayGroup) state.overlayGroup.visible = state.patchesVisible;
    updateToolState();
    requestRender(300);
    return state.patchesVisible;
  }

  function setProfileMode(on) {
    state.profileMode = !!on;
    if (chrome.profile) chrome.profile.classList.toggle("is-on", state.profileMode);
    if (state.profileMode) {
      state.profilePoints = [];
      clearProfileGraphic();
      drawProfilePanel();
    }
    updateToolState();
    requestRender(300);
    return state.profileMode;
  }

  function addProfilePoint(utm) {
    if (state.profilePoints.length >= 2) state.profilePoints = [];
    state.profilePoints.push(utm);
    if (state.profilePoints.length === 2) {
      computeProfile(state.profilePoints[0], state.profilePoints[1]);
    } else {
      drawProfilePanel();
    }
  }

  function clearProfile() {
    state.profilePoints = [];
    state.profileData = null;
    clearProfileGraphic();
    drawProfilePanel();
    requestRender(200);
  }

  function clearProfileGraphic() {
    if (state.profileGroup && state.root) {
      state.root.remove(state.profileGroup);
      disposeObject(state.profileGroup);
    }
    state.profileGroup = null;
  }

  function computeProfile(a, b) {
    var block = state.block;
    if (!block) return null;
    var length = Math.hypot(b[0] - a[0], b[1] - a[1]);
    if (length <= 0) return null;
    var step = block.mode === "utm" ? 15 : Math.max(1, length / 240);
    var count = Math.floor(length / step) + 1;
    if (count > 2000) { step = length / 1999; count = 2000; }
    var points = [];
    for (var i = 0; i < count; i++) {
      var t = count === 1 ? 0 : i / (count - 1);
      var e = a[0] + (b[0] - a[0]) * t;
      var n = a[1] + (b[1] - a[1]) * t;
      var elev = block.mode === "utm" ? block.sampleUTM(e, n) : null;
      points.push({
        dist_m: Math.round(t * length * 10) / 10,
        utm_e: Math.round(e * 100) / 100,
        utm_n: Math.round(n * 100) / 100,
        elev_m: elev == null ? null : Math.round(elev * 100) / 100,
        valid: elev != null
      });
    }
    var valid = points.filter(function (p) { return p.valid; });
    var elevMin = valid.length ? Math.min.apply(null, valid.map(function (p) { return p.elev_m; })) : null;
    var elevMax = valid.length ? Math.max.apply(null, valid.map(function (p) { return p.elev_m; })) : null;
    state.profileData = {
      a: a,
      b: b,
      length_m: Math.round(length * 10) / 10,
      step_m: Math.round(step * 10) / 10,
      points: points,
      elev_min_m: elevMin,
      elev_max_m: elevMax,
      relief_m: elevMin == null ? null : Math.round((elevMax - elevMin) * 10) / 10
    };
    drawProfileGraphic();
    drawProfilePanel();
    try {
      window.dispatchEvent(new CustomEvent("ytgeo:profile", { detail: state.profileData }));
    } catch (e) { /* 老浏览器 */ }
    requestRender(400);
    return state.profileData;
  }

  function drawProfileGraphic() {
    clearProfileGraphic();
    if (!state.root || !state.block) return;
    var data = state.profileData;
    if (!data) return;
    var block = state.block;
    var group = new THREE.Group();
    var pos = [];
    var lifted = [];
    for (var i = 0; i < data.points.length; i++) {
      var p = data.points[i];
      if (!p.valid) { lifted.push(null); continue; }
      var xy = utmToLocal([p.utm_e, p.utm_n]);
      var y = (p.elev_m - block.elevMin) * block.exag + (block.mode === "utm" ? 2.2 : 0.6);
      lifted.push([xy[0], y, xy[1]]);
    }
    var segs = [];
    var prev = null;
    for (var j = 0; j < lifted.length; j++) {
      if (lifted[j]) {
        if (prev) segs.push(prev[0], prev[1], prev[2], lifted[j][0], lifted[j][1], lifted[j][2]);
        prev = lifted[j];
      } else {
        prev = null;
      }
    }
    var geo = new THREE.BufferGeometry();
    geo.setAttribute("position", new THREE.Float32BufferAttribute(segs, 3));
    var mat = new THREE.LineBasicMaterial({ color: 0xffd27f, transparent: true, opacity: 0.95, depthWrite: false });
    group.add(new THREE.LineSegments(geo, mat));
    [data.a, data.b].forEach(function (utm, idx) {
      var xy = utmToLocal(utm);
      var elev = block.mode === "utm" ? block.sampleUTM(utm[0], utm[1]) : null;
      var y = (elev == null ? block.elevMin : elev - block.elevMin) * block.exag;
      var marker = new THREE.Mesh(
        new THREE.SphereGeometry(block.mode === "utm" ? 22 : 1.2, 12, 8),
        new THREE.MeshBasicMaterial({ color: idx === 0 ? 0x7fe6ff : 0xffc46b, toneMapped: false })
      );
      marker.position.set(xy[0], y + (block.mode === "utm" ? 6 : 0.9), xy[1]);
      group.add(marker);
    });
    state.profileGroup = group;
    state.root.add(group);
  }

  function drawProfilePanel() {
    if (!chrome.profile || !chrome.profileCanvas) return;
    var cvs = chrome.profileCanvas;
    var meta = chrome.profile.querySelector("[data-geo-profile-meta]");
    var data = state.profileData;
    var dpr = Math.min(2, window.devicePixelRatio || 1);
    var w = Math.max(240, cvs.clientWidth || chrome.profile.clientWidth || 320);
    var h = 108;
    cvs.width = Math.round(w * dpr);
    cvs.height = Math.round(h * dpr);
    var g = cvs.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, h);
    g.fillStyle = "rgba(6,18,28,0.92)";
    g.fillRect(0, 0, w, h);
    if (!data) {
      g.strokeStyle = "rgba(127,230,255,0.35)";
      g.setLineDash([4, 5]);
      g.beginPath();
      g.moveTo(10, h - 18);
      g.lineTo(w - 10, h - 18);
      g.stroke();
      if (meta) meta.textContent = state.profilePoints.length ? "已选 A 点，请点击 B 点" : "依次点击地形上 A、B 两点";
      return;
    }
    var padL = 42;
    var padR = 12;
    var padT = 12;
    var padB = 22;
    var lo = data.elev_min_m == null ? 0 : data.elev_min_m;
    var hi = data.elev_max_m == null ? lo + 1 : data.elev_max_m;
    if (hi - lo < 1) hi = lo + 1;
    function X(d) { return padL + (d / Math.max(1, data.length_m)) * (w - padL - padR); }
    function Y(e) { return padT + (1 - (e - lo) / (hi - lo)) * (h - padT - padB); }
    // 网格与刻度
    g.strokeStyle = "rgba(127,230,255,0.14)";
    g.lineWidth = 1;
    for (var k = 0; k <= 3; k++) {
      var yy = padT + (k / 3) * (h - padT - padB);
      g.beginPath();
      g.moveTo(padL, yy);
      g.lineTo(w - padR, yy);
      g.stroke();
      g.fillStyle = "rgba(190,235,250,0.7)";
      g.font = "10px system-ui, sans-serif";
      g.textAlign = "right";
      g.fillText((hi - (k / 3) * (hi - lo)).toFixed(0), padL - 6, yy + 3);
    }
    // 折线（缺测断线）
    g.lineWidth = 1.8;
    g.strokeStyle = "#ffd27f";
    g.beginPath();
    var open = false;
    for (var i = 0; i < data.points.length; i++) {
      var p = data.points[i];
      if (!p.valid) { open = false; continue; }
      var px = X(p.dist_m);
      var py = Y(p.elev_m);
      if (!open) { g.moveTo(px, py); open = true; } else g.lineTo(px, py);
    }
    g.stroke();
    // 缺测区标红
    g.fillStyle = "rgba(255,90,70,0.22)";
    var run = null;
    for (var m = 0; m < data.points.length; m++) {
      var q = data.points[m];
      if (!q.valid && run == null) run = q.dist_m;
      if ((q.valid || m === data.points.length - 1) && run != null) {
        var end = q.dist_m;
        g.fillRect(X(run), padT, Math.max(2, X(end) - X(run)), h - padT - padB);
        run = null;
      }
    }
    if (meta) {
      meta.textContent = "长度 " + fmt(data.length_m) + " m · 起 " + fmt(data.points[0].elev_m) +
        " m · 止 " + fmt(data.points[data.points.length - 1].elev_m) + " m · 起伏 " + fmt(data.relief_m) + " m";
    }
  }

  function getProfile() {
    return state.profileData;
  }

  // ---------------------------------------------------------------- 倍率
  function setExag(value) {
    var next = clamp(Number(value) || 1.0, 0.5, 10);
    if (!state.block || !state.assets) return state.exag;
    if (Math.abs(next - state.exag) < 0.01) return state.exag;
    var spec = state.block.spec;
    spec.exag = next;
    state.exag = next;
    var keptProfile = state.profileData;
    var profileA = keptProfile ? keptProfile.a : null;
    var profileB = keptProfile ? keptProfile.b : null;
    var keepScene = state.activeScene;
    var old = state.root;
    if (old) {
      state.scene.remove(old);
      disposeObject(old);
    }
    // 复用已加载资产重建几何；不重新请求网络
    var built = buildSceneLocal(spec, state.assets);
    state.root = null;
    state.profileData = null;
    swapScene(built, false);
    if (keepScene && keepScene !== state.activeScene) setScene(keepScene);
    if (profileA && profileB) {
      state.profilePoints = [profileA, profileB];
      computeProfile(profileA, profileB);
    }
    applyChrome(spec);
    requestRender(800);
    return state.exag;
  }

  function getState() {
    var b = state.block;
    return {
      ready: state.ready,
      loading: state.loading,
      activeKey: state.activeKey,
      activeScene: state.activeScene,
      scenes: getScenes(),
      exag: state.exag,
      swipe: state.swipe,
      patchesVisible: state.patchesVisible,
      profileMode: state.profileMode,
      profilePoints: state.profilePoints.slice(),
      source: state.source,
      mode: b ? b.mode : null,
      grid: b ? { width: b.gw, height: b.gh, resolution: b.mode === "utm" ? 30 : null } : null,
      version: b && b.mode === "utm" ? (b.manifest.version || null) : null,
      renderFrames: state.frame
    };
  }

  function verifyGridCoords() {
    var b = state.block;
    if (!b || b.mode !== "utm") return null;
    var picks = [
      [0, 0], [0, b.gw - 1], [b.gh - 1, 0], [b.gh - 1, b.gw - 1],
      [Math.floor(b.gh / 2), Math.floor(b.gw / 2)]
    ];
    return picks.map(function (rc) {
      var row = rc[0];
      var col = rc[1];
      return {
        row: row,
        col: col,
        east: b.eastOf(col),
        north: b.northOf(row),
        x: b.xOf(col),
        z: b.zOf(row),
        elev: b.elevAt(row, col)
      };
    });
  }

  // ---------------------------------------------------------------- 生命周期
  function buildSky() {
    var uniforms = {
      topColor: { value: new THREE.Color(0x071a2a) },
      horizonColor: { value: new THREE.Color(0x2c5a6d) },
      bottomColor: { value: new THREE.Color(0x04090e) },
      sunColor: { value: new THREE.Color(0xffd9a6) },
      sunDir: { value: new THREE.Vector3(-0.60, 0.38, 0.70).normalize() }
    };
    var mat = new THREE.ShaderMaterial({
      uniforms: uniforms,
      side: THREE.BackSide,
      depthWrite: false,
      fog: false,
      toneMapped: false,
      vertexShader: "varying vec3 vDir; void main(){ vDir = normalize(position); gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }",
      fragmentShader: [
        "varying vec3 vDir;",
        "uniform vec3 topColor;",
        "uniform vec3 horizonColor;",
        "uniform vec3 bottomColor;",
        "uniform vec3 sunColor;",
        "uniform vec3 sunDir;",
        "void main(){",
        "  vec3 d = normalize(vDir);",
        "  float h = d.y;",
        "  vec3 col = mix(bottomColor, horizonColor, smoothstep(-0.22, 0.16, h));",
        "  col = mix(col, topColor, smoothstep(0.05, 0.66, h));",
        "  float sd = max(dot(d, normalize(sunDir)), 0.0);",
        "  col += sunColor * (pow(sd, 9.0) * 0.55 + pow(sd, 2.0) * 0.10);",
        "  gl_FragColor = vec4(col, 1.0);",
        "}"
      ].join("\n")
    });
    var mesh = new THREE.Mesh(new THREE.SphereGeometry(40000, 32, 20), mat);
    mesh.frustumCulled = false;
    return mesh;
  }

  function initRenderer(stage) {
    var renderer;
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, powerPreference: "high-performance" });
    } catch (err) {
      showError("当前浏览器无法创建 WebGL 上下文，三维面板已降级。");
      return false;
    }
    renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
    renderer.setClearColor(0x000000, 0);
    renderer.outputEncoding = THREE.sRGBEncoding;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.06;
    renderer.shadowMap.enabled = false;
    renderer.domElement.className = "yw-geo-canvas";
    stage.insertBefore(renderer.domElement, stage.firstChild);
    state.renderer = renderer;
    state.canvas = renderer.domElement;
    state.stage = stage;

    var scene = new THREE.Scene();
    scene.fog = new THREE.Fog(0x0a1a26, 9000, 32000);
    scene.add(buildSky());
    state.scene = scene;
    state.camera = new THREE.PerspectiveCamera(38, 1.6, 1, 60000);

    var hemi = new THREE.HemisphereLight(0x9fd6ee, 0x1a2228, 0.62);
    scene.add(hemi);
    var amb = new THREE.AmbientLight(0x2a3a44, 0.34);
    scene.add(amb);
    var sun = new THREE.DirectionalLight(0xffe1bd, 1.9);
    sun.position.set(-2600, 2200, 3000);
    scene.add(sun);
    scene.add(sun.target);
    var rim = new THREE.DirectionalLight(0x4cc9ff, 0.5);
    rim.position.set(2400, 1400, -2800);
    scene.add(rim);

    if (THREE.OrbitControls) {
      var controls = new THREE.OrbitControls(state.camera, renderer.domElement);
      controls.enableDamping = true;
      controls.dampingFactor = 0.07;
      controls.enablePan = false;
      controls.rotateSpeed = 0.7;
      controls.zoomSpeed = 0.8;
      controls.minPolarAngle = 0.16;
      controls.maxPolarAngle = 1.46;
      controls.minDistance = 180;
      controls.maxDistance = 30000;
      controls.autoRotateSpeed = 0.65;
      controls.target.set(0, 0, 0);
      controls.addEventListener("start", function () {
        state.preset = null;
        state.dragging = true;
        requestRender(800);
      });
      controls.addEventListener("end", function () {
        state.dragging = false;
        requestRender(600);
      });
      controls.addEventListener("change", function () { requestRender(300); });
      controls.update();
      state.controls = controls;
    } else {
      console.warn("[geo3d] OrbitControls 未加载，交互降级。");
    }

    resize();
    return true;
  }

  function bindObservers(stage) {
    state.ro = null;
    state.io = null;
    if (window.ResizeObserver) {
      state.ro = new ResizeObserver(function () { resize(); });
      state.ro.observe(stage);
    }
    if (window.IntersectionObserver) {
      state.io = new IntersectionObserver(function (entries) {
        state.visible = entries[0] ? entries[0].isIntersecting : true;
        if (state.visible) requestRender(200);
      }, { threshold: 0.02 });
      state.io.observe(stage);
    }
    window.addEventListener("resize", onWindowResize);
  }

  function onWindowResize() {
    resize();
    drawProfilePanel();
  }

  function unbindObservers() {
    if (state.ro) { state.ro.disconnect(); state.ro = null; }
    if (state.io) { state.io.disconnect(); state.io = null; }
    window.removeEventListener("resize", onWindowResize);
  }

  function mount(stage, event) {
    if (!stage) return;
    if (state.renderer) unmount();
    state.epoch++;
    var mountEpoch = state.epoch;
    state.stage = stage;
    state.event = event || null;
    state.regions = null;
    state.sites = {};
    state.ready = false;
    state.loading = true;
    state.spin = false;
    state.imgMode = "after";
    state.mixValue = 1;
    state.mixTarget = 1;
    state.mixAnim = null;
    state.preset = null;
    state.source = "";
    state.dates = {};
    state.labels = [];
    state.beacons = [];
    state.patches = [];
    state.focusIds = {};
    state.focusPatches = [];
    state.view.target = new THREE.Vector3();
    state.visible = true;
    state.frame = 0;
    state.river = null;
    state.riverCore = null;
    state.surfaceU = null;
    state.terrainMesh = null;
    state.overlayGroup = null;
    state.assets = null;
    state.sceneList = [];
    state.activeScene = null;
    state.swipe = null;
    state.patchesVisible = true;
    state.profileMode = false;
    state.profilePoints = [];
    state.profileData = null;
    state.activeKey = null;
    state.dirty = true;
    ensureChrome(stage);
    if (!initRenderer(stage)) return;
    state.clock = new THREE.Clock();
    bindControls(stage);
    bindObservers(stage);
    setLoading(event ? "正在载入事件影像…" : "正在载入样区数据…");
    requestRender(400);

    loadRegions()
      .catch(function (err) {
        console.warn("[geo3d] regions 接口不可用，使用内置样区参数：", err && err.message);
        return fallbackRegions();
      })
      .then(function (items) {
        if (mountEpoch !== state.epoch || !state.stage) return;
        state.regions = items || [];
        state.sites = {};
        state.regions.forEach(function (item) { state.sites[item.id] = item; });
        buildSpecList();
        var key = event ? "event" : "site:p07_2023b";
        renderChips();
        switchRegion(key, true);
      });
  }

  function unmount() {
    state.epoch++;
    if (state.raf) {
      cancelAnimationFrame(state.raf);
      state.raf = 0;
    }
    unbindObservers();
    if (state.controls) {
      state.controls.dispose();
      state.controls = null;
    }
    state.preset = null;
    clearProfileGraphic();
    if (state.root && state.scene) {
      state.scene.remove(state.root);
      disposeObject(state.root);
      state.root = null;
    }
    state.sceneTextures.forEach(function (t) { if (t && t.dispose) t.dispose(); });
    state.sceneTextures = [];
    if (state.overlayTexture && state.overlayTexture.dispose) state.overlayTexture.dispose();
    state.overlayTexture = null;
    if (state.renderer) {
      state.renderer.dispose();
      if (state.renderer.domElement && state.renderer.domElement.parentNode) {
        state.renderer.domElement.parentNode.removeChild(state.renderer.domElement);
      }
    }
    if (chrome.labels) chrome.labels.innerHTML = "";
    if (chrome.profile) chrome.profile.classList.remove("is-on");
    state.renderer = null;
    state.canvas = null;
    state.scene = null;
    state.camera = null;
    state.block = null;
    state.root = null;
    state.labels = [];
    state.beacons = [];
    state.stage = null;
    state.ready = false;
    state.loading = false;
    state.activeKey = null;
    state.assets = null;
    state.profileData = null;
    state.profilePoints = [];
    chrome = {
      hud: null, sites: null, imagery: null, labels: null, tip: null, legend: null,
      hint: null, loading: null, card: null, compass: null, compassDial: null,
      tools: null, toolsButtons: {}, profile: null, profileCanvas: null, swipebar: null
    };
  }

  function setSpin(on) {
    state.spin = !!on;
    if (state.controls) {
      state.controls.autoRotate = state.spin;
      state.controls.autoRotateSpeed = 0.65;
    }
    requestRender(300);
  }

  window.YTGeo3D = {
    mount: mount,
    unmount: unmount,
    setPreset: setPreset,
    setSpin: setSpin,
    isReady: function () { return !!state.ready && !state.loading; },
    setExag: setExag,
    getExag: function () { return state.exag; },
    setScene: setScene,
    getScenes: getScenes,
    setSwipe: setSwipe,
    setPatchesVisible: setPatchesVisible,
    setProfileMode: setProfileMode,
    clearProfile: clearProfile,
    getProfile: getProfile,
    getState: getState,
    _verifyGridCoords: verifyGridCoords,
    _utm51Forward: utm51Forward,
    _sampleUTM: function (east, north) {
      var b = state.block;
      return b && b.mode === "utm" ? b.sampleUTM(east, north) : null;
    },
    _benchmark: function (frames) {
      if (!state.renderer || !state.scene || !state.camera) return null;
      var n = Math.max(10, Math.min(600, Number(frames) || 120));
      var gl = state.renderer.getContext();
      state.renderer.render(state.scene, state.camera);
      if (gl.finish) gl.finish();
      var t0 = performance.now();
      for (var i = 0; i < n; i++) state.renderer.render(state.scene, state.camera);
      if (gl.finish) gl.finish();
      var ms = (performance.now() - t0) / n;
      return { frames: n, ms_per_frame: Math.round(ms * 100) / 100, fps: Math.round(1000 / ms * 10) / 10,
        triangles: state.renderer.info.render.triangles, calls: state.renderer.info.render.calls };
    },
    _memory: function () {
      if (!state.renderer) return null;
      var info = state.renderer.info;
      return {
        geometries: info.memory.geometries,
        textures: info.memory.textures,
        calls: info.render.calls,
        triangles: info.render.triangles,
        programs: info.programs ? info.programs.length : null
      };
    },
    _debug: function () {
      var u = state.surfaceU;
      if (!u) return null;
      function texInfo(t) {
        if (!t || !t.image) return null;
        var img = t.image;
        var out = {
          w: img.width || img.naturalWidth,
          h: img.height || img.naturalHeight,
          complete: img.complete !== false,
          mipmaps: !!t.generateMipmaps,
          minFilter: t.minFilter
        };
        try {
          var cv = document.createElement("canvas");
          cv.width = 8;
          cv.height = 8;
          var g = cv.getContext("2d");
          g.drawImage(img, 0, 0, 8, 8);
          var px = g.getImageData(4, 4, 1, 1).data;
          out.centerPixel = [px[0], px[1], px[2], px[3]];
        } catch (e) { out.centerPixel = String(e); }
        return out;
      }
      return {
        hasA: u.uHasA.value,
        hasB: u.uHasB.value,
        mix: u.uMix.value,
        swipe: u.uSwipe.value,
        neutral: u.uNeutral.value.getHexString(),
        texA: texInfo(u.uMapA.value),
        texB: texInfo(u.uMapB.value),
        compiled: !!(state.surfaceMat && state.surfaceMat.program)
      };
    }
  };
})();