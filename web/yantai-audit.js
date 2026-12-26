/* 主动查漏盲审页：创建/加载审计、勾选证据、提交回执、分组指标。 */
(() => {
  "use strict";

  const API = "/api/yantai/missed-alert-audits";
  const GROUP_COLORS = { A: "#1d4ed8", B: "#b45309", "B+": "#7c3aed", C: "#0f766e" };
  const CAUSES = {
    suppression_false_negative: "压制误杀",
    threshold_shortfall: "阈值不足",
    data_uncovered: "数据未覆盖",
    attribution_unclear: "归因不明",
  };
  const state = {
    audits: [],
    auditId: "",
    audit: null,
    design: false,
    map: null,
    layer: null,
    reviewUnit: null,
    reviewStarted: 0,
  };

  const $ = (id) => document.getElementById(id);
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[char]));
  const stamp = () => encodeURIComponent((state.audit && (state.audit.updated_at || state.audit.created_at)) || "1");
  const fmt = (value, digits = 2) => {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
    return Number(value).toFixed(digits);
  };

  async function api(path, options = {}) {
    const response = await fetch(path, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    let data = null;
    try { data = await response.json(); } catch (error) { data = null; }
    if (!response.ok) {
      const detail = (data && (data.detail || data.message)) || `HTTP ${response.status}`;
      const error = new Error(detail);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function toast(message, error = false) {
    const box = document.createElement("div");
    box.className = "aa-chip";
    box.style.cssText = `position:fixed;right:18px;bottom:18px;z-index:2000;padding:9px 14px;border-radius:10px;background:${error ? "#fee2e2" : "#dcfce7"};color:${error ? "#991b1b" : "#166534"};box-shadow:0 10px 30px rgba(0,0,0,.16)`;
    box.textContent = message;
    document.body.appendChild(box);
    setTimeout(() => box.remove(), 3200);
  }

  function initMap() {
    if (!window.L || state.map) return;
    state.map = L.map("aa-map", { zoomControl: true }).setView([37.35, 120.3], 10);
    L.tileLayer("/api/tile/tdt/{z}/{x}/{y}", {
      maxZoom: 18,
      attribution: "天地图 · 遥感辅助判读",
    }).addTo(state.map);
    state.layer = L.layerGroup().addTo(state.map);
  }

  function renderMap(units) {
    if (!state.map || !state.layer) return;
    state.layer.clearLayers();
    const features = units
      .filter((unit) => unit.geometry)
      .map((unit) => ({
        type: "Feature",
        geometry: unit.geometry,
        properties: {
          unit_id: unit.unit_id,
          group: state.design ? ((unit.groups || [])[0] || "") : "",
        },
      }));
    if (!features.length) return;
    const layer = L.geoJSON({ type: "FeatureCollection", features }, {
      style: (feature) => ({
        color: GROUP_COLORS[feature.properties.group] || "#0f766e",
        weight: state.design ? 2 : 1.2,
        fillOpacity: state.design ? 0.18 : 0.08,
      }),
      onEachFeature: (feature, item) => {
        item.bindPopup(`<b>${esc(feature.properties.unit_id)}</b>${feature.properties.group ? `<br>${esc(feature.properties.group)} 组` : ""}`);
      },
    });
    layer.addTo(state.layer);
    try { state.map.fitBounds(layer.getBounds(), { padding: [24, 24] }); } catch (error) { /* 单点范围 */ }
  }

  function renderMeta() {
    const audit = state.audit;
    const box = $("aa-meta");
    if (!audit) {
      box.innerHTML = '<p class="aa-empty">选择或新建一个审计批次。</p>';
      return;
    }
    const frame = audit.frame || {};
    box.innerHTML = `
      <h2>批次</h2>
      <dl class="aa-kv">
        <dt>审计编号</dt><dd>${esc(audit.audit_id)}</dd>
        <dt>发布批次</dt><dd>${esc(audit.release_id)}</dd>
        <dt>状态</dt><dd>${esc(audit.status)}</dd>
        <dt>网格</dt><dd>${esc((frame.grid || {}).version || audit.grid_version)}</dd>
        <dt>掩膜摘要</dt><dd>${esc(String(audit.mask_digest || "").slice(0, 16))}…</dd>
        <dt>规则版本</dt><dd>${esc(audit.rule_version)}</dd>
        <dt>有效面积</dt><dd>${fmt(frame.valid_area_ha, 1)} ha</dd>
        <dt>单元 / 抽样</dt><dd>${frame.unit_count ?? "—"} / ${(audit.units || []).length}</dd>
      </dl>
      <p class="aa-note">抽样框、掩膜摘要、规则和网格版本在创建后固定；同配置重复提交返回同一批次。</p>`;
  }

  function renderProgress() {
    const progress = (state.audit && state.audit.progress) || {};
    $("aa-progress").innerHTML = `
      <dt>已选单元</dt><dd>${progress.selected ?? 0}</dd>
      <dt>待复核</dt><dd>${progress.pending ?? 0}</dd>
      <dt>单份回执</dt><dd>${progress.provisional ?? 0}</dd>
      <dt>已达共识</dt><dd>${progress.agreed ?? 0}</dd>
      <dt>待裁决</dt><dd>${progress.needs_adjudication ?? 0}</dd>`;
  }

  function renderMetrics() {
    const card = $("aa-metrics-card");
    const metrics = state.audit && state.audit.metrics;
    if (!state.design || !metrics) {
      card.hidden = true;
      return;
    }
    card.hidden = false;
    const rows = ["A", "B", "B+", "C"].map((group) => {
      const item = metrics[group] || {};
      return `<tr>
        <td>${esc(group)}</td>
        <td>${item.selected ?? 0}</td>
        <td>${item.reviewed ?? 0}</td>
        <td>${item.unique_occurrences ?? 0}</td>
        <td>${item.per_100_reviews == null ? "—" : fmt(item.per_100_reviews, 1)}</td>
        <td>${item.per_100_person_hours == null ? "—" : fmt(item.per_100_person_hours, 1)}</td>
      </tr>`;
    }).join("");
    const cUnique = metrics.C && metrics.C.unique_vs_other_groups != null
      ? `<p class="aa-note">C 独有且经盲审确认：<b>${metrics.C.unique_vs_other_groups}</b> 条</p>` : "";
    $("aa-metrics").innerHTML = `
      <div class="aa-metrics"><table>
        <thead><tr><th>组</th><th>选</th><th>审</th><th>确认</th><th>/百次</th><th>/百人时</th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>${cUnique}`;
  }

  function unitCard(unit) {
    const tags = [];
    if (state.design) {
      (unit.groups || []).forEach((group) => tags.push(`<span class="aa-tag">${esc(group)}</span>`));
      if (unit.sampling_probability != null) tags.push(`<span class="aa-tag">p=${fmt(unit.sampling_probability, 3)}</span>`);
      if (unit.hypothesis && unit.hypothesis.hypothesis_code) {
        const abstain = unit.hypothesis.abstain_reason;
        tags.push(`<span class="aa-tag ${abstain ? "warn" : "ok"}">${esc(unit.hypothesis.hypothesis_code)}</span>`);
      }
    }
    if (unit.review.state === "agreed") tags.push(`<span class="aa-tag ok">共识 ${esc(unit.review.outcome)}</span>`);
    else if (unit.review.state === "needs_adjudication") tags.push('<span class="aa-tag bad">待裁决</span>');
    else if (unit.review.state === "provisional") tags.push(`<span class="aa-tag warn">单份 ${esc(unit.review.outcome)}</span>`);
    if (unit.my_review) tags.push(`<span class="aa-tag">已提交 v${unit.my_review.version}</span>`);
    return `<article class="aa-unit">
      <div class="aa-unit-media">
        <figure><img loading="lazy" src="${esc(unit.images.before)}?v=${stamp()}" alt="前一期"><figcaption>前一期</figcaption></figure>
        <figure><img loading="lazy" src="${esc(unit.images.after)}?v=${stamp()}" alt="后一期"><figcaption>后一期</figcaption></figure>
      </div>
      <div class="aa-unit-body">
        <div class="aa-unit-head">
          <span class="aa-unit-id">${esc(unit.unit_id)}</span>
          <span class="aa-chip">${esc(unit.cell_count)} 格</span>
        </div>
        <div class="aa-unit-metrics">
          <span>有效覆盖 <b>${fmt(unit.valid_ratio * 100, 1)}%</b></span>
          <span>有效面积 <b>${fmt(unit.valid_area_ha, 1)} ha</b></span>
          <span>证据 <b>${(unit.feature_refs || []).length}</b></span>
        </div>
        <div class="aa-tags">${tags.join("") || '<span class="aa-tag">盲审</span>'}</div>
        <div class="aa-unit-actions">
          <button type="button" class="aa-btn primary" data-review="${esc(unit.unit_id)}">复核 / 回执</button>
        </div>
      </div>
    </article>`;
  }

  function renderUnits() {
    const units = (state.audit && state.audit.units) || [];
    $("aa-list-title").textContent = state.design ? "评估视图 · 全部分组单元" : "盲审队列";
    $("aa-list-count").textContent = `${units.length} 单元`;
    $("aa-units").innerHTML = units.length
      ? units.map(unitCard).join("")
      : '<p class="aa-empty">该批次没有可选单元。</p>';
    renderMap(units);
  }

  function render() {
    renderMeta();
    renderProgress();
    renderMetrics();
    renderUnits();
  }

  function fillAuditSelect() {
    const select = $("aa-audit-select");
    if (!state.audits.length) {
      select.innerHTML = '<option value="">暂无审计批次</option>';
      return;
    }
    select.innerHTML = state.audits.map((item) => {
      const label = `${item.audit_id} · ${item.status} · ${item.selected_count}/${item.unit_count} 单元`;
      return `<option value="${esc(item.audit_id)}">${esc(label)}</option>`;
    }).join("");
    select.value = state.auditId || state.audits[0].audit_id;
  }

  async function loadAudits(preferred, retried) {
    try {
      const data = await api(`${API}?limit=50`);
      state.audits = data.items || [];
      if (preferred) state.auditId = preferred;
      if (!state.auditId && state.audits.length) state.auditId = state.audits[0].audit_id;
      fillAuditSelect();
      if (state.auditId) await loadAudit(state.auditId);
      else render();
    } catch (error) {
      if (error.status === 401 && !retried && window.DemoSession) {
        const s = await window.DemoSession.ensureSession({ force: true });
        if (s && s.ok) return loadAudits(preferred, true);
      }
      const loginHref = window.DemoSession ? window.DemoSession.loginUrl() : "/workspace";
      const hint = error.status === 401
        ? `当前未登录或会话已失效，请前往 <a href="${esc(loginHref)}">案件工作台登录</a> 后返回。`
        : esc(error.message);
      $("aa-meta").innerHTML = `<p class="aa-error">${hint}</p>`;
    }
  }

  async function loadAudit(auditId) {
    if (!auditId) return;
    state.auditId = auditId;
    try {
      const query = state.design ? "?view=design" : "";
      const data = await api(`${API}/${encodeURIComponent(auditId)}${query}`);
      state.audit = data.audit;
      if (state.design && data.audit.blind) {
        state.design = false;
        toast("当前账号无评估视图权限，已切回盲审视图", true);
      }
      $("aa-design-toggle").textContent = state.design ? "盲审视图" : "评估视图";
      render();
    } catch (error) {
      $("aa-meta").innerHTML = `<p class="aa-error">${esc(error.message)}</p>`;
    }
  }

  function openModal(id) { $(id).hidden = false; }
  function closeModal(id) { $(id).hidden = true; }

  function openReview(unitId) {
    if (!state.audit) return;
    const unit = (state.audit.units || []).find((item) => item.unit_id === unitId);
    if (!unit) return;
    state.reviewUnit = unit;
    state.reviewStarted = Date.now();
    const previous = unit.my_review || {};
    const evidence = (unit.feature_refs || []).slice(0, 24).map((ref) => `
      <label><input type="checkbox" name="evidence" value="${esc(ref)}" ${(previous.evidence_refs || []).includes(ref) ? "checked" : ""}> ${esc(ref)}</label>`).join("");
    const causes = Object.entries(CAUSES).map(([code, label]) =>
      `<option value="${esc(code)}" ${previous.cause_code === code ? "selected" : ""}>${esc(label)}</option>`).join("");
    const designBlock = state.design && unit.hypothesis ? `
      <div class="aa-hypothesis">
        <b>${esc(unit.hypothesis.hypothesis_code)}</b>
        <p>${esc(unit.hypothesis.check_question || "")}</p>
        ${unit.hypothesis.abstain_reason ? `<p class="aa-note">弃权：${esc(unit.hypothesis.abstain_reason)}</p>` : ""}
        <p class="aa-note">证据组合：${esc((unit.hypothesis.evidence_refs || []).join(" · ") || "—")}</p>
      </div>` : "";
    $("aa-review-body").innerHTML = `
      <div class="aa-review-grid">
        <figure><img src="${esc(unit.images.before)}?v=${stamp()}" alt="前一期"><figcaption>前一期 · 盲审视图</figcaption></figure>
        <figure><img src="${esc(unit.images.after)}?v=${stamp()}" alt="后一期"><figcaption>后一期 · 盲审视图</figcaption></figure>
      </div>
      <div class="aa-review-panel">
        <h3>${esc(unit.unit_id)}</h3>
        <div class="aa-review-meta">
          <span>有效覆盖 ${fmt(unit.valid_ratio * 100, 1)}%</span>
          <span>有效面积 ${fmt(unit.valid_area_ha, 1)} ha</span>
          <span>${esc(unit.cell_count)} 个 100 m 格</span>
        </div>
        ${designBlock}
        <form id="aa-review-form" class="aa-form">
          <label>结论
            <select name="outcome" required>
              <option value="confirmed" ${previous.outcome === "confirmed" ? "selected" : ""}>确认窗口内有效变化</option>
              <option value="rejected" ${previous.outcome === "rejected" ? "selected" : ""}>排除</option>
              <option value="insufficient" ${previous.outcome === "insufficient" ? "selected" : ""}>材料不足，无法判读</option>
            </select>
          </label>
          <div class="aa-form-row">
            <label>扰动编号 occurrence_id <input name="occurrence_id" maxlength="64" value="${esc(previous.occurrence_id || "")}" placeholder="同一扰动跨单元填同一编号"></label>
            <label>原因码 <select name="cause_code"><option value="">（仅确认时必填）</option>${causes}</select></label>
          </div>
          <label>复核说明 <textarea name="note" maxlength="2000" placeholder="写清可见变化、反证和仍需材料">${esc(previous.note || "")}</textarea></label>
          <div>
            <p class="aa-note">勾选本次判读实际使用的快照证据（确认时至少一条）：</p>
            <div class="aa-evidence">${evidence || '<span class="aa-note">该单元没有可用证据引用。</span>'}</div>
          </div>
          <div class="aa-form-actions">
            <button type="submit" class="aa-btn primary">提交回执</button>
            <button type="button" class="aa-btn" data-close="aa-review-modal">取消</button>
          </div>
          <p id="aa-review-error" class="aa-error" hidden></p>
        </form>
      </div>`;
    openModal("aa-review-modal");
    document.querySelector("#aa-review-form [name=outcome]").focus();
  }

  async function submitReview(event) {
    event.preventDefault();
    if (!state.reviewUnit || !state.audit) return;
    const form = event.target;
    const data = new FormData(form);
    const outcome = data.get("outcome");
    const evidence = [...form.querySelectorAll('input[name="evidence"]:checked')].map((item) => item.value);
    const body = {
      unit_id: state.reviewUnit.unit_id,
      outcome,
      occurrence_id: String(data.get("occurrence_id") || "").trim() || null,
      cause_code: String(data.get("cause_code") || "").trim() || null,
      note: String(data.get("note") || "").trim() || null,
      evidence_refs: evidence,
      elapsed_seconds: Math.max(1, Math.round((Date.now() - state.reviewStarted) / 1000)),
    };
    if (outcome !== "confirmed") {
      body.occurrence_id = null;
      body.cause_code = null;
    }
    const errorBox = $("aa-review-error");
    errorBox.hidden = true;
    try {
      const result = await api(`${API}/${encodeURIComponent(state.audit.audit_id)}/reviews`, {
        method: "POST",
        body: JSON.stringify(body),
      });
      closeModal("aa-review-modal");
      toast(`回执已保存：${result.review.outcome}`);
      await loadAudit(state.audit.audit_id);
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
    }
  }

  async function submitCreate(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const body = {
      release_id: String(data.get("release_id") || "").trim() || null,
      aoi: data.get("aoi"),
      units_per_group: Number(data.get("units_per_group") || 10),
      budget_minutes: Number(data.get("budget_minutes") || 120),
      seed: Number(data.get("seed") || 20261209),
      use_agentarts: form.querySelector('[name="use_agentarts"]').checked,
    };
    const errorBox = $("aa-create-error");
    errorBox.hidden = true;
    try {
      const result = await api(API, { method: "POST", body: JSON.stringify(body) });
      closeModal("aa-create-modal");
      const created = result.created !== false;
      toast(created ? "审计已冻结并完成抽样" : "同配置批次已存在，已打开");
      state.auditId = result.audit.audit_id;
      await loadAudits(result.audit.audit_id);
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
    }
  }

  function bind() {
    $("aa-audit-select").addEventListener("change", (event) => loadAudit(event.target.value));
    $("aa-design-toggle").addEventListener("click", async () => {
      state.design = !state.design;
      await loadAudit(state.auditId);
    });
    $("aa-create-open").addEventListener("click", () => openModal("aa-create-modal"));
    $("aa-create-form").addEventListener("submit", submitCreate);
    $("aa-units").addEventListener("click", (event) => {
      const button = event.target.closest("[data-review]");
      if (button) openReview(button.dataset.review);
    });
    document.addEventListener("click", (event) => {
      const closer = event.target.closest("[data-close]");
      if (closer) closeModal(closer.dataset.close);
      if (event.target.classList.contains("aa-modal")) event.target.hidden = true;
    });
    document.addEventListener("submit", (event) => {
      if (event.target.id === "aa-review-form") submitReview(event);
    });
  }

  async function init() {
    initMap();
    bind();
    try {
      if (window.DemoSession) {
        try { await window.DemoSession.ensureSession(); } catch (_) { /* 保持原鉴权边界 */ }
      }
      await loadAudits();
    } catch (error) {
      $("aa-meta").innerHTML = `<p class="aa-error">${esc(error.message)}</p>`;
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();