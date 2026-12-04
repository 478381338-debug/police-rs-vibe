"""河道三目标 API：观测日历、候选图斑、高分复核清单与白名单状态。

数据只读 `data/yantai_river/<run_id>/` 与 `data/yantai_gscloud/<run_id>/`；
没有运行就返回空列表与 `no_data`，不补造候选、不把缺失写成 0。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from app import config
from mining_watch import multisource, river_models

router = APIRouter(prefix="/api/river", tags=["river"])

RIVER_BASE = Path(config.DATA) / "yantai_river"
GSCLOUD_BASE = Path(config.DATA) / "yantai_gscloud"
WHITELIST_DIR = Path(config.DATA) / "river_whitelist"


def _read_json(path: Path, default: Any) -> Any:
    return multisource.read_json(path, default)


def _latest_run() -> Path | None:
    run = multisource.latest_run(RIVER_BASE)
    if run:
        return run
    # 运行目录可自定义（--out），注册表里保存绝对路径；按注册记录回退。
    for record in reversed(multisource.list_runs(RIVER_BASE)):
        if record.get("status") != "accepted":
            continue
        directory = Path(str(record.get("directory") or ""))
        if directory.is_dir() and not multisource.validate_manifest(
                multisource.manifest_of(directory)):
            return directory
    return None


def _manifest(directory: Path | None) -> dict:
    return multisource.manifest_of(directory) if directory else {}


def _features(directory: Path, target: str | None = None) -> list[dict]:
    files = [f"candidates_{target}.geojson"] if target else [
        "candidates_sand.geojson", "candidates_encroach.geojson",
        "candidates_water_anomaly.geojson",
    ]
    out: list[dict] = []
    for name in files:
        payload = _read_json(directory / name, {})
        out.extend(payload.get("features") or [])
    return out


def _public_feature(feature: dict) -> dict:
    props = dict(feature.get("properties") or {})
    props.pop("geometry", None)
    return {"type": "Feature", "geometry": feature.get("geometry"), "properties": props}


@router.get("/observations")
def observations() -> dict:
    directory = _latest_run()
    if not directory:
        return {"status": "no_data", "run_id": None, "segments": [],
                "note": "尚无已验收的河道运行；先执行 scripts/run_river_pipeline.py。"}
    payload = _read_json(directory / "river_observations.json", {})
    manifest = _manifest(directory)
    return {
        "status": "ok",
        "run_id": directory.name,
        "as_of": manifest.get("as_of"),
        "target_date": manifest.get("target_date"),
        "baseline_date": manifest.get("baseline_date"),
        "segments": payload.get("segments") or [],
        "counts": manifest.get("counts") or {},
        "limitations": manifest.get("limitations") or [],
        "note": "observations 只记录实际可用像元比例；gap/degraded 不生成告警。",
    }


@router.get("/candidates")
def candidates(
    target: str | None = None,
    tier: str | None = None,
    limit: int = 200,
) -> dict:
    limit = max(1, min(int(limit), 1000))
    if target not in (None, "sand", "encroach", "water_anomaly"):
        raise HTTPException(status_code=400,
                            detail="target 只能是 sand/encroach/water_anomaly")
    if tier not in (None, "一级", "二级", "三级"):
        raise HTTPException(status_code=400, detail="tier 只能是一级/二级/三级")
    directory = _latest_run()
    if not directory:
        return {"status": "no_data", "items": [], "count": 0,
                "note": "尚无已验收的河道运行。"}
    features = _features(directory, target)
    if tier:
        features = [f for f in features
                    if (f.get("properties") or {}).get("tier") == tier]
    features.sort(key=lambda f: float((f.get("properties") or {}).get("rank_score") or 0),
                  reverse=True)
    manifest = _manifest(directory)
    return {
        "status": "ok",
        "run_id": directory.name,
        "as_of": manifest.get("as_of"),
        "target": target,
        "count": len(features),
        "items": [_public_feature(f) for f in features[:limit]],
        "counts": manifest.get("counts") or {},
        "note": ("rank_score 是证据排序分（未校准），不是违法概率；"
                 "一级/二级/三级只表示核查流转优先级。"),
    }


@router.get("/candidates/{candidate_id}")
def candidate_detail(candidate_id: str) -> dict:
    directory = _latest_run()
    if not directory:
        raise HTTPException(status_code=404, detail="尚无已验收的河道运行")
    for feature in _features(directory):
        props = feature.get("properties") or {}
        if props.get("id") == candidate_id:
            return {
                "status": "ok",
                "run_id": directory.name,
                "item": _public_feature(feature),
                "water_balance": (_manifest(directory).get("water_balance") or {}).get(
                    props.get("segment_id") or "", {}),
                "note": "候选为物理活动线索；合规结论需叠加许可红线与现场核查。",
            }
    raise HTTPException(status_code=404, detail=f"候选不存在：{candidate_id}")


@router.get("/gscloud-queue")
def gscloud_queue(limit: int = 50) -> dict:
    limit = max(1, min(int(limit), 200))
    run = multisource.latest_run(GSCLOUD_BASE)
    if not run:
        return {"status": "no_data", "run_id": None, "items": [],
                "note": "尚无高分复核运行；先运行 yantai_gscloud_ingest.py --build-queue。"}
    queue = _read_json(run / "procurement_plan.json", {})
    items = (queue.get("items") or [])[:limit]
    manifest = _manifest(run)
    return {
        "status": "ok",
        "run_id": run.name,
        "as_of": manifest.get("as_of"),
        "count": len(items),
        "items": items,
        "counts": manifest.get("counts") or {},
        "review_counts": manifest.get("review_counts") or {},
        "note": "清单只给下载参数；实际下载在地理空间数据云人工完成，不绕过登录与验证码。",
    }


@router.get("/whitelist")
def whitelist() -> dict:
    items = river_models.load_whitelist(str(WHITELIST_DIR))
    summary = []
    for item in items:
        props = item.get("properties") or {}
        summary.append({
            "kind": props.get("kind"),
            "name": props.get("name"),
            "permit_no": props.get("permit_no"),
            "valid_from": props.get("valid_from"),
            "valid_to": props.get("valid_to"),
            "source": props.get("_source"),
        })
    return {
        "status": "ok" if items else "empty",
        "count": len(items),
        "items": summary,
        "note": ("白名单只用于合规核对：命中采砂许可/清淤施工时标 authorized_activity，"
                 "不进入告警；河道蓝线只提示需核对管理范围。"),
    }


@router.get("/status")
def status() -> dict:
    directory = _latest_run()
    manifest = _manifest(directory)
    return {
        "status": manifest.get("status") or "no_data",
        "run_id": directory.name if directory else None,
        "as_of": manifest.get("as_of"),
        "counts": manifest.get("counts") or {},
        "runs": multisource.list_runs(RIVER_BASE)[-10:],
        "coverage_note": ("河道 10 m 三目标监测依赖 S2/S1 实际过境；"
                          "盲窗与窄河道显式降级，不用 0 代替缺失。"),
    }