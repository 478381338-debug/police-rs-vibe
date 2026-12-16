/* 零费用自动补数三图联动视图（活动候选 / 有效覆盖 / 缺测与补查 + 非空间待办 + 证据预览）
   只读调用 /api/yantai/rs-free/*，不改变生产主发布指针。 */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const toggleBtn = $("yw-rsfree-toggle");
  const panel = $("yw-rsfree-panel");
  if (!toggleBtn || !panel) return;

  const esc = (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");

  const COVERAGE_STATUS_LABEL = {
    valid_clear: "✓ 已运行无异常 (valid_clear)",
    valid: "✓ 有效可用 (valid)",
    candidate: "! 已运行有候选 (candidate)",
    degraded: "△ 局部降级 (degraded)",
    gap: "✕ 缺测 (gap)",
    not_run: "○ 未运行 (not_run)",
  };

  const GRADE_COLOR = {
    E4: "#027a48",
    E3: "#0f766e",
    E2: "#b42318",
    E1: "#b54708",
    E0: "#667085",
  };

  const state = {
    loaded: false,
    meta: null,
    layersData: { candidates: null, coverage: null, gaps: null },
    mapGroups: null,
  };

  async function apiJson(url) {
    const res = await fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } });
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }

  function getMap() {
    return window.YantaiMapBridge && window.YantaiMapBridge.getMap ? window.YantaiMapBridge.getMap() : null;
  }

  function ensureMapGroups() {
    const map = getMap();
    if (!map) return null;
    if (!state.mapGroups) {
      state.mapGroups = {
        candidates: L.layerGroup(),
        coverage: L.layerGroup(),
        gaps: L.layerGroup(),
      };
    }
    return state.mapGroups;
  }

  function syncVisibility() {
    const map = getMap();
    const groups = ensureMapGroups();
    if (!map || !groups) return;
    const isOpen = !panel.hidden;
    const vis = {
      candidates: isOpen && $("yw-rsf-layer-cand").checked,
      coverage: isOpen && $("yw-rsf-layer-cov").checked,
      gaps: isOpen && $("yw-rsf-layer-gap").checked,
    };
    Object.keys(vis).forEach((k) => {
      if (vis[k]) groups[k].addTo(map);
      else map.removeLayer(groups[k]);
    });
  }

  function passesFilter(props) {
    const sFilter = $("yw-rsf-sensor").value;
    const bFilter = $("yw-rsf-behavior").value;
    const gFilter = $("yw-rsf-grade").value;
    if (bFilter && props.behavior_type !== bFilter) return false;
    if (gFilter && props.evidence_grade !== gFilter) return false;
    if (sFilter) {
      const ratios = props.valid_ratio_by_sensor || {};
      if (ratios[sFilter] == null) return false;
    }
    return true;
  }

  function renderMapLayers() {
    const groups = ensureMapGroups();
    if (!groups) return;
    groups.candidates.clearLayers();
    groups.coverage.clearLayers();
    groups.gaps.clearLayers();

    // 1) 有效覆盖图层（文字+符号区分 not_run/gap/degraded/valid_clear/candidate）
    const covFeats = (state.layersData.coverage && state.layersData.coverage.features) || [];
    $("yw-rsf-cnt-cov").textContent = String(covFeats.length);
    covFeats.forEach((f) => {
      const p = f.properties || {};
      const st = p.status || "not_run";
      const label = COVERAGE_STATUS_LABEL[st] || st;
      const color = st === "degraded" ? "#f79009" : (st === "gap" || st === "not_run") ? "#667085" : "#0f766e";
      const layer = L.geoJSON(f, {
        style: {
          color, weight: 2, dashArray: st === "degraded" ? "6 4" : undefined,
          fillColor: color, fillOpacity: 0.08,
        },
      }).addTo(groups.coverage);
      const ratioTxt = p.common_valid_ratio != null ? (" · 共同有效 " + (Number(p.common_valid_ratio) * 100).toFixed(1) + "%")
        : (p.valid_ratio != null ? (" · 有效 " + (Number(p.valid_ratio) * 100).toFixed(1) + "%") : "");
      layer.bindTooltip(
        `<span class="yw-rsf-map-label">${esc(p.scope_id || "")}｜${esc(label)}${esc(ratioTxt)}</span>`,
        { sticky: true }
      );
    });

    // 2) 缺测与补查图层
    const gapFeats = (state.layersData.gaps && state.layersData.gaps.features) || [];
    $("yw-rsf-cnt-gap").textContent = String(gapFeats.length);
    gapFeats.forEach((f) => {
      const p = f.properties || {};
      const resolved = p.status === "resolved";
      const color = resolved ? "#12b76a" : "#7a5af8";
      const layer = L.geoJSON(f, {
        style: {
          color, weight: 2, dashArray: "3 4",
          fillColor: color, fillOpacity: resolved ? 0.05 : 0.12,
        },
      }).addTo(groups.gaps);
      layer.bindTooltip(
        `<span class="yw-rsf-map-label">${esc(p.gap_id)} [${esc(p.acquisition_state || p.status)}] → ${esc(p.next_action || "")}</span>`,
        { sticky: true }
      );
    });

    // 3) 活动候选图层（支持筛选 + 点击查证据详情）
    const candFeats = ((state.layersData.candidates && state.layersData.candidates.features) || [])
      .filter((f) => passesFilter(f.properties || {}));
    $("yw-rsf-cnt-cand").textContent = String(candFeats.length);
    candFeats.forEach((f) => {
      const p = f.properties || {};
      const color = GRADE_COLOR[p.evidence_grade] || "#b42318";
      const layer = L.geoJSON(f, {
        style: { color, weight: 2, fillColor: color, fillOpacity: 0.25 },
      }).addTo(groups.candidates);
      layer.bindTooltip(
        `[${esc(p.evidence_grade || "?")}] ${esc(p.behavior_type || "")} · ${esc(p.event_id || "")} (${esc(p.area_ha || "?")} ha)`,
        { sticky: true }
      );
      layer.on("click", () => openEvidence(p.event_id));
    });

    syncVisibility();
  }

  async function openEvidence(eventId) {
    const box = $("yw-rsfree-evidence");
    if (!box || !eventId) return;
    box.hidden = false;
    box.innerHTML = `<p>正在加载线索 <b>${esc(eventId)}</b> 证据包…</p>`;
    try {
      const data = await apiJson("/api/yantai/rs-free/evidence/" + encodeURIComponent(eventId));
      const ev = data.event || {};
      const tl = data.timeline || {};
      const ch = data.changes || {};
      const ce = (ch.counter_evidence || []).map((c) => `<li>${esc(c)}</li>`).join("") || "<li>无</li>";
      const imgs = (data.previews || []).map((pr) =>
        `<figure><img src="${esc(pr.url)}" alt="${esc(pr.name)}"><figcaption>${esc(pr.name)}</figcaption></figure>`
      ).join("");
      box.innerHTML = `
        <div><b>${esc(ev.event_id)}</b> · [${esc(ev.evidence_grade)}] ${esc(ev.behavior_type)} (${esc(ev.behavior_code || "")})</div>
        <div class="yw-rsfree-summary">
          范围：${esc(ev.domain)} ${esc(ev.segment_id || "")} · 面积 ${esc(ev.area_ha)} ha · 许可：${esc((ev.permit_status || {}).status || "资料不足")}
          <br>变化区间：(${esc(tl.last_unseen_date || "未知")}, ${esc(tl.first_visible_date || "?")}] · 最近活动：${esc(tl.latest_active_date || "?")} · 观测截止：${esc(tl.observed_through || "?")}
          <br>独立场景：${esc((tl.acquisition_ids || []).join(", "))}
        </div>
        <div><b>待排除反证：</b><ul style="margin:2px 0 4px 16px;padding:0">${ce}</ul></div>
        <div class="yw-rsf-previews">${imgs || "<span>暂无 PNG 预览</span>"}</div>`;
    } catch (err) {
      box.innerHTML = `<p style="color:#b42318">证据加载失败：${esc(err.message)}</p>`;
    }
  }

  function renderSummary() {
    const m = state.meta;
    if (!m || !m.available) {
      $("yw-rsfree-badge").textContent = "暂无试运行";
      $("yw-rsfree-summary").textContent = "尚未生成 outputs/rs_free 试运行产物。";
      return;
    }
    const g = m.gate_report || {};
    const z = (g.gates && g.gates.zero_paid_calls) || {};
    const cmp = m.comparison || {};
    const nrt = m.nrt_update || {};
    const sea = m.sea_sand || {};
    const bl = m.baseline_comparison || {};
    const wh = m.wanghe_multisource || {};
    const ra = m.rebuilt_audit || {};
    $("yw-rsfree-badge").textContent = `${m.run_id} · ${g.result || "ok"} · 付费 ${z.paid_calls ?? 0} 元`;
    $("yw-rsfree-summary").innerHTML =
      `试运行状态：<b>${esc(g.result || "")}</b>（策略拦截 ${esc(z.denied_before_request ?? 0)} 次，付费 0 次）` +
      ` · 矿带重算匹配旧发布 ${esc((cmp.geometry_iou || []).length)}/3` +
      (ra.rebuilt_count != null ? ` · 重建切片核验：${esc(ra.schema_grid_verified_count)}/${esc(ra.rebuilt_count)} 网格/SCL一致，原件字节 ${esc(ra.original_bytes_found_count ?? 0)}/${esc(ra.rebuilt_count)} (${esc(ra.gap_mb_exact_001_status || "waiting_external")})` : "") +
      (nrt.status ? ` · 近实时更新 (${esc(nrt.as_of)})：<b>${esc(nrt.status)}</b> (${esc(nrt.events_count ?? 0)} 线索)` : "") +
      (wh.status ? ` · 王河静态/S1-RTC：<b>${esc(wh.status)}</b>` : "") +
      (sea.status ? ` · 龙口海砂 S5-4：<b>${esc(sea.status)}</b>` : "") +
      (bl.methods && bl.methods.harmonic_huber_k2 ? ` · 谐波基线像元：${esc(bl.methods.harmonic_huber_k2.persistent_pixels)}` : "");

    const nonsp = m.nonspatial_gaps || [];
    $("yw-rsfree-nonspatial").innerHTML = nonsp.map((gItem) =>
      `<span class="yw-rsf-pill" title="${esc(gItem.reason)}">非空间待办 ${esc(gItem.gap_id)}：${esc(gItem.next_action)}</span>`
    ).join("");
  }

  async function loadAll() {
    if (state.loaded) {
      renderMapLayers();
      return;
    }
    $("yw-rsfree-badge").textContent = "加载中…";
    const [meta, cand, cov, gaps] = await Promise.all([
      apiJson("/api/yantai/rs-free/latest"),
      apiJson("/api/yantai/rs-free/layer/candidates"),
      apiJson("/api/yantai/rs-free/layer/coverage"),
      apiJson("/api/yantai/rs-free/layer/gaps"),
    ]);
    state.meta = meta;
    state.layersData = { candidates: cand, coverage: cov, gaps };
    state.loaded = true;
    renderSummary();
    renderMapLayers();
  }

  toggleBtn.addEventListener("click", async () => {
    const opening = panel.hidden;
    panel.hidden = !opening;
    toggleBtn.setAttribute("aria-expanded", String(opening));
    if (opening) {
      try {
        await loadAll();
      } catch (err) {
        $("yw-rsfree-badge").textContent = "加载失败";
        $("yw-rsfree-summary").textContent = err.message;
      }
    } else {
      syncVisibility();
    }
  });

  $("yw-rsfree-close").addEventListener("click", () => {
    panel.hidden = true;
    toggleBtn.setAttribute("aria-expanded", "false");
    syncVisibility();
  });

  ["yw-rsf-layer-cand", "yw-rsf-layer-cov", "yw-rsf-layer-gap"].forEach((id) => {
    $(id).addEventListener("change", syncVisibility);
  });
  ["yw-rsf-sensor", "yw-rsf-behavior", "yw-rsf-grade"].forEach((id) => {
    $(id).addEventListener("change", renderMapLayers);
  });

  window.addEventListener("yantai:map-ready", () => {
    if (state.loaded && !panel.hidden) renderMapLayers();
  });
})();
