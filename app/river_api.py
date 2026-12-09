"""河道三目标 API：观测日历、候选图斑、高分复核清单与白名单状态。

数据只读 `data/yantai_river/<run_id>/` 与 `data/yantai_gscloud/<run_id>/`；
没有运行就返回空列表与 `no_data`，不补造候选、不把缺失写成 0。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app import case_api, config, river_event_grouping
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
def gscloud_queue(limit: int = 50, domain: str = "river") -> dict:
    limit = max(1, min(int(limit), 200))
    if domain not in ("river", "all"):
        raise HTTPException(status_code=400, detail="domain 只能是 river/all")
    run = multisource.latest_run(GSCLOUD_BASE)
    if not run:
        return {"status": "no_data", "run_id": None, "items": [],
                "note": "尚无高分复核运行；先运行 yantai_gscloud_ingest.py --build-queue。"}
    queue = _read_json(run / "procurement_plan.json", {})
    raw = queue.get("items") or []
    if domain == "river":
        # 统一队列没有 domain 字段时，按河道事件编号前缀回退识别。
        raw = [item for item in raw
               if str(item.get("domain") or (
                   "river" if str(item.get("event_id") or "").startswith("RIV-")
                   else "mining")) == "river"]
    items = raw[:limit]
    manifest = _manifest(run)
    return {
        "status": "ok",
        "run_id": run.name,
        "as_of": manifest.get("as_of"),
        "domain": domain,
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


# ---------------------------------------------------------------------------
# 跨河段水色异常联合研判（方案4）
# ---------------------------------------------------------------------------
class JointEventIn(BaseModel):
    run_id: str | None = None
    targets: list[str] = ["water_anomaly"]
    mode: str = "same_scene"
    min_gap_days: int = 5
    max_gap_days: int = 21
    candidate_ids: list[str] | None = None
    network_version: str | None = None
    use_agentarts: bool = True


class JointReviewIn(BaseModel):
    decision: str
    edit_items: dict = {}
    reason: str | None = None
    elapsed_seconds: float | None = None
    idempotency_key: str | None = None


class TopologyVerifyIn(BaseModel):
    network_version: str
    confirm_flow: bool = False
    confirm_split: bool = False
    confirm_assignment: bool = False
    barriers: str = "unknown"
    tributaries: str = "unknown"
    note: str = ""


def _river_error(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(404, str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(403, str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(400, str(exc))
    return HTTPException(500, "会商单处理失败，未写入任何结论")


@router.get("/joint-events/topology")
def joint_topology(network_version: str | None = None):
    """当前河段拓扑版本与核定状态；只读。"""
    topology = river_event_grouping.load_topology(network_version=network_version)
    return {
        "status": "ok" if topology else "no_data",
        "topology": river_event_grouping.topology_summary(topology),
        "reaches": river_event_grouping.topology_reaches_payload(topology),
        "note": "拓扑未人工核定时只出单河段会商单，不跨段合并。",
    }


@router.get("/joint-events")
def list_joint_events(request: Request, limit: int = 50, run_id: str | None = None):
    case_api.current_user(request)
    return river_event_grouping.list_events(limit=limit, run_id=run_id)


@router.post("/joint-events")
async def create_joint_events(body: JointEventIn, request: Request):
    """生成会商草案；AgentArts 不可用时显式回退规则会商单。"""
    user = case_api.current_user(request)
    try:
        return await run_in_threadpool(
            river_event_grouping.build_joint_events,
            body.run_id, body.targets, body.mode, body.min_gap_days,
            body.max_gap_days, body.candidate_ids, body.network_version,
            body.use_agentarts, user,
        )
    except Exception as exc:  # noqa: BLE001 - 对外返回可操作提示
        raise _river_error(exc) from exc


@router.get("/joint-events/{event_id}")
def get_joint_event(event_id: str, request: Request):
    case_api.current_user(request)
    try:
        return river_event_grouping.get_event(event_id)
    except Exception as exc:  # noqa: BLE001
        raise _river_error(exc) from exc


@router.post("/joint-events/{event_id}/review")
def review_joint_event(event_id: str, body: JointReviewIn, request: Request):
    """人工确认/修改/拆组/待资料；追加版本，不覆盖历史。"""
    user = case_api.current_user(request)
    try:
        return river_event_grouping.record_review(
            user, event_id, body.decision, body.edit_items, body.reason,
            body.elapsed_seconds, body.idempotency_key,
        )
    except Exception as exc:  # noqa: BLE001
        raise _river_error(exc) from exc


@router.post("/joint-events/topology/verify")
def verify_joint_topology(body: TopologyVerifyIn, request: Request):
    """人工核定拓扑草案；必须显式确认流向、分段与候选归属。"""
    user = case_api.current_user(request)
    try:
        topology = river_event_grouping.verify_topology_file(
            body.network_version, user, confirm_flow=body.confirm_flow,
            confirm_split=body.confirm_split,
            confirm_assignment=body.confirm_assignment,
            barriers=body.barriers, tributaries=body.tributaries,
            note=body.note,
        )
        return {
            "status": "ok",
            "topology": river_event_grouping.topology_summary(topology),
            "note": "拓扑已核定；重新生成会商单后才会出现跨段合并。",
        }
    except Exception as exc:  # noqa: BLE001
        raise _river_error(exc) from exc
