(() => {
  "use strict";
  const state = {
    groups: [], currentId: null, detail: null, map: null, layer: null,
    basemap: null, mapObjects: [], user: null, topology: null,
  };
  const $ = (id) => document.getElementById(id);
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
  const shortId = (value) => String(value || "").split("-").slice(-1)[0];
  const fmtRatio = (value) => value == null ? "—" : Number(value).toFixed(3);
  const fmtArea = (value) => value == null ? "—" : Number(value).toFixed(2);
  const STATUS_LABEL = {
    Suggested: "建议", Waiting: "待资料", Confirmed: "已确认", Separate: "已拆组",
    InReview: "会商中", Revised: "已修订", Closed: "已关闭",
  };
  const REL_LABEL = {
    co_occurrence_same_scene: "同景共现",
    persistence_suspected: "持续疑点",
    single_reach: "单河段",
    topology_unverified: "拓扑待核",
    waiting_observation: "待补观测",
    blocked_by_topology: "拓扑阻断",
    manual_override: "人工覆盖",
  };
  const SOURCE_LABEL = {
    agentarts_runtime: "AgentArts",
    rule_template: "规则模板",
    rule_fallback: "规则回退",
    manual_edit: "人工修改",
  };
  const HYPO_LABEL = {supported: "支持", contradicted: "反证", insufficient: "待查"};
  const MISSING_LABEL = {
    rain_gauge_record: "授权雨量记录", construction_permit: "施工许可",
    water_quality_sample: "水质/藻密度", alternate_scene: "无云替代影像",
    seasonal_baseline: "同季基线", tributary_topology: "支流核定拓扑",
    gate_log: "闸口启闭记录", field_patrol: "现场巡查记录",
  };

  async function api(url, options = {}) {
    const response = await fetch(url, {
      credentials: "same-origin",
      headers: {"Content-Type": "application/json", ...(options.headers || {})},
      ...options,
    });
    if (response.status === 401) {
      location.href = "/";
      throw new Error("需要访问口令");
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `请求失败 ${response.status}`);
    return data;
  }

  function setText(id, value) {
    const node = $(id);
    if (node) node.textContent = value == null || value === "" ? "—" : String(value);
  }

  function setHint(text) {
    $("rj-hint").textContent = text || "同景共现只说明同一次过境内的空间关系，不标传播时延。";
  }

  function initMap() {
    if (state.map || !window.L) return;
    state.map = L.map("rj-map", {zoomControl: true, attributionControl: true}).setView([37.42, 121.30], 11);
    state.basemap = L.tileLayer("/api/tile/esri/{z}/{x}/{y}", {
      maxZoom: 18, attribution: "影像 © Esri · 候选 © 警务遥感",
    }).addTo(state.map);
    state.layer = L.layerGroup().addTo(state.map);
  }

  function clearMap() {
    if (!state.layer) return;
    state.layer.clearLayers();
    state.mapObjects = [];
  }

  function drawDetail(detail) {
    initMap();
    clearMap();
    const reaches = detail.topology_reaches || [];
    const bounds = [];
    const colors = ["#38bdf8", "#22d3ee", "#34d399", "#fbbf24", "#a78bfa", "#fb7185"];
    reaches.forEach((reach, index) => {
      const coords = (reach.geometry || {}).coordinates || [];
      if (coords.length < 2) return;
      const latlngs = coords.map(([lon, lat]) => [lat, lon]);
      bounds.push(...latlngs);
      const line = L.polyline(latlngs, {
        color: colors[index % colors.length], weight: 5, opacity: 0.85,
      }).addTo(state.layer);
      line.bindTooltip(`${esc(reach.reach_id)} · ${esc(reach.name || "")}`, {sticky: true});
      const mid = latlngs[Math.floor(latlngs.length / 2)];
      L.marker(mid, {
        icon: L.divIcon({
          className: "", iconSize: [64, 18],
          html: `<span style="font:10px/18px sans-serif;color:#dff6ff;background:#0b2a33;border:1px solid #2d6a86;border-radius:9px;padding:0 6px">${esc(reach.reach_id)}</span>`,
        }),
      }).addTo(state.layer);
    });
    const members = detail.event.member_observations || [];
    members.forEach((obs) => {
      const center = obs.center_lonlat;
      if (!Array.isArray(center) || center.length !== 2) return;
      const color = obs.phenotype_tag === "C1_algae" ? "#34d399" :
        obs.phenotype_tag === "C3_black_odorous" ? "#a78bfa" : "#38bdf8";
      const marker = L.circleMarker([center[1], center[0]], {
        radius: 8, color: "#e7eef7", weight: 1.5, fillColor: color, fillOpacity: 0.62,
      }).addTo(state.layer);
      marker.bindPopup(
        `<b>${esc(obs.candidate_id)}</b><br>` +
        `${esc(obs.phenotype_tag || "")} · ${esc(obs.reach_id || "未归段")}<br>` +
        `有效像元 ${fmtRatio(obs.valid_ratio)} · ${fmtArea(obs.area_ha)} ha`
      );
      bounds.push([center[1], center[0]]);
    });
    if (bounds.length) state.map.fitBounds(bounds, {padding: [24, 24], maxZoom: 14});
  }

  function renderList() {
    const list = $("rj-list");
    $("rj-count").textContent = String(state.groups.length);
    if (!state.groups.length) {
      list.innerHTML = '<p class="rj-empty">暂无会商单。点击「生成会商单」。</p>';
      return;
    }
    list.innerHTML = state.groups.map((group) => {
      const members = group.member_count ?? (group.members || []).length;
      const reaches = group.reach_ids || [];
      return `<button type="button" class="rj-item ${group.event_id === state.currentId ? "active" : ""}" data-id="${esc(group.event_id)}">
        <div class="rj-item-top">
          <b>${esc(shortId(group.event_id))}</b>
          <span class="rj-badge ${esc(group.status)}">${esc(STATUS_LABEL[group.status] || group.status)}</span>
        </div>
        <small>${esc(REL_LABEL[group.relation_state] || group.relation_state || "—")} ·
          ${members} 个图斑 · ${reaches.length} 段</small>
        <small>${esc((reaches || []).join(" / ") || "未归段")}</small>
      </button>`;
    }).join("");
    list.querySelectorAll(".rj-item").forEach((node) => {
      node.addEventListener("click", () => loadDetail(node.dataset.id));
    });
  }

  function renderDetail(detail) {
    const event = detail.event;
    const members = event.member_observations || [];
    const chain = event.reach_chain || [];
    const tags = [
      `<span class="rj-tag ${event.topology_verified ? "ok" : "hot"}">拓扑${event.topology_verified ? "已核定" : "草案"}</span>`,
      `<span class="rj-tag">${esc(REL_LABEL[event.relation_state] || event.relation_state)}</span>`,
      `<span class="rj-tag">${esc(SOURCE_LABEL[event.execution_source] || event.execution_source)}</span>`,
      `<span class="rj-tag">版本 v${esc(event.version)}</span>`,
    ];
    if (event.agent_error) tags.push(`<span class="rj-tag hot">AgentArts：${esc(event.agent_error)}</span>`);
    const rows = members.map((obs) => `<tr>
      <td>${esc(obs.candidate_id)}</td>
      <td>${esc(obs.reach_id || "未归段")}</td>
      <td>${esc(obs.phenotype_tag || "—")}</td>
      <td class="num">${fmtRatio(obs.valid_ratio)}</td>
      <td class="num">${fmtArea(obs.area_ha)}</td>
      <td class="num">${obs.rain_7d_mm == null ? "—" : `${Number(obs.rain_7d_mm).toFixed(1)} mm`}</td>
    </tr>`).join("");
    const chainHtml = chain.length ? chain.map((reach) => `<span class="rj-reach">${esc(reach.reach_id)}<span>${esc(reach.name || "")}</span></span>`).join("") : '<span class="rj-mini">未归入已核定河段</span>';
    const blocked = (event.blocked_pairs || []).map((pair) =>
      `<li>${esc(pair.left)} ↔ ${esc(pair.right)}：${esc(pair.reason)}（${(pair.missing || []).map((x) => esc(MISSING_LABEL[x] || x)).join("、")}）</li>`).join("");
    const notes = (event.notes || []).map((note) => `<li>${esc(note)}</li>`).join("");
    $("rj-detail").innerHTML = `
      <div class="rj-detail-head">
        <div>
          <h3>${esc(event.event_id)}</h3>
          <p class="rj-sub">${esc(event.captured_at || "—")} · 场景 ${esc(event.scene_id || "—")} ·
            规则 ${esc(event.rule_version)} · 拓扑 ${esc(event.topology_version || "无")}</p>
        </div>
        <span class="rj-badge ${esc(event.status)}">${esc(STATUS_LABEL[event.status] || event.status)}</span>
      </div>
      <div class="rj-tags">${tags.join("")}</div>
      <div class="rj-section"><h4>河段链</h4><div class="rj-chain">${chainHtml}</div></div>
      <div class="rj-section"><h4>锁定成员（${members.length}）</h4>
        <table class="rj-table"><thead><tr><th>候选</th><th>河段</th><th>子类</th>
          <th>有效像元</th><th>面积 ha</th><th>7 日雨量</th></tr></thead>
          <tbody>${rows || '<tr><td colspan="6">无成员</td></tr>'}</tbody></table>
      </div>
      ${blocked ? `<div class="rj-section"><h4>拓扑门阻断</h4><ul class="rj-mini">${blocked}</ul></div>` : ""}
      ${notes ? `<div class="rj-section"><h4>说明</h4><ul class="rj-mini">${notes}</ul></div>` : ""}
    `;
    renderHypotheses(event);
    renderHistory(detail);
    renderReview(event);
    setText("rj-scene", event.scene_id);
    drawDetail(detail);
  }

  function refLabel(ref) {
    const text = String(ref || "");
    if (text.startsWith("candidate:")) {
      const parts = text.split("-");
      return parts.length > 1 ? `WAT-${parts.slice(-1)[0]}` : text.slice(10);
    }
    if (text.startsWith("reach:")) return text.slice(6);
    if (text.startsWith("topology:")) return "拓扑版本";
    if (text.startsWith("scene:")) return "同景";
    if (text.startsWith("missing:")) {
      const key = text.split(":").slice(-1)[0];
      return MISSING_LABEL[key] || key;
    }
    return text;
  }

  function refTags(refs, cls, limit = 2) {
    const list = refs || [];
    const shown = list.slice(0, limit).map((ref) =>
      `<span class="rj-ref ${cls}" title="${esc(ref)}">${esc(refLabel(ref))}</span>`);
    if (list.length > limit) {
      shown.push(`<span class="rj-ref" title="${esc(list.slice(limit).join("\n"))}">+${list.length - limit}</span>`);
    }
    return shown.join("");
  }

  function renderHypotheses(event) {
    const box = $("rj-hypotheses");
    const items = event.hypotheses || [];
    if (!items.length) {
      box.innerHTML = '<p class="rj-empty">暂无解释。</p>';
      return;
    }
    box.innerHTML = items.map((item) => {
      const refs = [
        refTags(item.support_refs, "for"),
        refTags(item.against_refs, "against"),
        refTags(item.missing_refs, "missing"),
      ].join("");
      return `<div class="rj-hypo ${esc(item.status)}">
        <div class="rj-hypo-top"><b>${esc(item.label)}</b>
          <span class="rj-badge ${item.status === "supported" ? "Confirmed" : item.status === "contradicted" ? "Separate" : "Waiting"}">
            ${esc(HYPO_LABEL[item.status] || item.status)}</span></div>
        <p>${esc(item.note || "")}</p>
        <p class="rj-mini">责任人：${esc(item.owner || "—")} · 排查序 ${esc(item.priority || "—")}</p>
        <div class="rj-refs">${refs || '<span class="rj-mini">无引用</span>'}</div>
      </div>`;
    }).join("");
  }

  function renderHistory(detail) {
    const box = $("rj-history");
    const versions = (detail.versions || []).map((version) =>
      `<div class="rj-hist"><b>v${esc(version.version)}</b>${esc(version.reason || "")}
        <span class="rj-mini">${esc(version.created_at || "")}</span></div>`);
    const reviews = (detail.reviews || []).map((review) =>
      `<div class="rj-hist"><b>${esc(review.decision)}</b>${esc(review.reason || "")}
        <span class="rj-mini">${esc(review.reviewer_name || "")} · ${esc(review.created_at || "")}</span></div>`);
    box.innerHTML = [...reviews, ...versions].join("") || '<p class="rj-empty">暂无记录。</p>';
  }

  function renderReview(event) {
    $("rj-review").hidden = false;
    $("rj-review-empty").hidden = true;
    $("rj-review-msg").textContent = "";
    $("rj-reason").value = "";
    const members = event.member_observations || [];
    const blocked = !event.topology_verified && (event.reach_ids || []).length > 1;
    const accept = $("rj-decision").querySelector('option[value="accept"]');
    accept.disabled = blocked;
    if (blocked) $("rj-decision").value = "wait";
    $("rj-review-boundary").textContent = blocked
      ? "拓扑未核定：跨段建议只能待资料或拆组，核定拓扑后才能确认。"
      : "";
    $("rj-members-edit").innerHTML = members.map((obs) =>
      `<label><input type="checkbox" value="${esc(obs.candidate_id)}" checked>
        ${esc(obs.candidate_id)} · ${esc(obs.reach_id || "未归段")}</label>`).join("");
  }

  function reviewPayload(event, decision) {
    const reason = $("rj-reason").value.trim();
    if (!reason) throw new Error("研判必须填写理由");
    const members = (event.member_observations || []).map((obs) => obs.candidate_id);
    if (decision === "accept") return {decision, reason, edit_items: {}};
    if (decision === "wait") return {decision, reason, edit_items: {}};
    if (decision === "edit") {
      const kept = new Set([...$("rj-members-edit").querySelectorAll("input:checked")]
        .map((input) => input.value));
      const remove = members.filter((id) => !kept.has(id));
      if (!remove.length) throw new Error("成员没有变化");
      if (!kept.size) throw new Error("至少保留一个成员；如需全部拆开请用拆组");
      return {decision, reason, edit_items: {members_remove: remove}};
    }
    if (decision === "split") {
      const mode = $("rj-split-mode").value;
      let groups;
      if (mode === "candidate") {
        groups = members.map((id) => [id]);
      } else {
        const byReach = new Map();
        (event.member_observations || []).forEach((obs) => {
          const key = obs.reach_id || `UNASSIGNED:${obs.candidate_id}`;
          if (!byReach.has(key)) byReach.set(key, []);
          byReach.get(key).push(obs.candidate_id);
        });
        groups = [...byReach.values()];
      }
      if (groups.length < 2) throw new Error("当前分组无法拆成两个子组");
      return {decision, reason, edit_items: {split_groups: groups}};
    }
    return {decision, reason, edit_items: {}};
  }

  async function loadDetail(eventId) {
    state.currentId = eventId;
    renderList();
    $("rj-detail").classList.add("rj-loading");
    try {
      const detail = await api(`/api/river/joint-events/${encodeURIComponent(eventId)}`);
      state.detail = detail;
      renderDetail(detail);
    } catch (error) {
      $("rj-detail").innerHTML = `<p class="rj-empty">${esc(error.message)}</p>`;
    } finally {
      $("rj-detail").classList.remove("rj-loading");
    }
  }

  function summarizeGroup(draft) {
    return {
      event_id: draft.event_id, run_id: draft.run_id, scene_id: draft.scene_id,
      captured_at: draft.captured_at, relation_state: draft.relation_state,
      status: draft.status, version: draft.version, members: draft.members,
      reach_ids: draft.reach_ids, topology_version: draft.topology_version,
      execution_source: draft.execution_source, created_at: draft.created_at,
      updated_at: draft.updated_at, member_count: (draft.members || []).length,
    };
  }

  async function generate() {
    const button = $("rj-generate");
    button.disabled = true;
    const old = button.textContent;
    button.textContent = "生成中…";
    setHint("正在按拓扑与时间门生成会商单；AgentArts 不可用会自动回退。");
    try {
      const payload = await api("/api/river/joint-events", {
        method: "POST",
        body: JSON.stringify({use_agentarts: $("rj-agent").checked}),
      });
      if (payload.status === "no_data") {
        setHint(payload.note || "没有可用候选。");
        return;
      }
      state.groups = (payload.groups || []).map(summarizeGroup);
      setText("rj-run", payload.run_id);
      const topology = payload.topology || {};
      setText("rj-topo", topology.verified ? "已核定" : "草案");
      $("rj-topo-chip").className = `rj-chip ${topology.verified ? "ok" : "warn"}`;
      const notes = payload.notes || [];
      setHint(notes.join(" ") || "生成完成。");
      renderList();
      if (state.groups.length) await loadDetail(state.groups[0].event_id);
    } catch (error) {
      setHint(`生成失败：${error.message}`);
    } finally {
      button.disabled = false;
      button.textContent = old;
    }
  }

  async function refreshList() {
    try {
      const payload = await api("/api/river/joint-events?limit=100");
      state.groups = payload.items || [];
      renderList();
      if (!state.currentId && state.groups.length) await loadDetail(state.groups[0].event_id);
    } catch (error) {
      setHint(`读取失败：${error.message}`);
    }
  }

  async function refreshTopology() {
    try {
      const payload = await api("/api/river/joint-events/topology");
      const topology = payload.topology || {};
      state.topology = topology;
      setText("rj-topo", topology.verified ? "已核定" : (topology.network_version || "无"));
      $("rj-topo-chip").className = `rj-chip ${topology.verified ? "ok" : "warn"}`;
      $("rj-topo-chip").title = topology.note || "";
    } catch (error) {
      setText("rj-topo", "读取失败");
    }
  }

  function bindReview() {
    $("rj-decision").addEventListener("change", () => {
      const decision = $("rj-decision").value;
      $("rj-edit-box").hidden = decision !== "edit";
      $("rj-split-box").hidden = decision !== "split";
    });
    $("rj-review").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!state.detail) return;
      const decision = $("rj-decision").value;
      const msg = $("rj-review-msg");
      msg.textContent = "提交中…";
      try {
        const payload = reviewPayload(state.detail.event, decision);
        payload.idempotency_key = (crypto.randomUUID && crypto.randomUUID()) ||
          `rj-${Date.now()}-${Math.random().toString(16).slice(2)}`;
        await api(`/api/river/joint-events/${encodeURIComponent(state.currentId)}/review`, {
          method: "POST", body: JSON.stringify(payload),
        });
        msg.textContent = "已写入";
        await refreshList();
        await loadDetail(state.currentId);
      } catch (error) {
        msg.textContent = error.message;
      }
    });
  }

  async function ensureSession() {
    try {
      const status = await api("/api/auth/me");
      if (status.authenticated) {
        state.user = status.user;
        return true;
      }
    } catch (error) {
      // 继续尝试入口免密登录。
    }
    try {
      const login = await api("/api/auth/gate-login", {method: "POST"});
      state.user = login.user || null;
      return true;
    } catch (error) {
      return false;
    }
  }

  function updateVerifyButton() {
    const role = state.user && state.user.role;
    $("rj-verify-topo").hidden = !["admin", "commander", "reviewer"].includes(role);
  }

  function bindTopologyDialog() {
    $("rj-verify-topo").addEventListener("click", () => {
      const topology = state.topology || {};
      $("rj-topo-version").textContent = `拓扑版本：${topology.network_version || "—"} · ` +
        `核定状态：${topology.verified ? "已核定" : "草案"}`;
      $("rj-topo-msg").textContent = "";
      if (topology.verified) $("rj-topo-msg").textContent = "该版本已经核定；如需复核请重新生成草案。";
      $("rj-topo-dialog").showModal();
    });
    $("rj-topo-cancel").addEventListener("click", () => $("rj-topo-dialog").close());
    $("rj-topo-submit").addEventListener("click", async () => {
      const network = (state.topology || {}).network_version;
      if (!network) {
        $("rj-topo-msg").textContent = "未读取到拓扑版本。";
        return;
      }
      const payload = {
        network_version: network,
        confirm_flow: $("rj-confirm-flow").checked,
        confirm_split: $("rj-confirm-split").checked,
        confirm_assignment: $("rj-confirm-assignment").checked,
        barriers: $("rj-topo-barriers").value,
        tributaries: $("rj-topo-tributaries").value,
        note: $("rj-topo-note").value.trim(),
      };
      if (!(payload.confirm_flow && payload.confirm_split && payload.confirm_assignment)) {
        $("rj-topo-msg").textContent = "三项核对必须全部确认。";
        return;
      }
      $("rj-topo-msg").textContent = "提交中…";
      try {
        await api("/api/river/joint-events/topology/verify", {
          method: "POST", body: JSON.stringify(payload),
        });
        $("rj-topo-dialog").close();
        await refreshTopology();
        setHint("拓扑已核定。点击「生成会商单」重新生成跨段建议。");
      } catch (error) {
        $("rj-topo-msg").textContent = error.message;
      }
    });
  }

  document.addEventListener("DOMContentLoaded", async () => {
    bindReview();
    bindTopologyDialog();
    $("rj-generate").addEventListener("click", generate);
    $("rj-refresh").addEventListener("click", refreshList);
    initMap();
    const ready = await ensureSession();
    if (!ready) {
      $("rj-hint").textContent = "未取得工作台会话，请从站点入口口令重新进入。";
      return;
    }
    updateVerifyButton();
    await refreshTopology();
    await refreshList();
  });
})();