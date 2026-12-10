"""槽位热替换与按需分析编排器。

三种入口：
  1) refresh(slots, source, date_range, aois, force)  在线/收件箱更新；
  2) replace_from_files(slot_or_auto, files, ...)     上传/本地目录热替换；
  3) reanalyze(changed_slots, ...)                    按依赖图重算并发布新版本。

门禁失败时旧槽位与线上版本零受影响；发布失败时 LATEST 不移动。
重算只复用 L1 候选几何，L2/L3/L5 变化时才重新做候选筛选（由 NRT 在线路径完成）。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import traceback
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import config, yantai_layers, yantai_nrt, yantai_release
from mining_watch import layer_features, multisource

GEE_INBOX = config.DATA / "yantai_gee" / "inbox"
GSCLOUD_INBOX = config.DATA / "yantai_gscloud" / "inbox"

_JOBS: dict[str, dict] = {}
_JOB_LOCK = threading.Lock()
_ACTIVE: str | None = None

STAGES = ("detect", "fetch", "pre_gate", "commit", "fuse", "publish")


class PipelineError(RuntimeError):
    """面向操作者的流水线错误；消息可直接展示。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_running() -> bool:
    with _JOB_LOCK:
        return _ACTIVE is not None


def job(job_id: str) -> dict | None:
    with _JOB_LOCK:
        item = _JOBS.get(job_id)
        return dict(item) if item else None


def _start(kind: str, runner) -> dict:
    global _ACTIVE
    with _JOB_LOCK:
        if _ACTIVE is not None:
            raise PipelineError("已有图层更新任务在运行，请稍后再试")
        job_id = "LAYJOB-" + uuid.uuid4().hex[:10].upper()
        _ACTIVE = job_id
        _JOBS[job_id] = {
            "job_id": job_id,
            "kind": kind,
            "status": "running",
            "stage": "detect",
            "progress": [],
            "started_at": _now().isoformat(timespec="seconds"),
        }

    def _run():
        global _ACTIVE
        try:
            result = runner()
            status = "succeeded" if result.get("ok", True) else "failed"
        except PipelineError as exc:
            result = {"ok": False, "error": str(exc)}
            status = "failed"
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc),
                      "trace": traceback.format_exc()[-1600:]}
            status = "failed"
        finally:
            with _JOB_LOCK:
                _ACTIVE = None
        with _JOB_LOCK:
            item = _JOBS.get(job_id)
            if item:
                item.update({
                    "status": status,
                    "stage": "done" if status == "succeeded" else "failed",
                    "finished_at": _now().isoformat(timespec="seconds"),
                    "result": result,
                })

    threading.Thread(target=_run, name=f"yantai-layers-{kind}", daemon=True).start()
    return job(job_id) or {}


def _set_stage(job_id: str, stage: str, message: str, **extra) -> None:
    with _JOB_LOCK:
        item = _JOBS.get(job_id)
        if not item:
            return
        item["stage"] = stage
        item.setdefault("progress", []).append({
            "stage": stage,
            "at": _now().isoformat(timespec="seconds"),
            "message": message,
            **extra,
        })


# --------------------------------------------------------------- 公共入口
def start_refresh(slots: list[str] | None, source: str = "cdse", *,
                  date_from: str | None = None, date_to: str | None = None,
                  aois: list[str] | None = None, force: bool = False,
                  actor: dict | None = None) -> dict:
    source = (source or "").strip().lower()
    if source not in {"cdse", "gee", "gscloud"}:
        raise PipelineError("source 只能是 cdse / gee / gscloud")
    chosen = _clean_slots(slots)
    return _start("refresh", lambda: _refresh(chosen, source, date_from, date_to,
                                              aois, force, actor))


def start_replace(slot_id: str, files: dict[str, bytes], *,
                  source: str = "upload", manifest: dict | None = None,
                  data_date: str | None = None, reanalyze: bool = True,
                  actor: dict | None = None) -> dict:
    if not files:
        raise PipelineError("没有收到文件")
    return _start("replace", lambda: _replace_payload(
        slot_id, files, source=source, manifest=manifest, data_date=data_date,
        reanalyze=reanalyze, actor=actor))


def start_replace_dir(slot_id: str, directory: str | Path, *,
                      source: str = "local", manifest: dict | None = None,
                      data_date: str | None = None, reanalyze: bool = True,
                      actor: dict | None = None) -> dict:
    return _start("replace", lambda: _replace_dir(
        slot_id, Path(directory), source=source, manifest=manifest,
        data_date=data_date, reanalyze=reanalyze, actor=actor))


def _clean_slots(slots: list[str] | None) -> list[str]:
    if not slots:
        return list(yantai_layers.SLOT_IDS)
    out = []
    for slot in slots:
        slot = str(slot or "").strip()
        if slot and slot in yantai_layers.SLOTS and slot not in out:
            out.append(slot)
    if not out:
        raise PipelineError("没有有效槽位；可选 " + ", ".join(yantai_layers.SLOT_IDS))
    return out


# ------------------------------------------------------------------ refresh
def _refresh(slots: list[str], source: str, date_from: str | None,
             date_to: str | None, aois: list[str] | None, force: bool,
             actor: dict | None) -> dict:
    job_id = _ACTIVE or ""
    changed: list[str] = []
    notes: list[str] = []
    extra: dict = {}
    _set_stage(job_id, "detect", f"准备从 {source} 更新 {len(slots)} 个槽位")
    if source == "cdse":
        changed, notes, extra = _refresh_cdse(slots, date_from, date_to, job_id)
    elif source == "gee":
        changed, notes = _refresh_inbox("gee", slots, job_id, force)
    else:
        changed, notes = _refresh_inbox("gscloud", slots, job_id, force)
    if not changed:
        return {"ok": True, "status": "no_new", "source": source,
                "notes": notes, "slots_changed": [], **extra}
    result = _reanalyze(changed, actor=actor, trigger=f"layers-{source}",
                        job_id=job_id)
    return {"ok": True, "status": "published", "source": source,
            "slots_changed": changed, "notes": notes, **extra, **result}


def _refresh_cdse(slots: list[str], date_from: str | None, date_to: str | None,
                  job_id: str) -> tuple[list[str], list[str], dict]:
    degraded = not (os.environ.get("CDSE_CLIENT_ID")
                    and os.environ.get("CDSE_CLIENT_SECRET"))
    notes: list[str] = []
    extra: dict = {}
    if degraded:
        # 与后台 NRT 统一口径：无凭据时降级 Earth Search，而不是直接拦截。
        notes.append("未配置 CDSE 凭据：已降级走 Earth Search 公共 COG 完成本次更新")
        extra["source_degraded"] = True
        extra["env_hint"] = (
            "复制 .env.example 为 .env，填写 CDSE_CLIENT_ID / CDSE_CLIENT_SECRET "
            "后重启服务即可切换为 CDSE 正式检索（凭据不入库、不回显）")
    _set_stage(job_id, "fetch", "CDSE 在线拉取新景并做光学变化检测")
    days = 3
    if date_from:
        try:
            start = datetime.fromisoformat(date_from[:10])
            end = datetime.fromisoformat((date_to or date_from)[:10])
            days = max(1, min(14, (end - start).days + 1))
        except ValueError:
            pass
    result = yantai_nrt.run_cdse(days=days)
    if not result.get("ok"):
        raise PipelineError(f"CDSE 拉取/分析失败：{result.get('status')} "
                            f"{result.get('error') or ''}".strip())
    changed: list[str] = []
    run_id = result.get("run_id")
    l1 = result.get("l1") or {}
    if "L1_optical_change" in slots:
        if l1:
            changed.append("L1_optical_change")
            notes.append(
                f"NRT 版本 {run_id} 已自动镜像到 L1 槽位"
                f"（版本 {l1.get('version')}，{result.get('candidates')} 个候选）")
        elif result.get("status") == "s1_pending_insar":
            notes.append("本次只有 S1 新景，已登记待 InSAR；L1 光学槽位不更新")
        else:
            notes.append("本次 NRT 无候选，L1 槽位保持原版本")
    if result.get("l1_error"):
        notes.append(f"L1 镜像失败：{result.get('l1_error')}")
    if result.get("river"):
        river = result["river"]
        notes.append(
            f"NRT 河道轻量结果已写入 {river.get('directory') or 'data/yantai_river'}"
            f"（{river.get('counts') or {}}）")
    if "L4_sar_insar" in slots:
        cdse_run = multisource.latest_run(config.DATA / "yantai_cdse")
        if cdse_run and (cdse_run / "insar_f10.json").is_file():
            payload = multisource.read_json(cdse_run / "insar_f10.json", {})
            if payload.get("items"):
                run_manifest = multisource.manifest_of(cdse_run)
                data_date = (payload.get("as_of")
                             or run_manifest.get("as_of")
                             or (payload.get("meta") or {}).get("reference_date")
                             or payload.get("reference_date"))
                _commit_slot("L4_sar_insar", {"insar_f10.json": cdse_run / "insar_f10.json"},
                             source="cdse",
                             data_date=data_date,
                             manifest={"source": "cdse",
                                       "insar": payload.get("insar") or {},
                                       "limitations": [
                                           "InSAR 为单轨 LOS，不是垂直沉降；sltd 一律拒绝。"]},
                             job_id=job_id)
                changed.append("L4_sar_insar")
                notes.append("CDSE InSAR 已写入 L4 槽位")
            else:
                notes.append("CDSE 最新运行 insar_f10.json 为空（candidates: 0），未替换 L4")
        else:
            notes.append("CDSE 最新运行没有 insar_f10.json，L4 保持原版本")
    return changed, notes, extra


def _refresh_inbox(mode: str, slots: list[str], job_id: str,
                   force: bool = False) -> tuple[list[str], list[str]]:
    inbox = GEE_INBOX if mode == "gee" else GSCLOUD_INBOX
    if not inbox.is_dir():
        raise PipelineError(f"收件箱不存在：{inbox}")
    batches = [p for p in inbox.iterdir() if p.is_dir() and any(p.rglob("*"))]
    if not batches:
        raise PipelineError(
            f"{inbox} 没有新批次。GEE 请在 Code Editor 运行 "
            "scripts/gee/code_editor_yantai_bundle.js 并下载上传；"
            "gscloud 请把下载的高分包解压到该目录")
    unprocessed = [p for p in batches if not (p / ".layer_processed.json").is_file()]
    if not unprocessed and not force:
        return [], ["没有未处理的新批次；如需重跑最近批次请加 force=true"]
    batch = sorted(unprocessed or batches)[-1]
    _set_stage(job_id, "fetch", f"读取收件箱批次 {batch.name}")
    if mode == "gee":
        changed, notes = _ingest_gee_batch(batch, slots, job_id)
    else:
        changed, notes = _ingest_gscloud_batch(batch, slots, job_id)
    if changed:
        _write_temp_json(batch / ".layer_processed.json", {
            "processed_at": _now().astimezone().isoformat(timespec="seconds"),
            "slots": changed,
        })
    return changed, notes


def _carry_over_l1_channels(files: dict[str, Path]) -> dict[str, Path]:
    """GEE 导出只含陆地时，保留 L1 上一版的河道候选与观测，避免单通道覆盖掉另一通道。"""
    needed = ("candidates_land.geojson", "candidates_river.geojson",
              "river_observations.json")

    def _has_content(path: Path | None, name: str) -> bool:
        if path is None or not Path(path).is_file():
            return False
        data = _read_json(path, {})
        if name.endswith(".geojson"):
            return bool(data.get("features"))
        return bool(data.get("segments"))

    base = yantai_layers.LAYER_BASE / "L1_optical_change"
    versions = []
    if base.is_dir():
        versions = sorted((p for p in base.iterdir() if p.is_dir()),
                          key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    for name in needed:
        if _has_content(files.get(name), name):
            continue
        for version in versions:
            candidate = version / name
            if _has_content(candidate, name):
                files[name] = candidate
                break
    return files


def _ingest_gee_batch(batch: Path, slots: list[str], job_id: str, *,
                      run_id: str | None = None,
                      context: dict | None = None) -> tuple[list[str], list[str]]:
    batch_files = _batch_canonical_files(batch)
    # 对象级增强导出文件名是 *candidates_land_enriched.geojson，不在槽位标准名里；
    # 先交给 yantai_gee_ingest 标准化，再派生 L2/L3/L5，避免直接判“没有标准文件”。
    raw_candidates = [
        path for path in batch.rglob("*.geojson")
        if "candidates_land" in path.name.lower()
    ]
    if not batch_files and not raw_candidates:
        raise PipelineError(f"GEE 批次 {batch.name} 没有识别到标准文件")
    source_manifest = _read_manifest_file(batch)
    data_date = _clamp_past_date(
        str(source_manifest.get("data_date")
            or source_manifest.get("as_of") or "")[:10] or None
    )
    ingest_dir: Path | None = None
    if raw_candidates or ("L1_optical_change" in slots
                          and "candidates_land.geojson" in batch_files):
        run_id = run_id or f"gee-{_now().astimezone():%Y%m%d-%H%M%S}-slot"
        from scripts import yantai_gee_ingest as gee_ingest

        old_base = gee_ingest.GEE_BASE
        gee_ingest.GEE_BASE = config.DATA / "yantai_gee"
        try:
            code = gee_ingest.main_with_args([
                "--src", str(batch), "--run-id", run_id, "--allow-partial"])
        finally:
            gee_ingest.GEE_BASE = old_base
        if code != 0:
            raise PipelineError("GEE 导出包标准化失败；请检查文件名与字段是否完整")
        ingest_dir = config.DATA / "yantai_gee" / run_id
        if context is not None:
            context["ingest_dir"] = ingest_dir
            context["run_id"] = run_id
        batch_files.update(_batch_canonical_files(ingest_dir))
        if not data_date:
            run_manifest = multisource.read_json(ingest_dir / "manifest.json", {})
            data_date = _clamp_past_date(
                str(run_manifest.get("as_of")
                    or run_manifest.get("data_date") or "")[:10] or None
            )
    mapping = {
        "L1_optical_change": ("candidates_land.geojson", "candidates_river.geojson",
                              "river_observations.json"),
        "L2_dynamic_lulc": ("dw_lulc_summary.json",),
        "L3_alphaearth_emb": ("embedding_scores.json",),
        "L4_sar_insar": ("s1_change.json",),
        "L5_terrain_dem": ("terrain_stats.json",),
        "L6_history_night": ("history_bare_2000_2024.json", "viirs_f09.json"),
    }
    changed: list[str] = []
    notes: list[str] = []
    derived = _derive_layer_payloads(batch_files)
    with tempfile.TemporaryDirectory(prefix="yantai-gee-derived-") as tmp:
        for slot_id in ("L2_dynamic_lulc", "L3_alphaearth_emb", "L4_sar_insar",
                        "L5_terrain_dem", "L6_history_night"):
            if slot_id in derived:
                name = derived[slot_id]["filename"]
                path = Path(tmp) / name
                path.write_text(json.dumps(derived[slot_id]["payload"],
                                           ensure_ascii=False), encoding="utf-8")
                batch_files.setdefault(name, path)
        for slot_id, names in mapping.items():
            if slot_id not in slots:
                continue
            files = {name: batch_files[name] for name in names if name in batch_files}
            if not files:
                notes.append(f"{slot_id}: 导出包未提供标准文件，跳过")
                continue
            if slot_id == "L1_optical_change":
                files = _carry_over_l1_channels(files)
            if slot_id == "L6_history_night":
                viirs_path = files.get("viirs_f09.json")
                hist_path = files.get("history_bare_2000_2024.json")
                viirs = _read_json(viirs_path, {}) if viirs_path else {}
                hist = _read_json(hist_path, {}) if hist_path else {}
                if not (viirs.get("items") or hist.get("items") or hist.get("aois")):
                    notes.append("L6_history_night: VIIRS/历史本底为空，未激活")
                    continue
            _commit_slot(slot_id, files, source="gee", data_date=data_date,
                         manifest={"source": "gee", "data_date": data_date,
                                   "manifest_gee": source_manifest,
                                   "limitations": [
                                       "GEE 导出只代表所给时间窗与 AOI，不等于连续监测。",
                                       "S2_SR_HARMONIZED 只乘 0.0001，不得再减 0.1。"]},
                         job_id=job_id)
            changed.append(slot_id)
            if context is not None:
                context.setdefault("changed", []).append(slot_id)
    if not changed:
        notes.append("批次中没有本次所选槽位的文件")
    return changed, notes


def _derive_layer_payloads(batch_files: dict[str, Path]) -> dict[str, dict]:
    """从 GEE 候选属性拆分 L2/L3/L5/L6/L4(S1) 轻量槽位，避免重复下载。"""
    candidates = []
    for name in ("candidates_land.geojson", "candidates_river.geojson"):
        path = batch_files.get(name)
        if path and path.is_file():
            candidates.extend(multisource.read_json(path, {}).get("features") or [])
    if not candidates:
        return {}
    specs = {
        "L2_dynamic_lulc": ("dw_lulc_summary.json", (
            "dw_crops_p50", "dw_crops_max", "dw_bare_p50", "dw_trees_p50",
            "dw_built_p50", "dw_recovery")),
        "L3_alphaearth_emb": ("embedding_scores.json", (
            "ae_cosine_dist", "ae_mine_similarity", "ae_farmland_similarity",
            "ae_confounder_similarity", "ae_prototype_margin",
            "ae_mining_direction")),
        "L4_sar_insar": ("s1_change.json", ("dvv_db", "dvh_db", "s1_strength")),
        "L5_terrain_dem": ("terrain_stats.json", ("slope_deg", "tpi", "roughness")),
        "L6_history_night": ("history_bare_2000_2024.json", (
            "hist_bare_years", "first_bare_year", "reexploitation")),
    }
    out: dict[str, dict] = {}
    for slot_id, (filename, fields) in specs.items():
        items = {}
        for feature in candidates:
            props = feature.get("properties") or {}
            event_id = props.get("id") or props.get("event_id")
            if not event_id:
                continue
            subset = {field: props[field] for field in fields if props.get(field) is not None}
            if subset:
                items[str(event_id)] = subset
        if items:
            out[slot_id] = {
                "filename": filename,
                "payload": {
                    "items": items,
                    "generated_at": _now().astimezone().isoformat(timespec="seconds"),
                    "source": "derived_from_GEE_candidates",
                    "note": "从 GEE 候选属性拆分；缺失字段不写，不补 0。",
                },
            }
    return out


def _batch_canonical_files(directory: Path) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        name = yantai_layers.canonical_name(str(path.relative_to(directory)))
        if name == "source_manifest.json":
            continue
        if name.startswith("patches/") or name in {
                item for spec in yantai_layers.SLOTS.values() for item in spec["files"]}:
            out.setdefault(name, path)
    return out


def _read_manifest_file(directory: Path) -> dict:
    """读取 manifest_gee.json / manifest_gee.geojson（单要素属性）。"""
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        name = yantai_layers.canonical_name(str(path.relative_to(directory)))
        if name != "source_manifest.json":
            continue
        data = _read_json(path, {})
        if isinstance(data, dict) and data.get("features"):
            props = (data["features"][0] or {}).get("properties") or {}
            if props:
                return props
        if isinstance(data, dict) and data:
            return data
    return {}


def _ingest_gscloud_batch(batch: Path, slots: list[str],
                          job_id: str, *,
                          run_id: str | None = None,
                          context: dict | None = None) -> tuple[list[str], list[str]]:
    """高分收件箱两阶段：无复核表只切片入池；有复核表才提交 L7。"""
    if "L7_highres_verify" not in slots:
        return [], ["本次未选择 L7_highres_verify，gscloud 批次未入槽"]
    run_id = run_id or f"gscloud-{_now().astimezone():%Y%m%d-%H%M%S}-slot"
    from scripts import yantai_gscloud_ingest as gscloud

    archive = next((p for p in batch.rglob("*.zip")), None)
    temp_dir = None
    raw_dir = batch
    if archive is not None:
        temp_dir = tempfile.TemporaryDirectory(prefix="yantai-gscloud-zip-")
        _safe_extract(archive, Path(temp_dir.name))
        raw_dir = gscloud._scene_root(Path(temp_dir.name))
    review_csv = next(iter(sorted(batch.rglob("*review*.csv"))), None)
    args = ["--run-id", run_id, "--ingest-raw", str(raw_dir)]
    if review_csv is not None:
        args += ["--review-csv", str(review_csv)]
    old_base, old_samples = gscloud.GSCLOUD_BASE, gscloud.SAMPLES_DIR
    gscloud.GSCLOUD_BASE = config.DATA / "yantai_gscloud"
    gscloud.SAMPLES_DIR = config.DATA / "yantai_samples"
    try:
        run_dir_early = config.DATA / "yantai_gscloud" / run_id
        run_dir_early.mkdir(parents=True, exist_ok=True)
        queue_source = gscloud._latest_queue()
        if queue_source is not None:
            (run_dir_early / "procurement_plan.json").write_bytes(
                Path(queue_source).read_bytes())
        code = gscloud.main_with_args(args)
    finally:
        gscloud.GSCLOUD_BASE, gscloud.SAMPLES_DIR = old_base, old_samples
        if temp_dir is not None:
            temp_dir.cleanup()
    if code != 0:
        raise PipelineError("高分批次摄取失败；请检查影像、CRS/RPC 与 XML 元数据是否完整")
    run_dir = config.DATA / "yantai_gscloud" / run_id
    if context is not None:
        context["ingest_dir"] = run_dir
        context["run_id"] = run_id
    hr = run_dir / "hr_factors.json"
    reviewed = _reviewed_hr_items(run_dir)
    if reviewed.get("items"):
        return _commit_highres_dir(
            run_dir, reviewed["items"], context=context, job_id=job_id)
    state = _highres_state_summary(run_dir) if hr.is_file() else {}
    patches = int((state.get("counts") or {}).get("awaiting_review", 0))
    if not patches and not state.get("total"):
        raise PipelineError(
            "高分批次没有生成切片：请确认 data/yantai_gscloud/ 下存在最新 "
            "procurement_plan.json，且影像带 CRS/RPC 与精确拍摄日期")
    notes = [f"高分切片与预标注已就绪（{patches or state.get('total', 0)} 个事件），"
             "请前往高分复核工作台完成人工判读后提交入 L7"]
    if context is not None:
        context["status"] = "awaiting_review"
        context["patches"] = patches
        context["changed"] = []
    return [], notes


# ------------------------------------------------------------------ 高分复核
def _highres_state_summary(run_dir: Path) -> dict:
    from mining_watch import highres_state

    return highres_state.summary(run_dir)


def _reviewed_hr_items(run_dir: Path) -> dict:
    """把 review_state 中已签字条目汇总为标准 hr_factors 结构。"""
    from mining_watch import highres_state

    state = highres_state.read(run_dir)
    items: dict[str, dict] = {}
    warnings: list[str] = []
    for event_id, record in (state.get("items") or {}).items():
        if str(record.get("status")) != "reviewed":
            continue
        reviewer = str(record.get("reviewer") or "").strip()
        if not reviewer:
            warnings.append(f"{event_id}: 已复核但缺 reviewer，跳过")
            continue
        meta = multisource.read_json(run_dir / "patches" / event_id / "meta.json", {})
        after = (meta.get("patches") or {}).get("after") or {}
        domain = str(record.get("domain") or meta.get("domain") or "mining")
        try:
            gsd = float(record.get("sensor_gsd_m")
                        if record.get("sensor_gsd_m") is not None
                        else after.get("sensor_gsd_m"))
        except (TypeError, ValueError):
            gsd = None
        capture = str(record.get("capture_date")
                      or after.get("capture_date") or "").strip()
        capture_before = str(record.get("capture_date_before")
                             or ((meta.get("patches") or {}).get("before")
                                 or {}).get("capture_date") or "").strip()
        registration = meta.get("registration") or record.get("registration") or {}
        try:
            reg_err = float(registration.get("error_px"))
        except (TypeError, ValueError):
            reg_err = None
        factors = []
        for fid, value in (record.get("factors_json") or {}).items():
            try:
                strength = float(value)
            except (TypeError, ValueError):
                continue
            if strength not in (0.0, 0.33, 0.67, 1.0):
                warnings.append(f"{event_id}: {fid}={value} 不是离散热强度，跳过")
                continue
            if str(fid).upper() == "F07" and (gsd is None or gsd > 1.0):
                warnings.append(f"{event_id}: F07 需 sensor_gsd_m<=1.0，入槽时跳过")
                continue
            factors.append({
                "id": str(fid).upper(),
                "strength": strength,
                "observed_at": capture or None,
                "source": f"{record.get('sensor') or after.get('sensor') or '高分影像'}"
                          f"（{gsd if gsd is not None else '?'} m）",
                "sensor_gsd_m": gsd,
                "reviewer": reviewer,
                "is_preannotation": False,
                "note": record.get("note"),
            })
        if not factors:
            warnings.append(f"{event_id}: 没有可入槽的人工因子，跳过")
            continue
        quality = []
        if reg_err is not None and reg_err > 1.0:
            quality.append({"id": "Q01", "strength": 1.0,
                            "note": f"配准误差 {reg_err:.2f} px > 1.0，高分因子降权"})
        items[event_id] = {
            "domain": domain,
            "sensor": record.get("sensor") or after.get("sensor"),
            "sensor_gsd_m": gsd,
            "capture_date": capture or None,
            "capture_date_before": capture_before or None,
            "registration_error_px": reg_err,
            "reviewer": reviewer,
            "label": record.get("label"),
            "reason_code": record.get("reason_code"),
            "factors": factors,
            "quality": quality,
            "source": "高分在线/离线人工复核",
        }
    return {"items": items, "warnings": warnings}


def _commit_highres_dir(run_dir: Path, items: dict[str, dict], *,
                        context: dict | None = None,
                        job_id: str = "") -> tuple[list[str], list[str]]:
    from mining_watch import highres_state

    payload = {
        "status": "reviewed",
        "items": items,
        "warnings": [],
        "note": "F02/F04/F05/F06/F07/F13 仅来自高分人工复核；F07 需 <=1.0 m。",
        "generated_at": multisource.now_iso(),
    }
    multisource.write_json(run_dir / "hr_factors.json", payload)
    files: dict[str, Path] = {"hr_factors.json": run_dir / "hr_factors.json"}
    patches = run_dir / "patches"
    if patches.is_dir():
        for path in patches.rglob("*"):
            if path.is_file():
                files[str(path.relative_to(run_dir)).replace("\\", "/")] = path
    labels = config.DATA / "yantai_samples" / "verified_labels.csv"
    if labels.is_file():
        files["verified_labels.csv"] = labels
    captures = [str(item.get("capture_date") or "")[:10] for item in items.values()]
    data_date = max([value for value in captures if len(value) == 10], default=None)
    manifest = multisource.read_json(run_dir / "manifest.json", {})
    info = _commit_slot("L7_highres_verify", files, source="gscloud",
                        data_date=data_date or manifest.get("as_of"),
                        manifest={"source": "gscloud",
                                  "data_date": data_date or manifest.get("as_of"),
                                  "limitations": [
                                      "高分目视复核不等于现场核查；图角保留传感器/分辨率/日期。",
                                      "F07 仅在 sensor_gsd_m<=1.0 m 时有效。"]},
                        job_id=job_id)
    highres_state.bulk_status(run_dir, list(items), "committed_l7")
    if context is not None:
        context["status"] = "committed_l7"
        context["changed"] = ["L7_highres_verify"]
        context["version"] = info.get("version")
    return ["L7_highres_verify"], [f"高分批次 {run_dir.name} 已写入 L7（{len(items)} 个事件）"]


def start_highres_commit(run_id: str, actor: dict | None = None) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", str(run_id or "")):
        raise PipelineError("非法 run_id")
    return _start("highres", lambda: commit_highres_run(run_id, actor=actor))


def commit_highres_run(run_id: str, actor: dict | None = None) -> dict:
    """批次级提交：汇总已复核条目 → L7 强门禁 → 重算发布 → 样本幂等沉淀。"""
    from mining_watch import highres_state

    run_dir = config.DATA / "yantai_gscloud" / run_id
    if not run_dir.is_dir():
        raise PipelineError(f"高分批次不存在：{run_id}")
    reviewed = _reviewed_hr_items(run_dir)
    if not reviewed["items"]:
        raise PipelineError("该批次没有已确认（reviewed）的判读记录，无法提交入 L7")
    job_id = _ACTIVE or ""
    changed, notes = _commit_highres_dir(run_dir, reviewed["items"], job_id=job_id)
    # 样本库：只写 confirmed/excluded，inconclusive 不入训练表。
    from mining_watch import highres_labels

    label_rows = []
    for event_id, item in reviewed["items"].items():
        record = (highres_state.read(run_dir).get("items") or {}).get(event_id) or {}
        label_rows.append({
            "event_id": event_id,
            "sensor": item.get("sensor"),
            "sensor_gsd_m": item.get("sensor_gsd_m"),
            "capture_date": item.get("capture_date"),
            "label": record.get("label") or item.get("label"),
            "stratum": "highres_review",
            "reason_code": record.get("reason_code") or item.get("reason_code"),
            "reviewer": item.get("reviewer"),
            "note": record.get("note"),
            "domain": item.get("domain"),
        })
    samples = highres_labels.upsert_verified_labels(
        label_rows, config.DATA / "yantai_samples" / "verified_labels.csv")
    result: dict[str, Any] = {"slots_changed": changed, "notes": notes,
                              "samples": samples, "committed": reviewed["warnings"]}
    try:
        result.update(_reanalyze(changed, actor=actor,
                                 trigger="highres-commit", job_id=job_id))
        highres_state.bulk_status(run_dir, list(reviewed["items"]),
                                  "fused_published")
    except PipelineError as exc:
        result["ok"] = True
        result["status"] = "committed_without_reanalyze"
        result["reanalyze_error"] = str(exc)
        notes.append(f"L7 已激活；多源重算暂未执行：{exc}")
    return result


# ------------------------------------------------------------------ replace
def _replace_payload(slot_id: str, files: dict[str, bytes], *, source: str,
                     manifest: dict | None, data_date: str | None,
                     reanalyze: bool, actor: dict | None) -> dict:
    job_id = _ACTIVE or ""
    with tempfile.TemporaryDirectory(prefix="yantai-layer-upload-") as tmp:
        root = Path(tmp)
        written: dict[str, Path] = {}
        for name, content in files.items():
            safe = _safe_upload_name(name)
            path = root / safe
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            written[safe] = path
        # 单 zip：安全解压后按包内结构处理
        zips = [path for name, path in written.items() if name.lower().endswith(".zip")]
        if len(written) == 1 and zips:
            extracted = root / "_extracted"
            _safe_extract(zips[0], extracted)
            written = yantai_layers.collect_files(extracted)
        return _commit_and_maybe_reanalyze(
            slot_id, written, source=source, manifest=manifest,
            data_date=data_date, reanalyze=reanalyze, actor=actor, job_id=job_id)


def _replace_dir(slot_id: str, directory: Path, *, source: str,
                 manifest: dict | None, data_date: str | None,
                 reanalyze: bool, actor: dict | None) -> dict:
    job_id = _ACTIVE or ""
    if directory.is_file() and directory.suffix.lower() == ".zip":
        with tempfile.TemporaryDirectory(prefix="yantai-layer-zip-") as tmp:
            _safe_extract(directory, Path(tmp))
            written = yantai_layers.collect_files(tmp)
            return _commit_and_maybe_reanalyze(
                slot_id, written, source=source, manifest=manifest,
                data_date=data_date, reanalyze=reanalyze, actor=actor, job_id=job_id)
    written = yantai_layers.collect_files(directory)
    return _commit_and_maybe_reanalyze(
        slot_id, written, source=source, manifest=manifest,
        data_date=data_date, reanalyze=reanalyze, actor=actor, job_id=job_id)


def _commit_and_maybe_reanalyze(slot_id: str, files: dict[str, Path], *,
                                source: str, manifest: dict | None,
                                data_date: str | None, reanalyze: bool,
                                actor: dict | None, job_id: str) -> dict:
    merged = _merge_shards(files)
    slots_map = yantai_layers.detect_bundle_slots(merged.keys())
    if slot_id and slot_id != "auto":
        if slot_id not in yantai_layers.SLOTS:
            raise PipelineError(f"未知槽位：{slot_id}")
        selected = {slot_id: [name for name in merged
                              if yantai_layers.slot_for_name(name) == slot_id]}
    else:
        selected = slots_map
    if not selected:
        raise PipelineError("上传文件没有匹配任何标准槽位文件名")
    changed: list[str] = []
    details: list[dict] = []
    for slot, names in selected.items():
        subset = {name: merged[name] for name in names}
        _set_stage(job_id, "pre_gate", f"{slot}: 校验 {len(subset)} 个文件")
        info = _commit_slot(slot, subset, source=source, data_date=data_date,
                            manifest=manifest, job_id=job_id)
        changed.append(slot)
        details.append(info)
    result: dict[str, Any] = {"slots_changed": changed, "committed": details}
    if reanalyze:
        result.update(_reanalyze(changed, actor=actor, trigger="layers-replace",
                                 job_id=job_id))
    else:
        result["ok"] = True
        result["status"] = "committed_only"
    return result


def _commit_slot(slot_id: str, files: dict[str, Path], *, source: str,
                 data_date: str | None, manifest: dict | None,
                 job_id: str) -> dict:
    if not files:
        raise PipelineError(f"{slot_id}: 没有可入槽文件")
    try:
        info = yantai_layers.write_version(
            slot_id, files, manifest=manifest, source=source, data_date=data_date)
    except yantai_layers.LayerError as exc:
        _set_stage(job_id, "pre_gate", f"{slot_id}: Pre-Gate 拦截")
        raise PipelineError(f"{slot_id} Pre-Gate 拦截：{exc}") from exc
    _set_stage(job_id, "commit", f"{slot_id}: 已写入版本 {info['version']}",
               slot=slot_id, version=info["version"])
    return info


def _merge_shards(files: dict[str, Path]) -> dict[str, Path]:
    """同名 GeoJSON 分片合并（GEE 导出可能拆成多个文件）。"""
    grouped: dict[str, list[Path]] = {}
    for name, path in files.items():
        canonical = yantai_layers.canonical_name(name)
        if canonical == "source_manifest.json":
            continue
        grouped.setdefault(canonical, []).append(path)
    out: dict[str, Path] = {}
    for name, paths in grouped.items():
        if len(paths) == 1:
            out[name] = paths[0]
            continue
        if not name.endswith(".geojson"):
            out[name] = paths[0]
            continue
        features: list[dict] = []
        for path in paths:
            data = _read_json(path, {})
            features.extend(data.get("features") or [])
        merged_path = paths[0].parent / f"_merged_{name}"
        merged_path.write_text(json.dumps(
            {"type": "FeatureCollection", "features": features},
            ensure_ascii=False), encoding="utf-8")
        out[name] = merged_path
    return out


def _safe_upload_name(name: str) -> str:
    text = str(name or "").replace("\\", "/").lstrip("/")
    parts = [part for part in text.split("/") if part not in ("", ".", "..")]
    if not parts:
        raise PipelineError(f"非法上传文件名：{name!r}")
    return "/".join(parts)


def _safe_extract(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            target = (dest / member.filename).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise PipelineError(f"压缩包含越界路径：{member.filename}")
        zf.extractall(dest)


# ----------------------------------------------------------------- reanalyze
def _reanalyze(changed_slots: list[str], *, actor: dict | None,
               trigger: str, job_id: str) -> dict:
    _set_stage(job_id, "fuse", "读取 L1 候选并挂载 L2–L8 特征")
    layers = layer_features.active_layers(refresh=True)
    l1 = layers.get("L1_optical_change")
    if not l1:
        raise PipelineError("L1_optical_change 未激活，无法重算；请先导入 GEE/CDSE 光学层")
    land = _features(Path(l1["dir"]) / "candidates_land.geojson")
    river = _features(Path(l1["dir"]) / "candidates_river.geojson")
    if not land and not river:
        raise PipelineError("L1 当前版本没有候选要素；请检查导出包是否为空")

    from scripts import yantai_merge_multisource as merge

    as_of = _max_observed(land + river) or str(_now().date())
    prev_run = yantai_release.latest().get("active_run_id")
    observations = _observations(layers)
    events, _evidence, inputs = merge.fuse_candidates(
        land, river, as_of=as_of, layers=layers,
        gee_dir=multisource.latest_run(config.DATA / "yantai_gee"),
        cdse_dir=multisource.latest_run(config.DATA / "yantai_cdse"),
        gscloud_dir=multisource.latest_run(config.DATA / "yantai_gscloud"),
        observations=observations,
    )
    candidates = [{
        "type": "Feature",
        "geometry": event.get("geometry"),
        "properties": {
            "id": event.get("id"),
            "area_ha": event.get("area_ha"),
            "center_lonlat": event.get("center_lonlat"),
            "observed_at": event.get("observed_at"),
            "evidence_tier": event.get("evidence_tier"),
            "evidence_priority": event.get("evidence_priority"),
            "source": "layers",
        },
    } for event in events if event.get("geometry")]

    diff = compare_event_sets(prev_run, events, changed_slots=changed_slots)
    river_hotswap = _refresh_river_from_slots(changed_slots, as_of)
    run_id = f"yt-nrt-{_now().astimezone():%Y%m%d-%H%M%S}-layers-{uuid.uuid4().hex[:4]}"
    _set_stage(job_id, "publish", f"发布不可变版本 {run_id}（{len(events)} 个事件）")
    result = yantai_release.publish(
        run_id=run_id,
        trigger=trigger,
        source_as_of=as_of,
        scenes=[],
        observations=observations,
        candidates=candidates,
        events=events,
        manifest_extra={
            "slot_snapshot": yantai_layers.snapshot(),
            "layer_update": {
                "changed_slots": changed_slots,
                "trigger": trigger,
                "mode": "l1_reuse_layers",
                "layer_versions": layer_features.layer_inventory(layers),
                "input_origins": inputs.get("origins"),
                "river_hotswap": river_hotswap,
            },
        },
        extra_files={"diff_vs_prev.json": diff},
        sync_db=True,
    )
    record = {
        "run_id": run_id,
        "trigger": trigger,
        "changed_slots": changed_slots,
        "at": _now().isoformat(timespec="seconds"),
        "ok": result["ok"],
        "gate": result.get("gate"),
        "events": len(events),
        "slot_snapshot": yantai_layers.snapshot(),
        "diff": {key: diff.get(key) for key in
                 ("prev_run_id", "counts", "note") if key in diff},
    }
    yantai_layers.write_run_record(record)
    if not result["ok"]:
        raise PipelineError("发布门禁未通过：" + "；".join(
            (result.get("gate") or {}).get("errors", [])[:6]))
    return {"release": result, "diff": diff, "run_id": run_id,
            "events": len(events)}


def _refresh_river_from_slots(changed_slots: list[str], as_of: str) -> dict:
    """L1/L4/L5/L8 更新时触发河道三目标增量重算（有河道栈才执行）。"""
    triggers = {"L1_optical_change", "L4_sar_insar", "L5_terrain_dem",
                "L8_permits_boundary"}
    if not set(changed_slots) & triggers:
        return {"status": "skipped", "reason": "本次变更槽位不影响河道模型"}
    gee_dir = multisource.latest_run(config.DATA / "yantai_gee")
    stack_dir = (gee_dir / "river_stack") if gee_dir else None
    if stack_dir is None or not stack_dir.is_dir() or not any(stack_dir.iterdir()):
        return {"status": "skipped", "reason": "无河道栈（river_stack），未触发重算"}
    from scripts import run_river_pipeline

    run_id = f"river-hotswap-{_now().astimezone():%Y%m%d-%H%M%S}"
    try:
        code = run_river_pipeline.main([
            "--run-id", run_id,
            "--gee-run", gee_dir.name,
            "--target-date", str(as_of)[:10],
            "--allow-partial",
            "--sync-db",
        ])
        return {"status": "ok" if code == 0 else "partial", "run_id": run_id,
                "return_code": code}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "run_id": run_id, "error": str(exc)}


def _observations(layers: dict) -> list[dict]:
    l1 = layers.get("L1_optical_change")
    if not l1:
        return []
    payload = multisource.read_json(Path(l1["dir"]) / "river_observations.json", {})
    normalized = multisource.normalize_river_observation(payload)
    return normalized.get("segments") or []


def _features(path: Path) -> list[dict]:
    data = multisource.read_json(path, {}) if path.is_file() else {}
    return data.get("features") or []


def _clamp_past_date(value: str | None, *, fallback: str | None = None) -> str | None:
    """防止导出时间窗上界（如 2026-12-31）作为未来 data_date/source_as_of 污染槽位与发布。"""
    text = str(value or "").strip()[:10]
    if len(text) != 10:
        return fallback
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return fallback
    today = _now().astimezone().date()
    if parsed > today:
        return fallback or today.isoformat()
    return text


def _max_observed(features: list[dict]) -> str | None:
    today = _now().astimezone().date().isoformat()
    values = []
    for feature in features:
        props = feature.get("properties") or {}
        value = str(props.get("observed_at") or "")[:10]
        if len(value) == 10:
            clamped = _clamp_past_date(value, fallback=today)
            if clamped:
                values.append(clamped)
    return max(values) if values else None


# ---------------------------------------------------------------- diff/compare
_TIER_RANK = {"A": 4, "B": 3, "C": 2, "D": 1}
_PRIORITY_RANK = {"P1": 3, "P2": 2, "P3": 1, "Q": 0}


def _event_index(events: list[dict]) -> dict[str, dict]:
    out = {}
    for event in events:
        event_id = event.get("id")
        if event_id:
            out[str(event_id)] = event
    return out


def _event_flags(event: dict) -> dict:
    corr = event.get("corroboration") or {}
    return {
        "tier": event.get("evidence_tier"),
        "priority": event.get("priority"),
        "farmland": bool(corr.get("farmland_observation")),
        "quality_gate": bool(corr.get("quality_gate")),
        "score": event.get("evidence_score"),
        "area_ha": event.get("area_ha"),
    }


def compare_event_sets(prev_run_id: str | None, events: list[dict], *,
                       changed_slots: list[str] | None = None) -> dict:
    prev_events: list[dict] = []
    if prev_run_id:
        try:
            prev_events = (yantai_release.get_release(prev_run_id).get("events") or
                           {}).get("items") or []
        except (ValueError, LookupError):
            prev_events = []
    prev = _event_index(prev_events)
    current = _event_index(events)
    added = [current[key] for key in current.keys() - prev.keys()]
    removed = [prev[key] for key in prev.keys() - current.keys()]
    retained = current.keys() & prev.keys()
    tier_changes = []
    priority_changes = []
    farmland_suppressed = 0
    farmland_released = 0
    for key in retained:
        old, new = _event_flags(prev[key]), _event_flags(current[key])
        if old["tier"] != new["tier"]:
            tier_changes.append({"id": key, "from": old["tier"], "to": new["tier"],
                                 "direction": ("up" if _TIER_RANK.get(new["tier"], 0) >
                                               _TIER_RANK.get(old["tier"], 0) else "down")})
        if old["priority"] != new["priority"]:
            priority_changes.append({
                "id": key, "from": old["priority"], "to": new["priority"],
                "direction": ("up" if _PRIORITY_RANK.get(new["priority"], 0) >
                              _PRIORITY_RANK.get(old["priority"], 0) else "down")})
        if new["farmland"] and not old["farmland"]:
            farmland_suppressed += 1
        if old["farmland"] and not new["farmland"]:
            farmland_released += 1
    new_farmland = sum(1 for event in events
                       if (event.get("corroboration") or {}).get("farmland_observation"))
    new_quality = sum(1 for event in events
                      if (event.get("corroboration") or {}).get("quality_gate"))
    tier_up = sum(1 for item in tier_changes if item["direction"] == "up")
    tier_down = sum(1 for item in tier_changes if item["direction"] == "down")
    return {
        "prev_run_id": prev_run_id,
        "run_id": None,
        "changed_slots": changed_slots or [],
        "counts": {
            "prev_events": len(prev_events),
            "events": len(events),
            "added": len(added),
            "removed": len(removed),
            "retained": len(retained),
            "tier_up": tier_up,
            "tier_down": tier_down,
            "priority_up": sum(1 for item in priority_changes
                               if item["direction"] == "up"),
            "priority_down": sum(1 for item in priority_changes
                                 if item["direction"] == "down"),
            "farmland_suppressed": farmland_suppressed,
            "farmland_released": farmland_released,
            "farmland_total": new_farmland,
            "quality_gated_total": new_quality,
            "net_change": len(events) - len(prev_events),
        },
        "added": [{"id": e.get("id"), "tier": e.get("evidence_tier"),
                   "priority": e.get("priority"), "area_ha": e.get("area_ha")}
                  for e in added[:50]],
        "removed": [{"id": e.get("id"), "tier": e.get("evidence_tier"),
                     "priority": e.get("priority"), "area_ha": e.get("area_ha")}
                    for e in removed[:50]],
        "tier_changes": tier_changes[:100],
        "priority_changes": priority_changes[:100],
        "note": ("diff 只描述本次数据替换造成的版本差异，不是精度验证；"
                 "事件数下降可能来自输入覆盖变化，不能直接当作误报压制率。"),
    }


def compare_releases(run_id: str, prev_run_id: str) -> dict:
    current = yantai_release.get_release(run_id)
    base = yantai_release.RELEASE_BASE / run_id / "diff_vs_prev.json"
    stored = multisource.read_json(base, {})
    if stored and stored.get("prev_run_id") == prev_run_id:
        return stored
    events = (current.get("events") or {}).get("items") or []
    diff = compare_event_sets(prev_run_id, events)
    diff["run_id"] = run_id
    return diff


def _read_json(path: Path, default: Any) -> Any:
    return multisource.read_json(path, default)


def _write_temp_json(path: Path, value: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


# ------------------------------------------------------- gscloud 检索包
def build_procurement_package(top: int = 25) -> tuple[bytes, str]:
    """按当前 L1 候选生成 gscloud.cn 定向检索包（GeoJSON + 参数清单）。"""
    import io
    import zipfile

    from scripts import yantai_gscloud_ingest as gscloud

    limit = max(1, min(int(top or 20), 50))
    features, source_label = gscloud._load_candidates(
        None, "all", top_land=15, top_river=10)
    if not features:
        layers = layer_features.active_layers(refresh=True)
        l1 = layers.get("L1_optical_change")
        if l1:
            features = _features(Path(l1["dir"]) / "candidates_land.geojson")
            source_label = "L1_optical_change"
        if not features:
            active = yantai_release.latest().get("active_run_id")
            if active:
                try:
                    detail = yantai_release.get_release(active)
                    features = (detail.get("candidates") or {}).get("features") or []
                    source_label = f"release:{active}"
                except (ValueError, LookupError):
                    features = []
        if not features:
            fallback = config.DATA / "yantai_2025_v2" / "candidates_mining_belt.geojson"
            features = _features(fallback)
            source_label = str(fallback.relative_to(config.ROOT)) if features else source_label
    if not features:
        raise PipelineError("L1 未激活且当前版本无候选，无法生成高分采购包")

    items = gscloud._queue_items(features, limit)
    ids = {item["event_id"] for item in items}
    selected = []
    for feature in features:
        props = feature.get("properties") or {}
        event_id = props.get("id") or props.get("event_id")
        if event_id in ids:
            selected.append(feature)
    land = [f for f in selected
            if (f.get("properties") or {}).get("queue_domain") != "river"]
    river = [f for f in selected
             if (f.get("properties") or {}).get("queue_domain") == "river"]
    plan = {
        "generated_at": _now().astimezone().isoformat(timespec="seconds"),
        "source": source_label,
        "slot_version": None,
        "top": len(items),
        "channels": {"land": len(land), "river": len(river),
                     "manual": sum(1 for item in items
                                   if item.get("queue_reason") == "manual_requested")},
        "items": items,
        "note": "AOI 为候选外接多边形，不是许可边界；高分只用于复核，不改变合规状态。",
    }
    aoi = {"type": "FeatureCollection", "name": "gscloud_procurement_aoi_all",
           "features": selected}
    readme = (
        "地理空间数据云定向检索包\n"
        f"生成时间：{plan['generated_at']}\n"
        f"来源：{source_label}\n"
        f"条目：陆地 {len(land)} / 河道 {len(river)}\n\n"
        "用法：\n"
        "1. 打开 gscloud.cn，进入高分二号/高分一号/Landsat 检索；\n"
        "2. 上传 procurement_aoi_all.geojson 作为检索范围（也可分通道上传 "
        "procurement_aoi_land.geojson / procurement_aoi_river.geojson）；\n"
        f"3. 云量<10%；以 review_target_date="
        f"{plan['items'][0].get('review_target_date') if plan['items'] else '—'} 为界："
        "before 取该日前最近一景，after 取该日后最早一景；\n"
        "4. 河道采砂/侵占优先 GF-2（0.8 m）或无人机 DOM，F07 只在 GSD<=1.0 m 时解封；\n"
        "5. 下载的 .tar.gz/.zip 直接放到 data/yantai_gscloud/inbox/（不要放子目录），"
        "后台监听会自动解压、RPC 正射、切片与预标注；\n"
        "6. 在高分复核台完成判读并提交入 L7，或填写 hr_review_template.csv 后运行 "
        "scripts/yantai_layer_update.py --slot L7_highres_verify --from-dir <运行目录>。\n\n"
        "红线：高分目视复核不等于现场核查；F07 仅在 sensor_gsd_m<=1.0 m 时有效。\n"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("procurement_aoi_all.geojson", json.dumps(aoi, ensure_ascii=False))
        zf.writestr("procurement_aoi_land.geojson", json.dumps(
            {**aoi, "name": "gscloud_procurement_aoi_land", "features": land},
            ensure_ascii=False))
        zf.writestr("procurement_aoi_river.geojson", json.dumps(
            {**aoi, "name": "gscloud_procurement_aoi_river", "features": river},
            ensure_ascii=False))
        zf.writestr("procurement_plan.json",
                    json.dumps(plan, ensure_ascii=False, indent=1))
        zf.writestr("README.txt", readme)
    return buffer.getvalue(), f"yantai_procurement_aoi_{_now():%Y%m%d}.zip"