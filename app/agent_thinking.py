"""智能体思考过程：统一 7 阶段业务语言、思考步骤收集与英文枚举去噪。

设计边界：
1. 思考步骤只由编排器已执行的事实生成，不新增、不臆造结论；
2. 工具名、状态码在业务侧一律转中文，原始值只保留在技术审计字段；
3. 说明文字里的英文枚举统一改写为业务中文，原始 answer 字段保持不变，
   兼容既有接口与自动化测试。
"""
from __future__ import annotations

import re
import time

STAGES: tuple[tuple[str, str], ...] = (
    ("intent", "意图识别"),
    ("scout", "遥感侦察"),
    ("multisource", "多源核验"),
    ("skeptic", "反证排误"),
    ("jurist", "法制研判"),
    ("inspector", "核查规划"),
    ("critic", "合规自检"),
)
STAGE_LABELS = dict(STAGES)

# 28 个只读工具的业务中文名；界面与思考过程只展示这些名称。
TOOL_LABELS = {
    "get_platform_health": "平台健康检查",
    "get_yantai_overview": "烟台监测概况",
    "list_yantai_events": "预警线索检索",
    "get_yantai_event": "读取预警事件事实",
    "get_review_plan_context": "复核计划上下文",
    "get_p07_assessment": "P07 样区评估",
    "search_legal": "适用法条检索",
    "get_legal_checklist": "现场取证清单匹配",
    "get_case": "读取案件事实",
    "list_cases": "案件列表检索",
    "get_evidence_chain": "证据链完整性深校",
    "plan_arrival_circle": "30 分钟到达圈测算",
    "search_negative_cases": "误报反证检索",
    "get_weather_window": "天气时间窗核查",
    "score_evidence_sufficiency": "证据完备度评估",
    "classify_disturbance": "干扰排误诊断",
    "get_terrain_context": "地形坡度核查",
    "get_review_feedback": "复核反馈检索",
    "match_management_zones": "管理区与许可核验",
    "get_warning_event_timeline": "事件时间线复核",
    "get_warning_event_case_status": "关联案件状态核对",
    "get_agent_run_trace": "运行轨迹回溯",
    "retrieve_similar_feedback_cases": "历史核实案例比对",
    "get_learning_metrics": "经验记忆库指标",
    "get_layer_slot_status": "图层槽位状态检查",
    "get_active_release_diff": "发布版本差异比对",
    "list_river_candidates": "河道采砂候选检索",
    "get_model_gate_status": "模型门控状态",
}

GATE_LABELS = {
    "exclude": "建议核对反证后排除",
    "retain": "保留候选，转现场核查",
    "need_more": "证据不足，先补资料",
    "gap_stop": "观测缺口，停止定性",
    "pending": "进行中",
}

PRIORITY_LABELS = {
    "P1": "一级高优",
    "P2": "二级关注",
    "P3": "三级常规",
    "Q": "资料待补",
}

INTENT_LABELS = {
    "discovery": "线索发现",
    "compliance": "合规研判",
    "dispatch": "核查调度",
    "evidence": "证据审核",
    "overview": "平台总览",
    "multisource": "多源监测",
    "review_plan": "班次补查规划",
    "analytics": "全域数据分析",
    "search": "地区与线索检索",
    "knowledge": "知识库报告",
    "tool": "工具直调",
    "safety": "安全拒答",
}

STATUS_LABELS = {
    "running": "进行中",
    "done": "已完成",
    "skipped": "已跳过",
    "blocked": "已拦截",
    "fallback": "已回退",
}


def tool_label(name: str | None) -> str:
    return TOOL_LABELS.get(str(name or ""), "平台只读工具")


def tool_labels(names) -> list[str]:
    out: list[str] = []
    for name in names or []:
        label = tool_label(name)
        if label not in out:
            out.append(label)
    return out


class ThinkingCollector:
    """收集一次运行的思考步骤，并通过回调实时推送 SSE 事件。"""

    def __init__(self, on_event=None):
        self.steps: list[dict] = []
        self._by_stage: dict[str, dict] = {}
        self._started: dict[str, float] = {}
        self._counter = 0
        self.on_event = on_event

    def emit(self, event_type: str, payload: dict) -> None:
        if not self.on_event:
            return
        try:
            self.on_event(event_type, payload)
        except Exception:  # noqa: BLE001 - 推送失败不能影响研判
            pass

    def _next_id(self, stage: str) -> str:
        self._counter += 1
        return f"step-{self._counter}-{stage}"

    def begin(self, stage: str, title: str, thought: str = "",
              tools: list[str] | None = None, source: str = "workflow") -> dict:
        step = {
            "step_id": self._next_id(stage),
            "stage": stage,
            "stage_label": STAGE_LABELS.get(stage, stage),
            "status": "running",
            "title": title,
            "thought": thought,
            "finding": "",
            "decision": "",
            "tools": list(tools or []),
            "elapsed_ms": 0,
            "source": source,
        }
        self.steps.append(step)
        self._by_stage[stage] = step
        self._started[stage] = time.monotonic()
        self.emit("stage_start", {
            "step_id": step["step_id"], "stage": stage,
            "stage_label": step["stage_label"], "title": title,
            "thought": thought, "tools": step["tools"], "source": source,
        })
        return step

    def end(self, stage: str, finding: str = "", decision: str = "",
            status: str = "done", tools: list[str] | None = None) -> dict:
        step = self._by_stage.get(stage)
        if step is None:
            step = self.begin(stage, STAGE_LABELS.get(stage, stage))
        step["status"] = status
        step["finding"] = finding
        step["decision"] = decision
        if tools is not None:
            step["tools"] = list(tools)
        started = self._started.get(stage)
        step["elapsed_ms"] = int((time.monotonic() - started) * 1000) if started else 0
        self.emit("thought", {"step": dict(step)})
        return step

    def skip(self, stage: str, reason: str) -> dict:
        step = self._by_stage.get(stage) or self.begin(
            stage, STAGE_LABELS.get(stage, stage), thought=reason)
        step["status"] = "skipped"
        step["decision"] = reason
        started = self._started.get(stage)
        step["elapsed_ms"] = int((time.monotonic() - started) * 1000) if started else 0
        self.emit("thought", {"step": dict(step)})
        return step

    def block(self, stage: str, reason: str, title: str | None = None) -> dict:
        step = self.begin(stage, title or STAGE_LABELS.get(stage, stage), thought=reason)
        step["status"] = "blocked"
        step["decision"] = reason
        self.emit("thought", {"step": dict(step)})
        return step

    def fallback(self, stage: str, reason: str, title: str | None = None) -> dict:
        step = self.begin(stage, title or STAGE_LABELS.get(stage, stage), thought=reason)
        step["status"] = "fallback"
        step["decision"] = reason
        self.emit("thought", {"step": dict(step)})
        return step

    def to_list(self) -> list[dict]:
        return [dict(step) for step in self.steps]

    def has(self, stage: str) -> bool:
        return stage in self._by_stage

    def extend(self, steps) -> None:
        """并入云端已解析的思考步骤，保持业务顺序并补发 SSE 事件。"""
        for step in steps or []:
            item = dict(step)
            item["step_id"] = str(item.get("step_id") or self._next_id(
                str(item.get("stage") or "intent")))
            self.steps.append(item)
            self.emit("thought", {"step": dict(item)})


# ---------------------------------------------------------------- 业务语义化

_ENUM_REPLACEMENTS = (
    ("draft_requires_legal_review", "需法制复核"),
    ("stopped_fail_safe", "安全停机"),
    ("agentarts_studio_preview", "华为云 Studio 预览"),
    ("agentarts_runtime", "华为云 AI"),
    ("local_multi", "免费工作流"),
    ("valid=true · deep=true", "完整性校验通过 · 逐文件深校"),
    ("valid=false · deep=true", "完整性校验未通过 · 逐文件深校"),
    ("valid=true", "完整性校验通过"),
    ("valid=false", "完整性校验未通过"),
    ("deep=true", "逐文件深校"),
    ("deep=false", "仅链头校验"),
    ("post_filter", "出口过滤"),
    ("review_status", "复核状态"),
)

_CODE_LABELS = {
    "gap_stop": "观测缺口",
    "need_more": "资料待补",
    "exclude": "建议排除",
    "retain": "保留候选",
    "pending": "进行中",
    "valid": "有效观测",
    "gap": "观测缺口",
    "conflict": "观测冲突",
}

_REASON_LABELS = {
    "timeout": "网络超时",
    "connect_error": "网络连接失败",
    "auth_error": "鉴权失败",
    "auth_401": "鉴权失败",
    "auth_403": "无访问权限",
    "rate_limited": "请求过于频繁",
    "protocol_error": "云端响应格式异常",
    "config_missing": "云端配置缺失",
    "unknown": "未知原因",
}


def humanize_text(text: str) -> str:
    """把面向开发的英文枚举、状态码改写为业务中文，不改动事实数字。"""
    out = str(text or "")
    for raw, label in _ENUM_REPLACEMENTS:
        out = out.replace(raw, label)
    for code, label in _CODE_LABELS.items():
        out = re.sub(r"(?<![A-Za-z0-9_])" + re.escape(code) + r"(?![A-Za-z0-9_])", label, out)
    for code, label in _REASON_LABELS.items():
        out = out.replace(f"[{code}]", f"[{label}]")
    return out


def business_answer(answer: str) -> str:
    """业务展示用正文；保留原始 answer 以兼容既有调用与测试。"""
    return humanize_text(answer)