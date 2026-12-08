// 高分复核工作台：队列 / 前后卷帘 / 预标注 / 结构化判读 / 批次提交 L7。
// 单独文件挂载，避免把主工作区 IIFE 撑大；所有写操作走后端鉴权与审计。
(function () {
  "use strict";

  const FACTORS = ["F02", "F04", "F05", "F06", "F07", "F13"];
  const STRENGTHS = ["", 0, 0.33, 0.67, 1.0];
  const FACTOR_LABEL = {
    F02: "F02 采掘台阶/坑缘",
    F04: "F04 堆料/设施",
    F05: "F05 裸地扩张",
    F06: "F06 新增便道",
    F07: "F07 船机/机械",
    F13: "F13 老坑复采",
  };
  const REASONS = {
    mining: ["MINE_PIT", "MINE_STOCKPILE", "MINE_ROAD_EXPAND", "MINE_REMINING"],
    river: ["RIVER_SAND_BEACH", "RIVER_SAND_DREDGER", "RIVER_ENCROACH",
      "RIVER_WATER_POLLUTION"],
    negative: ["AGRI_CLEARING", "GREENHOUSE", "CONSTRUCTION", "NATURAL_BARE",
      "HYDRO_LOW_WATER", "LEGAL_DREDGING"],
  };
  const state = {
    items: [],
    current: null,
    domain: "",
    status: "",
    factors: {},
    label: null,
    reason: "",
    jobTimer: null,
  };

  const $ = (id) => document.getElementById(id);
  const esc = (value) => String(value == null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");

  function toast(message) {
    const el = $("yw-toast");
    if (!el) { console.log(message); return; }
    el.textContent = message;
    el.classList.add("show");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.remove("show"), 3600);
  }

  async function api(path, options) {
    const opt = Object.assign({ credentials: "same-origin", headers: {} }, options || {});
    opt.headers = Object.assign({ Accept: "application/json" }, opt.headers || {});
    if (opt.body && typeof opt.body !== "string") {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(opt.body);
    }
    const res = await fetch(path, opt);
    let data = null;
    try { data = await res.json(); } catch (_) { /* 非 JSON 响应 */ }
    if (!res.ok) {
      const detail = data && (data.detail || data.message);
      throw new Error(typeof detail === "string" ? detail : "请求失败 " + res.status);
    }
    return data;
  }

  function buildDrawer() {
    if ($("yw-highres")) return;
    const html =
      '<div class="yw-hr-drawer" id="yw-highres" hidden>' +
      '<div class="yw-hr-mask" data-hr-close></div>' +
      '<aside class="yw-hr-panel" role="dialog" aria-modal="true" aria-label="高分复核台">' +
      '<header class="yw-hr-panel-head"><div><h2>高分复核台</h2>' +
      '<p id="yw-hr-sub">选择批次中的事件，完成人工判读后提交 L7</p></div>' +
      '<button type="button" class="yw-btn small" data-hr-close>关闭</button></header>' +
      '<div class="yw-hr-toolbar">' +
      '<select id="yw-hr-domain"><option value="">全部通道</option>' +
      '<option value="mining">露天采矿</option><option value="river">河道采砂</option></select>' +
      '<select id="yw-hr-status"><option value="">全部状态</option>' +
      '<option value="awaiting_review">待复核</option><option value="review_draft">草稿</option>' +
      '<option value="reviewed">已复核</option><option value="committed_l7">已入 L7</option></select>' +
      '<button type="button" class="yw-btn small" id="yw-hr-refresh">刷新</button>' +
      '<button type="button" class="yw-btn small primary" id="yw-hr-commit">批次提交入 L7 并重算</button>' +
      "</div>" +
      '<div class="yw-hr-grid">' +
      '<div class="yw-hr-list" id="yw-hr-list" role="list"></div>' +
      '<div class="yw-hr-viewer" id="yw-hr-viewer"><p class="yw-note">左侧选择待复核事件。</p></div>' +
      '<div class="yw-hr-form" id="yw-hr-form"><p class="yw-note">先选择事件，再填写判读。</p></div>' +
      "</div></aside></div>";
    document.body.insertAdjacentHTML("beforeend", html);
    $("yw-hr-domain").addEventListener("change", (e) => { state.domain = e.target.value; loadQueue(); });
    $("yw-hr-status").addEventListener("change", (e) => { state.status = e.target.value; loadQueue(); });
    $("yw-hr-refresh").addEventListener("click", loadQueue);
    $("yw-hr-commit").addEventListener("click", commitRun);
    document.querySelectorAll("[data-hr-close]").forEach((el) =>
      el.addEventListener("click", close));
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !$("yw-highres").hidden) close();
    });
  }

  function open(eventId, runId) {
    buildDrawer();
    $("yw-highres").hidden = false;
    document.body.classList.add("yw-hr-lock");
    loadQueue().then(() => {
      if (eventId) {
        const item = state.items.find((x) => x.event_id === eventId
          && (!runId || x.run_id === runId)) || state.items.find((x) => x.event_id === eventId);
        if (item) selectItem(item);
      }
    });
  }

  function close() {
    const el = $("yw-highres");
    if (el) el.hidden = true;
    document.body.classList.remove("yw-hr-lock");
  }

  async function loadQueue() {
    if (!state.items.length) $("yw-hr-list").innerHTML = '<p class="yw-note">读取中…</p>';
    const params = new URLSearchParams();
    if (state.domain) params.set("domain", state.domain);
    if (state.status) params.set("status", state.status);
    try {
      const data = await api("/api/yantai/highres/queue?" + params.toString());
      state.items = data.items || [];
      renderList();
      const count = $("yw-highres-count");
      if (count) {
        const waiting = state.items.filter((x) => x.status === "awaiting_review").length;
        count.textContent = waiting ? String(waiting) : "";
        count.hidden = !waiting;
      }
      $("yw-hr-sub").textContent = "共 " + state.items.length + " 个高分事件；待复核 "
        + state.items.filter((x) => x.status === "awaiting_review").length + " 个";
    } catch (err) {
      $("yw-hr-list").innerHTML = '<p class="yw-note">读取失败：' + esc(err.message) + "</p>";
    }
  }

  function statusTag(status) {
    const label = {
      awaiting_review: "待复核", review_draft: "草稿", reviewed: "已复核",
      committed_l7: "已入 L7", fused_published: "已发布",
    }[status] || status;
    return '<span class="yw-hr-status ' + esc(status) + '">' + esc(label) + "</span>";
  }

  function renderList() {
    if (!state.items.length) {
      $("yw-hr-list").innerHTML = '<p class="yw-note">没有符合条件的高分事件。</p>';
      return;
    }
    $("yw-hr-list").innerHTML = state.items.map((item) =>
      '<button type="button" class="yw-hr-item' +
      (state.current && state.current.event_id === item.event_id
        && state.current.run_id === item.run_id ? " active" : "") +
      '" data-hr-item="' + esc(item.event_id) + '" data-run="' + esc(item.run_id) + '">' +
      '<b>' + esc(item.event_id) + "</b>" + statusTag(item.status) +
      '<span>' + esc(item.domain === "river" ? "河道采砂" : "露天采矿") + " · " +
      esc(item.sensor || "传感器未知") + " · " +
      (item.sensor_gsd_m == null ? "GSD 未知" : esc(item.sensor_gsd_m) + " m") + "</span>" +
      '<span>前 ' + esc(item.capture_date_before || "—") + " / 后 " +
      esc(item.capture_date_after || "—") + "</span></button>").join("");
    $("yw-hr-list").querySelectorAll("[data-hr-item]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = state.items.find((x) => x.event_id === btn.dataset.hrItem
          && x.run_id === btn.dataset.run);
        if (item) selectItem(item);
      });
    });
  }

  function selectItem(item) {
    state.current = item;
    state.factors = Object.assign({}, (item.review || {}).factors_json || {});
    state.label = (item.review || {}).label || null;
    state.reason = (item.review || {}).reason_code || "";
    renderList();
    renderViewer(item);
    renderForm(item);
  }

  function renderViewer(item) {
    const urls = item.urls || {};
    const reg = item.registration || {};
    const pre = item.pre_annotations || {};
    const regBadge = reg.error_px == null
      ? '<span class="yw-hr-badge">配准未评估</span>'
      : (Number(reg.error_px) <= 1
        ? '<span class="yw-hr-badge ok">配准通过 ' + esc(reg.error_px) + " px</span>"
        : '<span class="yw-hr-badge warn">Q01 配准超差 ' + esc(reg.error_px) + " px</span>");
    let compare = '<p class="yw-note">该事件尚无前后切片。</p>';
    if (urls.before_hr && urls.after_hr) {
      compare = '<div class="yw-hr-swipe" style="--split:50%">' +
        '<img class="yw-hr-after" src="' + esc(urls.after_hr) + '" alt="变化后高分切片"' +
        ' data-after-url="' + esc(urls.after_hr) + '" data-pre-url="' + esc(urls.preannotated || "") + '">' +
        '<img class="yw-hr-before" src="' + esc(urls.before_hr) + '" alt="变化前高分切片">' +
        '<input type="range" min="0" max="100" value="50" step="1" class="yw-hr-split" aria-label="高分前后卷帘">' +
        "</div>" +
        '<div class="yw-hr-caption"><span>变化前 · ' + esc(item.capture_date_before || "日期未知") +
        "</span><span>变化后 · " + esc(item.capture_date_after || "日期未知") + "</span></div>";
    }
    const assist = [];
    if ((pre.f02_shadow || {}).max_depth_m != null) {
      assist.push("F02 阴影垂高 中位 " + pre.f02_shadow.median_depth_m + " / 最大 "
        + pre.f02_shadow.max_depth_m + " m");
    }
    if ((pre.f06_road || {}).new_road_ratio != null) {
      assist.push("F06 新增便道占比 " + (Number(pre.f06_road.new_road_ratio) * 100).toFixed(1) + "%");
    }
    if ((pre.f07_targets || {}).allowed) {
      assist.push("F07 预检框 " + (pre.f07_targets.box_count || 0) + " 个");
    } else if (pre.f07_targets) {
      assist.push("F07 禁用：GSD>1.0 m 或未知");
    }
    $("yw-hr-viewer").innerHTML =
      '<div class="yw-hr-viewer-head">' + statusTag(item.status) + regBadge +
      '<span class="yw-hr-kv">' + esc(item.sensor || "传感器未知") + " · " +
      (item.sensor_gsd_m == null ? "GSD 未知" : esc(item.sensor_gsd_m) + " m") +
      " · " + esc(item.domain === "river" ? "河道" : "采矿") + "</span></div>" +
      compare +
      (urls.preannotated
        ? '<label class="yw-hr-toggle"><input type="checkbox" id="yw-hr-pre-toggle"> 叠加机器预标注（阴影/便道/船机框）</label>'
        : "") +
      (assist.length ? '<p class="yw-note">预标注：' + esc(assist.join(" · ")) + "</p>" : "") +
      '<p class="yw-note">' + esc(reg.note || "配准误差 >1 px 时仅降权高分因子，不否决光学主序。") + "</p>";
    const input = $("yw-hr-viewer").querySelector(".yw-hr-split");
    const box = $("yw-hr-viewer").querySelector(".yw-hr-swipe");
    if (input && box) {
      input.addEventListener("input", () => box.style.setProperty("--split", input.value + "%"));
    }
    const toggle = $("yw-hr-pre-toggle");
    if (toggle) {
      toggle.addEventListener("change", () => {
        const img = $("yw-hr-viewer").querySelector(".yw-hr-after");
        if (!img) return;
        img.src = toggle.checked && img.dataset.preUrl ? img.dataset.preUrl : img.dataset.afterUrl;
      });
    }
  }

  function factorButtons(fid, item) {
    const disabled = fid === "F07" && !item.f07_allowed;
    const value = state.factors[fid];
    return '<div class="yw-hr-factor' + (disabled ? " disabled" : "") + '" data-factor="' + fid + '">' +
      "<b>" + esc(FACTOR_LABEL[fid]) + "</b>" +
      '<div class="yw-hr-strengths">' + STRENGTHS.map((s) => {
        const label = s === "" ? "未判" : String(s);
        const active = (s === "" && (value == null)) || (s !== "" && Number(value) === Number(s));
        return '<button type="button" data-strength="' + esc(s) + '"' +
          (active ? ' class="active"' : "") + (disabled ? " disabled" : "") + ">" + label + "</button>";
      }).join("") + "</div>" +
      (disabled ? '<em class="yw-note">需 ≤1.0 m 亚米影像，当前保持 null</em>' : "") + "</div>";
  }

  function renderForm(item) {
    const domain = item.domain === "river" ? "river" : "mining";
    const reasons = REASONS[domain].concat(REASONS.negative);
    $("yw-hr-form").innerHTML =
      '<div class="yw-hr-form-head"><h3>' + esc(item.event_id) + "</h3>" +
      '<span class="yw-note">批次 ' + esc(item.run_id) + "</span></div>" +
      FACTORS.map((fid) => factorButtons(fid, item)).join("") +
      '<div class="yw-hr-choice"><b>判读结论</b><div class="yw-hr-options">' +
      [["confirmed", "确认采掘/采砂"], ["excluded", "排除误报"], ["inconclusive", "无法判定"]]
        .map(([value, label]) => '<button type="button" data-label="' + value + '"' +
          (state.label === value ? ' class="active"' : "") + ">" + label + "</button>").join("") +
      "</div></div>" +
      '<div class="yw-hr-choice"><b>细类原因码</b><select id="yw-hr-reason"><option value="">未选择</option>' +
      reasons.map((code) => '<option value="' + code + '"' +
        (state.reason === code ? " selected" : "") + ">" + code + "</option>").join("") +
      "</select></div>" +
      '<textarea id="yw-hr-note" placeholder="判读备注：台阶/便道/船机位置、影像清晰度、疑点">' +
      esc((item.review || {}).note || "") + "</textarea>" +
      '<div class="yw-hr-actions"><button type="button" class="yw-btn small" id="yw-hr-save-draft">保存草稿</button>' +
      '<button type="button" class="yw-btn small primary" id="yw-hr-save">保存判读</button></div>' +
      '<p class="yw-note" id="yw-hr-save-state"></p>';
    $("yw-hr-form").querySelectorAll("[data-factor]").forEach((group) => {
      const fid = group.dataset.factor;
      group.querySelectorAll("[data-strength]").forEach((btn) => {
        btn.addEventListener("click", () => {
          group.querySelectorAll("[data-strength]").forEach((x) => x.classList.remove("active"));
          btn.classList.add("active");
          const raw = btn.dataset.strength;
          if (raw === "") delete state.factors[fid];
          else state.factors[fid] = Number(raw);
        });
      });
    });
    $("yw-hr-form").querySelectorAll("[data-label]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.label = state.label === btn.dataset.label ? null : btn.dataset.label;
        renderForm(state.current);
      });
    });
    $("yw-hr-save-draft").addEventListener("click", () => save("review_draft"));
    $("yw-hr-save").addEventListener("click", () => save("reviewed"));
  }

  async function save(status) {
    const item = state.current;
    if (!item) return;
    const noteEl = $("yw-hr-note");
    const reasonEl = $("yw-hr-reason");
    const body = {
      run_id: item.run_id,
      status,
      factors: state.factors,
      label: state.label,
      reason_code: reasonEl ? (reasonEl.value || null) : null,
      note: noteEl ? (noteEl.value || null) : null,
      write_to_samples: status === "reviewed",
    };
    if (status === "reviewed" && !body.label) {
      toast("请先选择判读结论（确认/排除/无法判定）");
      return;
    }
    const out = $("yw-hr-save-state");
    if (out) out.textContent = "保存中…";
    try {
      const data = await api("/api/yantai/highres/items/" + encodeURIComponent(item.event_id) + "/review", {
        method: "POST", body,
      });
      const idx = state.items.findIndex((x) => x.event_id === item.event_id
        && x.run_id === item.run_id);
      if (idx >= 0) state.items[idx] = data.item;
      state.current = data.item;
      renderList();
      renderViewer(data.item);
      renderForm(data.item);
      toast(status === "reviewed" ? "判读已保存（reviewed）" : "草稿已保存");
    } catch (err) {
      if (out) out.textContent = "保存失败：" + err.message;
      toast("保存失败：" + err.message);
    }
  }

  async function commitRun() {
    const runId = state.current && state.current.run_id;
    if (!runId) { toast("先选择一个高分批次中的事件"); return; }
    try {
      const data = await api("/api/yantai/highres/runs/" + encodeURIComponent(runId) + "/commit", {
        method: "POST", body: {},
      });
      toast("已提交 L7 门禁任务：" + (data.job && data.job.job_id || ""));
      pollJob((data.job || {}).job_id);
    } catch (err) {
      toast("提交失败：" + err.message);
    }
  }

  function pollJob(jobId) {
    if (!jobId) return;
    clearInterval(state.jobTimer);
    const sub = $("yw-hr-sub");
    state.jobTimer = setInterval(async () => {
      try {
        const job = await api("/api/yantai/layers/jobs/" + encodeURIComponent(jobId));
        const stage = job.stage || job.status;
        if (sub) sub.textContent = "提交任务 " + jobId + " · " + stage;
        if (job.status === "succeeded" || job.status === "failed") {
          clearInterval(state.jobTimer);
          if (sub) sub.textContent = job.status === "succeeded"
            ? "已提交入 L7 并触发重算" : "提交失败：" + ((job.result || {}).error || "");
          toast(job.status === "succeeded" ? "L7 已激活，重算已触发" : "提交失败");
          loadQueue();
        }
      } catch (err) {
        clearInterval(state.jobTimer);
        if (sub) sub.textContent = "任务状态读取失败：" + err.message;
      }
    }, 2000);
  }

  document.addEventListener("click", (e) => {
    const btn = e.target.closest && e.target.closest("[data-highres-open]");
    if (!btn) return;
    e.preventDefault();
    open(btn.dataset.eventId, btn.dataset.runId);
  });

  document.addEventListener("DOMContentLoaded", () => {
    const navBtn = $("yw-highres-open");
    if (navBtn) navBtn.addEventListener("click", (e) => { e.preventDefault(); open(); });
  });

  window.YantaiHighres = { open, close, reload: loadQueue };
})();