/* 实体胶囊 + 悬停预览浮卡 + 点击跳转。
 * 视觉规则：中文业务名为主，末尾浅灰 11px 保留编号；技术原值放 data-tech-*。
 * 交互规则：悬停 180ms 出卡，移入浮卡不消失，移出 200ms 收起；点击胶囊整页跳转，
 * Ctrl/Cmd/Shift+点击或浮卡「新窗口打开」走新标签页。 */
(function () {
  "use strict";

  var GL = window.SiteGlossary || {
    humanize: function (t) { return String(t == null ? "" : t); },
    tool: function () { return "平台只读工具"; },
    layer: function () { return null; },
    slotId: function () { return ""; },
    term: function () { return null; },
    priority: function () { return "资料待补"; }
  };

  var TOKEN_RE = new RegExp(
    "(^|[^A-Za-z0-9-])(" +
      "(?:YT|HZ)-E-\\d{4}-\\d{3}" +
      "|RIV-[A-Z]{2,8}-\\d{8}-\\d{3,6}" +
      "|NRT-\\d{8}-[A-Z]{2,12}-\\d{3}" +
      "|GEE-[A-Z]-[A-Za-z0-9]{2,16}-\\d{3,6}" +
      "|CASE-[A-Za-z0-9-]{4,}" +
      "|YT-[A-Z]{1,5}-[A-Za-z0-9-]{4,32}" +
      "|L[1-8]_[a-z0-9_]+" +
      "|L[1-8]" +
      "|P0[0-9]" +
      "|P[1-3]" +
      "|F0[267]|N0[12]|Q01|BC[1-6]|ΔBSI|LOS|GSD|CUSUM|AHP" +
    ")(?![A-Za-z0-9-])", "g"
  );

  var SKIP_TAGS = { SCRIPT: 1, STYLE: 1, TEXTAREA: 1, INPUT: 1, SELECT: 1, OPTION: 1, PRE: 1, CODE: 1, SVG: 1 };
  var cache = new Map();
  var pending = new Map();
  var pop = null;
  var currentPill = null;
  var showTimer = null;
  var hideTimer = null;
  var scanTimer = null;

  var SITE_TARGETS = {
    p07: "/yantai/p07",
    river: "/river-joint",
    audit: "/yantai/audit",
    aircase: "/aircase",
    workspace: "/workspace",
    agent: "/agent"
  };

  function closest(el, selector) {
    while (el && el.nodeType === 1) {
      if (el.matches && el.matches(selector)) return el;
      el = el.parentElement;
    }
    return null;
  }

  function classify(token) {
    var text = String(token || "");
    if (/^CASE-/i.test(text)) return "case";
    if (/^(?:YT|HZ|RIV|NRT|GEE)-/i.test(text)) return "event";
    if (/^L[1-8]/i.test(text)) return "layer";
    if (/^P0\d$/i.test(text)) return "site";
    if (GL.term(text)) return "term";
    return "";
  }

  function entityId(type, token) {
    if (type === "layer") return GL.slotId(token) || token;
    if (type === "site") return String(token).toLowerCase();
    if (type === "event" || type === "case") return String(token).toUpperCase();
    return String(token).toUpperCase();
  }

  function defaultTitle(type, token) {
    if (type === "layer") {
      var layer = GL.layer(token);
      if (layer) return layer.label;
    }
    if (type === "term") {
      var term = GL.term(token);
      if (term) return term.title;
    }
    if (type === "site") return "重点采矿样区";
    return { event: "预警事件", case: "案件", legal: "法条" }[type] || "业务对象";
  }

  function defaultTarget(type, id) {
    if (type === "event") return "/yantai?event_id=" + encodeURIComponent(id);
    if (type === "case") return "/workspace?case=" + encodeURIComponent(id);
    if (type === "layer") return "/?open=layers&slot=" + encodeURIComponent(id);
    if (type === "site") return SITE_TARGETS[id] || "";
    return "";
  }

  function trimCache() {
    if (cache.size <= 200) return;
    var keys = Array.from(cache.keys()).slice(0, cache.size - 200);
    keys.forEach(function (key) { cache.delete(key); });
  }

  function fetchPreview(type, id) {
    var key = type + ":" + id;
    var hit = cache.get(key);
    if (hit && Date.now() - hit.ts < 60000) {
      hit.ts = Date.now();
      return Promise.resolve(hit.data);
    }
    if (pending.has(key)) return pending.get(key);
    var url = "/api/entity/preview?type=" + encodeURIComponent(type) + "&id=" + encodeURIComponent(id);
    var promise = fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) {
        if (!res.ok) throw new Error("preview " + res.status);
        return res.json();
      })
      .then(function (data) {
        if (data && data.ok) {
          cache.set(key, { ts: Date.now(), data: data });
          trimCache();
        }
        return data && data.ok ? data : null;
      })
      .catch(function () { return null; })
      .finally(function () { pending.delete(key); });
    pending.set(key, promise);
    return promise;
  }

  function makeName(type, token) {
    var span = document.createElement("span");
    span.className = "ent-name";
    span.textContent = defaultTitle(type, token);
    return span;
  }

  function refreshPill(pill, allowFetch) {
    var type = pill.getAttribute("data-entity-type");
    var id = pill.getAttribute("data-entity-id");
    if (!type || !id) return;
    var cached = cache.get(type + ":" + id);
    if (!cached) {
      if (!allowFetch) return;
      fetchPreview(type, id).then(function (data) {
        if (data) applyPreview(pill, data);
      });
      return;
    }
    applyPreview(pill, cached.data);
  }

  function applyPreview(pill, data) {
    var id = pill.getAttribute("data-entity-id");
    var name = pill.querySelector(".ent-name");
    var title = cleanTitle(String(data.title || ""), id);
    if (title.length > 18) title = title.slice(0, 18) + "…";
    if (name && title) name.textContent = title;
    if (data.status) pill.setAttribute("title", (data.title || title) + " · " + data.status);
    pill.setAttribute("data-entity-title", data.title || "");
    if (data.target_url) pill.setAttribute("data-entity-target", data.target_url);
    pill.classList.add("ent-ready");
  }

  function makePill(type, id, token) {
    var pill = document.createElement("span");
    pill.className = "ent-pill";
    pill.setAttribute("role", "button");
    pill.setAttribute("tabindex", "0");
    pill.setAttribute("data-entity-type", type);
    pill.setAttribute("data-entity-id", id);
    pill.setAttribute("data-entity-token", token);
    pill.setAttribute("title", "悬停查看摘要，点击进入业务页");
    pill.appendChild(makeName(type, token));
    var code = document.createElement("span");
    code.className = "ent-id";
    code.textContent = token;
    pill.appendChild(code);
    refreshPill(pill, false);
    return pill;
  }

  function enhanceExplicit(root) {
    var nodes = root.querySelectorAll ? root.querySelectorAll("[data-entity-type][data-entity-id]:not([data-ent-ready])") : [];
    Array.prototype.forEach.call(nodes, function (el) {
      var type = el.getAttribute("data-entity-type");
      var id = el.getAttribute("data-entity-id");
      if (!type || !id || el.classList.contains("ent-pill")) return;
      el.setAttribute("data-ent-ready", "1");
      el.classList.add("ent-pill");
      el.setAttribute("role", "button");
      el.setAttribute("tabindex", "0");
      var label = el.getAttribute("data-entity-label") || "";
      el.textContent = "";
      var name = document.createElement("span");
      name.className = "ent-name";
      name.textContent = GL.humanize(cleanTitle(label, id)) || defaultTitle(type, id);
      el.appendChild(name);
      if (el.getAttribute("data-entity-hide-id") !== "1") {
        var code = document.createElement("span");
        code.className = "ent-id";
        code.textContent = id;
        el.appendChild(code);
      }
      refreshPill(el, false);
    });
  }

  function shouldSkip(node) {
    var parent = node.parentElement;
    if (!parent) return true;
    if (SKIP_TAGS[parent.tagName]) return true;
    if (closest(parent, "[data-no-entity], .ent-pop, .ent-pill, .at-tech, .agent-tool, .agent-provenance, .agent-handoff-tools")) return true;
    if (closest(parent, "a, button") && !closest(parent, "[data-entity-allow]")) return true;
    return false;
  }

  function scanText(root) {
    if (!root || root.nodeType !== 1 && root.nodeType !== 9) return;
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: function (node) {
        var text = node.nodeValue || "";
        if (!text || text.length < 3 || shouldSkip(node)) return NodeFilter.FILTER_REJECT;
        TOKEN_RE.lastIndex = 0;
        return TOKEN_RE.test(text) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
      }
    });
    var nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach(function (node) {
      var text = node.nodeValue || "";
      TOKEN_RE.lastIndex = 0;
      var match;
      var cursor = 0;
      var frag = null;
      while ((match = TOKEN_RE.exec(text))) {
        var token = match[2];
        var type = classify(token);
        if (!type) continue;
        var start = match.index + match[1].length;
        var end = start + token.length;
        if (!frag) frag = document.createDocumentFragment();
        if (start > cursor) frag.appendChild(document.createTextNode(text.slice(cursor, start)));
        frag.appendChild(makePill(type, entityId(type, token), token));
        cursor = end;
      }
      if (frag) {
        if (cursor < text.length) frag.appendChild(document.createTextNode(text.slice(cursor)));
        if (node.parentNode) node.parentNode.replaceChild(frag, node);
      }
    });
  }

  function enhance(root) {
    var scope = root || document.body;
    if (!scope) return;
    enhanceExplicit(scope);
    scanText(scope);
  }

  function scheduleEnhance() {
    if (scanTimer) return;
    scanTimer = setTimeout(function () {
      scanTimer = null;
      enhance(document.body);
    }, 320);
  }

  function ensurePop() {
    if (pop) return pop;
    pop = document.createElement("div");
    pop.className = "ent-pop";
    pop.setAttribute("role", "dialog");
    pop.setAttribute("aria-label", "实体信息预览");
    pop.hidden = true;
    document.body.appendChild(pop);
    pop.addEventListener("mouseenter", function () { clearTimeout(hideTimer); });
    pop.addEventListener("mouseleave", function () { scheduleHide(); });
    pop.addEventListener("click", function (ev) { ev.stopPropagation(); });
    return pop;
  }

  function kvRow(label, value) {
    var row = document.createElement("div");
    row.className = "ent-kv-row";
    var key = document.createElement("span");
    key.className = "ent-kv-key";
    key.textContent = label;
    var val = document.createElement("b");
    val.className = "ent-kv-val";
    val.textContent = GL.humanize(value == null || value === "" ? "—" : value);
    row.append(key, val);
    return row;
  }

  function cleanTitle(text, id) {
    var out = String(text == null ? "" : text);
    var code = String(id || "").toUpperCase();
    if (!code) return out;
    if (out.toUpperCase().indexOf(code) === 0) out = out.slice(code.length).trim();
    if (out.toUpperCase().endsWith(code)) out = out.slice(0, out.length - code.length).trim();
    return out;
  }

  function displayTitle(data, type, id) {
    var text = cleanTitle((data && data.title) || defaultTitle(type, id), id);
    if (text.length > 30) text = text.slice(0, 30) + "…";
    return text;
  }

  function buildPop(data, pill) {
    var box = ensurePop();
    box.textContent = "";
    var type = data ? data.type : pill.getAttribute("data-entity-type");
    var id = data ? data.id : pill.getAttribute("data-entity-id");

    var head = document.createElement("div");
    head.className = "ent-pop-head";
    var kind = document.createElement("span");
    kind.className = "ent-pop-kind " + type;
    kind.textContent = { event: "预警事件", case: "案件", layer: "图层槽位", legal: "法条", site: "专题", term: "专业术语" }[type] || "业务对象";
    head.appendChild(kind);
    if (data && data.status) {
      var status = document.createElement("span");
      status.className = "ent-pop-status";
      status.textContent = GL.humanize(data.status);
      head.appendChild(status);
    }
    box.appendChild(head);

    var title = document.createElement("h4");
    title.className = "ent-pop-title";
    title.textContent = displayTitle(data, type, id);
    if (type !== "legal") {
      var code = document.createElement("span");
      code.className = "ent-pop-id";
      var codeText = id;
      if (type === "layer") codeText = (GL.layer(id) || {}).code || String(id).slice(0, 2);
      if (type === "case" && data && data.summary_kv) {
        var no = data.summary_kv.filter(function (item) { return item.k === "案件号"; })[0];
        if (no && no.v) codeText = no.v;
      }
      code.textContent = codeText;
      title.appendChild(code);
    }
    box.appendChild(title);

    if (data && data.subtitle) {
      var sub = document.createElement("p");
      sub.className = "ent-pop-sub";
      sub.textContent = GL.humanize(data.subtitle);
      box.appendChild(sub);
    }

    if (data && data.summary_kv && data.summary_kv.length) {
      var grid = document.createElement("div");
      grid.className = "ent-pop-kv";
      data.summary_kv.slice(0, 5).forEach(function (item) {
        grid.appendChild(kvRow(item.k || "", item.v));
      });
      box.appendChild(grid);
    } else if (!data) {
      var loading = document.createElement("p");
      loading.className = "ent-pop-loading";
      loading.textContent = "正在读取摘要…";
      box.appendChild(loading);
    }

    var target = (data && data.target_url) || pill.getAttribute("data-entity-target") || defaultTarget(type, id);
    var links = document.createElement("div");
    links.className = "ent-pop-links";
    if (target) {
      var main = document.createElement("a");
      main.className = "ent-pop-main";
      main.href = target;
      main.textContent = type === "case" ? "打开案件办理"
        : type === "layer" ? "打开图层管理"
        : type === "site" ? "进入专题"
        : "查看预警与影像";
      links.appendChild(main);
      var blank = document.createElement("button");
      blank.type = "button";
      blank.className = "ent-pop-blank";
      blank.textContent = "新窗口打开";
      blank.addEventListener("click", function () {
        window.open(target, "_blank", "noopener,noreferrer");
      });
      links.appendChild(blank);
    }
    (data && data.extra_links || []).forEach(function (link) {
      if (!link || !link.url || link.label === "新窗口打开") return;
      var a = document.createElement("a");
      a.className = "ent-pop-extra";
      a.href = link.url;
      a.textContent = link.label;
      links.appendChild(a);
    });
    if (links.childNodes.length) box.appendChild(links);
    box.hidden = false;
    return box;
  }

  function positionPop(pill) {
    if (!pop || pop.hidden) return;
    var rect = pill.getBoundingClientRect();
    var width = pop.offsetWidth || 300;
    var height = pop.offsetHeight || 180;
    var left = Math.min(Math.max(8, rect.left), window.innerWidth - width - 8);
    var top = rect.bottom + 10;
    if (top + height > window.innerHeight - 8) top = Math.max(8, rect.top - height - 10);
    pop.style.left = left + "px";
    pop.style.top = top + "px";
  }

  function showPopover(pill, force) {
    if (!pill || !document.body.contains(pill)) return;
    currentPill = pill;
    var type = pill.getAttribute("data-entity-type");
    var id = pill.getAttribute("data-entity-id");
    var hit = cache.get(type + ":" + id);
    buildPop(hit ? hit.data : null, pill);
    positionPop(pill);
    if (!force) console.debug("entity-hover", type, id);
    var quick = { type: type, id: id, title: (hit && hit.data && hit.data.title) || pill.getAttribute("data-entity-title") || "" };
    if (typeof window.AgentPanelLink === "function") {
      try { window.AgentPanelLink(quick); } catch (_) { /* ignore */ }
    }
    if (!hit) {
      fetchPreview(type, id).then(function (data) {
        if (data && currentPill === pill) {
          applyPreview(pill, data);
          buildPop(data, pill);
          positionPop(pill);
        }
      });
    }
  }

  function scheduleHide() {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(function () {
      if (pop) pop.hidden = true;
      currentPill = null;
    }, 200);
  }

  function hideNow() {
    clearTimeout(showTimer);
    clearTimeout(hideTimer);
    if (pop) pop.hidden = true;
    currentPill = null;
  }

  function pillTarget(pill) {
    var type = pill.getAttribute("data-entity-type");
    var id = pill.getAttribute("data-entity-id");
    var hit = cache.get(type + ":" + id);
    return (hit && hit.data && hit.data.target_url)
      || pill.getAttribute("data-entity-target")
      || defaultTarget(type, id);
  }

  function bind() {
    document.addEventListener("mouseover", function (ev) {
      var pill = closest(ev.target, ".ent-pill");
      if (!pill) return;
      clearTimeout(hideTimer);
      clearTimeout(showTimer);
      showTimer = setTimeout(function () { showPopover(pill); }, 180);
    });
    document.addEventListener("mouseout", function (ev) {
      var pill = closest(ev.target, ".ent-pill");
      if (!pill) return;
      if (pop && ev.relatedTarget && pop.contains(ev.relatedTarget)) return;
      scheduleHide();
    });
    document.addEventListener("focusin", function (ev) {
      var pill = closest(ev.target, ".ent-pill");
      if (pill) showPopover(pill);
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") hideNow();
      if ((ev.key === "Enter" || ev.key === " ") && closest(ev.target, ".ent-pill")) {
        ev.preventDefault();
        var pill = closest(ev.target, ".ent-pill");
        if (pill.getAttribute("data-entity-no-nav") === "1") return;
        var target = pillTarget(pill);
        if (target) window.location.href = target;
      }
    });
    document.addEventListener("click", function (ev) {
      var pill = closest(ev.target, ".ent-pill");
      if (!pill) return;
      if (pill.getAttribute("data-entity-no-nav") === "1") return;
      var target = pillTarget(pill);
      if (!target) return;
      ev.preventDefault();
      if (ev.ctrlKey || ev.metaKey || ev.shiftKey) {
        window.open(target, "_blank", "noopener,noreferrer");
      } else {
        window.location.href = target;
      }
    });
    window.addEventListener("scroll", function () {
      if (currentPill) positionPop(currentPill);
    }, { passive: true });
    window.addEventListener("resize", function () {
      if (currentPill) positionPop(currentPill);
    });
  }

  function prime(entities) {
    (entities || []).forEach(function (item) {
      if (!item || !item.type || !item.id) return;
      cache.set(item.type + ":" + item.id, { ts: Date.now(), data: item });
    });
    enhance(document.body);
  }

  function init() {
    bind();
    enhance(document.body);
    if (window.MutationObserver) {
      new MutationObserver(function (records) {
        for (var i = 0; i < records.length; i += 1) {
          if (records[i].addedNodes && records[i].addedNodes.length) {
            scheduleEnhance();
            return;
          }
        }
      }).observe(document.body, { childList: true, subtree: true });
    }
    document.addEventListener("site-entity-refresh", function () { enhance(document.body); });
  }

  window.SiteEntityLink = {
    enhance: enhance,
    prime: prime,
    preview: fetchPreview,
    hide: hideNow
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();