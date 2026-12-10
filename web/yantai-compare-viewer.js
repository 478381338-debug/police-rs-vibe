/* 烟台同步影像精查：单视图状态的双 Canvas 卷帘引擎。
 *
 * 设计要点（见 docs/烟台同步影像精查满幅与真实影像放大优化实施方案-20261209.md）：
 * - 前后期共用一个 worldToScreen 线性变换，屏幕偏差恒为 0 CSS px；
 * - 默认以业务样区高度适配视窗，东西两侧由真实外扩影像填满，消除横向留白；
 * - 支持卷帘 / 闪烁 / 像元级放大 / 框选与点查，所有几何都在屏幕像素坐标重绘；
 * - 缺测只读后端 mask 图层，不再用 RGB 亮度猜测。
 */
(function () {
  "use strict";

  const MIN_MPP = 0.08;     // 最大放大倍率：约 0.08 m/CSS px
  const MAX_MPP = 400.0;

  function clamp(value, lo, hi) { return Math.max(lo, Math.min(hi, value)); }

  function niceDistance(mpp) {
    const target = mpp * 120;
    const pow = Math.pow(10, Math.floor(Math.log10(target)));
    const candidates = [1, 2, 5, 10].map((k) => k * pow);
    let best = candidates[0];
    for (const value of candidates) {
      if (Math.abs(value - target) < Math.abs(best - target)) best = value;
    }
    return best;
  }

  function ringPath(rings, toScreen) {
    const path = new Path2D();
    (rings || []).forEach((ring) => {
      if (!ring || !ring.length) return;
      ring.forEach((pt, index) => {
        const [x, y] = toScreen(pt[0], pt[1]);
        if (index === 0) path.moveTo(x, y); else path.lineTo(x, y);
      });
      path.closePath();
    });
    return path;
  }

  class CompareViewer {
    constructor(container, options) {
      this.root = container;
      this.options = options || {};
      this.stage = container.querySelector("#yw-compare-stage");
      this.after = container.querySelector("#yw-canvas-after");
      this.before = container.querySelector("#yw-canvas-before");
      this.svg = container.querySelector("#yw-overlay-svg");
      this.tags = {
        before: container.querySelector("#yw-tag-before"),
        after: container.querySelector("#yw-tag-after"),
      };
      this.handle = container.querySelector("#yw-split-handle");
      this.range = container.querySelector("#yw-split");
      this.scaleBar = container.querySelector("#yw-scalebar");
      this.zoomBadge = container.querySelector("#yw-zoom-badge");
      this.minimap = container.querySelector("#yw-minimap");
      this.minimapCanvas = this.minimap ? this.minimap.querySelector("canvas") : null;
      this.empty = container.querySelector("#yw-compare-empty");
      this.selectHint = container.querySelector("#yw-select-hint");
      this.ctxAfter = this.after ? this.after.getContext("2d") : null;
      this.ctxBefore = this.before ? this.before.getContext("2d") : null;

      this.view = { centerE: 0, centerN: 0, mpp: 20 };
      this.split = 50;
      this.mode = "swipe";
      this.blinkOn = true;
      this.blinkTimer = null;
      this.scene = null;
      this.images = new Map();
      this.patchFlags = { show: true, labels: true, showAll: false };
      this.overlay = { mask: true, dndvi: false, dbsi: false, grid: false };
      this.selectMode = null; // null | "point" | "rect"
      this.drag = null;
      this.pointers = new Map();
      this.pinch = null;
      this.labelBoxes = [];
      this.frame = 0;

      this.width = 1;
      this.height = 1;
      this.dpr = Math.min(2, window.devicePixelRatio || 1);

      this._bind();
      this._observe();
      this.setSplit(50);
    }

    // ------------------------------------------------------------------ 场景
    setScene(scene) {
      this.scene = scene;
      this.images.clear();
      this.labelBoxes = [];
      this._stopBlink();
      this.blinkOn = true;
      if (this.empty) {
        this.empty.hidden = !!scene;
        this.empty.textContent = scene ? "" : "该对象暂无可对齐的成对影像；缺测不按 0 处理。";
      }
      if (this.tags.before) {
        const phase = scene && scene.phases && scene.phases[0];
        this.tags.before.textContent = phase
          ? ((phase.sensor || "S2") + " · " + (phase.date || "日期未知"))
          : "基线";
      }
      if (this.tags.after) {
        const phase = scene && scene.phases && scene.phases[1];
        this.tags.after.textContent = phase
          ? ((phase.sensor || "S2") + " · " + (phase.date || "日期未知"))
          : "当前";
      }
      if (!scene) { this._render(); return; }
      const loads = (scene.phases || []).map((phase) => this._load(phase.url));
      const extras = scene.overlays || {};
      ["d_ndvi", "d_bsi", "mask_base", "mask_now"].forEach((key) => {
        if (extras[key]) loads.push(this._load(extras[key]));
      });
      Promise.all(loads).then(() => {
        this._render();
      }).catch(() => {
        if (this.empty) {
          this.empty.hidden = false;
          this.empty.textContent = "影像加载失败，请检查网络后重试。";
        }
      });
      this._defaultView();
    }

    _load(url) {
      if (!url) return Promise.resolve(null);
      if (this.images.has(url)) return Promise.resolve(this.images.get(url));
      return new Promise((resolve, reject) => {
        const image = new Image();
        image.onload = () => { this.images.set(url, image); resolve(image); };
        image.onerror = () => reject(new Error("image load failed"));
        image.src = url;
      });
    }

    _defaultView() {
      const scene = this.scene;
      if (!scene) return;
      const extent = scene.extent || scene.aoi;
      if (!extent) return;
      const aoi = scene.aoi || extent;
      const aoiH = Math.max(1, aoi[3] - aoi[1]);
      const extentW = Math.max(1, extent[2] - extent[0]);
      if (scene.kind === "event_pack") {
        // 年度证据包是 1 km 级小切片：先看全幅，再允许放大到像元级。
        const mpp = Math.max(extentW / this.width,
                             (extent[3] - extent[1]) / this.height) * 1.02;
        this.view = {
          centerE: (extent[0] + extent[2]) / 2,
          centerN: (extent[1] + extent[3]) / 2,
          mpp: clamp(mpp, MIN_MPP, MAX_MPP),
        };
      } else if (scene.status === "preview_only" || !scene.expanded) {
        // 旧 PNG 预览或覆盖不足时：等比例铺满，允许拖动；不留灰带。
        const cover = Math.max(this.width / extentW,
                               this.height / Math.max(1, extent[3] - extent[1]));
        this.view = {
          centerE: (extent[0] + extent[2]) / 2,
          centerN: (extent[1] + extent[3]) / 2,
          mpp: 1 / Math.max(cover, 1e-6),
        };
      } else {
        // 外扩就绪：业务样区高度适配视窗高度，东西两侧显示真实外扩影像。
        const mpp = aoiH / Math.max(1, this.height);
        this.view = {
          centerE: (aoi[0] + aoi[2]) / 2,
          centerN: (aoi[1] + aoi[3]) / 2,
          mpp: clamp(mpp, MIN_MPP, MAX_MPP),
        };
      }
      this._render();
      this._emitView();
    }

    setPatches(patches, flags) {
      this.patches = patches || [];
      if (flags) {
        this.patchFlags.show = flags.show !== false;
        this.patchFlags.labels = flags.labels !== false;
        this.patchFlags.showAll = !!flags.showAll;
        this.focus = flags.focus || [];
        this.selected = flags.selected || null;
      }
      this._render();
    }

    setShowPatches(show) { this.patchFlags.show = !!show; this._render(); }
    setShowLabels(labels, showAll) {
      this.patchFlags.labels = !!labels;
      this.patchFlags.showAll = !!showAll;
      this._render();
    }
    setSelected(id) { this.selected = id; this._render(); }
    setFocus(ids) { this.focus = ids || []; this._render(); }

    setOverlay(name, on) {
      if (name in this.overlay) this.overlay[name] = !!on;
      this._render();
    }

    setSplit(value) {
      this.split = clamp(Number(value) || 0, 0, 100);
      if (this.handle) this.handle.style.left = this.split + "%";
      if (this.range && String(this.range.value) !== String(Math.round(this.split))) {
        this.range.value = String(Math.round(this.split));
      }
      this.root.style.setProperty("--split", this.split + "%");
      this._render();
    }

    setMode(mode) {
      this.mode = mode === "blink" ? "blink" : "swipe";
      this.root.classList.toggle("blink", this.mode === "blink");
      this._stopBlink();
      if (this.mode === "blink") {
        this.blinkOn = true;
        this.blinkTimer = setInterval(() => {
          this.blinkOn = !this.blinkOn;
          this._render();
        }, 760);
      }
      this._render();
    }

    setSelectMode(mode) {
      this.selectMode = mode || null;
      this.root.classList.toggle("selecting", !!mode);
      if (this.selectHint) {
        this.selectHint.hidden = !mode;
        this.selectHint.textContent = mode === "point"
          ? "点击影像查询该点两期指数；Esc 取消"
          : "拖动框选统计范围；Esc 取消";
      }
      this.stage.style.cursor = mode ? "crosshair" : "grab";
    }

    // ------------------------------------------------------------------ 视图
    worldToScreen(e, n) {
      return [(e - this.view.centerE) / this.view.mpp + this.width / 2,
              (this.view.centerN - n) / this.view.mpp + this.height / 2];
    }

    screenToWorld(x, y) {
      return [this.view.centerE + (x - this.width / 2) * this.view.mpp,
              this.view.centerN - (y - this.height / 2) * this.view.mpp];
    }

    zoomAt(factor, sx, sy) {
      const before = this.screenToWorld(sx, sy);
      this.view.mpp = clamp(this.view.mpp / factor, MIN_MPP, MAX_MPP);
      const after = this.screenToWorld(sx, sy);
      this.view.centerE += before[0] - after[0];
      this.view.centerN += before[1] - after[1];
      this._render();
      this._emitView();
    }

    zoomBy(factor) {
      this.zoomAt(factor, this.width / 2, this.height / 2);
    }

    fitAll() {
      const scene = this.scene;
      if (!scene) return;
      const extent = scene.extent || scene.aoi;
      if (!extent) return;
      const w = Math.max(1, extent[2] - extent[0]);
      const h = Math.max(1, extent[3] - extent[1]);
      const mpp = Math.max(w / this.width, h / this.height) * 1.05;
      this.view = {
        centerE: (extent[0] + extent[2]) / 2,
        centerN: (extent[1] + extent[3]) / 2,
        mpp: clamp(mpp, MIN_MPP, MAX_MPP),
      };
      this._render();
      this._emitView();
    }

    fitCover() {
      const scene = this.scene;
      if (!scene) return;
      const extent = scene.extent || scene.aoi;
      if (!extent) return;
      const w = Math.max(1, extent[2] - extent[0]);
      const h = Math.max(1, extent[3] - extent[1]);
      const mpp = Math.min(w / this.width, h / this.height);
      this.view = {
        centerE: (extent[0] + extent[2]) / 2,
        centerN: (extent[1] + extent[3]) / 2,
        mpp: clamp(mpp, MIN_MPP, MAX_MPP),
      };
      this._render();
      this._emitView();
    }

    fitBounds(bounds, padding) {
      if (!bounds || bounds.length !== 4) return;
      const pad = padding == null ? 0.2 : padding;
      const w = Math.max(1, bounds[2] - bounds[0]);
      const h = Math.max(1, bounds[3] - bounds[1]);
      const mpp = Math.max(w / this.width, h / this.height) * (1 + pad);
      this.view = {
        centerE: (bounds[0] + bounds[2]) / 2,
        centerN: (bounds[1] + bounds[3]) / 2,
        mpp: clamp(mpp, MIN_MPP, MAX_MPP),
      };
      this._render();
      this._emitView();
    }

    getView() { return Object.assign({}, this.view); }

    setView(view) {
      if (view) {
        this.view.centerE = Number(view.centerE);
        this.view.centerN = Number(view.centerN);
        this.view.mpp = clamp(Number(view.mpp), MIN_MPP, MAX_MPP);
      }
      this._render();
      this._emitView();
    }

    // ------------------------------------------------------------------ 渲染
    resize() {
      if (!this.stage) return;
      const rect = this.stage.getBoundingClientRect();
      this.width = Math.max(1, Math.round(rect.width));
      this.height = Math.max(1, Math.round(rect.height));
      [this.after, this.before].forEach((canvas) => {
        if (!canvas) return;
        canvas.width = Math.round(this.width * this.dpr);
        canvas.height = Math.round(this.height * this.dpr);
        canvas.style.width = this.width + "px";
        canvas.style.height = this.height + "px";
      });
      if (this.svg) {
        this.svg.setAttribute("width", String(this.width));
        this.svg.setAttribute("height", String(this.height));
        this.svg.setAttribute("viewBox", "0 0 " + this.width + " " + this.height);
      }
      // 容器变大后若当前倍率会让影像露出空白，自动回到铺满，避免灰带。
      const scene = this.scene;
      if (scene && scene.expanded && scene.extent) {
        const ext = scene.extent;
        const coverMpp = Math.min((ext[2] - ext[0]) / this.width,
                                  (ext[3] - ext[1]) / this.height);
        if (this.view.mpp > coverMpp) {
          this.view.mpp = clamp(coverMpp, MIN_MPP, MAX_MPP);
          this.view.centerE = (ext[0] + ext[2]) / 2;
          this.view.centerN = (ext[1] + ext[3]) / 2;
        }
      }
      this._render();
    }

    _observe() {
      if (typeof ResizeObserver !== "undefined") {
        this._ro = new ResizeObserver(() => this.resize());
        this._ro.observe(this.stage);
      } else {
        window.addEventListener("resize", () => this.resize());
      }
    }

    _render() {
      if (this.frame) return;
      this.frame = requestAnimationFrame(() => {
        this.frame = 0;
        this._draw();
      });
    }

    _ctxTransform(ctx) {
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    }

    _imageRect(bounds) {
      const [x0, y0] = this.worldToScreen(bounds[0], bounds[3]);
      const [x1, y1] = this.worldToScreen(bounds[2], bounds[1]);
      return [x0, y0, x1 - x0, y1 - y0];
    }

    _drawPhase(ctx, phase, clipRight) {
      if (!phase) return;
      const image = this.images.get(phase.url);
      if (!image) return;
      const bounds = phase.bounds || (this.scene && this.scene.extent);
      if (!bounds) return;
      const [x, y, w, h] = this._imageRect(bounds);
      ctx.save();
      if (clipRight != null) {
        ctx.beginPath();
        ctx.rect(0, 0, clipRight, this.height);
        ctx.clip();
      }
      const mpp = this.view.mpp;
      const gsd = phase.gsd || (this.scene && this.scene.gsd) || 10;
      ctx.imageSmoothingEnabled = mpp >= gsd * 0.35;
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(image, x, y, w, h);
      // 变化专题图与质量掩膜只画在对应时相一侧
      const overlays = (this.scene && this.scene.overlays) || {};
      if (this.overlay.dndvi && overlays.d_ndvi && this.images.has(overlays.d_ndvi)) {
        ctx.globalAlpha = 0.82;
        ctx.drawImage(this.images.get(overlays.d_ndvi), x, y, w, h);
        ctx.globalAlpha = 1;
      }
      if (this.overlay.dbsi && overlays.d_bsi && this.images.has(overlays.d_bsi)) {
        ctx.globalAlpha = 0.82;
        ctx.drawImage(this.images.get(overlays.d_bsi), x, y, w, h);
        ctx.globalAlpha = 1;
      }
      if (this.overlay.mask) {
        const maskUrl = phase.role === "base" ? overlays.mask_base : overlays.mask_now;
        if (maskUrl && this.images.has(maskUrl)) {
          ctx.drawImage(this.images.get(maskUrl), x, y, w, h);
        }
      }
      ctx.restore();
    }

    _drawPixelGrid(ctx) {
      const scene = this.scene;
      if (!scene || !this.overlay.grid) return;
      const extent = scene.extent;
      const gsd = scene.gsd || 10;
      if (this.view.mpp > gsd / 8) return; // 单像元 <8 CSS px 不画
      const [x0, y0] = this.worldToScreen(extent[0], extent[3]);
      const [x1, y1] = this.worldToScreen(extent[2], extent[1]);
      const step = gsd / this.view.mpp;
      ctx.save();
      ctx.strokeStyle = "rgba(255,255,255,0.35)";
      ctx.lineWidth = 0.5;
      ctx.beginPath();
      for (let x = x0; x <= x1; x += step) { ctx.moveTo(x, y0); ctx.lineTo(x, y1); }
      for (let y = y0; y <= y1; y += step) { ctx.moveTo(x0, y); ctx.lineTo(x1, y); }
      ctx.stroke();
      ctx.restore();
    }

    _draw() {
      if (!this.ctxAfter || !this.ctxBefore) return;
      const ctxAfter = this.ctxAfter;
      const ctxBefore = this.ctxBefore;
      this._ctxTransform(ctxAfter);
      this._ctxTransform(ctxBefore);
      ctxAfter.clearRect(0, 0, this.width, this.height);
      ctxBefore.clearRect(0, 0, this.width, this.height);
      const scene = this.scene;
      if (!scene) { this._drawSvg(); return; }
      const phases = scene.phases || [];
      const base = phases[0];
      const now = phases[1] || phases[0];
      if (this.mode === "blink") {
        this.after.style.opacity = this.blinkOn ? "1" : "0";
        this.before.style.opacity = "0";
        this._drawPhase(ctxAfter, now, null);
        this._drawPixelGrid(ctxAfter);
      } else {
        this.after.style.opacity = "1";
        this.before.style.opacity = "1";
        const splitX = Math.round((this.split / 100) * this.width);
        this._drawPhase(ctxAfter, now, null);
        this._drawPixelGrid(ctxAfter);
        this._drawPhase(ctxBefore, base, splitX);
      }
      this._drawSvg();
      this._drawScaleBar();
      this._drawMinimap();
      if (this.zoomBadge) {
        const gsd = scene.gsd || 10;
        this.zoomBadge.hidden = !(this.view.mpp < gsd);
        if (this.view.mpp < gsd) {
          this.zoomBadge.textContent = "像元放大 · " + this.view.mpp.toFixed(2) + " m/px";
        }
      }
    }

    _drawSvg() {
      const svg = this.svg;
      if (!svg) return;
      const scene = this.scene;
      const ns = "http://www.w3.org/2000/svg";
      while (svg.firstChild) svg.removeChild(svg.firstChild);
      this.labelBoxes = [];
      if (!scene) return;
      const toScreen = (e, n) => this.worldToScreen(e, n);
      const aoi = scene.aoi;
      if (aoi && scene.expanded) {
        const [x0, y0] = toScreen(aoi[0], aoi[3]);
        const [x1, y1] = toScreen(aoi[2], aoi[1]);
        const rect = document.createElementNS(ns, "rect");
        rect.setAttribute("x", x0); rect.setAttribute("y", y0);
        rect.setAttribute("width", x1 - x0); rect.setAttribute("height", y1 - y0);
        rect.setAttribute("class", "yw-aoi-frame");
        svg.appendChild(rect);
      }
      if (this.patchFlags.show && this.patches && this.patches.length) {
        this.patches.forEach((patch) => {
          const rings = patch.rings_utm;
          if (!rings || !rings.length) return;
          const path = document.createElementNS(ns, "path");
          path.setAttribute("d", this._pathData(rings));
          path.setAttribute("fill-rule", "evenodd");
          path.setAttribute("data-pid", patch.id);
          path.setAttribute("class", "yw-patch-hit " +
            (patch.priority ? "priority " : "") +
            (this.focus && this.focus.includes(patch.id) ? "focus " : "") +
            (this.selected === patch.id ? "selected" : ""));
          path.addEventListener("click", (ev) => {
            ev.stopPropagation();
            if (this.options.onPatchClick) this.options.onPatchClick(patch.id);
          });
          svg.appendChild(path);
          if (patch.center_utm) {
            const [cx, cy] = toScreen(patch.center_utm[0], patch.center_utm[1]);
            const dot = document.createElementNS(ns, "circle");
            dot.setAttribute("cx", cx); dot.setAttribute("cy", cy);
            dot.setAttribute("r", patch.priority ? 3 : 2.5);
            dot.setAttribute("class", "yw-patch-dot");
            svg.appendChild(dot);
            if (this.focus && this.focus.includes(patch.id)) {
              const ring = document.createElementNS(ns, "circle");
              ring.setAttribute("cx", cx); ring.setAttribute("cy", cy);
              ring.setAttribute("r", 9);
              ring.setAttribute("class", "yw-patch-focus-ring");
              svg.appendChild(ring);
            }
          }
        });
      }
      if (!this.patchFlags.labels) return;
      const items = (this.patches || []).filter((patch) =>
        patch.center_utm &&
        (this.patchFlags.showAll || patch.label ||
         (this.focus && this.focus.includes(patch.id)) ||
         this.selected === patch.id));
      const placed = [];
      const overlaps = (a, b) =>
        !(a.x + a.w < b.x || b.x + b.w < a.x || a.y + a.h < b.y || b.y + b.h < a.y);
      items.forEach((patch) => {
        const [cx, cy] = toScreen(patch.center_utm[0], patch.center_utm[1]);
        const text = patch.id;
        const wpx = Math.max(30, text.length * 6.2 + 8);
        const hpx = 15;
        let box = null;
        const offsets = [[8, -19], [8, 5], [-wpx - 8, -19], [-wpx - 8, 5],
                         [0, -24], [0, 10], [-wpx / 2, -28]];
        for (const [dx, dy] of offsets) {
          const candidate = { x: cx + dx, y: cy + dy, w: wpx, h: hpx };
          if (candidate.x < 2 || candidate.y < 22 ||
              candidate.x + wpx > this.width - 2 || candidate.y + hpx > this.height - 34) continue;
          if (!placed.some((b) => overlaps(b, candidate))) { box = candidate; break; }
        }
        if (!box) box = { x: clamp(cx + 8, 2, this.width - wpx - 2), y: cy - 20, w: wpx, h: hpx };
        placed.push(box);
        const group = document.createElementNS(ns, "g");
        group.setAttribute("class", "yw-patch-labelg" +
          (patch.priority ? " priority" : "") +
          (this.selected === patch.id ? " selected" : ""));
        const rect = document.createElementNS(ns, "rect");
        rect.setAttribute("x", box.x); rect.setAttribute("y", box.y);
        rect.setAttribute("width", wpx); rect.setAttribute("height", hpx);
        rect.setAttribute("rx", 3);
        const label = document.createElementNS(ns, "text");
        label.setAttribute("x", box.x + 4);
        label.setAttribute("y", box.y + 11);
        label.textContent = text;
        group.appendChild(rect); group.appendChild(label);
        group.style.cursor = "pointer";
        group.addEventListener("click", (ev) => {
          ev.stopPropagation();
          if (this.options.onPatchClick) this.options.onPatchClick(patch.id);
        });
        svg.appendChild(group);
        const line = document.createElementNS(ns, "line");
        line.setAttribute("x1", cx); line.setAttribute("y1", cy);
        line.setAttribute("x2", box.x + wpx / 2); line.setAttribute("y2", box.y + hpx / 2);
        line.setAttribute("class", "yw-leader");
        svg.appendChild(line);
      });
    }

    _pathData(rings) {
      return rings.map((ring) => {
        if (!ring || !ring.length) return "";
        return "M" + ring.map((pt) => {
          const [x, y] = this.worldToScreen(pt[0], pt[1]);
          return x.toFixed(1) + " " + y.toFixed(1);
        }).join("L") + "Z";
      }).join("");
    }

    _drawScaleBar() {
      if (!this.scaleBar) return;
      const distance = niceDistance(this.view.mpp);
      const px = distance / this.view.mpp;
      const text = distance >= 1000
        ? (distance / 1000).toFixed(distance % 1000 === 0 ? 0 : 1) + " km"
        : distance.toFixed(distance < 10 ? 1 : 0) + " m";
      this.scaleBar.innerHTML = '<i style="width:' + Math.round(px) +
        'px"></i><b>' + text + "</b>";
    }

    _drawMinimap() {
      if (!this.minimapCanvas || !this.scene) return;
      const scene = this.scene;
      const extent = scene.extent;
      if (!extent) return;
      const cw = this.minimapCanvas.width;
      const ch = this.minimapCanvas.height;
      const ctx = this.minimapCanvas.getContext("2d");
      ctx.clearRect(0, 0, cw, ch);
      const phase = scene.phases && scene.phases[1];
      const image = phase && this.images.get(phase.url);
      if (image) ctx.drawImage(image, 0, 0, cw, ch);
      const w = Math.max(1, extent[2] - extent[0]);
      const h = Math.max(1, extent[3] - extent[1]);
      const viewW = this.width * this.view.mpp;
      const viewH = this.height * this.view.mpp;
      const rx = clamp(((this.view.centerE - viewW / 2) - extent[0]) / w, 0, 1);
      const ry = clamp(((extent[3] - this.view.centerN - viewH / 2) / h), 0, 1);
      const rw = clamp(viewW / w, 0, 1);
      const rh = clamp(viewH / h, 0, 1);
      ctx.strokeStyle = "#ff4d4f";
      ctx.lineWidth = 1.5;
      ctx.strokeRect(rx * cw, ry * ch,
                     Math.max(3, rw * cw), Math.max(3, rh * ch));
    }

    _emitView() {
      if (this.options.onView) {
        this.options.onView(this.view.centerE, this.view.centerN, this.view.mpp);
      }
    }

    // ------------------------------------------------------------------ 交互
    _bind() {
      if (!this.stage) return;
      this.stage.style.cursor = "grab";
      const local = (ev) => {
        const rect = this.stage.getBoundingClientRect();
        return [ev.clientX - rect.left, ev.clientY - rect.top];
      };
      this.stage.addEventListener("pointerdown", (ev) => {
        if (ev.button !== 0) return;
        if (this.selectMode !== "rect" && ev.target && ev.target.closest &&
            ev.target.closest(".yw-patch-hit, .yw-patch-labelg")) return;
        this.stage.setPointerCapture(ev.pointerId);
        this.pointers.set(ev.pointerId, local(ev));
        if (this.pointers.size === 2) {
          const pts = [...this.pointers.values()];
          this.pinch = {
            dist: Math.hypot(pts[0][0] - pts[1][0], pts[0][1] - pts[1][1]),
            mpp: this.view.mpp,
            center: [(pts[0][0] + pts[1][0]) / 2, (pts[0][1] + pts[1][1]) / 2],
          };
          this.drag = null;
          return;
        }
        const [x, y] = local(ev);
        if (this.selectMode === "rect") {
          this.drag = { type: "select", x0: x, y0: y, x1: x, y1: y };
          this._drawSelection();
        } else {
          this.drag = { type: "pan", x0: x, y0: y, cx: this.view.centerE, cy: this.view.centerN };
          this.stage.style.cursor = "grabbing";
        }
      });
      this.stage.addEventListener("pointermove", (ev) => {
        if (!this.pointers.has(ev.pointerId)) return;
        this.pointers.set(ev.pointerId, local(ev));
        if (this.pinch && this.pointers.size >= 2) {
          const pts = [...this.pointers.values()];
          const dist = Math.hypot(pts[0][0] - pts[1][0], pts[0][1] - pts[1][1]);
          const center = [(pts[0][0] + pts[1][0]) / 2, (pts[0][1] + pts[1][1]) / 2];
          if (dist > 4 && this.pinch.dist > 4) {
            const factor = dist / this.pinch.dist;
            const target = clamp(this.pinch.mpp / factor, MIN_MPP, MAX_MPP);
            const before = this.screenToWorld(center[0], center[1]);
            this.view.mpp = target;
            const after = this.screenToWorld(center[0], center[1]);
            this.view.centerE += before[0] - after[0];
            this.view.centerN += before[1] - after[1];
            this._render();
            this._emitView();
          }
          return;
        }
        if (!this.drag) return;
        const [x, y] = local(ev);
        if (this.drag.type === "pan") {
          this.view.centerE = this.drag.cx - (x - this.drag.x0) * this.view.mpp;
          this.view.centerN = this.drag.cy + (y - this.drag.y0) * this.view.mpp;
          this._render();
          this._emitView();
        } else {
          this.drag.x1 = x; this.drag.y1 = y;
          this._drawSelection();
        }
      });
      const finish = (ev) => {
        if (!this.pointers.has(ev.pointerId)) return;
        this.pointers.delete(ev.pointerId);
        if (this.pointers.size < 2) this.pinch = null;
        const drag = this.drag;
        this.drag = null;
        this.stage.style.cursor = this.selectMode ? "crosshair" : "grab";
        this._clearSelection();
        if (!drag) return;
        const [x, y] = local(ev);
        if (drag.type === "pan") {
          const moved = Math.hypot(x - drag.x0, y - drag.y0);
          if (moved < 5 && this.selectMode === "point" && this.options.onSelect) {
            this.options.onSelect(
              { type: "Point", coordinates: this.screenToWorld(x, y) }, "point");
          }
          return;
        }
        if (drag.type === "select") {
          const dx = Math.abs(x - drag.x0);
          const dy = Math.abs(y - drag.y0);
          if (dx < 6 && dy < 6) {
            if (this.options.onSelect) {
              this.options.onSelect({ type: "Point", coordinates: this.screenToWorld(x, y) }, "point");
            }
            return;
          }
          const [e0, n1] = this.screenToWorld(Math.min(drag.x0, x), Math.min(drag.y0, y));
          const [e1, n0] = this.screenToWorld(Math.max(drag.x0, x), Math.max(drag.y0, y));
          if (this.options.onSelect) {
            this.options.onSelect({
              type: "Polygon",
              coordinates: [[[e0, n0], [e1, n0], [e1, n1], [e0, n1], [e0, n0]]],
            }, "polygon");
          }
        }
      };
      this.stage.addEventListener("pointerup", finish);
      this.stage.addEventListener("pointercancel", finish);
      this.stage.addEventListener("wheel", (ev) => {
        ev.preventDefault();
        const [x, y] = local(ev);
        this.zoomAt(ev.deltaY < 0 ? 1.22 : 1 / 1.22, x, y);
      }, { passive: false });
      this.stage.addEventListener("dblclick", (ev) => {
        const [x, y] = local(ev);
        this.zoomAt(1.8, x, y);
      });
      this.stage.tabIndex = 0;
      this.stage.addEventListener("keydown", (ev) => {
        if (ev.key === "+" || ev.key === "=") { this.zoomBy(1.3); ev.preventDefault(); }
        else if (ev.key === "-") { this.zoomBy(1 / 1.3); ev.preventDefault(); }
        else if (ev.key === "Escape") { this.setSelectMode(null); }
      });
    }

    _drawSelection() {
      if (!this.svg || !this.drag || this.drag.type !== "select") return;
      let rect = this.svg.querySelector(".yw-select-rect");
      if (!rect) {
        rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
        rect.setAttribute("class", "yw-select-rect");
        this.svg.appendChild(rect);
      }
      rect.setAttribute("x", Math.min(this.drag.x0, this.drag.x1));
      rect.setAttribute("y", Math.min(this.drag.y0, this.drag.y1));
      rect.setAttribute("width", Math.abs(this.drag.x1 - this.drag.x0));
      rect.setAttribute("height", Math.abs(this.drag.y1 - this.drag.y0));
    }

    _clearSelection() {
      if (!this.svg) return;
      const rect = this.svg.querySelector(".yw-select-rect");
      if (rect) rect.remove();
    }

    _stopBlink() {
      if (this.blinkTimer) { clearInterval(this.blinkTimer); this.blinkTimer = null; }
      if (this.after) this.after.style.opacity = "1";
      this.root.classList.remove("blink");
    }

    destroy() {
      this._stopBlink();
      if (this._ro) this._ro.disconnect();
    }
  }

  window.YantaiCompareViewer = CompareViewer;
})();