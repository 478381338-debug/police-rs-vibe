'use strict';

/* 多源开放数据：OSM / WorldPop / MPC / DEM。
   面板是独立模块，避免把 9k 条道路一次性塞进首屏加载。 */

const OD = {
  info: null,
  inited: false,
  groups: {},
  loaded: { pop: false, poi: false, roads: false, buildings: false, hillshade: false, sentinel1: false, lulc: false },
  view: 'map',
};

const OD_POP_COLORS = ['#0a84ff', '#22d3ee', '#ffd60a', '#ff9500', '#ff3b30'];
const OD_POI_COLORS = { police: '#38bdf8', hospital: '#ff6384', school: '#ffd60a', fire: '#ff9500' };
const OD_POI_LABELS = { police: '警务设施', hospital: '医疗机构', school: '学校', fire: '消防站' };

function odFmt(n) {
  const x = Number(n || 0);
  if (x >= 10000) return `${(x / 10000).toFixed(x >= 1000000 ? 1 : 0)}万`;
  return x.toLocaleString('zh-CN');
}

function odPanes(map) {
  const add = (name, z, pointer = 'auto') => {
    if (!map.getPane(name)) {
      const p = map.createPane(name);
      p.style.zIndex = String(z);
      p.style.pointerEvents = pointer;
    }
  };
  add('odRaster', 325, 'none');
  add('odTerrain', 335, 'none');
  add('odPop', 345, 'none');
  add('odRoads', 355, 'none');
  add('odBuilding', 365, 'none');
  add('odFacility', 650);
}

function odGroup(key) {
  if (!OD.groups[key]) {
    OD.groups[key] = L.layerGroup().addTo(state.map);
  }
  return OD.groups[key];
}

async function odJSON(url) {
  const r = await fetch(url, { cache: 'no-store' });
  if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  return r.json();
}

async function loadOdInfo() {
  try {
    const d = await odJSON('/api/open-data');
    OD.info = d;
    const stats = document.querySelectorAll('#od-stats b');
    if (stats.length >= 4) {
      stats[0].textContent = odFmt(d.population?.total);
      stats[1].textContent = odFmt(d.counts?.pois);
      stats[2].textContent = odFmt(d.counts?.roads);
      stats[3].textContent = odFmt(d.counts?.buildings);
    }
    const note = document.getElementById('od-note');
    if (note) {
      const src = (d.sources || []).length;
      note.textContent = `已接入 ${src} 类开放数据；人口统计：${odFmt(d.population?.total)} 人。`;
    }
  } catch (e) {
    const note = document.getElementById('od-note');
    if (note) note.textContent = '开放数据清单读取失败：' + e.message;
  }
}

async function buildPopulation() {
  if (OD.loaded.pop) return;
  const d = await odJSON('/data/external/population_grid.geojson');
  odGroup('pop').clearLayers();
  L.geoJSON(d, {
    pane: 'odPop',
    style: (f) => {
      const lv = Math.max(0, Math.min(4, Number((f.properties || {}).pop_level || 0)));
      return { color: 'rgba(231,242,255,.18)', weight: 0.4, fillColor: OD_POP_COLORS[lv],
        fillOpacity: lv === 0 ? 0.10 : 0.34 };
    },
  }).addTo(odGroup('pop'));
  OD.loaded.pop = true;
}

async function buildPoi() {
  if (OD.loaded.poi) return;
  const d = await odJSON('/data/external/osm_pois.geojson');
  odGroup('poi').clearLayers();
  L.geoJSON(d, {
    pane: 'odFacility',
    pointToLayer: (f, latlng) => {
      const kind = (f.properties || {}).kind || 'school';
      return L.circleMarker(latlng, {
        pane: 'odFacility', radius: kind === 'school' ? 3.2 : 4.6, weight: 1,
        color: 'rgba(2,7,13,.85)', fillColor: OD_POI_COLORS[kind] || '#38bdf8', fillOpacity: 0.9,
      });
    },
    onEachFeature: (f, layer) => {
      const p = f.properties || {};
      layer.bindPopup(`<div class="od-popup"><b>${p.name || '未命名'}</b><br>${OD_POI_LABELS[p.kind] || p.kind || '开放设施'}<br><span>${p.address || 'OSM 开放数据'}</span></div>`);
    },
  }).addTo(odGroup('poi'));
  OD.loaded.poi = true;
}

async function buildRoads() {
  if (OD.loaded.roads) return;
  const d = await odJSON('/data/external/osm_roads.geojson');
  odGroup('roads').clearLayers();
  const color = { motorway: '#f1d98b', trunk: '#d4af37', primary: '#7dd3fc', secondary: '#5b8fb9' };
  L.geoJSON(d, {
    pane: 'odRoads',
    style: (f) => {
      const h = (f.properties || {}).highway || 'secondary';
      return { pane: 'odRoads', color: color[h] || '#5b8fb9', weight: h === 'motorway' ? 1.7 : h === 'trunk' ? 1.4 : 0.9,
        opacity: 0.72 };
    },
  }).addTo(odGroup('roads'));
  OD.loaded.roads = true;
}

async function buildBuildings() {
  if (OD.loaded.buildings) return;
  const d = await odJSON('/data/external/osm_buildings.geojson');
  odGroup('buildings').clearLayers();
  L.geoJSON(d, {
    pane: 'odBuilding',
    style: () => ({ pane: 'odBuilding', color: 'rgba(226,240,255,.42)', weight: 0.5,
      fillColor: '#b7c9dd', fillOpacity: 0.16 }),
  }).addTo(odGroup('buildings'));
  OD.loaded.buildings = true;
}

function buildHillshade() {
  if (OD.loaded.hillshade) return;
  // 实时 DEM 山体阴影瓦片：随视野加载，不再贴离线静态地形图。
  L.tileLayer('/api/terrain-color/{z}/{x}/{y}.png', {
    pane: 'odTerrain', opacity: 0.62, maxZoom: 14, maxNativeZoom: 14,
    attribution: '',
  }).addTo(odGroup('hillshade'));
  OD.loaded.hillshade = true;
}

function buildMpcTiles() {
  if (OD.loaded.sentinel1) return;
  L.tileLayer('/api/mpc-tile/sentinel1/{z}/{x}/{y}', {
    pane: 'odRaster', opacity: 0.68, maxZoom: 18, maxNativeZoom: 18,
    attribution: '',
  }).addTo(odGroup('sentinel1'));
  OD.loaded.sentinel1 = true;
}

function buildLulc() {
  if (OD.loaded.lulc) return;
  L.tileLayer('/api/mpc-tile/lulc_2023/{z}/{x}/{y}', {
    pane: 'odRaster', opacity: 0.52, maxZoom: 18, maxNativeZoom: 18,
    attribution: '',
  }).addTo(odGroup('lulc'));
  OD.loaded.lulc = true;
}

async function ensureOdLayer(key) {
  try {
    if (key === 'pop') await buildPopulation();
    else if (key === 'poi') await buildPoi();
    else if (key === 'roads') await buildRoads();
    else if (key === 'buildings') await buildBuildings();
    else if (key === 'hillshade') buildHillshade();
    else if (key === 'sentinel1') buildMpcTiles();
    else if (key === 'lulc') buildLulc();
    const g = odGroup(key);
    if (!state.map.hasLayer(g)) g.addTo(state.map);
  } catch (e) {
    toast(`开放数据图层加载失败：${e.message}`, 'error');
  }
}

function odToggle(key, id) {
  const el = document.getElementById(id);
  if (!el) return;
  el.addEventListener('change', async (e) => {
    if (e.target.checked) await ensureOdLayer(key);
    else {
      const g = OD.groups[key];
      if (g && state.map.hasLayer(g)) state.map.removeLayer(g);
    }
  });
}

function gmtUrl(az, el) {
  return `/api/gmt/render?az=${encodeURIComponent(az)}&el=${encodeURIComponent(el)}&v=${Date.now()}`;
}

function gmtRefresh() {
  const azEl = document.getElementById('gmt-az');
  const elEl = document.getElementById('gmt-el');
  const img = document.getElementById('od-modal-img');
  const open = document.getElementById('od-modal-open');
  const status = document.getElementById('gmt-status');
  if (!azEl || !elEl || !img) return;
  const az = Number(azEl.value), el = Number(elEl.value);
  document.getElementById('gmt-az-v').textContent = `${az}°`;
  document.getElementById('gmt-el-v').textContent = `${el}°`;
  const url = gmtUrl(az, el);
  if (status) status.textContent = 'GMT 正在渲染…';
  img.onload = () => { if (status) status.textContent = `已渲染 ${az}° / ${el}°`; };
  img.onerror = () => { if (status) status.textContent = '渲染失败，请稍后重试'; };
  img.src = url;
  if (open) open.href = url;
}

function initOpenData() {
  if (typeof state === 'undefined' || !state.map || !window.L) return false;
  if (OD.inited) return true;
  OD.inited = true;
  odPanes(state.map);
  loadOdInfo();

  odToggle('pop', 'od-pop');
  odToggle('poi', 'od-poi');
  odToggle('roads', 'od-roads');
  odToggle('buildings', 'od-buildings');
  odToggle('hillshade', 'od-hillshade');
  odToggle('sentinel1', 'od-sentinel1');
  odToggle('lulc', 'od-lulc');

  // 默认不加载大量点/面，避免遮住核查点；用户按需开启。
  return true;
}

window.addEventListener('app-ready', () => initOpenData());
// app.js 的初始化是异步的；脚本加载顺序之外再做一次兜底。
(function odBoot() {
  if (initOpenData()) return;
  let n = 0;
  const t = setInterval(() => {
    if (initOpenData() || ++n > 50) clearInterval(t);
  }, 200);
})();
