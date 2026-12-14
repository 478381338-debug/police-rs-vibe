"""业务实体摘要：随智能体响应下发 entities，并提供轻量预览接口的数据。

统一字段（响应 <1KB）：
    {type, id, title, subtitle, status, summary_kv, target_url, extra_links, tech}
其中 title 是中文业务名称，id 只作为末尾淡色小字保留；tech 存放原始枚举，
前端默认折叠在“技术审计详情”里。
"""
from __future__ import annotations

import re
from urllib.parse import quote

from app.agent_thinking import PRIORITY_LABELS, humanize_text

TYPE_LABELS = {
    "event": "预警事件",
    "case": "案件",
    "layer": "图层槽位",
    "legal": "法条",
    "site": "专题",
    "term": "专业术语",
}

_EVENT_RE = re.compile(
    r"\b(?:"
    r"[A-Z]{2,6}-E-\d{4}-\d{3,6}"
    r"|RIV-[A-Z]{2,8}-\d{8}-\d{3,6}"
    r"|NRT-\d{8}-[A-Z]{2,12}-\d{3}"
    r"|GEE-[A-Z]-[A-Za-z0-9]{2,16}-\d{3,6}"
    r"|YT-(?:NRT|CAND|EV)-[A-Za-z0-9-]{4,24}"
    r")\b",
    re.IGNORECASE,
)
_CASE_RE = re.compile(r"\bCASE-[A-Za-z0-9-]{4,}\b", re.IGNORECASE)
_SLOT_RE = re.compile(r"\bL([1-8])(?:_[a-z0-9_]+)?\b", re.IGNORECASE)

TERMS: dict[str, dict] = {
    "P1": {"title": "一级高优", "summary": "变化面积大、裸土增强明显且有采掘形迹，优先安排核查。"},
    "P2": {"title": "二级关注", "summary": "存在可疑变化但证据尚不完整，纳入关注清单。"},
    "P3": {"title": "三级常规", "summary": "弱变化或远离矿带，按常规频次复核。"},
    "Q": {"title": "资料待补", "summary": "缺少有效观测或许可资料，暂不宜定性，先补资料。"},
    "F02": {"title": "新增开采面识别", "summary": "高分影像上新增的裸露开采面，需结合坑口与堆料判读。"},
    "F06": {"title": "新增便道识别", "summary": "为运输或设备进场新辟的道路痕迹，常与采掘活动伴生。"},
    "F07": {"title": "机具与堆料预检", "summary": "影像中可辨的挖掘机、破碎机或堆料场，仅作预检线索。"},
    "N01": {"title": "农田耕作干扰", "summary": "翻耕、清表、收割等农事活动会造成相似裸土变化，优先排误。"},
    "N02": {"title": "季节性植被变化", "summary": "物候与降水导致的植被波动，不等同人为开挖。"},
    "Q01": {"title": "影像质量不合格", "summary": "云量、阴影或分辨率不足，无法支撑定性判断。"},
    "BC1": {"title": "时序基线不一致", "summary": "两期影像季节或传感器差异过大，需重选基线。"},
    "BC2": {"title": "影像配准偏差", "summary": "两期影像未对准，边缘伪变化可能被误判为新增图斑。"},
    "BC3": {"title": "云阴影干扰", "summary": "云与阴影造成暗像元，需掩膜后再比较。"},
    "BC4": {"title": "地形阴影干扰", "summary": "山体阴影导致反射率下降，易与裸土混淆。"},
    "BC5": {"title": "水体边界变化", "summary": "河道水位涨落造成岸线变化，不等于采砂。"},
    "BC6": {"title": "建成区扩张干扰", "summary": "施工与城镇扩张形成裸地，需结合用地手续排除。"},
    "ΔBSI": {"title": "裸土增强幅度", "summary": "两期裸土指数之差，正值越大裸土增加越明显。"},
    "LOS": {"title": "雷达视线向形变", "summary": "InSAR 沿卫星视线方向的位移，不是垂直沉降。"},
    "GSD": {"title": "影像分辨率", "summary": "单个像元对应的地面尺寸，数值越小越清晰。"},
    "CUSUM": {"title": "累积和突变检测", "summary": "用累积偏差识别时序上的持续变化起点。"},
    "E0": {"title": "基线证据层", "summary": "事件成立所依据的原始观测与台账证据。"},
    "AHP": {"title": "层次分析法", "summary": "多因子权重排序方法，只用于排序不用于定性。"},
}

SITES: dict[str, dict] = {
    "p07": {
        "title": "P07 重点采矿样区",
        "summary": "烟台重点采石群样区，覆盖历史老坑、在采面与复绿区域。",
        "target_url": "/yantai/p07",
        "extra_links": [{"label": "实景三维", "url": "/yantai/p07?view=real"}],
    },
    "river": {
        "title": "河道采砂联合研判",
        "summary": "跨河段水色异常与采砂船线索的联合会商专题。",
        "target_url": "/river-joint",
        "extra_links": [],
    },
    "audit": {
        "title": "主动查漏审计",
        "summary": "固定抽样框、盲审队列与规则反哺台账，用于发现漏报。",
        "target_url": "/yantai/audit",
        "extra_links": [],
    },
    "aircase": {
        "title": "空地协同核查",
        "summary": "卫星初筛到无人机同机位精查的航线规划与取证。",
        "target_url": "/aircase",
        "extra_links": [],
    },
    "workspace": {
        "title": "案件办理",
        "summary": "建案、派单、证据上传与复核归档的唯一写操作入口。",
        "target_url": "/workspace",
        "extra_links": [],
    },
    "agent": {
        "title": "智能协办",
        "summary": "多智能体只读研判、反证排误与法条草稿。",
        "target_url": "/agent",
        "extra_links": [],
    },
}


def _priority_label(event: dict) -> str:
    label = str(event.get("priority_label") or "").strip()
    if label:
        return label
    return PRIORITY_LABELS.get(str(event.get("priority") or "Q").upper(), "资料待补")


def _base(entity_type: str, entity_id: str) -> dict:
    return {
        "type": entity_type,
        "id": entity_id,
        "title": TYPE_LABELS.get(entity_type, "业务对象"),
        "subtitle": "",
        "status": "",
        "summary_kv": [],
        "target_url": "",
        "extra_links": [],
        "tech": {"type": entity_type, "id": entity_id},
    }


def event_entity(event_id: str) -> dict:
    from app import warning_store

    entity = _base("event", event_id)
    entity["target_url"] = "/yantai?event_id=" + quote(event_id)
    entity["extra_links"] = [
        {"label": "无人机航线", "url": "/aircase?event_id=" + quote(event_id)},
        {"label": "新窗口打开", "url": "/yantai?event_id=" + quote(event_id)},
    ]
    try:
        event = warning_store.get_warning_event(event_id)
    except (LookupError, ValueError):
        entity["title"] = "预警事件 " + event_id
        entity["status"] = "事件台账未命中"
        return entity
    entity["title"] = str(event.get("title") or event_id)
    entity["subtitle"] = str(event.get("subtitle") or "")
    entity["status"] = str(event.get("disposition_status") or event.get("lifecycle") or "")
    entity["summary_kv"] = [
        {"k": "优先级", "v": _priority_label(event)},
        {"k": "观测状态", "v": str(event.get("observation_status") or "未读取")},
        {"k": "面积", "v": (f"{event.get('area_ha')} 公顷" if event.get("area_ha") not in (None, "") else "未测算")},
        {"k": "观测日期", "v": str(event.get("observed_at") or "未记录")},
    ]
    entity["tech"] = {
        "type": "event",
        "id": event_id,
        "priority": event.get("priority"),
        "run_id": event.get("run_id"),
        "observation_status": event.get("observation_status"),
    }
    try:
        case = warning_store.get_case_by_warning_event(event_id)
    except Exception:  # noqa: BLE001 - 关联案件只作附加入口
        case = None
    if case and case.get("id"):
        entity["extra_links"].append({
            "label": "案件办理",
            "url": "/workspace?case=" + quote(str(case["id"])),
        })
    return entity


def case_entity(case_id: str, user: dict | None = None) -> dict:
    from app import case_store

    entity = _base("case", case_id)
    entity["target_url"] = "/workspace?case=" + quote(case_id)
    entity["extra_links"] = [{"label": "新窗口打开", "url": "/workspace?case=" + quote(case_id)}]
    if not user:
        entity["title"] = "案件 " + case_id
        return entity
    try:
        case = case_store.get_case(case_id, user)
    except LookupError:
        # 业务界面上常见的是案件号（CASE-YYYYMMDD-NNN），这里解析为内部 id。
        case = next((item for item in case_store.list_cases(user, limit=500)
                     if str(item.get("case_no") or "").upper() == case_id.upper()
                     or str(item.get("id") or "").upper() == case_id.upper()), None)
        if case is None:
            entity["title"] = "案件 " + case_id
            entity["status"] = "案件未命中"
            return entity
    except PermissionError:
        entity["title"] = "案件 " + case_id
        entity["status"] = "无查看权限"
        return entity
    except ValueError:
        entity["title"] = "案件 " + case_id
        entity["status"] = "案件未命中"
        return entity
    real_id = str(case.get("id") or case_id)
    entity["id"] = real_id
    entity["target_url"] = "/workspace?case=" + quote(real_id)
    entity["extra_links"] = [{"label": "新窗口打开", "url": entity["target_url"]}]
    entity["title"] = str(case.get("title") or case.get("case_no") or case_id)
    entity["subtitle"] = str(case.get("location") or "")
    entity["status"] = str(case.get("status") or "")
    entity["summary_kv"] = [
        {"k": "案件号", "v": str(case.get("case_no") or case_id)},
        {"k": "承办人", "v": str(case.get("assignee_name") or "未指派")},
        {"k": "任务", "v": f"{len(case.get('tasks') or [])} 项"},
        {"k": "证据", "v": f"{len(case.get('evidence') or [])} 份"},
    ]
    entity["tech"] = {"type": "case", "id": case_id, "status": case.get("status")}
    if case.get("warning_event_id"):
        entity["extra_links"].append({
            "label": "来源预警",
            "url": "/yantai?event_id=" + quote(str(case["warning_event_id"])),
        })
    return entity


def normalize_slot(value: str) -> str | None:
    from app import yantai_layers

    text = str(value or "").strip()
    if text in yantai_layers.SLOT_IDS:
        return text
    found = _SLOT_RE.search(text)
    if not found:
        return None
    number = found.group(1)
    for slot_id in yantai_layers.SLOT_IDS:
        if slot_id.startswith("L" + number + "_"):
            return slot_id
    return None


def layer_entity(slot_id: str) -> dict:
    from app import yantai_layers

    entity = _base("layer", slot_id)
    entity["target_url"] = "/?open=layers&slot=" + quote(slot_id)
    entity["extra_links"] = [{"label": "新窗口打开", "url": entity["target_url"]}]
    try:
        status = yantai_layers.slot_status(slot_id)
    except Exception:  # noqa: BLE001 - 未知槽位返回基础信息
        entity["title"] = "图层槽位 " + slot_id
        return entity
    entity["title"] = str(status.get("label") or slot_id)
    entity["subtitle"] = str(status.get("role") or "")
    entity["status"] = str(status.get("status_label") or "未接入")
    entity["summary_kv"] = [
        {"k": "接入状态", "v": str(status.get("status_label") or "未接入")},
        {"k": "数据日期", "v": str(status.get("data_date") or "—")},
        {"k": "分辨率", "v": str(status.get("resolution") or "—")},
        {"k": "来源", "v": str(status.get("source") or "—")},
    ]
    entity["tech"] = {
        "type": "layer",
        "id": slot_id,
        "status": status.get("status"),
        "active_version": status.get("active_version"),
    }
    return entity


def legal_entity(entry_id: str) -> dict:
    from app import legal

    entity = _base("legal", entry_id)
    entry = legal.get_entry(entry_id)
    if not entry:
        entity["title"] = "法条 " + entry_id
        entity["status"] = "知识库未命中"
        return entity
    entity["title"] = f"{entry.get('law') or ''} {entry.get('article') or ''}".strip() or entry_id
    entity["subtitle"] = str(entry.get("heading") or "")
    entity["status"] = "法条草稿（需法制复核）"
    summary = str(entry.get("summary") or "")
    entity["summary_kv"] = [
        {"k": "适用说明", "v": summary[:90] + ("…" if len(summary) > 90 else "")},
        {"k": "性质", "v": "草稿摘要，不是正式法律意见"},
    ]
    entity["tech"] = {"type": "legal", "id": entry_id, "category": entry.get("category")}
    return entity


def term_entity(term_id: str) -> dict:
    entity = _base("term", term_id)
    item = TERMS.get(str(term_id or "").upper())
    if not item:
        entity["title"] = "专业术语 " + term_id
        entity["status"] = "词条未收录"
        return entity
    entity["title"] = item["title"]
    entity["subtitle"] = term_id
    entity["status"] = "通俗释义"
    entity["summary_kv"] = [{"k": "释义", "v": item["summary"]}]
    entity["tech"] = {"type": "term", "id": term_id}
    return entity


def site_entity(site_id: str) -> dict:
    entity = _base("site", site_id)
    item = SITES.get(str(site_id or "").lower())
    if not item:
        entity["title"] = "专题 " + site_id
        entity["status"] = "专题未收录"
        return entity
    entity["title"] = item["title"]
    entity["status"] = "覆盖说明"
    entity["summary_kv"] = [{"k": "简介", "v": item["summary"]}]
    entity["target_url"] = item["target_url"]
    entity["extra_links"] = list(item.get("extra_links") or [])
    entity["tech"] = {"type": "site", "id": site_id}
    return entity


def preview(entity_type: str, entity_id: str, user: dict | None = None) -> dict:
    kind = str(entity_type or "").strip().lower()
    value = str(entity_id or "").strip()
    if not value:
        raise ValueError("缺少实体编号")
    if kind == "event":
        return event_entity(value)
    if kind == "case":
        return case_entity(value, user)
    if kind == "layer":
        slot = normalize_slot(value)
        if not slot:
            raise ValueError(f"未知图层槽位：{value}")
        return layer_entity(slot)
    if kind == "legal":
        return legal_entity(value)
    if kind == "term":
        return term_entity(value)
    if kind == "site":
        return site_entity(value)
    raise ValueError("type 只能是 event/case/layer/legal/site/term")


def _entity_key(item: dict) -> str:
    return f"{item.get('type')}:{item.get('id')}"


def build_entities(message: str, state, response: dict, user: dict | None = None) -> list[dict]:
    """汇总本次回答涉及的实体，供前端零额外请求渲染胶囊与浮卡。"""
    found: dict[str, dict] = {}
    event_id = getattr(state, "event_id", None)
    case_id = getattr(state, "case_id", None)
    text = str(message or "") + " " + str((response or {}).get("answer") or "")
    if not event_id:
        hit = _EVENT_RE.search(text)
        event_id = hit.group(0).upper() if hit else None
    if not case_id:
        hit = _CASE_RE.search(text)
        case_id = hit.group(0).upper() if hit else None
    if event_id:
        entity = event_entity(event_id)
        found[_entity_key(entity)] = entity
    if case_id:
        entity = case_entity(case_id, user)
        found[_entity_key(entity)] = entity
    for draft in getattr(state, "legal_drafts", None) or []:
        entry_id = draft.get("id")
        if entry_id:
            entity = legal_entity(str(entry_id))
            found[_entity_key(entity)] = entity
    for slot_id in getattr(state, "layer_slots", None) or []:
        entity = layer_entity(slot_id)
        found[_entity_key(entity)] = entity
    for match in _SLOT_RE.finditer(str((response or {}).get("answer") or "")):
        slot = normalize_slot(match.group(0))
        if slot:
            entity = layer_entity(slot)
            found[_entity_key(entity)] = entity
    return list(found.values())


def humanize_entity(entity: dict) -> dict:
    """预览接口返回前统一清洗英文枚举。"""
    out = dict(entity)
    out["title"] = humanize_text(out.get("title") or "")
    out["subtitle"] = humanize_text(out.get("subtitle") or "")
    out["status"] = humanize_text(out.get("status") or "")
    out["summary_kv"] = [
        {"k": humanize_text(item.get("k") or ""), "v": humanize_text(str(item.get("v") or ""))}
        for item in out.get("summary_kv") or []
    ]
    return out