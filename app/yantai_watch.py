"""烟台多源新景监听。

只做“发现新景 + 登记观测质量”，不在这里做变化检测。真正分析由
`app/yantai_nrt.py` 调度；这样即使分析失败，观测日历仍然可信。

数据源顺序（执行方案 §3.1）：
1. CDSE OData（目录检索免鉴权；下载实体波段时才需要 OAuth2）；
2. CDSE 连续失败 → Earth Search STAC；
3. 再失败 → Microsoft Planetary Computer STAC。

所有网络请求使用 requests.Session + 指数退避（3 次）；状态文件原子写。
首次运行只建立基线，不把历史场景全部报成“新”。
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app import config

STATE_PATH = config.ROOT / "instance" / "yantai_watch_state.json"
MAX_SEEN = 5000

# 烟台 Sentinel-2 MGRS 瓦片（P07 与 7 大 AOI 覆盖到的常用瓦片）
TILES = ("T51STB", "T51STC", "T50SQG", "T50SRG", "T51SUB")
# 覆盖全市与三条河道的检索框（WGS84）
SEARCH_BBOX = (119.80, 36.80, 121.20, 37.95)
CDSE_ODATA_URL = os.getenv(
    "CDSE_ODATA_URL", "https://catalogue.dataspace.copernicus.eu/odata/v1"
).rstrip("/")
EARTH_SEARCH_URL = "https://earth-search.aws.element84.com/v1"
MPC_STAC_URL = "https://planetarycomputer.microsoft.com/api/stac/v1"

CLOUD_TRIGGER_MAX = 40.0
DISCLAIMER = (
    "“新景”只表示有新卫星影像到访，不表示影像里存在异常；"
    "变化检测结果仍是候选，不是违法认定。"
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3, connect=3, read=3, backoff_factor=0.8,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST"}),
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=8)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": "eco-police-yantai-nrt/1.0"})
    return session


def _read_state() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def _attr(product: dict, name: str) -> Any:
    for item in product.get("Attributes") or []:
        if item.get("Name") == name:
            return item.get("Value")
    return None


def _tile_of(text: str) -> str | None:
    match = re.search(r"(T\d{2}[A-Z]{3})", str(text or ""))
    return match.group(1) if match else None


def _normalize_scene(*, scene_id: str, dt: Any, cloud: Any, tile: Any,
                     platform: Any, source: str, published: Any = None,
                     collection: str = "sentinel-2-l2a",
                     product_type: str | None = None) -> dict:
    return {
        "id": str(scene_id),
        "collection": collection,
        "product_type": product_type,
        "datetime": str(dt or "")[:19].replace(" ", "T"),
        "published": str(published or "")[:19].replace(" ", "T") or None,
        "cloud_cover": None if cloud is None else float(cloud),
        "tile": str(tile) if tile else _tile_of(scene_id),
        "platform": platform,
        "source": source,
    }


# ------------------------------------------------------------------ CDSE OData
def _cdse_odata(session: requests.Session, product_type: str, start: datetime,
                end: datetime, collection: str) -> list[dict]:
    minx, miny, maxx, maxy = SEARCH_BBOX
    polygon = (f"POLYGON(({minx} {miny},{maxx} {miny},{maxx} {maxy},"
               f"{minx} {maxy},{minx} {miny}))")
    filters = [
        f"Collection/Name eq '{collection}'",
        f"ContentDate/Start ge {start.strftime('%Y-%m-%dT%H:%M:%S.000Z')}",
        f"ContentDate/Start le {end.strftime('%Y-%m-%dT%H:%M:%S.999Z')}",
        f"OData.CSC.Intersects(area=geography'SRID=4326;{polygon}')",
        ("Attributes/OData.CSC.StringAttribute/any(att:att/Name eq 'productType'"
         f" and att/OData.CSC.StringAttribute/Value eq '{product_type}')"),
    ]
    params = {
        "$filter": " and ".join(filters),
        "$expand": "Attributes",
        "$orderby": "ContentDate/Start desc",
        "$top": 200,
    }
    response = session.get(f"{CDSE_ODATA_URL}/Products", params=params, timeout=45)
    response.raise_for_status()
    products = (response.json() or {}).get("value") or []
    items = []
    for product in products:
        content = product.get("ContentDate") or {}
        tile = _attr(product, "tileId") or _tile_of(product.get("Name"))
        if tile:
            tile = str(tile)
            # CDSE 的 tileId 是 51STC（不带 T），Earth Search 是 T51STC。
            if re.fullmatch(r"\d{2}[A-Z]{3}", tile):
                tile = "T" + tile
        if tile and tile not in TILES and product_type == "S2MSI2A":
            continue
        items.append(_normalize_scene(
            scene_id=product.get("Name") or product.get("Id"),
            dt=content.get("Start"),
            cloud=_attr(product, "cloudCover"),
            tile=tile,
            platform=_attr(product, "platformShortName"),
            source="cdse-odata",
            published=product.get("PublicationDate"),
            collection=collection,
            product_type=product_type,
        ))
    return items


# ------------------------------------------------------------------ STAC fallback
def _stac_search(session: requests.Session, endpoint: str, collection: str,
                 start: datetime, end: datetime, cloud_max: float | None = None) -> list[dict]:
    body = {
        "collections": [collection],
        "bbox": list(SEARCH_BBOX),
        "datetime": f"{_iso(start)}/{_iso(end)}",
        "limit": 100,
        "sortby": [{"field": "datetime", "direction": "desc"}],
    }
    if cloud_max is not None:
        body["query"] = {"eo:cloud_cover": {"lt": cloud_max}}
    response = session.post(f"{endpoint}/search", json=body, timeout=45)
    response.raise_for_status()
    features = (response.json() or {}).get("features") or []
    items = []
    for feature in features:
        props = feature.get("properties") or {}
        tile = props.get("s2:mgrs_tile") or _tile_of(feature.get("id"))
        if tile and str(tile) not in TILES:
            continue
        items.append(_normalize_scene(
            scene_id=feature.get("id"),
            dt=props.get("datetime"),
            cloud=props.get("eo:cloud_cover"),
            tile=tile,
            platform=props.get("platform"),
            source="earth-search" if "element84" in endpoint else "mpc",
            published=props.get("created"),
            collection=collection,
        ))
    return items


def _fetch_all(session: requests.Session, start: datetime,
               end: datetime) -> tuple[list[dict], dict]:
    """按 CDSE → Earth Search → MPC 顺序取数；返回场景与降级说明。"""
    errors: list[str] = []
    items: list[dict] = []
    source = "cdse-odata"
    try:
        s2 = _cdse_odata(session, "S2MSI2A", start, end, "SENTINEL-2")
        s1 = _cdse_odata(session, "IW_SLC__1S", start, end, "SENTINEL-1")
        items = s2 + s1
        if not s2:
            errors.append("CDSE 未返回 S2 新景")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"CDSE OData 失败：{exc}")
    if not items:
        source = "earth-search"
        try:
            items = _stac_search(session, EARTH_SEARCH_URL, "sentinel-2-l2a",
                                 start, end, cloud_max=100.0)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Earth Search 失败：{exc}")
    if not items:
        source = "mpc"
        try:
            items = _stac_search(session, MPC_STAC_URL, "sentinel-2-l2a",
                                 start, end, cloud_max=100.0)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"MPC 失败：{exc}")
    degraded = source != "cdse-odata"
    return items, {
        "source": source,
        "source_degraded": degraded,
        "errors": errors,
    }


def check(fetcher: Callable[[datetime, datetime], tuple[list[dict], dict]] | None = None,
          days: int = 3, cloud_trigger_max: float = CLOUD_TRIGGER_MAX) -> dict:
    """查询新景并与状态去重。

    首次运行只建立基线（new_scenes 为空），避免把窗口内历史景全报成新。
    fetcher(start, end) -> (items, meta) 可注入，用于离线测试。
    """
    days = max(1, min(int(days or 3), 14))
    now = _now()
    start = now - timedelta(days=days)
    state = _read_state()
    seen = {str(x) for x in (state.get("seen_ids") or []) if x}

    if fetcher is None:
        session = _session()
        items, meta = _fetch_all(session, start, now)
    else:
        items, meta = fetcher(start, now)

    items = [item for item in items if item.get("id")]
    items.sort(key=lambda item: _parse_dt(item.get("datetime"))
               or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    first_run = not seen
    new_items = [] if first_run else [item for item in items if item["id"] not in seen]
    trigger, degraded = [], []
    for item in new_items:
        cloud = item.get("cloud_cover")
        if cloud is not None and float(cloud) > cloud_trigger_max:
            item = dict(item)
            item["observation_status"] = "degraded"
            degraded.append(item)
        else:
            item = dict(item)
            item["observation_status"] = "valid"
            trigger.append(item)

    ordered = []
    for item in items:
        if item["id"] not in ordered:
            ordered.append(item["id"])
    for old in state.get("seen_ids") or []:
        if old not in ordered:
            ordered.append(str(old))
    ordered = ordered[:MAX_SEEN]

    result = {
        "checked_at": _iso(now),
        "window_days": days,
        "first_baseline": first_run,
        "source": meta.get("source"),
        "source_degraded": bool(meta.get("source_degraded")),
        "errors": meta.get("errors") or [],
        "counts": {
            "queried": len(items),
            "new": len(new_items),
            "trigger": len(trigger),
            "degraded": len(degraded),
            "seen": len(ordered),
        },
        "new_scenes": new_items,
        "trigger_scenes": trigger,
        "degraded_scenes": degraded,
        "latest": items[:12],
        "disclaimer": DISCLAIMER,
    }
    _write_state({
        "last_checked_at": result["checked_at"],
        "window_days": days,
        "seen_ids": ordered,
        "last_source": result["source"],
        "source_degraded": result["source_degraded"],
        "last_errors": result["errors"],
        "last_counts": result["counts"],
        "last_new_scenes": new_items[:50],
    })
    return result


def status() -> dict:
    state = _read_state()
    return {
        "ok": bool(state),
        "state_path": str(STATE_PATH),
        "last_checked_at": state.get("last_checked_at"),
        "last_source": state.get("last_source"),
        "source_degraded": state.get("source_degraded"),
        "last_errors": state.get("last_errors") or [],
        "counts": state.get("last_counts") or {},
        "seen": len(state.get("seen_ids") or []),
        "tiles": list(TILES),
        "disclaimer": DISCLAIMER,
    }