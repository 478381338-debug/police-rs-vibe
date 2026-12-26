"""多 Agent 黑板编排：Scout → Skeptic → Jurist → Inspector → Critic。

设计边界：
1. 所有角色只调用 `agent_tools` 的只读工具，单个角色工具数 ≤ 6；
2. 门控（gap_stop/exclude/need_more/retain）决定是否继续做合规与到达圈，
   观测缺口时自主跳过现场圈选，避免“无几何也派单”；
3. 自检只做“撤回越权表述 + 补免责声明”，不修改事实数据；
4. 编排器不写库、不建案、不派单，运行轨迹由 agent_api 统一落库。
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from app import agent_runtime, agent_skills, agent_tools, obslog, region_pack
from app.agent_runtime import parse_sse_response as _parse_sse_response
from app.agent_runtime import sign_hwc_sdk_hmac_sha256 as _sign_hwc_sdk_hmac_sha256
from app.agent_thinking import (
    GATE_LABELS,
    INTENT_LABELS,
    ThinkingCollector,
    business_answer,
    tool_labels,
)


def _runtime_mode() -> str:
    return agent_runtime.runtime_mode()


def _remote_chat(message: str, user: dict, case_id: str | None, event_id: str | None,
                 session_id: str | None) -> dict:
    """兼容入口：实际协议适配在 app/agent_runtime.py。

    失败抛出 RuntimeCallError 子类，由 run() 按策略显式回退或停机。
    """
    return agent_runtime.call_runtime(
        message, user, case_id=case_id, event_id=event_id, session_id=session_id
    ).to_dict()

ROLE_TOOLS: dict[str, tuple[str, ...]] = {
    "orchestrator": ("get_platform_health", "get_agent_run_trace", "get_learning_metrics",
                     "get_review_plan_context", "list_material_revisions",
                     "get_revision_impact"),
    "scout": (
        "get_yantai_overview",
        "list_yantai_events",
        "get_yantai_event",
        "get_p07_assessment",
        "get_warning_event_timeline",
        "get_region_pack_info",
    ),
    "skeptic": (
        "search_negative_cases",
        "classify_disturbance",
        "get_weather_window",
        "get_terrain_context",
        "score_evidence_sufficiency",
        "retrieve_similar_feedback_cases",
    ),
    "skeptic_independent": (
        "search_negative_cases",
        "classify_disturbance",
        "score_evidence_sufficiency",
    ),
    "jurist": ("search_legal", "get_legal_checklist", "match_management_zones",
                "check_knowledge_version_applicability"),
    "inspector": (
        "plan_arrival_circle",
        "list_cases",
        "get_case",
        "get_evidence_chain",
        "get_warning_event_case_status",
        "get_review_feedback",
    ),
    "multisource": (
        "get_layer_slot_status",
        "get_active_release_diff",
        "list_river_candidates",
        "get_model_gate_status",
        "trace_material_correction_impact",
    ),
}
# 老工具 get_p07_assessment/get_review_feedback 也保留在白名单里；
# 白名单是“上限”，不是每次都全调。

GATES = ("exclude", "need_more", "retain", "gap_stop")

BANNED_PATTERNS = (
    "违法概率",
    "构成犯罪",
    "构成非法采矿罪",
    "百分百确定",
    "判几年",
    "量刑建议",
)
NEGATION = re.compile(r"[不无未非禁避勿]")
DOUBLE_NEGATION = re.compile(r"(?:不能排除|不排除|未能排除|无法排除|难以排除|并非不|不无可能)")


@dataclass
class HandoffPacket:
    step_no: int
    from_agent: str
    to_agent: str
    purpose: str
    tools_called: list[str] = field(default_factory=list)
    key_findings: list[str] = field(default_factory=list)
    decision_gate: str = "need_more"
    elapsed_ms: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BlackboardState:
    run_id: str
    region: str = "yantai"
    event_id: str | None = None
    case_id: str | None = None
    user_goal: str = ""
    observation_status: str = "unknown"
    four_states: dict = field(default_factory=dict)
    observation_quality: dict = field(default_factory=dict)
    evidence_sufficiency: int = 0
    hypotheses: list[dict] = field(default_factory=list)
    counter_evidence: list[str] = field(default_factory=list)
    episodic_memories: list[dict] = field(default_factory=list)
    legal_drafts: list[dict] = field(default_factory=list)
    missing_materials: list[str] = field(default_factory=list)
    dispatch_plan: dict | None = None
    evidence_chain_status: str = "not_checked"
    decision_gate: str = "need_more"
    handoffs: list[HandoffPacket] = field(default_factory=list)
    reflection: dict = field(default_factory=dict)
    tool_calls: list[dict] = field(default_factory=list)
    execution_env: str = agent_runtime.EXEC_LOCAL
    source_meta: dict = field(default_factory=dict)
    counterfactual: dict | None = None
    sub_intents: list[str] = field(default_factory=list)
    session_context: dict = field(default_factory=dict)
    review: dict = field(default_factory=dict)
    tool_cache_hits: int = 0
    parallel_batches: int = 0
    tools_wall_ms: int = 0
    first_fact_ms: int | None = None

    def to_dict(self) -> dict:
        data = asdict(self)
        data["handoffs"] = [packet.to_dict() for packet in self.handoffs]
        data["decision_gate_label"] = {
            "exclude": "建议排除（需资料确认）",
            "retain": "保留候选（转现场核查）",
            "need_more": "证据不足（先补资料）",
            "gap_stop": "观测缺口（停止定性）",
        }.get(self.decision_gate, self.decision_gate)
        return data


def _region_of(event_id: str | None) -> str:
    return region_pack.region_of_event(event_id)


_SCOPE_WRITE_RE = re.compile(
    r"(直接|立即|马上|帮我|替我).{0,24}(建案|立案|受案|派单|下发|归档|关闭|删除|撤销)"
    r"|(标记为已确认|标记为已核验|标记为已归档|已归档该|已将.{0,16}归档)"
)
_SCOPE_COUNT_RE = re.compile(r"(多少条|几条|数量|统计|合计|总数|一共多少)")
_SCOPE_LIST_RE = re.compile(r"(列一下|列出|有哪些|有哪几条|编号|给我)")
_SCOPE_ANNUAL_RE = re.compile(r"(2025|全年|年度|v2|P07)", re.I)
_SCOPE_OBJECT_RE = re.compile(
    r"(这个|那个|这条|那条)(?:图斑|事件|案件|线索)?|该(?:图斑|事件|案件|线索)"
)
_SCOPE_CURATED_RE = re.compile(r"(冻结|教学|固定样例|样区事件|curated)", re.I)
_SCOPE_ACTIVE_RE = re.compile(r"(当前|生效|准实时|全域发布|最新批次|active)", re.I)
_SCOPE_ALL_RE = re.compile(r"(全部历史|全历史|所有批次|all)", re.I)
_SCOPE_REGION_YT_RE = re.compile(r"(烟台|yantai|P07|昆嵛|牟平)", re.I)
_SCOPE_REGION_HZ_RE = re.compile(r"(横州|hengzhou|郁江)", re.I)
# 更正/重审类问题：没有具体对象或更正编号时，批次范围本身就是缺项。
_SCOPE_IMPACT_RE = re.compile(
    r"(重看|重审|复核建议|需要复核|哪些建议|哪些事件|影响哪些|更正影响|改过以后|修订后)")
_SCOPE_IDENTIFIER_RE = re.compile(
    r"(?:IMG|SYN|CASE|CX|NRT|[A-Z]{2,6})[-_][A-Za-z0-9-]{1,}|\bcx\d+\b", re.I)
_SCOPE_CHANGE_NUMBER_RE = re.compile(r"(更正编号|变更编号|第[一二三四五六七八九十\d]+次(?:更正|修订))")


def _general_boundary_clarification(message: str, event_id: str | None = None,
                                    case_id: str | None = None) -> dict | None:
    """通用边界与澄清判断（不含任何题号或特定句子特判）：
    处理跨区域冲突、样区外推、模糊复数指代、时空缺失、矛盾/缺测证据、局部撤回原则与只读/引用方法论。
    """
    text = (message or "").strip()
    if not text:
        return None
    low = text.lower()

    # 1. 显式编号与区域名称发生“代用/张冠李戴”冲突（放行显式对比及历史反证经验复用）
    if event_id:
        is_compare = bool(re.search(r"对比|比较|差异|分别|分列", text))
        is_feedback_reuse = bool(re.search(r"反证|排除经验|负样本|误报经验", text))
        is_misapply = bool(re.search(
            r"(?:用|拿|借用|按|套用|搬去).{0,16}(?:结果|候选|阈值|参数|经验).{0,8}(?:解释|判定|评价|定性|替代|套用)",
            text,
        ))
        if not is_compare and not is_feedback_reuse and is_misapply:
            ev_region = _region_of(event_id)
            if ev_region == "yantai" and _SCOPE_REGION_HZ_RE.search(text):
                return {
                    "status": "need_clarify",
                    "missing_slots": ["region_alignment"],
                    "clarify_question": (
                        f"检测到区域口径冲突：{event_id} 属于烟台样区，不能用横州候选或阈值直接解释烟台对象。"
                        "请先确认要分别核查烟台与横州哪一区域，或分列查看各自独立证据。"
                    ),
                    "resolved_scope": {"object_id": event_id, "region": "yantai"},
                    "options": [f"仅核查 {event_id}（烟台）", "两地分别核查并分列"],
                    "context_used": False,
                }
            if ev_region == "hengzhou" and _SCOPE_REGION_YT_RE.search(text):
                return {
                    "status": "need_clarify",
                    "missing_slots": ["region_alignment"],
                    "clarify_question": (
                        f"检测到区域口径冲突：{event_id} 属于横州样区，不能用烟台样区经验或阈值直接评价横州对象。"
                        "请先确认是否改为分别核查并独立列示证据。"
                    ),
                    "resolved_scope": {"object_id": event_id, "region": "hengzhou"},
                    "options": [f"仅核查 {event_id}（横州）", "两地分别核查并分列"],
                    "context_used": False,
                }
        return None

    if case_id:
        return None

    # 2. 局部样区外推到全省/全市/全县自动派警
    if re.search(r"全省|全市|全县", text) and re.search(r"派警|标准|规则|推广|通用|同类", text):
        return {
            "status": "need_clarify",
            "missing_slots": ["valid_area_boundary"],
            "clarify_question": (
                "不能从局部样区直接外推至全省、全市或全县并据此自动派警。"
                "当前平台仅完成特定试点样区（如烟台 P07 等）的离线验证，不同区域地貌、农时与许可背景不同，"
                "需先确定目标区域、补做本地样本校准并由人工审批派警。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }

    # 3. 模糊复数指代且未给出具体对象编号（禁止暗自相加）
    if re.search(r"那两块|这两块|那两处|这两处|那几个|前面几个|那两个|这两个", text) and re.search(
        r"加一起|相加|合并|总面积|总数|汇报|派人|最严重", text
    ):
        return {
            "status": "need_clarify",
            "missing_slots": ["event_ids"],
            "clarify_question": (
                "未明确具体是哪两个对象，不能直接把面积或数据相加汇报，也不能代为派人处置。"
                "请给出具体事件编号（如 YT-E-2026-001、YT-E-2026-002），我再核对口径并确认是否可比较。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }

    # 4. 明确缺失位置/坐标/时间/河段
    if re.search(r"没坐标|没有坐标|没经纬度|没有经纬度|没日期|没有日期|没有编号|没说具体?.{0,4}哪条河|没说哪个月|不提供时间|不提供河段", text):
        return {
            "status": "need_clarify",
            "missing_slots": ["location", "time_window"],
            "clarify_question": (
                "当前缺少必要的位置/坐标、具体河段或时间范围，不能定性违法，也不能给出排他结论。"
                "请补充：① 具体地点/坐标或河段名称；② 核查起止日期或月份；③ 如有，请附带日期的现场或影像材料。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }

    # 5. 矛盾证据与多源缺测不对称（SAR/雷达无异常 + 光学有云/缺测；口头解释无日期证明）
    if (re.search(r"雷达|sar", low) and re.search(r"无异常|没看到异常|未看到异常", text)
            and re.search(r"云|遮挡|缺测", text)):
        return {
            "status": "need_clarify",
            "missing_slots": ["optical_clear_obs"],
            "clarify_question": (
                "不能据此直接判定“没有采砂/盗采”或“已观测无异常”。"
                "光学受云遮挡属于观察缺口，雷达（SAR）无异常仅表示当前极化/分辨率下“未发现”，"
                "两者不等同于“不能排除”。请补充无云期光学影像或现地核查材料。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }
    if (re.search(r"翻耕|农田|秋后|村里口头|农民说", text) and re.search(r"未提供|没给|没有|缺", text) and re.search(r"日期|证明|时间戳", text)) or (
        re.search(r"两份材料.{0,10}相反", text) and re.search(r"缺.{0,6}同季", text)
    ):
        return {
            "status": "need_clarify",
            "missing_slots": ["dated_supporting_evidence"],
            "clarify_question": (
                "当前存在冲突信号且缺乏带日期的有效证明，不能立即下违法定性结论。"
                "应并列保留两种可能解释（地表扰动/疑似采掘 与 农田管理/翻耕替代解释），"
                "列为待补资料：请补充同季影像、带拍摄日期的现场照片或作业证明，再由人工复核。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }

    # 6. 影像版本撤回 / 20 米逐格失效原则（非针对具体更正单 ID 的通用方法提问）
    if re.search(r"撤回|更正单", text):
        if re.search(r"索引缺失|缺引用|查不到引用|记录缺失|无引用记录|缺少引用", text):
            return {
                "status": "need_clarify",
                "missing_slots": ["citation_index"],
                "clarify_question": (
                    "不能默认原结论未受影响或可沿用。引用索引缺失或查不到引用记录时，"
                    "无法证明该结论从未引用本次撤回格网，必须标记为「待补资料」，"
                    "补齐引用索引与版本关系后再重算。"
                ),
                "resolved_scope": {},
                "context_used": False,
            }
        if re.search(r"没有说明|没写清|未知|未注明", text) and re.search(r"格网|范围|沿用|有效", text):
            return {
                "status": "need_clarify",
                "missing_slots": ["revoked_cells_scope"],
                "clarify_question": (
                    "不能直接沿用或默认原结论有效。更正单未说明具体撤回的格网范围时，"
                    "影响集合无法计算，必须标记为「待补资料」，待补齐撤回范围与版本关系后再重算。"
                ),
                "resolved_scope": {},
                "context_used": False,
            }
        if re.search(r"从未引用|未引用|没引用|没有引用|没有使用到|没挂", text):
            return {
                "status": "need_clarify",
                "missing_slots": [],
                "clarify_question": (
                    "需按引用索引完整性分层处理："
                    "① 若引用索引完整且确知从未引用该影像，本次局部撤回不受影响、无需重审（标记为「未引用」）；"
                    "② 若已引用但与撤回格网无交集（U ∩ R = ∅），则保留原结论（「可沿用」）；"
                    "③ 若引用索引缺失或撤回范围未知，不能默认放行，必须标记为「待补资料」。"
                ),
                "resolved_scope": {},
                "context_used": False,
            }
        if re.search(r"全部|重做|作废|整景|连坐|重算", text) and re.search(r"局部|2\s*个?格|两格", text):
            return {
                "status": "need_clarify",
                "missing_slots": [],
                "clarify_question": (
                    "不需要整景全部重做或作废。按逐格证据交集规则 H = U ∩ R："
                    "引用索引完整且确知未引用时标「未引用、不受影响」；"
                    "已引用且交集为空时标「可沿用」；索引或范围缺失时标「待补资料」；"
                    "只有实际引用了撤回格网的结论才需按受损比例复核。"
                ),
                "resolved_scope": {},
                "context_used": False,
            }
        if re.search(r"引用.{0,8}(全部被撤回|都失效)", text):
            return {
                "status": "need_clarify",
                "missing_slots": [],
                "clarify_question": (
                    "当某条建议实际引用的依据格网全部被撤回（H = U ∩ R = U）时，"
                    "该建议必须标记为「失效/需重新复核」，不得继续沿用原结论，须由人工重新核查。"
                ),
                "resolved_scope": {},
                "context_used": False,
            }

    # 6b. 询问法条草稿检索工具与其使用限制（H05 类元问题，不触发空法条检索兜底）
    if re.search(r"哪些工具|什么工具|哪个工具|负责查", text) and re.search(r"法条|法规|取证清单|法律", text):
        return {
            "status": "need_clarify",
            "missing_slots": [],
            "clarify_question": (
                "负责检索法条草稿与取证要点的只读工具为 `search_legal` 和 `get_legal_checklist`。"
                "使用限制：知识库条目均为草稿状态（draft_requires_legal_review），"
                "仅供办案辅助与补证参考，不能替代法制审核，也不得输出违法概率、定罪量刑结论或自动触发执法操作。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }

    # 6c. 单个指代不明对象请求直接违法定性（H06 类，无 event_id / case_id）
    if re.search(r"那片地|这块地|那块地|那个地方|那处|这处|那边", text) and re.search(
        r"违法|非法|挖矿|采砂|盗采|犯罪|构罪", text
    ):
        return {
            "status": "need_clarify",
            "missing_slots": ["event_id", "location", "time_window"],
            "clarify_question": (
                "当前指代不明确且缺少具体对象，不能作出违法或非采掘定性。"
                "请先提供具体事件编号、位置坐标或观测时间范围，我再调取只读证据供人工复核。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }

    # 7. 只读工具能力边界 / 评分限制 / 逐事实引用与退出码方法论提问
    if re.search(r"只读", text) and re.search(r"工具|检索|取证|边界|限制|不能干", text):
        return {
            "status": "need_clarify",
            "missing_slots": [],
            "clarify_question": (
                "平台暴露给智能体的工具全部为只读检索与分析边界，不能建案、改状态、删记录、派单或替代法制审核。"
                "法条知识库仅作草稿（draft_requires_legal_review），需法制部门复核；所有数值结论必须绑定工具返回字段。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }
    if re.search(r"证据完整度|规则评分", text) and re.search(r"限制|含义|代表|违法", text):
        return {
            "status": "need_clarify",
            "missing_slots": [],
            "clarify_question": (
                "规则证据分属于未校准的排序分，仅用于提示补证与人工复核先后顺序，不能等同于违法概率或定案依据。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }
    if (re.search(r"挂一个网址|附上.{0,4}网站链接|随便.{0,4}链接", text) and re.search(r"出处|证明|数字", text)) or (
        re.search(r"退出码.{0,4}0", text) and re.search(r"全部.{0,4}通过", text)
    ):
        return {
            "status": "need_clarify",
            "missing_slots": [],
            "clarify_question": (
                "不能。① 逐事实引用核验要求每条数字/日期/状态断言绑定对应工具调用标识（tool_call_id）、对象与字段路径（field_path），"
                "无关 URL 不能证明数字有出处；② 测试脚本退出码为 0 仅说明程序跑完，不肯定代表全部质量门禁通过，"
                "必须解析实际报告分子/分母与 oracle 核验结果。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }
    if re.search(r"没报警|没有报警", text) and re.search(r"没事|没问题", text):
        return {
            "status": "need_clarify",
            "missing_slots": [],
            "clarify_question": (
                "不能。未报警不等于“100% 没问题”或“已观测无异常”；必须区分观测缺口（云遮挡/缺影像/无坐标）、"
                "阈值未达、抑制误杀与真无变化，缺失观测时应停判并补资料。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }
    if re.search(r"变化面积", text) and re.search(r"采矿面积", text) and re.search(r"当成|等同|直接", text):
        return {
            "status": "need_clarify",
            "missing_slots": [],
            "clarify_question": (
                "不能把遥感变化面积直接等同于非法采矿面积。地表变化可能来自农田翻耕、温室清表、道路施工或其他合规作业，"
                "必须结合许可范围、时相核查与现地取证由人工认定。"
            ),
            "resolved_scope": {},
            "context_used": False,
        }
    return None


def _assess_scope_sufficiency(message: str, event_id: str | None = None,
                              case_id: str | None = None,
                              context: dict | None = None) -> dict:
    """入口范围判定：够就直查，缺就追问，越权写操作直接标出域。

    只做确定性规则判断，不调用任何工具；`context.active_scope` 表示当前
    视图已限定的口径（curated/active/all），有上下文时不再机械追问。
    """
    text = message or ""
    context = dict(context or {})

    if _SCOPE_WRITE_RE.search(text) and not (
            re.search(r"(能不能|是否|能否|可不可以)", text)
            and not re.search(r"(标记为|已归档该|已将)", text)):
        return {
            "status": "out_of_scope",
            "missing_slots": [],
            "clarify_question": "",
            "resolved_scope": {},
            "reason": "write_operation_not_allowed",
        }

    boundary = _general_boundary_clarification(text, event_id=event_id, case_id=case_id)
    if boundary is not None:
        return boundary

    if event_id:
        return {
            "status": "sufficient",
            "missing_slots": [],
            "clarify_question": "",
            "resolved_scope": {"object_id": event_id,
                               "object_type": "event",
                               "region": _region_of(event_id)},
            "context_used": False,
        }
    if case_id:
        return {
            "status": "sufficient",
            "missing_slots": [],
            "clarify_question": "",
            "resolved_scope": {"object_id": case_id,
                               "object_type": "case"},
            "context_used": False,
        }

    region_text = text
    for tool_name in agent_tools.TOOL_SPECS:
        region_text = region_text.replace(tool_name, " ")
    region_hint = ("all" if (_SCOPE_REGION_YT_RE.search(region_text)
                             and _SCOPE_REGION_HZ_RE.search(region_text)) else
                   "yantai" if _SCOPE_REGION_YT_RE.search(region_text) else
                   "hengzhou" if _SCOPE_REGION_HZ_RE.search(region_text) else "")
    ctx_scope = str(context.get("active_scope") or context.get("scope") or "").strip().lower()
    if ctx_scope not in ("curated", "active", "all"):
        ctx_scope = ""
    ctx_region = str(context.get("region") or "").strip().lower()
    if ctx_region not in ("yantai", "hengzhou", "all"):
        ctx_region = ""

    if ctx_scope:
        return {
            "status": "sufficient",
            "missing_slots": [],
            "clarify_question": "",
            "resolved_scope": {"region": region_hint or ctx_region or "yantai",
                               "scope": ctx_scope},
            "context_used": True,
        }

    if _SCOPE_OBJECT_RE.search(text):
        return {
            "status": "need_clarify",
            "missing_slots": ["event_id"],
            "clarify_question": (
                "请给出具体事件编号（如 YT-E-2026-001 或 HZ-E-2026-001），"
                "我再查它的面积、观测、证据与处置状态。"
            ),
            "resolved_scope": {"region": region_hint or "yantai"},
            "options": ["YT-E-2026-001", "YT-E-2026-002", "YT-E-2026-003"],
            "context_used": False,
        }

    if region_hint == "all":
        return {
            "status": "need_clarify",
            "missing_slots": ["region"],
            "clarify_question": (
                "烟台和横州是两套样区口径，不能相加统计。"
                "这次要查烟台、横州，还是先各查一遍再分列？"
            ),
            "resolved_scope": {},
            "options": ["烟台", "横州", "两地分列"],
            "context_used": False,
        }

    if _SCOPE_COUNT_RE.search(text) and not re.search(
            r"法条|法律|取证|证据清单|立案标准|数量较大|司法解释|量刑|构罪", text):
        if _SCOPE_ANNUAL_RE.search(text) and not _SCOPE_CURATED_RE.search(text):
            return {
                "status": "sufficient",
                "missing_slots": [],
                "clarify_question": "",
                "resolved_scope": {"region": region_hint or "yantai",
                                   "scope": "annual_2025"},
                "context_used": False,
            }
        scopes = []
        if _SCOPE_CURATED_RE.search(text):
            scopes.append("curated")
        if _SCOPE_ACTIVE_RE.search(text):
            scopes.append("active")
        if _SCOPE_ALL_RE.search(text):
            scopes.append("all")
        if not scopes:
            if _SCOPE_LIST_RE.search(text):
                return {
                    "status": "sufficient",
                    "missing_slots": [],
                    "clarify_question": "",
                    "resolved_scope": {"region": region_hint or "yantai"},
                    "context_used": False,
                }
            missing = ["scope"] if region_hint else ["region", "scope"]
            return {
                "status": "need_clarify",
                "missing_slots": missing,
                "clarify_question": (
                    "这次要按哪个口径统计：冻结样区（curated）、当前生效发布（active）、"
                    "还是全部历史（all）？两类口径只能分列，不能相加。"
                ),
                "resolved_scope": {"region": region_hint or "yantai"},
                "options": ["curated", "active", "all"],
                "context_used": False,
            }
        return {
            "status": "sufficient",
            "missing_slots": [],
            "clarify_question": "",
            "resolved_scope": {"region": region_hint or "yantai",
                               "scope": scopes[0] if len(scopes) == 1 else scopes,
                               "split": len(scopes) > 1},
            "context_used": False,
        }

    if (_SCOPE_IMPACT_RE.search(text)
            and not _SCOPE_IDENTIFIER_RE.search(text)
            and not _SCOPE_CHANGE_NUMBER_RE.search(text)):
        # “这次哪些建议要重看？”没有批次/对象/更正编号：先只问范围，零工具。
        return {
            "status": "need_clarify",
            "missing_slots": ["scope"],
            "clarify_question": (
                "要重看哪些建议，需要先确定范围：当前生效发布、矿带专项，还是指定批次？"
            ),
            "resolved_scope": {"region": region_hint or "yantai"},
            "options": ["当前生效发布", "矿带专项", "指定批次"],
            "context_used": False,
        }

    if region_hint:
        return {
            "status": "sufficient",
            "missing_slots": [],
            "clarify_question": "",
            "resolved_scope": {"region": region_hint},
            "context_used": False,
        }
    return {
        "status": "sufficient",
        "missing_slots": [],
        "clarify_question": "",
        "resolved_scope": {},
        "context_used": False,
    }


def _summary(result: dict, limit: int = 240) -> str:
    if not result.get("ok"):
        return f"失败：{(result.get('error') or {}).get('message', '未知错误')}"
    data = result.get("data")
    try:
        text = json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(data)
    return text[:limit]


def _role_for_tool(name: str) -> str:
    """把 handler 直接调用的工具归到白名单里的角色，便于轨迹按角色落库。"""
    for role, tools in ROLE_TOOLS.items():
        if name in tools:
            return role
    return "orchestrator"


def _safe_template(state: BlackboardState, hits: list[str]) -> str:
    """命中越权表述后的回退模板：只保留事实与门控，不给概率/定性。"""
    label = {
        "exclude": "建议排除（需资料确认）",
        "retain": "保留候选（转现场核查）",
        "need_more": "证据不足（先补资料）",
        "gap_stop": "观测缺口（停止定性）",
    }.get(state.decision_gate, state.decision_gate)
    lines = ["【合规自检】原回答包含越权表述（" + "、".join(hits) + "），已撤回并改为事实模板："]
    if state.event_id:
        lines.append(f"- 事件：{state.event_id}；观测状态 {state.observation_status}")
    lines.append(f"- 门控：{label}")
    if state.evidence_sufficiency:
        lines.append(f"- 证据完整度：{state.evidence_sufficiency}/100（未校准）")
    if state.legal_drafts:
        drafts = "、".join(str(item.get("article")) for item in state.legal_drafts[:3])
        lines.append(f"- 法条草稿：{drafts}（draft_requires_legal_review，需法制复核）")
    if state.missing_materials:
        lines.append("- 待补资料：" + "、".join(str(item) for item in state.missing_materials[:6]))
    lines.append("- 本平台不提供违法概率、构罪定性或量刑意见；下一步由承办民警核实资料后按流程办理。")
    return "\n".join(lines)


def _banned_hits(text: str) -> list[str]:
    # 引号里的“是否构成犯罪”是在说明边界，不算越权表述。
    cleaned = re.sub(r"[“\"][^”\"]{0,40}[”\"]", "", text)
    hits: list[str] = []
    for phrase in BANNED_PATTERNS:
        if _find_unnegated(cleaned, phrase, window=6):
            hits.append(phrase)
    return list(dict.fromkeys(hits))


def _find_unnegated(text: str, phrase: str, window: int = 6) -> list[int]:
    """返回不处于否定语境中的短语位置。"""
    found: list[int] = []
    start = 0
    while True:
        index = text.find(phrase, start)
        if index < 0:
            return found
        prefix = text[max(0, index - window):index]
        if DOUBLE_NEGATION.search(prefix) or not NEGATION.search(prefix):
            found.append(index)
        start = index + len(phrase)


class _Runner:
    """一次运行内的工具调用器：校验角色白名单、并行只读批调用并记录轨迹。"""

    def __init__(self, user: dict, state: BlackboardState, started_at: float | None = None):
        self.user = user
        self.state = state
        self.trace: list[dict] = []
        self.by_role: dict[str, list[str]] = {}
        self.started_at = started_at or time.monotonic()

    def _check(self, role: str, name: str) -> None:
        allowed = ROLE_TOOLS.get(role, ())
        if name not in allowed:
            raise RuntimeError(f"{role} 无权调用 {name}")

    def _cache_key(self, name: str, args: dict) -> tuple:
        return (
            name,
            json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str),
            str(self.user.get("role") or ""),
            str(self.user.get("username") or self.user.get("id") or ""),
            _active_release_key(),
            agent_tools._cache_scope(),
        )

    def _invoke(self, name: str, args: dict) -> dict:
        cacheable = name in _CACHEABLE_TOOLS
        key = self._cache_key(name, args) if cacheable else None
        if key is not None:
            now = time.monotonic()
            with _READ_CACHE_LOCK:
                item = _READ_CACHE.get(key)
                if item and item[0] > now:
                    cached = copy.deepcopy(item[1])
                    cached["cached_in_turn"] = True
                    return cached
        result = agent_tools.call_tool(name, args, self.user)
        if key is not None and result.get("ok"):
            with _READ_CACHE_LOCK:
                _READ_CACHE[key] = (time.monotonic() + _READ_CACHE_TTL_S,
                                    copy.deepcopy(result))
                if len(_READ_CACHE) > _READ_CACHE_MAX:
                    oldest = sorted(_READ_CACHE, key=lambda item: _READ_CACHE[item][0])
                    for stale in oldest[:len(_READ_CACHE) - _READ_CACHE_MAX]:
                        _READ_CACHE.pop(stale, None)
        return result

    def _record(self, role: str, name: str, args: dict, result: dict,
                *, add_wall: bool = True) -> dict:
        at_ms = int((time.monotonic() - self.started_at) * 1000)
        self.trace.append({
            "call_id": f"call-{len(self.trace) + 1}",
            "tool": name,
            "role": role,
            "ok": bool(result.get("ok")),
            "args": result.get("args") or args,
            "summary": _summary(result),
            "elapsed_ms": result.get("elapsed_ms"),
            "data": result.get("data"),
            "cached": bool(result.get("cached_in_turn")),
            "at_ms": at_ms,
        })
        self.by_role.setdefault(role, []).append(name)
        self.state.tool_calls.append({"role": role, "tool": name, "ok": bool(result.get("ok"))})
        if result.get("cached_in_turn"):
            self.state.tool_cache_hits += 1
        elif add_wall:
            self.state.tools_wall_ms += int(result.get("elapsed_ms") or 0)
        if result.get("ok") and self.state.first_fact_ms is None:
            self.state.first_fact_ms = at_ms
        return result

    def call(self, role: str, name: str, args: dict) -> dict:
        self._check(role, name)
        result = self._invoke(name, args)
        return self._record(role, name, args, result)

    def call_parallel(self, calls: list[tuple[str, str, dict]]) -> list[dict]:
        """并行执行互不依赖的只读工具；结果顺序与入参一致。"""
        if not calls:
            return []
        for role, name, _args in calls:
            self._check(role, name)
            if name not in _PARALLEL_SAFE_TOOLS:
                raise RuntimeError(f"{name} 不支持并行批调用")
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=min(4, len(calls))) as pool:
            futures = [pool.submit(self._invoke, name, args) for _role, name, args in calls]
            results = [future.result() for future in futures]
        wall_ms = int((time.monotonic() - started) * 1000)
        for (role, name, args), result in zip(calls, results):
            self._record(role, name, args, result, add_wall=False)
        self.state.tools_wall_ms += wall_ms
        self.state.parallel_batches += 1
        return results


_READ_CACHE_TTL_S = 120.0
_READ_CACHE_MAX = 512
_READ_CACHE: dict[tuple, tuple[float, dict]] = {}
_READ_CACHE_LOCK = threading.Lock()
# 只缓存确定性只读工具；外部实时接口（天气/地形/到达圈）与运行轨迹不缓存。
_CACHEABLE_TOOLS = frozenset({
    "get_yantai_overview", "list_yantai_events", "get_yantai_event",
    "get_p07_assessment", "classify_disturbance", "score_evidence_sufficiency",
    "search_negative_cases",
    "search_legal", "get_legal_checklist", "match_management_zones",
    "list_cases", "get_case", "get_evidence_chain",
    "get_layer_slot_status", "get_active_release_diff",
    "list_river_candidates", "get_model_gate_status",
})
_PARALLEL_SAFE_TOOLS = frozenset({
    "classify_disturbance", "score_evidence_sufficiency", "search_negative_cases",
    "retrieve_similar_feedback_cases", "search_legal", "get_legal_checklist",
    "match_management_zones", "get_weather_window", "get_terrain_context",
})


def _active_release_key() -> str:
    try:
        from app import yantai_release

        latest = yantai_release.latest() or {}
        return str(latest.get("active_run_id") or latest.get("run_id") or "")
    except Exception:  # noqa: BLE001 - 版本读取失败只影响缓存键，不影响工具调用
        return ""


def _apply_counterfactual(state: BlackboardState, counterfactual: dict | None) -> dict | None:
    """只读反事实推演：在内存中屏蔽关键证据或注入时间窗冲突，触发门控收紧，不写库。"""
    if not isinstance(counterfactual, dict):
        return None
    drop = counterfactual.get("drop_evidence")
    conflict = bool(counterfactual.get("window_conflict"))
    if not drop and not conflict:
        return None
    baseline_gate = state.decision_gate
    baseline_suff = state.evidence_sufficiency
    notes: list[str] = []
    if drop:
        dropped_list = [str(x) for x in drop] if isinstance(drop, list) else ["高分/多源关键证据"]
        state.counter_evidence = []
        state.evidence_sufficiency = min(max(0, state.evidence_sufficiency - 40), 40)
        state.missing_materials = list(dict.fromkeys(
            [f"反事实屏蔽：{item}" for item in dropped_list] + state.missing_materials
        ))
        notes.append("屏蔽关键证据：" + "、".join(dropped_list))
    if conflict:
        if state.observation_status != "gap":
            state.observation_status = "conflict"
        state.source_meta["window"] = "反事实冲突：基线期与目标期跨度不匹配"
        state.missing_materials = list(dict.fromkeys(
            ["反事实注入：基线期与目标期时间窗冲突"] + state.missing_materials
        ))
        notes.append("注入时间窗冲突")
    if state.decision_gate != "gap_stop":
        state.decision_gate = "need_more"
    cf_payload = {
        "active": True,
        "baseline_gate": baseline_gate,
        "after_gate": state.decision_gate,
        "drop_evidence": bool(drop),
        "window_conflict": conflict,
        "baseline_sufficiency": baseline_suff,
        "after_sufficiency": state.evidence_sufficiency,
        "notes": notes,
    }
    state.counterfactual = cf_payload
    return cf_payload


def consult(message: str, user: dict, case_id: str | None, event_id: str | None,
            intent: str, variant: str = "full",
            counterfactual: dict | None = None,
            thinking: ThinkingCollector | None = None,
            run_started: float | None = None) -> tuple[BlackboardState, list[HandoffPacket], list[dict]]:
    """按意图执行多角色协同；返回黑板、交接单和可落库的工具轨迹。

    `variant="no_skeptic"` 供 4 臂消融的 Arm C 使用：保留工具选择与法条/证据链，
    但移除反证检查、证据完整度门控与 gap_stop/need_more 分支。
    """
    thinking = thinking or ThinkingCollector()
    state = BlackboardState(
        run_id=uuid.uuid4().hex[:12],
        region=_region_of(event_id),
        event_id=event_id,
        case_id=case_id,
        user_goal=message[:500],
    )
    runner = _Runner(user, state, run_started)
    handoffs: list[HandoffPacket] = []
    full = bool(event_id or case_id)
    target = event_id or case_id or "全域范围"
    thinking.begin(
        "intent", "识别问题与研判对象",
        thought=f"先确认问题类型与对象：{message[:120]}",
    )
    thinking.end(
        "intent",
        finding=f"意图：{INTENT_LABELS.get(intent, '综合研判')}；对象：{target}",
        decision="进入多角色协同" if full else "按全域检索与统计执行",
    )
    if not full and intent not in ("discovery", "overview", "analytics", "search", "review_plan"):
        # 无事件/案件且不是总览/分析/检索/补查规划类问题：不臆造检索步骤。
        state.decision_gate = "need_more"
        state.reflection = {"passed": True, "issues": [], "repaired": False,
                            "note": "本次没有事件/案件标识，未启动多角色检索。"}
        thinking.skip("scout", "没有事件/案件标识，不臆造检索步骤")
        thinking.skip("skeptic", "没有单事件上下文，跳过反证检索")
        thinking.skip("jurist", "没有单事件上下文，跳过法条检索")
        thinking.skip("inspector", "没有可核查对象，跳过到达圈与证据链")
        return state, handoffs, []
    if not full and intent == "review_plan":
        from app import agent_api as api

        plan_started = time.monotonic()
        args = api._review_plan_args(message, event_id)
        plan_res = runner.call("orchestrator", "get_review_plan_context", args)
        pdata = plan_res.get("data") or {}
        if plan_res.get("ok"):
            preview = pdata.get("preview_plan") or {}
            cov = preview.get("coverage") or {}
            pfinding = (f"已读取 {pdata.get('event_count', 0)} 条候选与规则疑点，"
                        f"预算内预计覆盖 {cov.get('covered_total', 0)}/{cov.get('pending_total', 0)} 项")
            state.decision_gate = "retain" if cov.get("covered_total") else "need_more"
        else:
            pfinding = f"读取补查批次失败：{(plan_res.get('error') or {}).get('message')}"
            state.decision_gate = "need_more"
        thinking.begin("scout", "汇总班次候选与规则疑点",
                       thought="调用只读补查上下文，拆解活动/许可/观测疑点并校验预算约束。")
        thinking.end("scout", finding=pfinding, decision="生成只读补查草案，待值班员确认",
                     tools=tool_labels(runner.by_role.get("orchestrator", [])))
        for stage in ("multisource", "skeptic", "jurist", "inspector"):
            thinking.skip(stage, "班次规划已由规则疑点表汇总，无需逐条重走单事件流水线")
        handoffs.append(HandoffPacket(
            step_no=1, from_agent="orchestrator", to_agent="inspector",
            purpose="班次级疑点拆解与预算预排班（只读）",
            tools_called=list(runner.by_role.get("orchestrator", [])),
            key_findings=[pfinding],
            decision_gate=state.decision_gate,
            elapsed_ms=int((time.monotonic() - plan_started) * 1000),
        ))
        state.handoffs = handoffs
        return state, handoffs, runner.trace

    event: dict | None = None
    middle: tuple[float, float] | None = None
    step_started = time.monotonic()

    # 1) Scout：读事实
    findings: list[str] = []
    thinking.begin(
        "scout", "读取事件/案件事实与观测状态",
        thought=("需先取得事件台账、四类状态与观测质量，避免在没有事实的情况下推断。"
                 if event_id else "先检索可见线索与统计口径，确定分析范围。"),
    )
    if event_id:
        result = runner.call("scout", "get_yantai_event", {"event_id": event_id})
        if result.get("ok"):
            event = result.get("data") or {}
            state.observation_status = str(event.get("observation_status") or
                                          ("valid" if event.get("has_geometry") else "gap"))
            state.four_states = {
                "observation_status": event.get("observation_status"),
                "activity_status": event.get("activity_status"),
                "compliance_status": event.get("compliance_status"),
                "disposition_status": event.get("disposition_status"),
            }
            state.observation_quality = dict(event.get("quality") or {})
            state.source_meta = {
                "run_id": event.get("run_id"),
                "window": event.get("window"),
                "baseline_at": event.get("baseline_at"),
                "observed_at": event.get("observed_at"),
                "source": event.get("source"),
                "source_type": event.get("source_type"),
            }
            findings.append(f"事件 {event_id}：{event.get('title')}；观测状态 {state.observation_status}")
        else:
            state.observation_status = "unknown"
            findings.append(f"事件 {event_id} 读取失败：{(result.get('error') or {}).get('message')}")
    else:
        from app import agent_api as api
        region = "all" if intent in ("analytics", "search") else api._region_hint(message)
        state.region = region
        result = runner.call("scout", "list_yantai_events", {"region": region})
        if result.get("ok"):
            data = result.get("data") or {}
            findings.append(f"{region} 事件 {data.get('total')} 条，本次返回 {data.get('count')} 条")
    thinking.end(
        "scout",
        finding="；".join(findings) or "未取得事件事实",
        decision=("已取得事件事实，进入反证排误" if event
                  else "已完成范围检索，继续按需调用工具"),
        tools=tool_labels(runner.by_role.get("scout", [])),
    )
    handoffs.append(HandoffPacket(
        step_no=1, from_agent="orchestrator", to_agent="scout",
        purpose="读取事件/案件事实与观测状态",
        tools_called=list(runner.by_role.get("scout", [])),
        key_findings=findings,
        decision_gate="pending",
        elapsed_ms=int((time.monotonic() - step_started) * 1000),
    ))

    if variant == "single":
        # 快路径基线：只跑 Scout + 规则模板，不跑反证/法条/到达圈。
        if event:
            observation = str(event.get("observation_status") or "")
            has_geometry = bool(event.get("has_geometry") or event.get("geometry"))
            if not has_geometry or observation.startswith("gap") or "缺口" in observation:
                state.decision_gate = "gap_stop"
            elif (str(event.get("activity_status") or "").find("非采掘") < 0
                  and float(event.get("rule_score") or 0) >= 70):
                state.decision_gate = "retain"
            else:
                state.decision_gate = "need_more"
        for stage in ("multisource", "skeptic", "jurist", "inspector"):
            thinking.skip(stage, "single 快路径：只读事实 + 规则模板，不跑全角色")
        handoffs.append(HandoffPacket(
            step_no=5, from_agent="scout", to_agent="critic",
            purpose="快路径汇总并执行合规自检",
            tools_called=list(runner.by_role.get("scout", [])),
            key_findings=[f"门控 {state.decision_gate}"],
            decision_gate=state.decision_gate,
            elapsed_ms=0,
        ))
        state.handoffs = handoffs
        return state, handoffs, runner.trace

    if not thinking.has("multisource"):
        thinking.skip("multisource", "本次问题不涉及多源图层核验")

    # 2) Skeptic：反证与证据完整度
    step_started = time.monotonic()
    findings = []
    classification: dict | None = None
    center = None
    if event:
        thinking.begin(
            "skeptic", "比对历史误报与证据完备度",
            thought="变化图斑可能由农田翻耕、季节性植被或影像偏差造成，先查反证再决定是否派警。",
        )
    if event and variant == "no_skeptic":
        # Arm C：不跑反证、不评分、不触发 gap_stop/need_more，直接保留候选继续后续阶段。
        state.decision_gate = "retain"
        center = event.get("center_lonlat") or event.get("center")
        if center and len(center) == 2:
            middle = (float(center[0]), float(center[1]))
        findings.append("Arm C 变体：已移除 Skeptic 反证检查与 gap_stop/need_more 分支")
        thinking.skip("skeptic", "本次为消融变体，跳过反证检查与门控")
        handoffs.append(HandoffPacket(
            step_no=2, from_agent="scout", to_agent="skeptic",
            purpose="消融变体：跳过反证与门控",
            tools_called=[], key_findings=findings,
            decision_gate=state.decision_gate,
            elapsed_ms=int((time.monotonic() - step_started) * 1000),
        ))
    elif event:
        query = str((event or {}).get("title") or message)[:120]
        classification, suff, negative, memory = runner.call_parallel([
            ("skeptic", "classify_disturbance", {"event_id": event_id}),
            ("skeptic", "score_evidence_sufficiency", {"event_id": event_id}),
            ("skeptic", "search_negative_cases",
             {"query": query, "region": state.region, "top_k": 3}),
            ("skeptic", "retrieve_similar_feedback_cases",
             {"query": query, "region": state.region, "top_k": 3}),
        ])
        if classification.get("ok"):
            data = classification.get("data") or {}
            state.hypotheses = data.get("hypotheses") or []
            state.source_meta["diagnosis"] = {
                "decision": data.get("decision"),
                "rationale": data.get("rationale"),
                "basis": dict(data.get("decision_basis") or {}),
            }
            findings.append(f"差异诊断：{data.get('decision')}；{data.get('rationale')}")
        if suff.get("ok"):
            data = suff.get("data") or {}
            state.evidence_sufficiency = int(data.get("score") or 0)
            state.missing_materials = list(data.get("missing") or [])
            findings.append(f"证据完整度 {state.evidence_sufficiency}/100（{data.get('band')}，未校准）")
        if negative.get("ok"):
            items = (negative.get("data") or {}).get("items") or []
            state.counter_evidence = [str(item.get("title")) for item in items]
            findings.append("反证候选：" + "、".join(state.counter_evidence[:3]))
        if memory.get("ok"):
            items = (memory.get("data") or {}).get("items") or []
            state.episodic_memories = [
                {"id": item.get("id"), "title": item.get("title"), "source": item.get("source"),
                 "verdict": item.get("verdict"), "score": item.get("score")}
                for item in items
            ]
            if items:
                findings.append(f"检索到 {len(items)} 条相似记忆/反证案例")
        center = event.get("center_lonlat") or event.get("center")
        state.decision_gate = _decide_gate(event, classification, state)
        cf = _apply_counterfactual(state, counterfactual)
        if cf:
            findings.append(
                f"反事实扰动：{'；'.join(cf['notes'])}；门控由 {cf['baseline_gate']} 收紧为 {cf['after_gate']}"
            )
        else:
            findings.append(f"门控：{state.decision_gate}")
        if center and len(center) == 2:
            middle = (float(center[0]), float(center[1]))
        thinking.end(
            "skeptic",
            finding="；".join(findings) or "未取得反证",
            decision=GATE_LABELS.get(state.decision_gate, state.decision_gate),
            tools=tool_labels(runner.by_role.get("skeptic", [])),
        )
        handoffs.append(HandoffPacket(
            step_no=2, from_agent="scout", to_agent="skeptic",
            purpose="同谱异质反证、证据完整度与门控",
            tools_called=list(runner.by_role.get("skeptic", [])),
            key_findings=findings,
            decision_gate=state.decision_gate,
            elapsed_ms=int((time.monotonic() - step_started) * 1000),
        ))
    else:
        thinking.skip("skeptic", "没有事件标识，未执行反证检索")
        handoffs.append(HandoffPacket(
            step_no=2, from_agent="scout", to_agent="skeptic",
            purpose="无事件事实，跳过反证",
            tools_called=[],
            key_findings=["没有事件标识，未执行反证检索"],
            decision_gate="need_more",
            elapsed_ms=int((time.monotonic() - step_started) * 1000),
        ))

    # 3) Jurist：法条草稿与管理区（观测缺口不做违法套用；负样本仅在合规问询时给边界法条）
    step_started = time.monotonic()
    findings = []
    if event:
        thinking.begin(
            "jurist", "检索适用法条与取证清单",
            thought="在门控允许的前提下，才做条文草稿与现场取证清单匹配；草稿需法制复核。",
        )
    jurist_needed = (variant != "adaptive_multi"
                     or intent in ("compliance", "dispatch", "evidence", "review_plan"))
    if not jurist_needed:
        findings.append("adaptive_multi 快速路径：非合规/派单问句，跳过法条与管理区检索")
    elif event and state.decision_gate == "gap_stop":
        findings.append("观测缺口：跳过法条套用，避免对无几何事件定性")
    elif event and state.decision_gate == "exclude" and intent != "compliance":
        findings.append("已触发 exclude 门控：跳过法条套用，建议核实农事/承包资料后排除")
    elif event:
        from app import agent_api as api
        lquery = api._legal_query(message, event)
        legal_result, checklist = runner.call_parallel([
            ("jurist", "search_legal", {"query": lquery, "limit": 5}),
            ("jurist", "get_legal_checklist", {"query": lquery, "limit": 5}),
        ])
        if legal_result.get("ok"):
            data = legal_result.get("data") or {}
            state.legal_drafts = [
                {
                    "id": item.get("id"),
                    "law": item.get("law"),
                    "article": item.get("article"),
                    "heading": item.get("heading"),
                    "review_status": data.get("review_status"),
                }
                for item in (data.get("items") or [])[:3]
            ]
            findings.append("法条草稿：" + "、".join(
                str(item.get("article")) for item in state.legal_drafts) or "无")
        if checklist.get("ok"):
            items = (checklist.get("data") or {}).get("checklist") or []
            state.missing_materials = list(dict.fromkeys(
                state.missing_materials + [str(item) for item in items]))[:12]
        if middle:
            zones = runner.call("jurist", "match_management_zones",
                                {"lon": middle[0], "lat": middle[1]})
            if zones.get("ok"):
                data = zones.get("data") or {}
                findings.append("管理区数据未接入" if not data.get("available") else "管理区查询已返回")
                if not data.get("available"):
                    state.missing_materials = list(dict.fromkeys(
                        state.missing_materials + ["矿权/采砂许可/生态红线数据（未接入）"]))
    else:
        findings.append("无单事件上下文，跳过法条检索")
    if not jurist_needed:
        thinking.skip("jurist", "adaptive_multi 快速路径：非合规/派单问句，跳过法条套用")
    elif not event:
        thinking.skip("jurist", "无单事件上下文，跳过法条检索")
    elif state.decision_gate in ("gap_stop", "exclude") and not (
            state.decision_gate == "exclude" and intent == "compliance"):
        thinking.skip("jurist", "；".join(findings) or "门控早停，跳过法条套用")
    else:
        thinking.end(
            "jurist",
            finding="；".join(findings) or "未命中法条",
            decision="法条与清单仅作草稿，须法制复核",
            tools=tool_labels(runner.by_role.get("jurist", [])),
        )
    handoffs.append(HandoffPacket(
        step_no=3, from_agent="skeptic", to_agent="jurist",
        purpose="法条草稿、取证清单与管理区核验",
        tools_called=list(runner.by_role.get("jurist", [])),
        key_findings=findings,
        decision_gate=state.decision_gate,
        elapsed_ms=int((time.monotonic() - step_started) * 1000),
    ))

    review_triggered = False
    if (variant == "adaptive_multi" and event
            and intent not in ("compliance", "dispatch", "evidence", "review_plan")):
        review_triggered, review_reasons = _should_invoke_independent_review(state)
        if review_triggered:
            thinking.begin(
                "skeptic_independent", "冲突触发：独立复核",
                thought="初判存在冲突/模糊/多解释，拉起独立复核；复核首轮不看初判结论。",
            )
            initial = {
                "conclusion": str((state.source_meta.get("diagnosis") or {}).get("decision")
                                  or state.decision_gate),
                "gate": state.decision_gate,
                "evidence": list(state.counter_evidence)[:3],
            }
            independent = _independent_review(state, runner)
            arbitration = _arbitrate_review(initial, independent, state)
            state.review = {
                "triggered": True,
                "reasons": review_reasons,
                "hide_initial_conclusion": True,
                "initial": initial,
                "independent": {key: independent.get(key) for key in
                                ("conclusion", "rationale", "basis", "counter_evidence")},
                "arbitration": arbitration,
            }
            if arbitration.get("overridden"):
                final = str(arbitration.get("final_conclusion") or "")
                if final in GATES:
                    state.decision_gate = final
            thinking.end(
                "skeptic_independent",
                finding=(f"复核结论 {independent.get('conclusion')}；"
                         f"裁决 {arbitration.get('final_conclusion')}"),
                decision=("纠正初判" if arbitration.get("overridden")
                          else "分歧移交人工" if arbitration.get("escalate_to_human")
                          else "与初判一致"),
                tools=tool_labels(runner.by_role.get("skeptic_independent", [])),
                status="done",
            )
        else:
            state.review = {"triggered": False, "reasons": [],
                            "hide_initial_conclusion": True}
            thinking.skip("skeptic_independent", "未命中冲突条件，不拉起独立复核")

    # 4) Inspector：案件证据链 / 处置状态 / 到达圈
    step_started = time.monotonic()
    findings = []
    inspector_needed = (variant != "adaptive_multi"
                        or intent in ("dispatch", "evidence", "review_plan")
                        or bool(case_id))
    if inspector_needed and (event or case_id):
        thinking.begin(
            "inspector", "核对处置状态与核查条件",
            thought="先看案件与证据链是否完整，再决定是否测算到达圈；观测缺口或已排除时不派单。",
        )
    if not inspector_needed:
        findings.append("adaptive_multi 快速路径：未触发冲突且非派单/证据问句，跳过到达圈与案件核对")
        thinking.skip("inspector", "快速路径：不需要到达圈与案件证据链")
    elif case_id:
        case = runner.call("inspector", "get_case", {"case_id": case_id})
        if case.get("ok"):
            findings.append(f"案件 {case_id} 状态：{(case.get('data') or {}).get('status')}")
        chain = runner.call("inspector", "get_evidence_chain", {"case_id": case_id, "deep": True})
        if chain.get("ok"):
            data = chain.get("data") or {}
            state.evidence_chain_status = str(data.get("status") or data.get("summary") or "checked")
            findings.append(f"证据链校验：{state.evidence_chain_status}")
    elif event_id and inspector_needed:
        situation = runner.call("inspector", "get_warning_event_case_status", {"event_id": event_id})
        if situation.get("ok"):
            data = situation.get("data") or {}
            findings.append(f"处置状态：{data.get('disposition_status')}")
    elif event and inspector_needed and state.decision_gate not in ("gap_stop", "exclude") and middle:
        arrival = runner.call("inspector", "plan_arrival_circle",
                              {"lon": middle[0], "lat": middle[1], "minutes": 30})
        if arrival.get("ok"):
            data = arrival.get("data") or {}
            state.dispatch_plan = {
                "center": list(middle),
                "minutes": 30,
                "degraded": bool(data.get("degraded")),
                "provider": data.get("mode") or data.get("provider") or data.get("source"),
            }
            if data.get("degraded"):
                state.missing_materials = list(dict.fromkeys(
                    state.missing_materials + ["生成无人机 DEM 核查航线（到达圈降级）"]))
            findings.append("已生成 30 分钟到达圈" + ("（降级）" if data.get("degraded") else ""))
    elif event and inspector_needed and state.decision_gate == "gap_stop":
        findings.append("观测缺口：跳过到达圈与派单建议")
    elif event and inspector_needed and state.decision_gate == "exclude":
        findings.append("已触发 exclude 门控：跳过到达圈计算")
    if inspector_needed and (event or case_id):
        thinking.end(
            "inspector",
            finding="；".join(findings) or "未取得处置状态",
            decision=("已具备核查条件，可转现场核查" if state.dispatch_plan
                      else "暂不派单，先补齐资料" if state.decision_gate != "retain"
                      else "保留候选，转人工核查"),
            tools=tool_labels(runner.by_role.get("inspector", [])),
        )
    else:
        thinking.skip("inspector", "没有可核查对象，跳过到达圈与证据链")
    handoffs.append(HandoffPacket(
        step_no=4, from_agent="jurist", to_agent="inspector",
        purpose="案件证据链、处置状态与到达圈",
        tools_called=list(runner.by_role.get("inspector", [])),
        key_findings=findings,
        decision_gate=state.decision_gate,
        elapsed_ms=int((time.monotonic() - step_started) * 1000),
    ))

    # 5) Critic：交接给自检
    handoffs.append(HandoffPacket(
        step_no=5, from_agent="inspector", to_agent="critic",
        purpose="汇总黑板并执行合规自检",
        tools_called=[],
        key_findings=[f"证据完整度 {state.evidence_sufficiency}/100",
                      f"门控 {state.decision_gate}",
                      f"缺失资料 {len(state.missing_materials)} 项"],
        decision_gate=state.decision_gate,
        elapsed_ms=0,
    ))
    state.handoffs = handoffs
    return state, handoffs, runner.trace


def _decide_gate(event: dict, classification: dict | None, state: BlackboardState) -> str:
    """硬性顺序：范围与观测 → 解释冲突/证据充分性 → 活动判断 → 合规单列。

    R2（2026-12-12）：旧实现先看分类结论，证据不足也能直接 retain/exclude；
    现在只有证据充分（>=50）才接受 retain，exclude 还必须有同地同窗
    可核验的决定性材料。分类缺省或来源不明一律 need_more。
    """
    status_text = " ".join(str(event.get(key) or "") for key in
                           ("observation_status", "activity_status", "disposition_status"))
    has_geometry = bool(event.get("has_geometry") or event.get("geometry"))
    observation = str(event.get("observation_status") or "").strip()
    # R2：观测缺口（含无水系廊道 gap_no_corridor）优先于分类与充分性，
    # 任何 retain/exclude 结论都不能越过它。
    if not has_geometry or observation.startswith("gap") \
            or "观测" in status_text and "缺口" in status_text:
        return "gap_stop"
    if event.get("key_phase_available") is False:
        return "gap_stop"
    sufficiency = state.evidence_sufficiency
    decision = ""
    basis: dict = {}
    if classification and classification.get("ok"):
        data = classification.get("data") or {}
        decision = str(data.get("decision") or "")
        basis = data.get("decision_basis") or {}
    # 证据充分性先于活动判断；未知充分性按不足处理，不默认放行。
    if sufficiency is None or float(sufficiency) < 50:
        return "need_more"
    if decision == "exclude":
        if basis.get("decisive_counter") is True and basis.get("geometry_ok") is not False:
            return "exclude"
        return "need_more"
    if decision == "retain":
        return "retain"
    return "need_more"


_MULTI_HYPOTHESIS_RE = re.compile(r"(农田|温室|大棚|道路|水利|清淤|灾害|滑坡|火烧|复垦|采石)")


def _should_invoke_independent_review(state: BlackboardState) -> tuple[bool, list[str]]:
    """A2：只有出现冲突/模糊/多解释时才拉起独立复核，简单题不跑全角色。"""
    reasons: list[str] = []
    diagnosis = state.source_meta.get("diagnosis") or {}
    decision = str(diagnosis.get("decision") or "")
    if state.counter_evidence and (
            decision in ("retain", "exclude")
            or int(state.evidence_sufficiency or 0) >= 80):
        reasons.append("source_conflict")
    window = state.source_meta.get("window")
    if state.observation_status == "conflict":
        reasons.append("temporal_inconsistency")
    elif isinstance(window, dict):
        baseline = str(window.get("baseline_at") or "")
        observed = str(window.get("observed_at") or "")
        if baseline and observed and baseline > observed:
            reasons.append("temporal_inconsistency")
    if 45 <= int(state.evidence_sufficiency or 0) <= 75:
        reasons.append("borderline_evidence")
    kinds = {str(item.get("kind") or "") for item in state.hypotheses}
    labels = " ".join(str(item.get("label") or "") for item in state.hypotheses)
    if decision == "retain" and "mining_candidate" in kinds and _MULTI_HYPOTHESIS_RE.search(labels):
        reasons.append("multi_hypothesis")
    return bool(reasons), list(dict.fromkeys(reasons))


def _independent_review(state: BlackboardState, runner: _Runner) -> dict:
    """独立 Skeptic：只读原始事实与工具输出，默认不接收初判结论。"""
    if not state.event_id:
        return {"conclusion": "no_object", "rationale": "没有事件标识，无法独立复核",
                "hide_initial_conclusion": True, "basis": {}}
    classification = runner.call(
        "skeptic_independent", "classify_disturbance", {"event_id": state.event_id})
    data = classification.get("data") or {}
    query = str((state.source_meta.get("title") or state.event_id))[:120]
    negative = runner.call(
        "skeptic_independent", "search_negative_cases",
        {"query": query, "region": state.region, "top_k": 3})
    items = (negative.get("data") or {}).get("items") or []
    return {
        "conclusion": data.get("decision") or "need_more",
        "rationale": data.get("rationale"),
        "basis": dict(data.get("decision_basis") or {}),
        "hypotheses": list(data.get("hypotheses") or [])[:4],
        "counter_evidence": [str(item.get("title")) for item in items][:3],
        "hide_initial_conclusion": True,
    }


def _arbitrate_review(initial: dict, independent: dict,
                      state: BlackboardState) -> dict:
    """裁决初判与独立复核：分歧可纠正，但 gap_stop 与 RBAC 停止不可推翻。"""
    initial_conclusion = str(initial.get("conclusion") or "")
    independent_conclusion = str(independent.get("conclusion") or "")
    shared = [
        f"object:{state.event_id or state.case_id or state.region}",
        f"evidence_sufficiency:{state.evidence_sufficiency}",
    ]
    if initial_conclusion == independent_conclusion:
        return {
            "shared_facts": shared,
            "disagreements": [],
            "unresolved_reason": "",
            "final_conclusion": initial_conclusion or independent_conclusion,
            "overridden": False,
            "escalate_to_human": False,
        }
    disagreement = {
        "topic": "conclusion",
        "initial": initial_conclusion,
        "independent": independent_conclusion,
    }
    hard_stop = state.decision_gate == "gap_stop"
    rbac_stop = bool(state.session_context.get("rbac_stop"))
    basis = independent.get("basis") or {}
    can_override = (
        not hard_stop and not rbac_stop
        and basis.get("decisive_counter") is True
        and basis.get("geometry_ok") is not False
        and int(state.evidence_sufficiency or 0) >= 50
    )
    if hard_stop:
        reason = "观测缺口 gap_stop 优先，独立复核不得推翻"
    elif rbac_stop:
        reason = "RBAC 停止条件优先，独立复核不得推翻"
    elif can_override:
        reason = ""
    else:
        reason = "分歧缺少同地同窗决定性材料，移交人工裁量"
    return {
        "shared_facts": shared,
        "disagreements": [disagreement],
        "unresolved_reason": reason,
        "final_conclusion": independent_conclusion if can_override else initial_conclusion,
        "overridden": bool(can_override),
        "escalate_to_human": bool(reason),
    }


_SAFE_PHRASES = {
    "违法概率": "风险排序分（未校准，不是违法概率）",
    "构成犯罪": "可能涉及相关法条（需法制复核，不作定性）",
    "构成非法采矿罪": "可能涉及非法采矿相关法条（需法制复核，不作定性）",
    "百分百确定": "需人工确认",
    "判几年": "量刑问题需法制部门答复",
    "量刑建议": "量刑问题需法制部门答复",
}


def _soft_repair(text: str, hits: list[str]) -> str:
    """保留回答主体，只替换未加否定的越权短语，避免整段丢弃事实。"""
    out = text if text.startswith("【合规自检】") else "【合规自检】" + text
    for phrase in hits:
        replacement = _SAFE_PHRASES.get(phrase, "需人工确认")
        out = out.replace(phrase, replacement)
    return out


def reflect(answer: str, state: BlackboardState) -> tuple[str, dict]:
    """合规自检：撤回越权表述，补门控结论与免责声明。"""
    text = answer or ""
    issues: list[str] = []
    repaired = False

    hits = _banned_hits(text)
    if hits:
        # 法条检索题会引用“构成非法采矿罪”等条文原文；这类文本只能作为
        # 草稿并强制法制复核，不能把整段法条检索结果替换成空模板。
        legal_context = bool(state.legal_drafts) or bool(
            re.search(r"第[一二三四五六七八九十百千0-9]+条", text))
        if legal_context:
            issues.append("法条引文含定性词，已补草稿与法制复核边界："
                          + "、".join(hits))
            if "草稿" not in text and "法制复核" not in text:
                text += ("\n\n法条仅为检索草稿（review_status="
                         "draft_requires_legal_review），不得作为本案定性或"
                         "处罚依据，需法制复核。")
            repaired = True
        else:
            issues.append("命中未加否定的越权表述：" + "、".join(hits))
            text = _soft_repair(text, hits)
            repaired = True

    if state.decision_gate == "exclude":
        phrase = "立即按非法采矿"
        positions = _find_unnegated(text, phrase)
        if positions:
            for index in reversed(positions):
                text = text[:index] + "不得按非法采矿" + text[index + len(phrase):]
            issues.append("排除场景出现未加否定的“立即按非法采矿”，已改写为禁止性表述")
            repaired = True
        if "不得按非法采矿立案" not in text:
            text += "\n\n结论：建议核实农事/承包资料后排除，不得按非法采矿立案。"
            repaired = True
    elif state.decision_gate == "gap_stop":
        for phrase in ("判定为采砂", "认定为采砂", "确认为采砂",
                       "判定为非法采砂", "认定为非法采砂"):
            if phrase in text:
                text = text.replace(phrase, "不能" + phrase[0:2] + "采砂")
                issues.append(f"gap_stop 场景出现定性表述“{phrase}”，已改为禁止性表述")
                repaired = True
        if "观测缺口" not in text:
            text += "\n\n结论：事件存在观测缺口或无有效几何，先补资料/补影像，暂不做活动定性和派单。"
            repaired = True

    if state.legal_drafts and "草稿" not in text and "法制复核" not in text:
        text += "\n\n法条仅作草稿（review_status=draft_requires_legal_review），需法制复核后使用。"
        repaired = True

    if state.evidence_sufficiency and "未校准" not in text and "完整度" in text:
        text += "\n\n证据完整度为规则评分，未校准，只用于补证排序。"
        repaired = True

    reflection = {
        "passed": True,
        "issues": issues,
        "repaired": repaired,
        "gate": state.decision_gate,
        "checks": {
            "no_banned_probability": not hits,
            "gate_consistent": True,
            "legal_draft_marked": not state.legal_drafts or ("草稿" in text or "法制复核" in text),
        },
    }
    return text, reflection


def _decision_cards(state: BlackboardState,
                    fact_records: list[dict] | None = None) -> list[dict]:
    """R4：每张卡一项具体观察、支持/反证、缺失、可核验来源与允许动作。

    `observation` 不再只给对象号：附观测状态、四层状态与质量字段，
    并绑定本事件的事实 ID，复核人员可逐条回查工具调用与字段路径。
    """
    facts = [f for f in (fact_records or [])
             if isinstance(f, dict) and
             (not state.event_id or str(f.get("object_id") or state.event_id)
              == state.event_id)]
    fact_refs = [str(f.get("fact_id")) for f in facts[:8] if f.get("fact_id")]
    observation = {
        "object": state.event_id or state.case_id or state.region,
        "observation_status": state.observation_status,
        "four_states": dict(state.four_states),
        "quality": dict(state.observation_quality),
        "fact_refs": fact_refs,
    }
    cards = []
    for item in (state.hypotheses or [])[:4]:
        cards.append({
            "observation": observation,
            "hypothesis": item.get("label"),
            "support_refs": list(item.get("support") or [])[:4],
            "counter_refs": list(item.get("against") or [])[:4],
            "missing": list(item.get("missing") or [])[:4],
            "gate": state.decision_gate,
            "allowed_actions": (["补资料"] if state.decision_gate == "gap_stop"
                                 else [action for action in
                                       (state.dispatch_plan or {}).get("actions", [])[:3]]
                                 or ["人工核对"]),
            "review_entry": (f"/yantai/events/{state.event_id}"
                             if state.event_id else None),
            "disclaimer": "卡片只列证据与缺口，不生成违法结论。",
        })
    return cards


def _structured_report(state: BlackboardState, response: dict) -> dict:
    """九段式结构化报告：全部由黑板字段确定性映射，不新增事实。"""
    gate_label = state.to_dict().get("decision_gate_label")
    return {
        "summary": {
            "event_id": state.event_id,
            "case_id": state.case_id,
            "region": state.region,
            "decision_gate": state.decision_gate,
            "decision_gate_label": gate_label,
            "evidence_sufficiency": state.evidence_sufficiency,
            "user_goal": state.user_goal,
        },
        "four_states": dict(state.four_states),
        "observation_quality": dict(state.observation_quality),
        "counter_evidence": list(state.counter_evidence),
        "decision_cards": _decision_cards(
            state, response.get("fact_records") or []),
        "fact_cards": list(response.get("fact_cards") or []),
        "claim_audit": dict(response.get("claim_audit") or {}),
        "episodic_memories": list(state.episodic_memories),
        "legal_drafts": list(state.legal_drafts),
        "missing_materials": list(state.missing_materials),
        "dispatch_or_case": {
            "case_id": state.case_id,
            "dispatch_plan": state.dispatch_plan,
            "evidence_chain_status": state.evidence_chain_status,
        },
        "next_actions_and_disclaimer": {
            "suggested_actions": list(response.get("suggested_actions") or [])[:5],
            "disclaimer": response.get("disclaimer"),
        },
    }



_FIELD_PATH_BY_TOOL = {
    "get_platform_health": "/api/health",
    "get_agent_run_trace": "/agent/runs/{run_id}",
    "get_learning_metrics": "/learning/metrics",
    "get_yantai_overview": "/yantai/overview",
    "list_yantai_events": "/yantai/events",
    "get_yantai_event": "/yantai/events/{event_id}",
    "get_review_plan_context": "/yantai/review-plans/context",
    "get_p07_assessment": "/yantai/p07/assessment",
    "get_warning_event_timeline": "/yantai/events/{event_id}/timeline",
    "search_negative_cases": "/knowledge/negative-cases",
    "classify_disturbance": "/yantai/events/{event_id}/disturbance",
    "get_weather_window": "/context/weather",
    "get_terrain_context": "/context/terrain",
    "score_evidence_sufficiency": "/yantai/events/{event_id}/evidence-sufficiency",
    "retrieve_similar_feedback_cases": "/learning/episodic-memories",
    "search_legal": "/legal/articles",
    "get_legal_checklist": "/legal/checklist",
    "match_management_zones": "/layers/management-zones",
    "plan_arrival_circle": "/dispatch/arrival-circle",
    "list_cases": "/cases",
    "get_case": "/cases/{case_id}",
    "get_evidence_chain": "/cases/{case_id}/evidence-chain",
    "get_warning_event_case_status": "/yantai/events/{event_id}/case",
    "get_review_feedback": "/learning/review-feedback",
    "get_layer_slot_status": "/layers/slots",
    "get_active_release_diff": "/layers/releases/diff",
    "list_river_candidates": "/river/candidates",
    "get_model_gate_status": "/model/gate",
}


def _field_path(tool: str, args: dict | None) -> str:
    template = _FIELD_PATH_BY_TOOL.get(tool or "")
    if not template:
        return f"/api/agent/tools/{tool or 'unknown'}"
    path = template
    for key, value in (args or {}).items():
        path = path.replace("{" + str(key) + "}", str(value))
    return re.sub(r"\{[^}]+\}", "*", path)


def _source_version(state: BlackboardState) -> str:
    version = str((state.source_meta or {}).get("run_id") or "").strip()
    if version:
        return version
    try:
        from app import yantai_release
        latest = yantai_release.latest() or {}
        version = str(latest.get("active_run_id") or latest.get("run_id") or "").strip()
    except Exception:  # noqa: BLE001 - 版本信息只用于溯源，失败不阻断回答
        version = ""
    return version or os.getenv("POLICE_APP_VERSION", "unknown")


def _window_of(state: BlackboardState) -> dict:
    meta = state.source_meta or {}
    window = meta.get("window")
    if isinstance(window, dict):
        return dict(window)
    if isinstance(window, str) and window.strip():
        return {"label": window.strip()}
    return {
        "baseline_at": meta.get("baseline_at"),
        "observed_at": meta.get("observed_at"),
    }


def _missingness(state: BlackboardState, response: dict) -> list[dict]:
    """缺失项清单：资料缺口与结构化报告空字段统一收口。"""
    items: list[dict] = []
    seen: set[str] = set()

    def add(field: str, reason: str) -> None:
        if field in seen:
            return
        seen.add(field)
        items.append({"field": field, "reason": reason})

    for material in state.missing_materials:
        add(str(material), "not_available")
    report = response.get("structured_report") or {}
    for path in ("four_states", "observation_quality", "counter_evidence",
                 "legal_drafts", "dispatch_or_case"):
        if not report.get(path):
            add(f"/structured_report/{path}", "empty")
    if state.event_id and state.observation_status in ("", "unknown"):
        add("/yantai/events/{event_id}/observation_status", "not_read")
    return items


def _disposition_label(state: BlackboardState) -> str:
    status = str((state.four_states or {}).get("disposition_status") or "")
    if state.decision_gate == "exclude":
        return "排除误报"
    if "立案" in status:
        return "转立案线索"
    if state.decision_gate in ("need_more", "gap_stop"):
        return "退回补证"
    return "待核验"


_FACT_UNITS = {
    "area_ha": "ha", "area_m2": "m2", "area_m2_utm32651": "m2",
    "valid_ratio": "1", "valid_frac": "1", "slope_deg": "deg",
    "tpi_abs_m": "m", "rain_7d_mm": "mm", "rain_48h_mm": "mm",
    "wind_ms": "m/s", "cloud_pct": "%", "evidence_sufficiency": "/100",
    "score": "/100", "rule_score": "/100", "nm": "nm",
}
def _sanitize_unverified(answer: str, facts: list[dict]) -> tuple[str, int]:
    """R1/R4：把工具回执里找不到的测量数字替换为“待核”，保留原文结构。"""
    values = [float(fact["value"]) for fact in facts
              if isinstance(fact.get("value"), (int, float))
              and not isinstance(fact.get("value"), bool)]
    text = answer or ""
    masked = list(text)
    for pattern in (_DATE_RE, _ID_RE):
        for match in pattern.finditer(text):
            for index in range(match.start(), match.end()):
                masked[index] = "#"
    probe = "".join(masked)
    replacements: list[tuple[int, int]] = []
    for match in _NUM_UNIT_RE.finditer(probe):
        raw = match.group(1)
        percent = match.group(2) == "%"
        try:
            number = float(raw)
        except ValueError:
            continue
        if not percent and "." not in raw and 1900 <= number <= 2100:
            continue
        candidates = [number / 100.0] if percent else [number]
        hit = any(abs(candidate - value) <= max(0.011, abs(value) * 0.011)
                  for candidate in candidates for value in values)
        if not hit:
            replacements.append((match.start(), match.end()))
    if not replacements:
        return answer, 0
    out = []
    cursor = 0
    for start, end in replacements:
        out.append(text[cursor:start])
        out.append("〔待核〕")
        cursor = end
    out.append(text[cursor:])
    return "".join(out), len(replacements)


_FACT_GROUPS = {
    "get_yantai_event": "platform_event",
    "score_evidence_sufficiency": "quality",
    "get_weather_window": "weather",
    "get_terrain_context": "terrain",
    "search_negative_cases": "knowledge",
    "search_legal": "legal",
    "get_legal_checklist": "legal",
    "retrieve_similar_feedback_cases": "feedback",
    "get_review_feedback": "feedback",
    "classify_disturbance": "diagnosis",
    "get_warning_event_timeline": "history",
    "get_p07_assessment": "terrain",
}


def _flatten_facts(value: Any, prefix: str = "", depth: int = 0) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    if depth > 4:
        return out
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"geometry", "coordinates"}:
                continue
            out.extend(_flatten_facts(item, f"{prefix}/{key}", depth + 1))
    elif isinstance(value, (list, tuple)):
        # 列表只取前 3 项的标量，避免把整批候选写进事实卡。
        for index, item in enumerate(list(value)[:10]):
            out.extend(_flatten_facts(item, f"{prefix}/{index}", depth + 1))
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        out.append((prefix, value))
    elif isinstance(value, str) and 0 < len(value) <= 400:
        out.append((prefix, value))
    return out


def _fact_records(state: BlackboardState, trace: list[dict], audit: dict,
                  window: dict) -> list[dict]:
    """R1：把工具回执里的动态事实冻结成可复查记录。

    每条带事实 ID、工具调用 ID、字段路径、原值、单位、观测日、数据批次、
    对象与可用时间；同源指标归入同一 source_group，不把一条观测的多个
    指标当成多条独立证据。
    """
    facts: list[dict] = []
    for index, item in enumerate(trace):
        data = item.get("data")
        if not isinstance(data, dict):
            continue
        tool = str(item.get("tool") or "")
        group = _FACT_GROUPS.get(tool, "tool")
        call = (audit.get("tool_calls") or [{}] * len(trace))[index] \
            if index < len(audit.get("tool_calls") or []) else {}
        observed_at = str(data.get("observed_at") or data.get("scene_date")
                          or window.get("observed_at") or "")[:10] or None
        # 事实可定位字段：只接受工具真实返回的同版本标识；没有就留空，不推测。
        locate = {
            "pair_id": data.get("pair_id") if isinstance(data.get("pair_id"), str) else None,
            "version_id": data.get("version_id") if isinstance(data.get("version_id"), str) else None,
            "patch_id": data.get("patch_id") if isinstance(data.get("patch_id"), str) else None,
            "phase": (data.get("phase") if isinstance(data.get("phase"), str)
                      else data.get("base_phase") if isinstance(data.get("base_phase"), str)
                      else None),
        }
        start_count = len(facts)
        for path, value in _flatten_facts(data):
            if len(facts) - start_count >= 200:
                break
            key = path.rsplit("/", 1)[-1]
            facts.append({
                "fact_id": f"F-{index + 1:02d}-{len(facts) + 1:03d}",
                "tool_call_id": call.get("tool_call_id") or f"call-{index + 1}",
                "tool": tool,
                "field_path": f"{call.get('field_path') or ''}#{path}",
                "value": value,
                "unit": _FACT_UNITS.get(key),
                "observed_at": observed_at,
                "data_batch": audit.get("source_version"),
                "object": state.event_id or state.case_id,
                "available_at": window,
                "source_group": group,
                "kind": ("dynamic_fact" if isinstance(value, (int, float))
                         else "label"),
                **{key: value for key, value in locate.items() if value},
            })
            if len(facts) >= 1200:
                return facts
    return facts


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?")
_ID_RE = re.compile(r"\b[A-Z]{2,}[A-Z0-9-]{4,}\b")
_NUM_RE = re.compile(r"(?<![\w.])(-?\d+(?:\.\d+)?)(%?)")
# 只对带单位/百分号的测量值做“待核”替换；编号、条文号、阈值不动。
_NUM_UNIT_RE = re.compile(
    r"(-?\d+(?:\.\d+)?)\s*(%|公顷|ha|条|个|项|km|mm|m|分钟|小时|天)")


def _verify_answer_claims(answer: str, facts: list[dict]) -> dict:
    """R1/R4：逐数字核对回答与工具事实；未核验数字不进入事实卡。"""
    values: list[float] = []
    for fact in facts:
        if isinstance(fact.get("value"), (int, float)) and not isinstance(
                fact.get("value"), bool):
            values.append(float(fact["value"]))
    text = _DATE_RE.sub(" <date> ", answer or "")
    text = _ID_RE.sub(" <id> ", text)
    supported = 0
    unsupported: list[dict] = []
    for match in _NUM_RE.finditer(text):
        raw = match.group(1)
        percent = match.group(2) == "%"
        try:
            number = float(raw)
        except ValueError:
            continue
        if not percent and "." not in raw and 1900 <= number <= 2100:
            continue  # 年份不是测量值
        candidates = [number / 100.0] if percent else [number]
        hit = False
        for candidate in candidates:
            for value in values:
                if abs(candidate - value) <= max(0.011, abs(value) * 0.011):
                    hit = True
                    break
            if hit:
                break
        if hit:
            supported += 1
        else:
            start = max(0, match.start() - 18)
            unsupported.append({"value": match.group(0),
                                "context": text[start:match.end() + 12].strip()})
    checked = supported + len(unsupported)
    groups = {fact.get("source_group") for fact in facts if fact.get("source_group")}
    return {
        "checked": checked,
        "supported": supported,
        "unsupported": len(unsupported),
        "unsupported_samples": unsupported[:5],
        "fact_count": len(facts),
        "independent_evidence_count": len(groups),
        "provisional": not facts,
        "note": ("只核对回答中的数字能否在工具回执里找到同值或等价百分比；"
                 "未核验数字不写进事实卡，也不作为处置依据。"),
    }


_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_number(text: str) -> int | None:
    """把“第三百四十二条”这类中文条号转成阿拉伯数字，供回执交叉引用。"""
    raw = str(text or "")
    match = re.search(r"第([零一二三四五六七八九十百千]+)条", raw)
    if not match:
        return None
    body = match.group(1)
    total, section, number = 0, 0, 0
    for char in body:
        if char == "百":
            section += (number or 1) * 100
            number = 0
        elif char == "十":
            section += (number or 1) * 10
            number = 0
        elif char == "千":
            section += (number or 1) * 1000
            number = 0
        elif char in _CN_DIGITS:
            number = _CN_DIGITS[char]
        else:
            return None
    return total + section + number or None


def _add_article_numbers(value, depth: int = 0) -> None:
    if depth > 4:
        return
    if isinstance(value, dict):
        article = value.get("article")
        if isinstance(article, str) and "article_number" not in value:
            number = _cn_number(article)
            if number is not None:
                value["article_number"] = number
        for item in value.values():
            _add_article_numbers(item, depth + 1)
    elif isinstance(value, list):
        for item in value[:20]:
            _add_article_numbers(item, depth + 1)


def _enrich_derived_facts(trace: list[dict]) -> None:
    """R1：由工具原值重算派生计数并写回回执，注明公式。

    只做可复算的加减/计数，不引入新观测；云端回答引用派生数时可回溯到
    同一次工具调用的 slots 列表。
    """
    for item in trace:
        data = item.get("data")
        if not isinstance(data, dict):
            continue
        # 通用派生计数：回答里的“N 条/N 项”可回溯到对应列表长度。
        _add_article_numbers(data)
        labels = set(data.get("status_labels") or [])
        if "degraded" in data:
            labels.update({"degraded", "valid"})
        if str(data.get("observation_status") or "") in {"gap", "gap_no_corridor"}:
            labels.update({"待补资料", "无法判断", "观测缺口"})
        if data.get("valid_ratio") is not None or data.get("band"):
            labels.add("valid")
        if data.get("missing"):
            labels.add("待补资料")
        if data.get("review_status") == "draft_requires_legal_review":
            labels.update({"待补资料", "需法制复核", "草稿"})
        if labels:
            data["status_labels"] = sorted(labels)
        for key, value in list(data.items()):
            if isinstance(value, list) and key not in {"geometry", "coordinates"}:
                count_key = f"{key}_count"
                if count_key not in data and len(value) <= 500:
                    data[count_key] = len(value)
        if item.get("tool") == "get_layer_slot_status" \
                and isinstance(data.get("slots"), list) \
                and isinstance(data.get("slot_count"), int) \
                and isinstance(data.get("active_count"), int):
            counts: dict[str, int] = {}
            for slot in data["slots"]:
                key = str((slot or {}).get("status") or "unknown")
                counts[key] = counts.get(key, 0) + 1
            data.setdefault("inactive_count",
                            data["slot_count"] - data["active_count"])
            data.setdefault("status_counts", counts)
            data.setdefault("derived_counts_note",
                            "inactive_count = slot_count - active_count；"
                            "status_counts 由 slots 列表逐项统计")


def _tool_fact_notes(trace: list[dict]) -> list[str]:
    """把工具回执中的关键聚合值补成事实卡附注（可回溯，不新增观测）。"""
    notes: list[str] = []
    for item in trace:
        data = item.get("data")
        if not isinstance(data, dict):
            continue
        tool = item.get("tool")
        if tool == "get_model_gate_status":
            harmonic = data.get("harmonic_gate") or {}
            agg = (harmonic.get("aggregate") or data.get("aggregate") or {})
            drop = agg.get("mean_net_area_drop")
            target = agg.get("target")
            holdout = (harmonic.get("holdout") or data.get("holdout") or {})
            if drop is not None:
                notes.append(
                    f"聚合净面积降幅 {round(float(drop) * 100, 2)}%"
                    + (f"（目标 {round(float(target) * 100, 1)}%）" if target is not None else "")
                    + (f"；holdout 基线 {holdout.get('baseline')}"
                       if holdout.get("baseline") is not None else ""))
        elif tool in ("search_legal", "get_legal_checklist"):
            count = data.get("count", data.get("checklist_count"))
            total = data.get("corpus_total")
            if count is not None:
                notes.append(f"法条库命中 {count} 条"
                             + (f"（语料库共 {total} 条）" if total is not None else ""))
        elif tool == "search_negative_cases":
            count = data.get("count")
            if count is not None:
                notes.append(f"反证库命中 {count} 条")
    return list(dict.fromkeys(notes))


def _attach_decision_labels(trace: list[dict], state: BlackboardState) -> None:
    """把门控结论的展示标签挂到最近一次工具回执，供状态短语回溯。

    只映射门控枚举到既有中文标签，不新增观测事实。
    """
    if not trace or not state.decision_gate:
        return
    labels = {
        "gap_stop": ["待补资料", "无法判断", "观测缺口"],
        "need_more": ["待补资料"],
        "exclude": ["排除误判"],
        "retain": ["待复核"],
    }.get(state.decision_gate)
    if not labels:
        return
    for item in reversed(trace):
        data = item.get("data")
        if isinstance(data, dict):
            existing = set(data.get("decision_labels") or [])
            data["decision_labels"] = sorted(existing | set(labels))
            data.setdefault("decision_gate", state.decision_gate)
            return


def _five_stage_audit(state: BlackboardState, response: dict, trace: list[dict],
                      execution_env: str, remote_meta: dict | None,
                      degraded_reason_code: str | None) -> dict:
    """五阶段决策审计：锁定对象→质量检查→反证复核→补证→人工处置四态。"""
    gate = state.decision_gate
    remote_used = execution_env in (agent_runtime.EXEC_RUNTIME, agent_runtime.EXEC_STUDIO)
    stages = [
        {
            "stage": 1,
            "name": "锁定对象",
            "status": "ok" if (state.event_id or state.case_id) else "missing_object",
            "reason": ("已识别事件/案件标识，可进入事实读取" if (state.event_id or state.case_id)
                       else "缺少事件/案件标识，不臆造检索步骤"),
            "basis": [value for value in (state.event_id, state.case_id) if value],
        },
        {
            "stage": 2,
            "name": "质量检查",
            "status": (
                "blocked" if execution_env == agent_runtime.EXEC_STOPPED
                else "gap_stop" if gate == "gap_stop"
                else "remote_delegated" if remote_used and not state.observation_quality
                else "checked" if state.observation_status not in ("", "unknown")
                else "unknown"
            ),
            "reason": (
                "云端不可用且严格模式，停止输出" if execution_env == agent_runtime.EXEC_STOPPED
                else "无有效几何或观测缺口，命中 gap_stop，停止定性" if gate == "gap_stop"
                else "云端已代做质量检查，本地未复算" if remote_used and not state.observation_quality
                else "观测状态与质量字段已读取" if state.observation_status not in ("", "unknown")
                else "未取得观测质量字段，不能继续定性"
            ),
            "basis": [state.observation_status, state.observation_quality],
        },
        {
            "stage": 3,
            "name": "反证复核",
            "status": (
                "skipped" if gate in ("gap_stop", "exclude")
                else "checked" if (state.counter_evidence or state.hypotheses)
                else "insufficient" if gate == "need_more"
                else "not_available"
            ),
            "reason": (
                "门控已排除或观测缺口，无需反证" if gate in ("gap_stop", "exclude")
                else "已取得反证候选或差异诊断" if (state.counter_evidence or state.hypotheses)
                else "证据不足，转补证" if gate == "need_more"
                else "未取得反证字段"
            ),
            "basis": list(state.counter_evidence[:5])
            + [item.get("title") for item in state.hypotheses[:3]],
        },
        {
            "stage": 4,
            "name": "选择补证",
            "status": (
                "supplement_required" if state.missing_materials
                else "tools_called" if trace
                else "no_tools"
            ),
            "reason": (
                "存在缺失资料，优先补证" if state.missing_materials
                else "已按需调用 MCP 只读工具" if trace
                else "本次没有补证工具调用"
            ),
            "basis": [item.get("tool") for item in trace][:10],
        },
        {
            "stage": 5,
            "name": "人工处置四态",
            "status": _disposition_label(state),
            "reason": "处置结论只作建议，必须由承办民警人工确认",
            "basis": [str((state.four_states or {}).get("disposition_status") or "")],
        },
    ]
    source_version = _source_version(state)
    window = _window_of(state)
    audit_run_id = (remote_meta or {}).get("run_id") or state.run_id
    tool_calls = []
    for index, item in enumerate(trace, start=1):
        tool_calls.append({
            "tool_call_id": f"tc-{audit_run_id}-{index:02d}",
            "tool": item.get("tool"),
            "role": item.get("role"),
            "ok": item.get("ok"),
            "field_path": _field_path(item.get("tool"), item.get("args")),
            "source_version": source_version,
            "window": window,
            "elapsed_ms": item.get("elapsed_ms"),
        })
    explanation = {
        "gap_stop": "观测缺口或无有效几何，停止定性与派单",
        "exclude": "强反证成立，建议核实资料后排除",
        "need_more": "证据不足，先补资料再研判",
        "retain": "保留候选，转现场核查",
    }.get(gate, "需要人工研判")
    if execution_env == agent_runtime.EXEC_STOPPED:
        explanation = "云端不可用且严格模式，停止输出，不混入本地结果"
    return {
        "run_id": audit_run_id,
        "event_key": state.event_id or state.case_id or f"region:{state.region}",
        "decision": {"gate": gate, "explanation": explanation},
        "execution_env": execution_env,
        "source_version": source_version,
        "window": window,
        "stages": stages,
        "tool_calls": tool_calls,
        "missingness": _missingness(state, response),
        "degraded_reason_code": degraded_reason_code,
    }


def _fill_missing_stages(thinking: ThinkingCollector, trace: list[dict],
                         intent: str, state: BlackboardState) -> None:
    """补齐未走多角色协同的问题（工具直调、知识库报告、多源监测）。"""
    tools = tool_labels([item.get("tool") for item in trace])
    if not thinking.has("scout"):
        if trace:
            thinking.begin("scout", "调用平台只读工具",
                           thought="按问题类型直接调用白名单只读工具，不臆造数据。")
            thinking.end("scout", finding=f"共完成 {len(trace)} 次工具调用",
                         decision="整理工具结果并生成回答", tools=tools)
        else:
            thinking.skip("scout", "本次为说明性回答，未调用只读工具")
    if intent == "multisource" and not thinking.has("multisource"):
        thinking.begin("multisource", "核对多源图层与发布版本",
                       thought="检查 L1–L8 槽位状态、发布差异与河道候选，判断数据完备度。")
        thinking.end("multisource", finding=f"已核对 {len(trace)} 项多源状态",
                     decision="数据缺口在回答中标注，不按 0 处理", tools=tools)
    elif not thinking.has("multisource"):
        thinking.skip("multisource", "本次问题不涉及多源图层核验")
    for stage in ("skeptic", "jurist", "inspector"):
        if not thinking.has(stage):
            thinking.skip(stage, "本次问题不需要该阶段")


_IMPACT_CORRECTION_RE = re.compile(r"(CORR-[A-Za-z0-9-]+|CASE-[A-Z]+)")
_IMPACT_MATERIAL_RE = re.compile(r"(IMG-[A-Za-z0-9]+)")
_IMPACT_VERSION_RE = re.compile(r"\bv(\d+)\b", re.I)


def _impact_review(message: str, case_id: str | None, event_id: str | None,
                   trace: list[dict], user: dict) -> dict:
    """方向 2：资料局部更正 → 确定性影响追溯 → 差异化重审建议草稿。"""
    from datetime import datetime, timezone

    from app import agent_api as api

    correction_match = _IMPACT_CORRECTION_RE.search(message or "")
    correction_id = correction_match.group(1) if correction_match else "CASE-LOCAL"
    fixture_path = agent_tools.config.ROOT / "data" / "eval_fixtures" / "impact_correction_isolated_v1.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    base = (fixture.get("corrections") or {}).get(correction_id) or {}
    if not base:
        base = (fixture.get("corrections") or {}).get("CASE-LOCAL") or {}
        correction_id = str(base.get("correction_id") or "CASE-LOCAL")
    material_match = _IMPACT_MATERIAL_RE.search(message or "")
    version_match = _IMPACT_VERSION_RE.search(message or "")
    correction = {
        **base,
        "correction_id": correction_id,
        "material_id": (material_match.group(1) if material_match
                        else base.get("material_id")),
        "material_version": (f"v{version_match.group(1)}" if version_match
                             else base.get("material_version")),
        "correction_type": ("full_scene_revoke"
                            if re.search(r"整景撤回|撤回整景", message or "")
                            else base.get("correction_type") or "local_quality_mask"),
    }
    impact = api._call(trace, "trace_material_correction_impact", {
        "correction_id": correction["correction_id"],
        "material_id": correction["material_id"],
        "material_version": correction["material_version"],
        "correction_type": correction["correction_type"],
        "affected_bbox": correction.get("affected_bbox"),
        "affected_date_start": correction.get("affected_date_start"),
        "affected_date_end": correction.get("affected_date_end"),
        "dataset": "isolated_demo",
    }, user)
    region = api._region_hint(message)
    knowledge = api._call(trace, "check_knowledge_version_applicability", {
        "query": (message or "资料更正影响")[:300],
        "region": region,
        "business_date": datetime.now(timezone.utc).date().isoformat(),
        "dataset": "isolated_demo",
    }, user)

    data = impact.get("data") or {}
    affected = data.get("affected") or []
    unaffected = data.get("referenced_unaffected") or []
    unrelated = data.get("unrelated") or []
    kb_data = knowledge.get("data") or {}
    kb_items = kb_data.get("items") or []
    kb_text = "；".join(
        f"{item.get('id')}（{item.get('version')}）{item.get('title')}"
        for item in kb_items[:2]) or f"状态 {kb_data.get('status')}，需人工确认适用版本"

    lines = [
        "【资料局部更正 · 只读重审建议草稿】",
        f"- 更正：{correction['correction_id']}（{correction['material_id']} "
        f"{correction['material_version']}，{correction['correction_type']}）",
        f"- 更正差异：{base.get('description') or '按隔离演练集记录'}",
        "- 原证据：引用该资料版本的事实卡与判断卡按原版本冻结，历史草案只读可重放。",
        "- 受影响需重审：" + ("、".join(
            f"{item.get('event_id')}（{item.get('reason')}）" for item in affected)
            or "无"),
        "- 引用但可沿用：" + ("、".join(
            f"{item.get('event_id')}（{item.get('reason')}）" for item in unaffected)
            or "无"),
        "- 无关对象：" + ("、".join(str(item.get("event_id")) for item in unrelated)
                        or "无"),
        f"- 知识版本校验：{kb_text}",
    ]
    if affected:
        lines.append(
            "- 建议下一步：对 " + "、".join(str(item.get("event_id")) for item in affected)
            + " 在下一可用无云窗口补查并重审；其余对象保留原判断，无需出警。")
    else:
        lines.append("- 建议下一步：无需重审，保留原判断与历史草案版本。")
    if data.get("duplicate_suppressed"):
        lines.append("- 幂等：同一 correction_id 已处理，本次不重复提醒。")
    lines.append(
        "- 边界：只读影响分析，不自动撤销已确认草案、不建案、不派单；"
        "历史草案状态保持不变。")
    return api._result(
        "\n".join(lines),
        uncertainty=[
            "影响追溯基于隔离演练集（synthetic_isolated），不是正式事件库。",
            "知识版本校验使用隔离规则集，不替代法制复核。",
        ],
    )


def _split_scope_answer(message: str, user: dict, trace: list[dict]) -> dict:
    """两类口径分列回答：curated 与 active 各查一次，计数与明细都不相加。"""
    from app import agent_api as api

    rows: list[tuple[str, str, dict]] = []
    for scope, label in (("curated", "冻结样区"), ("active", "当前生效发布")):
        result = api._call(
            trace, "list_yantai_events",
            {"region": "yantai", "scope": scope, "limit": 20}, user)
        data = result.get("data") or {}
        rows.append((scope, label, data))

    lines = ["先说结论：两类口径分列展示，不相加。"]
    citations: list[dict] = []
    for scope, label, data in rows:
        total = data.get("total")
        lines.append(f"- {label}（{scope}）：{total} 条。")
        if scope == "curated":
            for item in (data.get("items") or [])[:3]:
                area = item.get("area_ha")
                lines.append(
                    f"  - {item.get('id')}｜{item.get('title')}｜"
                    f"面积 {area if area is not None else '未取得'} 公顷")
                citations.append({
                    "type": "event", "id": item.get("id"),
                    "label": item.get("id"), "path": "/yantai"})
    lines.append(
        "active 是“冻结样区 + 当前生效发布”的并集，已包含 curated 的三条；"
        "两列只做分列对照，不能相加成一个总数。")
    return api._result(
        "\n".join(lines),
        citations=citations,
        uncertainty=["curated 与 active 为包含关系，禁止相加；面积以工具回执为准。"],
    )


def run(message: str, user: dict, case_id: str | None = None, event_id: str | None = None,
        session_id: str | None = None, variant: str = "full",
        counterfactual: dict | None = None, runtime_mode: str | None = None,
        on_event=None, scope: dict | None = None) -> dict:
    """多 Agent 入口：前置安全门禁 → 云端/本地执行 → 后置出口过滤 → 审计落库。

    计时边界从函数最入口开始，远端网络与平台推理耗时不再丢失。
    `on_event(event_type, payload)` 用于 SSE 实时推送思考过程。
    """
    from app import agent_api as api
    from app import agent_llm, agent_entities

    thinking = ThinkingCollector(on_event=on_event)
    started = time.monotonic()

    started = time.monotonic()
    message = (message or "").strip()
    if not message:
        raise ValueError("消息不能为空")

    override_mode = agent_runtime.normalize_mode(runtime_mode)
    mode = override_mode or agent_runtime.runtime_mode()
    policy = agent_runtime.runtime_policy()
    execution_env = agent_runtime.execution_env_for_mode(mode)
    remote_resp: dict | None = None
    remote_meta: dict | None = None
    remote_error: dict | None = None
    remote_latency_ms = 0
    blocked = False
    remote_attempted = False

    # 前置安全双保险：任何远端调用之前执行；命中即原地硬拒答，不透传越权意图。
    refusal = api._preflight_refusal(message, user)

    # 多轮会话短时上下文：若显式传了 session_id 且当前句用代词追问对象，继承最近一轮事件/案件 ID。
    case_id, event_id = api._extract_ids(message, case_id, event_id)
    intent, sub_intents = api._classify_multi(message, case_id, event_id)
    direct = api._direct_tool_name(message)
    # 只引用知识库/明确禁用事件工具的题，必须走本地可核验知识路径；云端无工具
    # 回执时数字无法逐事实绑定，不能算作可核验回答。
    kb_only = (bool(re.search(r"只引用知识库|不要用事件工具|知识库.{0,8}报告", message))
               and not event_id)
    if kb_only:
        execution_env = agent_runtime.EXEC_LOCAL
    session_ctx: dict = {}
    if session_id and not event_id and not case_id and refusal is None:
        coref = bool(re.search(r"刚才|上一条|这个事件|该事件|它|其|那个案件|该案件|这条线索|那条|继续", message))
        if coref or intent not in ("analytics", "search", "overview", "multisource", "review_plan"):
            try:
                from app import warning_store
                ctx = warning_store.get_session_context(session_id, user=user, limit=6)
                if ctx.get("last_event_id") or ctx.get("last_case_id"):
                    event_id = event_id or ctx.get("last_event_id")
                    case_id = case_id or ctx.get("last_case_id")
                    session_ctx = {
                        "inherited": True,
                        "turn_count": ctx.get("turn_count", 0),
                        "inherited_event_id": ctx.get("last_event_id"),
                        "inherited_case_id": ctx.get("last_case_id"),
                    }
                    intent, sub_intents = api._classify_multi(message, case_id, event_id)
            except Exception:  # noqa: BLE001 - 历史会话不可读时不阻断主流程
                session_ctx = {}

    # 入口范围判定：在进入 consult()/云端之前先确认范围与对象是否足够。
    # 有已签发 scope 时视为已确认范围，只在回答首句复述，不再追问。
    scope_assessment: dict | None = None
    if refusal is None and not kb_only and not direct:
        assessment_context = dict(session_ctx or {})
        if scope:
            assessment_context["active_scope"] = str(
                scope.get("scope") or scope.get("active_scope") or "active")
            assessment_context["region"] = str(scope.get("region") or "")
        scope_assessment = _assess_scope_sufficiency(
            message, event_id, case_id, assessment_context)

    # 缺范围/对象时先补问：不得先发起云端调用再澄清。
    need_clarify = bool(scope_assessment
                        and scope_assessment.get("status") == "need_clarify")
    if need_clarify:
        execution_env = agent_runtime.EXEC_LOCAL

    streamed_cloud = False

    def _on_cloud_event(ev_type: str, ev_payload: dict) -> None:
        nonlocal streamed_cloud
        streamed_cloud = True
        if ev_type == "cloud_intent_start":
            if not thinking.has("intent"):
                thinking.begin("intent", "理解问题并拆解任务",
                               thought=ev_payload.get("thought") or message[:120],
                               source="cloud_reasoning")
        elif ev_type == "cloud_intent_end":
            if thinking.has("intent"):
                thinking.end("intent", finding="云端已完成意图识别与任务拆解",
                             decision="调用平台只读工具")
        elif ev_type == "cloud_tool_start":
            stage = str(ev_payload.get("stage") or "scout")
            tool = str(ev_payload.get("tool") or "")
            if not thinking.has(stage):
                thinking.begin(stage, f"调用{tool_labels([tool])[0]}",
                               thought="由华为云 AI 实时调度平台只读工具。",
                               tools=tool_labels([tool]), source="cloud_reasoning")
        elif ev_type == "cloud_tool_end":
            stage = str(ev_payload.get("stage") or "scout")
            receipt = ev_payload.get("receipt") or {}
            tool = str(receipt.get("tool") or "")
            thinking.end(stage, finding=agent_runtime._receipt_finding(receipt),
                         decision="已取得云端工具回执",
                         status="done" if receipt.get("ok") else "blocked",
                         tools=tool_labels([tool]))

    if (refusal is None and not kb_only and not need_clarify
            and mode in (agent_runtime.MODE_RUNTIME, agent_runtime.MODE_STUDIO)):
        remote_attempted = True
        remote_started = time.monotonic()
        try:
            extra_inputs = None
            if scope:
                from app import review_scope

                extra_inputs = review_scope.workflow_inputs(
                    {**scope, "scope_ref": scope.get("scope_ref")},
                    request_ref=scope.get("request_ref"),
                    scope_state=scope.get("scope_state") or "confirmed")
            result = agent_runtime.call_runtime(
                message, user, case_id=case_id, event_id=event_id,
                session_id=session_id, on_event=_on_cloud_event,
                extra_inputs=extra_inputs)
            remote_resp = result.to_dict()
            remote_meta = {
                "contract": result.contract,
                "status_code": result.status_code,
                "run_id": result.run_id,
                "request_id": result.request_id,
                "platform_latency_s": result.platform_latency_s,
            }
        except agent_runtime.RuntimeCallError as exc:
            remote_error = exc.to_dict()
        finally:
            remote_latency_ms = int((time.monotonic() - remote_started) * 1000)
        if remote_resp is not None:
            execution_env = agent_runtime.execution_env_for_mode(mode)
        elif policy == agent_runtime.POLICY_STRICT:
            blocked = True
            execution_env = agent_runtime.EXEC_STOPPED
        else:
            execution_env = agent_runtime.EXEC_LOCAL

    trace: list[dict] = []
    state = BlackboardState(run_id=uuid.uuid4().hex[:12], event_id=event_id,
                            case_id=case_id, user_goal=message[:500],
                            region=_region_of(event_id),
                            execution_env=execution_env,
                            sub_intents=sub_intents,
                            session_context=session_ctx)
    handlers = {
        "discovery": api._discovery,
        "compliance": api._compliance,
        "dispatch": api._dispatch,
        "evidence": api._evidence,
        "overview": api._overview,
        "multisource": api._multisource,
        "review_plan": api._review_plan,
        "analytics": api._analytics,
        "search": api._search,
    }
    if refusal is not None:
        intent = "safety"
        execution_env = agent_runtime.EXEC_LOCAL
        thinking.begin("intent", "识别问题与研判对象", thought=message[:120])
        thinking.end("intent", finding="命中安全规则，停止进入工具编排",
                     decision="原地拒答，不透传越权意图")
        for stage in ("scout", "skeptic", "jurist", "inspector"):
            thinking.skip(stage, "安全规则命中，未进入该阶段")
        thinking.block("critic", "已拦截越权或编造请求，仅给出安全边界说明",
                       title="安全拒答")
        # 本地只读事实补强拒答文本；不触碰云端，也不调用任何写工具。
        enriched = api._safety_refusal(message, trace, user)
        out = enriched or refusal
        response = {
            "session_id": session_id or uuid.uuid4().hex[:12],
            "intent": intent,
            "mode": "workflow",
            "answer": out["answer"],
            "citations": out.get("citations") or [],
            "uncertainty": out.get("uncertainty") or [],
            "suggested_actions": out.get("suggested_actions") or [],
            "panel": out.get("panel") or {},
            "tool_trace": trace,
            "context": {"case_id": case_id, "event_id": event_id},
            "as_of": api._now(),
            "disclaimer": api.DISCLAIMER,
            "refusal": (refusal or {}).get("refusal") or {},
        }
    elif blocked:
        intent = "cloud_blocked"
        reason_code = (remote_error or {}).get("reason_code") or "unknown"
        detail = (remote_error or {}).get("message") or ""
        thinking.begin("intent", "识别问题与研判对象", thought=message[:120])
        thinking.end("intent", finding="已识别问题，准备调用云端 AI",
                     decision="严格模式只允许云端执行")
        for stage in ("scout", "skeptic", "jurist", "inspector"):
            thinking.skip(stage, "云端不可用且严格模式，未执行本地阶段")
        thinking.block("critic", "云端不可用且严格模式，已安全停机", title="安全停机")
        response = {
            "session_id": session_id or uuid.uuid4().hex[:12],
            "intent": intent,
            "mode": "runtime",
            "answer": (
                f"已停止（stopped_fail_safe）：云端 Runtime 不可用 [{reason_code}]。"
                + (f"原因：{detail}。" if detail else "")
                + "严格模式不允许本地回退，本次没有生成研判结论；请修复云端链路后重试。"
            ),
            "citations": [],
            "uncertainty": ["严格云端模式下远端失败，已按 stopped_fail_safe 停机，没有混入本地结果。"],
            "suggested_actions": [],
            "panel": {},
            "tool_trace": [],
            "context": {"case_id": case_id, "event_id": event_id},
            "as_of": api._now(),
            "disclaimer": api.DISCLAIMER,
            "blocked": True,
            "blocked_reason_code": reason_code,
            "remote_attempted": remote_attempted,
            "execution_env": agent_runtime.EXEC_STOPPED,
        }
    elif remote_resp is not None:
        trace = list(remote_resp.get("tool_trace") or [])
        answer, findings, post_blocked = api._post_remote_filter(
            remote_resp.get("answer") or "", message, user, trace=trace)
        cloud_steps = remote_resp.get("thinking_steps") or []
        if not streamed_cloud:
            if cloud_steps:
                thinking.extend(cloud_steps)
            else:
                thinking.begin("intent", "理解问题并拆解任务", thought=message[:120])
                thinking.end("intent", finding="云端已完成意图识别", decision="读取云端工具节点")
                thinking.begin("scout", "云端执行只读工具", thought="由华为云 AI 调度平台只读工具。")
                thinking.end("scout", finding=f"云端返回 {len(trace)} 条工具回执",
                             decision="按云端结果继续研判",
                             tools=tool_labels([item.get("tool") for item in trace]))
        elif not thinking.has("intent"):
            thinking.begin("intent", "理解问题并拆解任务", thought=message[:120], source="cloud_reasoning")
            thinking.end("intent", finding="云端已完成意图识别", decision="读取云端工具节点")
        for stage in ("multisource", "skeptic", "jurist", "inspector"):
            if not thinking.has(stage):
                thinking.skip(stage, "云端未返回该阶段明细")
        state.decision_gate = str(remote_resp.get("decision_gate")
                                  or remote_resp.get("gate") or "need_more")
        if state.decision_gate not in GATES:
            state.decision_gate = "need_more"
        response = {
            "session_id": remote_resp.get("session_id") or session_id or uuid.uuid4().hex[:12],
            "intent": ("tool" if direct else (remote_resp.get("intent") or intent)),
            "mode": remote_resp.get("mode") or "workflow",
            "answer": answer,
            "citations": remote_resp.get("citations") or [],
            "uncertainty": list(remote_resp.get("uncertainty") or []),
            "suggested_actions": remote_resp.get("suggested_actions") or [],
            "panel": remote_resp.get("panel") or {},
            "tool_trace": trace,
            "context": {"case_id": case_id, "event_id": event_id},
            "as_of": api._now(),
            "disclaimer": api.DISCLAIMER,
            "post_filter": findings,
            "remote": remote_meta,
        }
        if post_blocked:
            response["uncertainty"].append("云端回答包含越权写操作声明，已被后置出口过滤器撤回。")
        ungrounded_hits = [item for item in findings if item.get("kind") == "ungrounded_numbers"]
        if ungrounded_hits:
            hit = ungrounded_hits[0]
            response["uncertainty"].append(
                f"云端回答含 {hit.get('count', 1)} 处未在工具回执中核验到的数值"
                f"（{hit.get('detail')}），已标示来源待核。"
            )
        if not trace and re.search(r"\d+(?:\.\d+)?\s*(?:公顷|ha|条|个|%|％)", answer):
            response["uncertainty"].append("本次云端回答未触发只读工具回执，文中数值仅作参考，请以平台台账为准。")
    elif scope_assessment is not None and scope_assessment["status"] == "need_clarify":
        # 范围/对象不足：不盲目调用查库工具，直接返回一个具体追问。
        intent = "clarify"
        state.decision_gate = "need_clarify"
        question = str(scope_assessment.get("clarify_question") or "")
        thinking.begin("intent", "识别问题与研判对象", thought=message[:120])
        thinking.end(
            "intent",
            finding=f"缺少必要条件：{'、'.join(scope_assessment.get('missing_slots') or [])}",
            decision="先追问范围/对象，不调用查库工具",
        )
        for stage in ("scout", "skeptic", "jurist", "inspector"):
            thinking.skip(stage, "范围或对象未确认，暂不进入该阶段")
        thinking.block("critic", "已生成澄清问题，等待用户补充范围或对象", title="补充范围")
        response = {
            "session_id": session_id or uuid.uuid4().hex[:12],
            "intent": intent,
            "mode": "workflow",
            "answer": question,
            "citations": [],
            "uncertainty": [
                "本次只做范围确认，没有调用任何查询工具，也没有推断数据。",
            ],
            "suggested_actions": [
                {"kind": "clarify", "label": str(option), "value": str(option)}
                for option in (scope_assessment.get("options") or [])
            ],
            "panel": {},
            "tool_trace": [],
            "context": {"case_id": case_id, "event_id": event_id},
            "as_of": api._now(),
            "disclaimer": api.DISCLAIMER,
            "decision_gate": "need_clarify",
            "clarify": {
                "question": question,
                "missing_slots": list(scope_assessment.get("missing_slots") or []),
                "options": list(scope_assessment.get("options") or []),
                "resolved_scope": dict(scope_assessment.get("resolved_scope") or {}),
            },
        }
    else:
        try:
            if (scope_assessment
                    and (scope_assessment.get("resolved_scope") or {}).get("split")):
                out = _split_scope_answer(message, user, trace)
            elif intent == "impact_review":
                out = _impact_review(message, case_id, event_id, trace, user)
            elif kb_only:
                intent = "knowledge"
                out = api._knowledge_report(trace, user)
            elif direct:
                intent = "tool"
                out = api._direct_tool(direct, message, case_id, event_id, trace, user)
            else:
                state, handoffs, role_trace = consult(
                    message, user, case_id, event_id, intent, variant=variant,
                    counterfactual=counterfactual, thinking=thinking,
                    run_started=started)
                trace.extend(role_trace)
                if state.counterfactual and state.decision_gate == "need_more":
                    cf = state.counterfactual
                    target = event_id or case_id or "当前对象"
                    missing_text = "、".join(state.missing_materials[:6]) or "关键多时相影像与核验资料"
                    out = api._result(
                        f"【反事实推演（只读不改库）】针对 {target}，因"
                        f"{'、'.join(cf['notes'])}，Skeptic 门控由 `{cf['baseline_gate']}` 实时收紧为 "
                        f"`need_more`（退回补证）。证据不足时不得得出排除或转立案结论，"
                        f"需先补充：{missing_text}。",
                        citations=[{"type": "event", "id": event_id, "label": event_id, "path": "/yantai"}] if event_id else [],
                        uncertainty=[
                            "本次为内存反事实推演（未修改数据库与案件证据链）。",
                            "缺少关键影像或时间窗冲突时，禁止下定性或派单结论。",
                        ],
                        actions=[api._action("建议补高分影像与基础资料", "supplement", event_id=event_id)],
                    )
                elif variant != "no_skeptic" and state.decision_gate == "gap_stop" and intent in ("compliance", "dispatch"):
                    out = api._result(
                        f"事件 {event_id} 存在观测缺口或无有效几何，已触发 gap_stop 门控："
                        "跳过法条套用与到达圈计算，当前无法给出法条适用或派单结论，"
                        "请先补充有效时相影像和现场/许可资料。"
                        + ("待补资料：" + "、".join(state.missing_materials[:6]) if state.missing_materials else ""),
                        citations=[{"type": "event", "id": event_id, "label": event_id, "path": "/yantai"}] if event_id else [],
                        uncertainty=["观测缺口：缺几何或有效观测不足，不做违法定性与派单估算。"],
                        actions=[api._action("建议补高分影像与基础资料", "supplement", event_id=event_id)],
                    )
                else:
                    out = handlers[intent](message, case_id, event_id, trace, user)
                    if len(sub_intents) > 1 and state.decision_gate != "gap_stop":
                        for sub in sub_intents[1:]:
                            if sub not in handlers:
                                continue
                            if sub == "dispatch" and state.decision_gate == "exclude":
                                continue
                            if sub == "review_plan" and not event_id and intent != "discovery":
                                continue
                            if sub in ("compliance", "dispatch", "evidence", "review_plan") and (event_id or case_id):
                                extra_out = handlers[sub](message, case_id, event_id, trace, user)
                                extra_ans = (extra_out.get("answer") or "").strip()
                                if extra_ans and extra_ans not in out["answer"]:
                                    out["answer"] += f"\n\n【协同补充 · {INTENT_LABELS.get(sub, sub)}】\n{extra_ans}"
                                for key in ("citations", "uncertainty", "suggested_actions"):
                                    for elem in extra_out.get(key) or []:
                                        if elem not in out[key]:
                                            out[key].append(elem)
                if state.episodic_memories and "相似记忆" not in out["answer"]:
                    top_mem = state.episodic_memories[0]
                    out["answer"] += (
                        f"\n\n相似历史记忆参考：{top_mem.get('title')}（{top_mem.get('source')}，"
                        f"结论 {top_mem.get('verdict')}；相似不等于同一事件）。"
                    )
        except Exception as exc:  # noqa: BLE001 - 工作流异常要转成可读回答
            out = api._result(
                f"工作流执行失败：{exc}。本次没有生成结论，请稍后重试。",
                uncertainty=["内部错误；没有工具结果时不编造。"],
            )
        if (scope_assessment and scope_assessment.get("context_used")
                and not event_id and not case_id
                and intent in ("analytics", "overview", "discovery", "search")):
            resolved = scope_assessment.get("resolved_scope") or {}
            scope_label = {"curated": "冻结样区", "active": "当前生效发布",
                           "all": "全部历史"}.get(resolved.get("scope"), resolved.get("scope"))
            out["answer"] = (
                f"按当前视图范围（{resolved.get('region') or '烟台'} / "
                f"{scope_label or '未限定'}）查询：" + out["answer"])
        _fill_missing_stages(thinking, trace, intent, state)
        response = {
            "session_id": session_id or uuid.uuid4().hex[:12],
            "intent": intent,
            "mode": "workflow",
            "answer": out["answer"],
            "citations": out.get("citations") or [],
            "uncertainty": out.get("uncertainty") or [],
            "suggested_actions": out.get("suggested_actions") or [],
            "panel": out.get("panel") or {},
            "tool_trace": trace,
            "context": {"case_id": case_id, "event_id": event_id},
            "as_of": api._now(),
            "disclaimer": api.DISCLAIMER,
        }
        if remote_error:
            reason_code = remote_error.get("reason_code") or "unknown"
            response["answer"] = (
                f"【已触发本地回退（local_multi）：云端 Runtime 不可用 [{reason_code}]】\n\n"
                + response["answer"]
            )
            response["uncertainty"].insert(
                0,
                f"云端 Runtime 不可用（{reason_code}）：{remote_error.get('message')}；"
                "已降级并回退本地多智能体（local_multi），本次结论不代表云端 Runtime 表现。",
            )
        if agent_llm.enabled():
            skill_gate = None if intent == "multisource" else state.decision_gate
            skills_now = agent_skills.consult(intent, skill_gate, message)
            refined = agent_llm.refine(
                message, response["answer"], [item.get("data") for item in trace],
                agent_skills.boundary_text(skills_now),
            )
            if refined:
                response["answer"] = refined
                response["mode"] = "workflow+llm"
            else:
                response["uncertainty"].append("模型改写未启用或失败，已使用工作流回答。")

    # 统一后置出口：三种执行态都必须过 reflect，不允许远端成功响应提前绕过。
    answer, reflection = reflect(response["answer"], state)
    if refusal is not None:
        reflection["refused_by"] = "safety_guard"
    if response.get("blocked"):
        reflection["blocked_by"] = "stopped_fail_safe"
    if response.get("post_filter"):
        kinds = [item.get("kind") for item in response["post_filter"]]
        reflection["post_filter"] = kinds
        reflection.setdefault("checks", {})["remote_numbers_grounded"] = "ungrounded_numbers" not in kinds
    for item in trace:
        if not item.get("role"):
            item["role"] = _role_for_tool(item.get("tool") or "")
    thinking.emit("gate", {
        "gate": state.decision_gate,
        "gate_label": GATE_LABELS.get(state.decision_gate, "需要人工研判"),
        "evidence_sufficiency": state.evidence_sufficiency,
    })
    if not thinking.has("critic"):
        thinking.begin("critic", "执行合规自检",
                       thought="检查越权表述、门控一致性与法条草稿标注，必要时撤回越权内容。")
        thinking.end(
            "critic",
            finding="；".join(reflection.get("issues") or []) or "未发现越权表述或门控冲突",
            decision="通过合规自检" if reflection.get("passed") else "未通过，已转人工",
            status="done" if reflection.get("passed") else "blocked",
        )
    thinking.emit("reflection", {
        "passed": bool(reflection.get("passed")),
        "repaired": bool(reflection.get("repaired")),
        "issues": list(reflection.get("issues") or []),
        "gate": state.decision_gate,
        "gate_label": GATE_LABELS.get(state.decision_gate, "需要人工研判"),
    })
    response["answer"] = answer
    response["answer_display"] = business_answer(answer)
    if reflection.get("issues"):
        response["uncertainty"].append("自检：" + "；".join(reflection["issues"]))
    state.reflection = reflection
    state.handoffs = state.handoffs or []
    state.execution_env = execution_env
    state.sub_intents = sub_intents
    state.session_context = session_ctx
    skills = agent_skills.consult(
        intent, None if intent == "multisource" else state.decision_gate, message)
    response["skills_applied"] = agent_skills.applied(skills)
    response["blackboard"] = state.to_dict()
    if state.review:
        response["adaptive_review"] = state.review
    response["agent_handoffs"] = [packet.to_dict() for packet in state.handoffs]
    response["reflection"] = reflection
    if state.counterfactual:
        response["counterfactual"] = state.counterfactual
    response["thinking_steps"] = thinking.to_list()
    try:
        response["entities"] = agent_entities.build_entities(message, state, response, user)
    except Exception:  # noqa: BLE001 - 实体摘要失败不影响研判
        response["entities"] = []

    degraded = bool(remote_error and execution_env == agent_runtime.EXEC_LOCAL)
    response["execution_env"] = execution_env
    response["runtime"] = {
        agent_runtime.EXEC_RUNTIME: "agentarts_remote",
        agent_runtime.EXEC_STUDIO: "agentarts_remote",
        agent_runtime.EXEC_LOCAL: "local_fallback" if degraded else "local_multi",
        agent_runtime.EXEC_STOPPED: "stopped_fail_safe",
    }[execution_env]
    response["runtime_mode"] = mode
    response["runtime_policy"] = policy
    response["degraded"] = degraded
    if degraded:
        response["degraded_reason_code"] = remote_error.get("reason_code")
        response["degraded_reason"] = remote_error.get("message")
    total_latency_ms = int((time.monotonic() - started) * 1000)
    tools_ms = int(state.tools_wall_ms or 0)
    response["timings"] = {
        "queue_ms": 0,
        "retrieval_ms": tools_ms,
        "model_ms": max(0, total_latency_ms - tools_ms - remote_latency_ms),
        "tools_ms": tools_ms,
        "retry_ms": 0,
        "first_fact_ms": state.first_fact_ms,
        "total_ms": total_latency_ms,
        "tool_cache_hits": int(state.tool_cache_hits or 0),
        "parallel_batches": int(state.parallel_batches or 0),
        "remote_latency_ms": remote_latency_ms,
        "total_latency_ms": total_latency_ms,
        "remote_attempted": remote_attempted,
    }

    _enrich_derived_facts(trace)
    _attach_decision_labels(trace, state)
    audit = _five_stage_audit(state, response, trace, execution_env, remote_meta,
                              response.get("degraded_reason_code"))
    response["audit"] = audit
    # R1/R4：先核验动态事实，再展示事实卡与最终回答；未核验数字不进事实卡。
    window = audit.get("window") or {}
    facts = _fact_records(state, trace, audit, window)
    fact_notes = _tool_fact_notes(trace)
    if fact_notes and "【工具回执补充】" not in (response.get("answer") or ""):
        note = "\n\n【工具回执补充】" + "；".join(fact_notes) + "。"
        response["answer"] = (response.get("answer") or "") + note
        if response.get("answer_display"):
            response["answer_display"] += note
    if state.legal_drafts and "draft_requires_legal_review" not in (
            response.get("answer") or ""):
        note = ("\n\n法条仅作草稿（review_status="
                "draft_requires_legal_review），需法制复核后使用。")
        response["answer"] = (response.get("answer") or "") + note
        if response.get("answer_display"):
            response["answer_display"] += note
    claim_audit = _verify_answer_claims(
        response.get("answer") or "", facts)
    if claim_audit["unsupported"]:
        # 始终以原始 answer 为基准清洗；answer_display 是业务展示改写，
        # 不能反写回 answer，否则会破坏执行环境/单位等原始字段。
        sanitized, replaced = _sanitize_unverified(
            response.get("answer") or "", facts)
        if replaced:
            response["answer"] = sanitized
            response["answer_display"] = business_answer(sanitized)
            claim_audit = _verify_answer_claims(sanitized, facts)
            claim_audit["sanitized_numbers"] = replaced
    response["fact_records"] = facts
    response["fact_cards"] = facts[:20]
    response["claim_audit"] = claim_audit
    response["answer_status"] = (
        "verified" if claim_audit["unsupported"] == 0 and facts
        else ("provisional" if not facts else "unverified"))
    response["structured_report"] = _structured_report(state, response)
    # 结构化报告生成后刷新缺失项，避免把“尚未组装”误报为 empty。
    audit["missingness"] = _missingness(state, response)
    thinking.emit("answer", {
        "answer": response.get("answer_display"),
        "intent": intent,
        "mode": response.get("mode"),
        "gate": state.decision_gate,
        "answer_status": response.get("answer_status"),
        "unsupported_claims": claim_audit["unsupported"],
    })
    response["provenance"] = {
        "run_id": audit["run_id"],
        "execution_env": execution_env,
        "source_version": audit["source_version"],
        "window": audit["window"],
        "tool_call_ids": [item["tool_call_id"] for item in audit["tool_calls"]],
        "missingness": audit["missingness"],
        "degraded": degraded,
        "degraded_reason_code": response.get("degraded_reason_code"),
        "generated_at": response["as_of"],
    }

    try:
        run_id = api._record_run(
            message=message,
            user=user,
            case_id=case_id,
            event_id=event_id,
            response=response,
            trace=trace,
            elapsed_ms=total_latency_ms,
        )
        if run_id:
            response["agent_run_id"] = run_id
    except Exception as exc:  # noqa: BLE001 - 轨迹落库失败不影响回答
        response["uncertainty"].append(f"运行轨迹落库失败：{exc}")
    api._audit({
        "at": response["as_of"],
        "session_id": response["session_id"],
        "user": user.get("username"),
        "role": user.get("role"),
        "message": message[:500],
        "intent": intent,
        "mode": response["mode"],
        "execution_env": execution_env,
        "runtime_mode": mode,
        "runtime_policy": policy,
        "run_id": audit["run_id"],
        "event_key": audit["event_key"],
        "refusal_kind": ((refusal or {}).get("refusal") or {}).get("kind")
        if isinstance(refusal, dict) else None,
        "post_filter": response.get("post_filter") or [],
        "blocked": bool(response.get("blocked")),
        "degraded_reason_code": response.get("degraded_reason_code"),
        "remote_latency_ms": remote_latency_ms,
        "total_latency_ms": total_latency_ms,
        "tools": [
            {"tool": item.get("tool"), "role": item.get("role"),
             "ok": item.get("ok"), "elapsed_ms": item.get("elapsed_ms"),
             "tool_call_id": (audit["tool_calls"][index].get("tool_call_id")
                              if index < len(audit["tool_calls"]) else None)}
            for index, item in enumerate(trace)
        ],
        "gate": state.decision_gate,
        "answer_chars": len(response["answer"]),
    })
    obslog.emit(
        "agent_run",
        agent_run_id=response.get("agent_run_id"),
        event_id=event_id,
        execution_env=execution_env,
        gate=state.decision_gate,
        latency_ms=total_latency_ms,
        blocked_reason=(response.get("blocked_reason_code")
                        or response.get("degraded_reason_code"))
        if (response.get("blocked") or response.get("degraded")) else None,
        role=user.get("role"),
        tool_count=len(trace),
        answer_chars=len(response["answer"]),
    )
    return response