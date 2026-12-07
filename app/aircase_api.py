"""空中办案 REST 接口。所有能力为新增，路由前缀 /api/aircase，不影响既有接口。"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from app import aircase

router = APIRouter(prefix="/api/aircase", tags=["aircase"])


class SortieRequest(BaseModel):
    patch_id: str = Field(..., min_length=2, max_length=8)
    mode: Literal["precise", "scene"] = "precise"
    rel_height_m: float = Field(120.0, ge=40.0, le=300.0)


class YantaiRouteRequest(BaseModel):
    event_id: str = Field(..., min_length=3, max_length=64)
    mode: Literal["precise", "scene"] = "scene"
    rel_height_m: float = Field(120.0, ge=40.0, le=300.0)


def _yantai_sources():
    from app import yantai_api

    return yantai_api


@router.get("/yantai/overview")
def yantai_overview(limit: int = Query(60, ge=1, le=200)) -> dict:
    """空地协同主视图：烟台真实事件、真实两期观测与真实航线参数。"""
    yantai = _yantai_sources()
    events = yantai._events("yantai", None)
    picked = []
    for event in events:
        if not event.get("geometry") or not event.get("center_lonlat"):
            continue
        picked.append(event)
    # 有真实成对观测的事件优先，其次按证据排序分；两类都单列，不混算。
    picked.sort(key=lambda e: (
        bool((e.get("images") or {}).get("before")),
        e.get("rank_score_continuous") or e.get("evidence_score") or 0,
    ), reverse=True)
    picked = picked[:limit]
    regions = yantai._regions()
    region_map = {r.get("id"): r for r in regions}
    items = []
    for event in picked:
        region = region_map.get(event.get("region_id")) or {}
        images = dict(event.get("images") or {})
        if not images.get("before") and region.get("images"):
            images = dict(region["images"])
        items.append({
            "id": event.get("id"),
            "title": event.get("title"),
            "priority": event.get("priority"),
            "area_ha": event.get("area_ha"),
            "center_lonlat": event.get("center_lonlat"),
            "bbox": event.get("bbox"),
            "geometry": event.get("geometry"),
            "region_id": event.get("region_id"),
            "images": images,
            "dates": region.get("dates") or {
                "base": event.get("baseline_at"), "now": event.get("observed_at")},
            "observed_at": event.get("observed_at"),
            "baseline_at": event.get("baseline_at"),
            "domain": event.get("domain"),
            "lifecycle": event.get("lifecycle"),
        })
    return {
        "items": items,
        "count": len(items),
        "regions": [{
            "id": r.get("id"), "label": r.get("label"), "bbox_wgs84": r.get("bbox_wgs84"),
            "images": r.get("images"), "dates": r.get("dates"),
            "patch_count": r.get("patch_count"),
        } for r in regions],
        "image_note": "两期影像均为真实 Sentinel-2 观测；无图斑事件回落到所在样区的真实观测对。",
    }


@router.post("/yantai/route")
def yantai_route(payload: YantaiRouteRequest) -> dict:
    """按真实事件几何规划无人机航线，返回 KML/GeoJSON/CSV。"""
    yantai = _yantai_sources()
    event = next((e for e in yantai._events("yantai", None)
                  if e.get("id") == payload.event_id), None)
    if not event:
        raise HTTPException(404, "未找到指定事件")
    center = event.get("center_lonlat")
    if not center:
        raise HTTPException(400, "该事件没有可用中心点，无法规划航线")
    area_ha = event.get("area_ha")
    if not area_ha:
        bbox = event.get("bbox") or []
        if len(bbox) == 4:
            import math
            width_km = abs(bbox[2] - bbox[0]) * 111.32 * math.cos(math.radians(center[1]))
            height_km = abs(bbox[3] - bbox[1]) * 110.57
            area_ha = max(0.01, width_km * height_km * 100)
        else:
            area_ha = 0.5
    patch = {
        "id": event.get("id"),
        "area_ha": float(area_ha),
        "center_lonlat": center,
        "bbox": event.get("bbox"),
    }
    route = aircase._plan_route(patch, payload.mode, payload.rel_height_m)
    return {
        "event_id": event.get("id"),
        "mode": payload.mode,
        "route": route,
        "kml": route.get("kml"),
        "csv": route.get("csv"),
        "geojson": route.get("geojson"),
        "note": "航线按真实事件几何与相对航高计算；实际飞行须经空域审批与现场安全确认。",
    }


@router.get("/overview")
def overview() -> dict:
    """演示 AOI、候选图斑、最近任务。"""
    try:
        return aircase.overview()
    except FileNotFoundError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.post("/sortie")
def create_sortie(payload: SortieRequest) -> dict:
    """为指定图斑生成同机位航线与精查任务。"""
    try:
        return aircase.create_sortie(payload.patch_id, payload.mode, payload.rel_height_m)
    except KeyError as exc:
        raise HTTPException(404, "未找到指定图斑") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get("/sortie/{sortie_id}")
def get_sortie(sortie_id: str) -> dict:
    try:
        return aircase.get_sortie(sortie_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/sortie/{sortie_id}/run")
def run_sortie(sortie_id: str) -> dict:
    """执行变化检测、面积量算、测量意见与证据清单（幂等）。"""
    try:
        return aircase.run_sortie(sortie_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/sortie/{sortie_id}/measure")
def measure(sortie_id: str, format: str = Query("md", pattern="^(md|html|json)$")) -> Response:
    try:
        path, media = aircase.measure_content(sortie_id, format)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    headers = {"Cache-Control": "no-cache", "Content-Disposition": "inline"}
    return Response(content=path.read_bytes(), media_type=media, headers=headers)


@router.get("/sortie/{sortie_id}/scene-map")
def scene_map(sortie_id: str) -> FileResponse:
    try:
        path = aircase.asset_path(sortie_id, "scene_map.png")
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, "该任务尚未生成现场方位图，请先执行精查") from exc
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-cache"})


@router.post("/sortie/{sortie_id}/verify")
def verify(sortie_id: str) -> dict:
    """重算逐文件 SHA-256、清单根哈希与 HMAC 签名。"""
    try:
        return aircase.verify_sortie(sortie_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/demo/{name}")
def demo_asset(name: str) -> FileResponse:
    """初始三维态势使用的演示影像（不依赖具体任务）。"""
    if name not in {"before.png", "after.png", "before_hd.png", "after_hd.png"}:
        raise HTTPException(404, "未找到演示影像")
    path = aircase.DEMO / name
    if not path.is_file():
        raise HTTPException(404, "演示影像尚未生成")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-cache"})


@router.get("/asset/{sortie_id}/{name}")
def asset(sortie_id: str, name: str) -> FileResponse:
    try:
        path = aircase.asset_path(sortie_id, name)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, "文件名不合法") from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    suffix = path.suffix.lower()
    media = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".kml": "application/vnd.google-earth.kml+xml",
        ".csv": "text/csv; charset=utf-8",
        ".geojson": "application/geo+json",
        ".md": "text/markdown; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".json": "application/json",
    }.get(suffix, "application/octet-stream")
    return FileResponse(path, media_type=media, headers={"Cache-Control": "no-cache"})