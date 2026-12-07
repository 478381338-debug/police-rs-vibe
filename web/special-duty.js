/* 专项勤务：活动安保与线性巡护，直接调用真实路网/风险格网接口。 */
(function () {
  "use strict";

  function $(id) { return document.getElementById(id); }

  function api(path, body) {
    return fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body),
    }).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        if (!res.ok) {
          var err = new Error((data && (data.detail || data.message)) || ("请求失败 " + res.status));
          err.status = res.status;
          throw err;
        }
        return data;
      });
    });
  }

  function esc(v) {
    return String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function formData(form) {
    var out = {};
    new FormData(form).forEach(function (value, key) {
      out[key] = value;
    });
    ["lon", "lat", "people", "start_lon", "start_lat", "end_lon", "end_lat", "buffer_km", "sample_km", "radius_km"]
      .forEach(function (k) { if (k in out) out[k] = Number(out[k]); });
    return out;
  }

  function fail(box, err) {
    box.innerHTML = '<p class="hint" style="color:#ff9b95">' +
      (err.status === 401 ? "专项勤务需登录案件办理后使用。" : "计算失败：" + esc(err.message)) + "</p>";
  }

  function eventResult(data) {
    var s = data.summary || {};
    return "<b>" + esc((data.event || {}).name || "活动安保") + "</b><br>" +
      "圈层：" + (data.rings || []).map(function (r) {
        return esc(r.name) + " " + esc(r.radius_km) + " km";
      }).join(" / ") + "<br>" +
      "圈内警务设施 <b>" + (s.police_within_outer || 0) + "</b> 处 · 历史高发点 <b>" +
      (s.hotspots_within || 0) + "</b> 处 · 风险格网 <b>" + (s.risk_cells_within || 0) + "</b> 格<br>" +
      "建议警力：核心 <b>" + (s.suggested_core_posts || 0) + "</b> 岗 · 交通 <b>" +
      (s.suggested_traffic_posts || 0) + "</b> 岗 · 合计 <b>" + (s.suggested_total_posts || 0) + "</b> 岗";
  }

  function linearResult(data) {
    var st = data.stats || {};
    return "<b>" + esc(data.title || "线性巡护") + "</b><br>" +
      "走廊长度 <b>" + esc(st.route_km) + " km</b> · 采样点 <b>" + esc(st.samples) + "</b> · 路网模式 <b>" +
      esc(data.mode === "osrm" ? "真实路网" : "直线估算") + "</b><br>" +
      "沿线高发点 <b>" + (data.hotspots_near || (data.near_hotspots || []).length || 0) +
      "</b> 处 · 风险格网 <b>" + (data.risk_cells_near || (data.near_risk_cells || []).length || 0) + "</b> 格";
  }

  function bind(formId, path, render) {
    var form = $(formId);
    if (!form) return;
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var box = $("special-result");
      box.innerHTML = '<p class="hint">正在按真实路网与风险格网计算…</p>';
      api(path, formData(form)).then(function (data) {
        box.innerHTML = render(data);
      }).catch(function (err) { fail(box, err); });
    });
  }

  bind("special-event-form", "/api/operations/event", eventResult);
  bind("special-linear-form", "/api/operations/linear", linearResult);

  if (new URLSearchParams(location.search).get("view") === "special") {
    var panel = $("special-panel");
    if (panel) {
      panel.classList.add("is-focus");
      setTimeout(function () { panel.scrollIntoView({ behavior: "smooth", block: "center" }); }, 150);
    }
  }
})();