"""批次健康门禁：光谱越界、退化走廊与隔离批次。

方案 1 的数据层止血入口。所有候选在进入发布包、多源合并与 M1 样本池前
必须先过本模块，禁止把 ``aoi_bbox`` 退化框或越界光谱当作有效线索。
"""
from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
QUARANTINE_REGISTRY = (ROOT / "data" / "yantai_releases" / "quarantine"
                       / "registry.json")

# 单期指数已由 indices 裁剪到 [-1, 1]；双期差值物理上限为 [-2, 2]。
SPECTRAL_LIMITS: dict[str, float] = {
    "delta_ndvi": 2.0,
    "delta_bsi": 2.0,
    "delta_ndbi": 2.0,
    "ndvi_water": 1.0,
    "BSI": 1.0,
    "NDBI": 1.0,
    "NDVI": 1.0,
}

QUARANTINED_STATUS = {
    "quarantined",
    "quarantined_20261203_batch",
    "quarantined_batch",
}

# 明确的批次级隔离名单（run/release id 或 L1 version）。
QUARANTINED_BATCH_IDS: set[str] = {
    "yt-nrt-20261206-140058-layers-c96c",
}


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _metric(props: dict, key: str) -> float | None:
    metrics = props.get("metrics") or {}
    value = metrics.get(key) if isinstance(metrics, dict) else None
    if value is None:
        value = props.get(key)
    # 陆地旧字段名兼容：GEE 候选写 d_ndvi，河道写 delta_ndvi。
    if value is None and key == "delta_ndvi":
        value = props.get("d_ndvi")
    if value is None and key == "delta_bsi":
        value = props.get("r_bsi")
    return _num(value)


def feature_health(props: dict, *, corridor_source: str | None = None) -> tuple[bool, list[str]]:
    """返回 (是否健康, 拒绝原因列表)。"""
    reasons: list[str] = []
    status = str(props.get("batch_status") or "")
    if status in QUARANTINED_STATUS:
        reasons.append("quarantined_batch")
    batch_id = str(props.get("batch_id") or props.get("release_id") or "")
    if batch_id and batch_id in QUARANTINED_BATCH_IDS:
        reasons.append("quarantined_batch_id")

    source = corridor_source or props.get("corridor_source")
    if source in {"aoi_bbox", "none", "gap_no_corridor"}:
        reasons.append(f"degraded_corridor_{source}")

    for key, limit in SPECTRAL_LIMITS.items():
        value = _metric(props, key)
        if value is not None and abs(value) > limit:
            reasons.append(f"spectral_out_of_range_{key}")
    return (not reasons), reasons


def filter_features(features: Iterable[dict], *,
                    corridor_source: str | None = None) -> tuple[list[dict], dict]:
    """过滤不健康候选，并返回可审计的计数报告。"""
    kept: list[dict] = []
    reasons: Counter[str] = Counter()
    rejected_ids: list[str] = []
    total = 0
    for feature in features:
        total += 1
        props = feature.get("properties") if isinstance(feature, dict) else None
        props = props if isinstance(props, dict) else {}
        ok, bad = feature_health(props, corridor_source=corridor_source)
        if ok:
            kept.append(feature)
        else:
            reasons.update(bad)
            rejected_ids.append(str(props.get("id") or ""))
    report = {
        "input_count": total,
        "kept_count": len(kept),
        "rejected_count": total - len(kept),
        "reasons": dict(reasons),
        "rejected_ids": rejected_ids[:50],
    }
    return kept, report


def duplicate_ids(features: Iterable[dict]) -> dict[str, int]:
    counts = Counter(str(((f or {}).get("properties") or {}).get("id") or "")
                     for f in features)
    return {key: value for key, value in counts.items() if key and value > 1}


# ------------------------------------------------------------ 隔离批次登记表
def load_quarantine_registry(path: Path | None = None) -> dict:
    """读取隔离登记表；文件缺失时返回空表，退化为字段级门禁。"""
    target = Path(path) if path else QUARANTINE_REGISTRY
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"batches": []}
    return data if isinstance(data, dict) else {"batches": []}


def quarantined_run_ids(registry: dict | None = None) -> set[str]:
    data = registry if registry is not None else load_quarantine_registry()
    ids: set[str] = set()
    for batch in data.get("batches") or []:
        ids.update(str(item) for item in (batch.get("run_ids") or []) if item)
    return ids


def is_quarantined_batch(batch_id: str | None, *, registry: dict | None = None) -> bool:
    """按 run/release/batch id 判断是否属于隔离批次。"""
    key = str(batch_id or "")
    if not key:
        return False
    if key in QUARANTINED_BATCH_IDS:
        return True
    data = registry if registry is not None else load_quarantine_registry()
    for batch in data.get("batches") or []:
        if key == str(batch.get("batch_id") or "") or \
                key == str(batch.get("release_id") or "") or \
                key in {str(item) for item in (batch.get("run_ids") or [])}:
            return True
    return False


def is_quarantined_event(event: dict, *, registry: dict | None = None) -> bool:
    """事件级判定（供服务加载/Agent/样本池使用）。

    只按 run_id + 通道匹配，命中隔离登记表才拦截；显式审计查询由调用方放行。
    """
    run_id = str(event.get("run_id") or "")
    if not run_id:
        return False
    data = registry if registry is not None else load_quarantine_registry()
    channel = str(event.get("domain") or event.get("channel") or "")
    for batch in data.get("batches") or []:
        if run_id not in {str(item) for item in (batch.get("run_ids") or [])}:
            continue
        channels = {str(item) for item in (batch.get("channels") or [])}
        if channels and channel and channel not in channels:
            continue
        return True
    return False


def filter_quarantined_events(events: Iterable[dict], *,
                              registry: dict | None = None) -> tuple[list[dict], int]:
    """剔除隔离批次事件，返回 (保留, 剔除数)。"""
    data = registry if registry is not None else load_quarantine_registry()
    kept: list[dict] = []
    dropped = 0
    for event in events:
        if is_quarantined_event(event, registry=data):
            dropped += 1
            continue
        kept.append(event)
    return kept, dropped


def batch_manifest_quarantine_reasons(manifest: dict) -> list[str]:
    """河道批次 manifest 自证：退化走廊段或隔离标记。"""
    if not isinstance(manifest, dict):
        return []
    reasons: list[str] = []
    if str(manifest.get("batch_status") or "") in QUARANTINED_STATUS:
        reasons.append("batch_status_quarantined")
    for obs in (manifest.get("observations") or []):
        source = str((obs or {}).get("corridor_source") or "")
        if source in {"aoi_bbox", "none", "gap_no_corridor"}:
            reasons.append(f"{obs.get('aoi') or obs.get('segment_id')}:{source}")
    return reasons