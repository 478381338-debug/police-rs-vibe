"""河道水文参照：GloFAS 河流流量（m³/s），不冒充水位。

项目没有接入水文站水位日值。这里只提供公开的 GloFAS 河道流量作为
“同河段、近似水文条件”的参照，并明确标注：

  - 流量不是水位，也不是采砂活动证据；
  - 缺测保持 null，不补 0；
  - 缓存按 AOI 与日期区间落盘，断网可复算。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
CACHE_ROOT = ROOT / "data" / "hydrology"
FLOOD_URL = "https://flood-api.open-meteo.com/v1/flood"
PROVIDER = "GloFAS river discharge via Open-Meteo Flood API"


def cache_path(aoi_key: str) -> Path:
    return CACHE_ROOT / str(aoi_key) / "river_discharge.json"


def fetch_discharge(lat: float, lon: float, start: str, end: str,
                    path: str | Path | None = None, *, force: bool = False,
                    timeout: int = 60, retries: int = 3) -> dict[str, Any]:
    """抓取并缓存逐日 river_discharge；缓存覆盖区间时直接复用。"""
    target = Path(path) if path else None
    if target and target.exists() and not force:
        try:
            doc = json.loads(target.read_text(encoding="utf-8"))
            meta = doc.get("meta") or {}
            if (abs(float(meta.get("lat", 9e9)) - lat) < 1e-3
                    and abs(float(meta.get("lon", 9e9)) - lon) < 1e-3
                    and str(meta.get("start", "")) <= start
                    and str(meta.get("end", "")) >= end
                    and isinstance((doc.get("daily") or {}).get("time"), list)):
                return doc
        except (OSError, ValueError, TypeError):
            pass
    import time

    import requests

    last: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            resp = requests.get(FLOOD_URL, params={
                "latitude": f"{lat:.5f}", "longitude": f"{lon:.5f}",
                "start_date": start, "end_date": end,
                "daily": "river_discharge", "timezone": "Asia/Shanghai",
            }, timeout=timeout)
            if resp.status_code == 429:
                time.sleep(8 * (attempt + 1))
                last = RuntimeError("HTTP 429")
                continue
            resp.raise_for_status()
            payload = resp.json()
            daily = payload.get("daily") or {}
            if not isinstance(daily.get("time"), list) or \
                    not isinstance(daily.get("river_discharge"), list):
                raise ValueError("Flood API 返回缺少 daily.river_discharge")
            doc = {
                "meta": {
                    "provider": PROVIDER,
                    "endpoint": FLOOD_URL,
                    "lat": lat, "lon": lon,
                    "start": start, "end": end,
                    "timezone": "Asia/Shanghai",
                    "unit": "m3/s",
                    "fetched_at": datetime.now().isoformat(timespec="seconds"),
                    "note": "河道流量参照，不是水位，不是采砂证据",
                },
                "daily": {"time": daily["time"],
                          "river_discharge": daily["river_discharge"]},
            }
            if target:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(doc, ensure_ascii=False),
                                  encoding="utf-8")
            return doc
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"GloFAS 流量获取失败: {last}")


def daily_index(doc: dict[str, Any]) -> dict[str, float | None]:
    daily = doc.get("daily") or {}
    times: Iterable = daily.get("time") or []
    values = daily.get("river_discharge") or []
    return {str(day)[:10]: (None if value is None else float(value))
            for day, value in zip(times, values)}


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def discharge_on(index: dict[str, float | None], day: Any,
                 max_skew_days: int = 3) -> dict[str, Any]:
    """取目标日或最近 ±max_skew_days 的流量；不跨季、不外推。"""
    target = _day(day)
    if target is None or not index:
        return {"available": False, "reason": "日期或缓存无效"}
    for skew in range(0, max_skew_days + 1):
        for candidate in ((target.toordinal() - skew), (target.toordinal() + skew)):
            key = date.fromordinal(candidate).isoformat()
            if key in index and index[key] is not None:
                return {"available": True, "date": key,
                        "discharge_m3s": index[key],
                        "skew_days": abs(candidate - target.toordinal())}
    return {"available": False, "reason": f"{target} 附近无流量日值"}


def load_index(aoi_key: str) -> dict[str, float | None]:
    path = cache_path(aoi_key)
    if not path.is_file():
        return {}
    try:
        return daily_index(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def river_hydrology(aoi_key: str, day: Any) -> dict[str, Any]:
    """河道水文参照：流量可用性 + 水位缺失说明。"""
    index = load_index(aoi_key)
    if not index:
        return {"available": False, "discharge_m3s": None,
                "water_level_available": False, "water_level_m": None,
                "reason": f"{aoi_key} 无 GloFAS 流量缓存；水位站日值未接入",
                "provider": PROVIDER}
    hit = discharge_on(index, day)
    values = [value for value in index.values() if value is not None]
    percentile = None
    if hit.get("available") and values:
        below = sum(1 for value in values if value <= hit["discharge_m3s"])
        percentile = round(100.0 * below / len(values), 1)
    return {
        "available": bool(hit.get("available")),
        "date": hit.get("date"),
        "discharge_m3s": hit.get("discharge_m3s"),
        "discharge_percentile": percentile,
        "water_level_available": False,
        "water_level_m": None,
        "water_level_reason": "项目未接入水位站日值；流量仅作同河段水文参照",
        "reason": hit.get("reason"),
        "provider": PROVIDER,
        "note": "GloFAS 流量不是水位，也不是采砂活动证据；缺测不补 0",
    }


__all__ = ["fetch_discharge", "daily_index", "discharge_on", "load_index",
           "river_hydrology", "cache_path", "PROVIDER"]
