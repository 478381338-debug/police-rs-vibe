"""C1：标准区域配置包加载器。

只读 JSON 配置，不包含任何区域专属业务分支；新增地区只需新增配置包。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[1] / "configs" / "regions"
REQUIRED_FIELDS = (
    "region_code", "display_name", "deployment_maturity", "event_id_prefix",
    "crs", "bbox", "available_layers", "missing_layers", "missing_layer_policy",
    "data_freshness", "kb_version", "enabled_tools",
)
MATURITY_VALUES = {"production_pilot", "adaptation_verified_sample_only"}
EVENT_PREFIX_RE = re.compile(r"^[A-Z]{2,6}-E-$")


def _config_dir(config_dir: Path | None) -> Path:
    return Path(config_dir or DEFAULT_CONFIG_DIR)


def load_region_pack(region_code: str, config_dir: Path | None = None) -> dict:
    code = str(region_code or "").strip().lower()
    if not code:
        raise ValueError("region_code 不能为空")
    path = _config_dir(config_dir) / f"{code}.json"
    if not path.exists():
        raise ValueError(f"区域配置包不存在：{code}")
    pack = json.loads(path.read_text(encoding="utf-8"))
    errors = validate_region_pack(pack)
    if errors:
        raise ValueError("区域配置包不合法：" + "；".join(errors))
    return pack


def list_region_packs(config_dir: Path | None = None) -> list[dict]:
    packs = []
    for path in sorted(_config_dir(config_dir).glob("*.json")):
        try:
            pack = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        packs.append({
            "region_code": pack.get("region_code") or path.stem,
            "display_name": pack.get("display_name"),
            "deployment_maturity": pack.get("deployment_maturity"),
            "event_id_prefix": pack.get("event_id_prefix"),
            "data_freshness": pack.get("data_freshness"),
            "missing_layer_policy": pack.get("missing_layer_policy"),
        })
    return packs


def valid_region_codes(config_dir: Path | None = None) -> set[str]:
    """动态读取当前已配置的全部合法区域代码。"""
    codes = {str(item.get("region_code") or "").strip().lower() for item in list_region_packs(config_dir)}
    return {code for code in codes if code}


def event_prefix_map(config_dir: Path | None = None) -> dict[str, str]:
    """构建事件前缀到区域代码的动态映射，避免业务代码硬编码区域分支。"""
    mapping: dict[str, str] = {}
    for item in list_region_packs(config_dir):
        code = str(item.get("region_code") or "").strip().lower()
        prefix = str(item.get("event_id_prefix") or "").strip().upper()
        if not code or not prefix:
            continue
        mapping[prefix] = code
        short = prefix.split("-", 1)[0]
        if short and short not in mapping:
            mapping[short] = code
    return mapping


def validate_region_pack(pack: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(pack, dict):
        return ["配置包必须是 JSON 对象"]
    for field_name in REQUIRED_FIELDS:
        if field_name not in pack:
            errors.append(f"缺少字段 {field_name}")
    bbox = pack.get("bbox")
    if not (isinstance(bbox, list) and len(bbox) == 4):
        errors.append("bbox 必须是 4 个数值 [minx,miny,maxx,maxy]")
    elif not (float(bbox[0]) < float(bbox[2]) and float(bbox[1]) < float(bbox[3])):
        errors.append("bbox 顺序必须是 [minx,miny,maxx,maxy]")
    if pack.get("deployment_maturity") not in MATURITY_VALUES:
        errors.append("deployment_maturity 不在允许枚举内")
    if pack.get("missing_layer_policy") != "explicit_unavailable_no_guess":
        errors.append("missing_layer_policy 必须为 explicit_unavailable_no_guess")
    prefix = str(pack.get("event_id_prefix") or "").strip()
    if not EVENT_PREFIX_RE.fullmatch(prefix):
        errors.append("event_id_prefix 必须符合 <2-6位大写字母>-E- 格式（如 YT-E-、HZ-E-）")
    tools = pack.get("enabled_tools")
    if not (isinstance(tools, list) and all(isinstance(item, str) and item for item in tools)):
        errors.append("enabled_tools 必须是非空字符串数组")
    return errors


def region_of_event(event_id: str | None, config_dir: Path | None = None) -> str:
    text = str(event_id or "").strip().upper()
    if not text:
        return "yantai"
    mapping = event_prefix_map(config_dir)
    for prefix, code in sorted(mapping.items(), key=lambda kv: -len(kv[0])):
        if "-" in prefix and text.startswith(prefix):
            return code
    head = text.split("-", 1)[0]
    if head in mapping:
        return mapping[head]
    return "yantai"
