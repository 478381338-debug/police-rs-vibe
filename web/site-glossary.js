/* 全站去代号词典：工具名、图层槽位、遥感术语、英文枚举统一转业务中文。
 * 只做展示层替换，不改后端原始字段；技术审计区保留原值。 */
(function () {
  "use strict";

  var TOOL_LABELS = {
    get_platform_health: "平台健康检查",
    get_yantai_overview: "烟台监测概况",
    list_yantai_events: "预警线索检索",
    get_yantai_event: "读取预警事件事实",
    get_review_plan_context: "复核计划上下文",
    get_p07_assessment: "P07 样区评估",
    search_legal: "适用法条检索",
    get_legal_checklist: "现场取证清单匹配",
    get_case: "读取案件事实",
    list_cases: "案件列表检索",
    get_evidence_chain: "证据链完整性深校",
    plan_arrival_circle: "30 分钟到达圈测算",
    search_negative_cases: "误报反证检索",
    get_weather_window: "天气时间窗核查",
    score_evidence_sufficiency: "证据完备度评估",
    classify_disturbance: "干扰排误诊断",
    get_terrain_context: "地形坡度核查",
    get_review_feedback: "复核反馈检索",
    match_management_zones: "管理区与许可核验",
    get_warning_event_timeline: "事件时间线复核",
    get_warning_event_case_status: "关联案件状态核对",
    get_agent_run_trace: "运行轨迹回溯",
    retrieve_similar_feedback_cases: "历史核实案例比对",
    get_learning_metrics: "经验记忆库指标",
    get_layer_slot_status: "图层槽位状态检查",
    get_active_release_diff: "发布版本差异比对",
    list_river_candidates: "河道采砂候选检索",
    get_model_gate_status: "模型门控状态"
  };

  var LAYERS = {
    "L1_optical_change": { code: "L1", label: "光学影像变化", full: "光学谐波变化与蚀变层" },
    "L2_dynamic_lulc": { code: "L2", label: "动态农田识别", full: "动态地类与农田抑制层" },
    "L3_alphaearth_emb": { code: "L3", label: "多模态语义变化", full: "AlphaEarth 多模态语义变化层" },
    "L4_sar_insar": { code: "L4", label: "雷达形变监测", full: "雷达散射变化与规范 InSAR 层" },
    "L5_terrain_dem": { code: "L5", label: "地形坡度高程", full: "地形坡度与地貌约束层" },
    "L6_history_night": { code: "L6", label: "历史老坑与夜光", full: "历史老坑本底与夜光异常层" },
    "L7_highres_verify": { code: "L7", label: "高分卫星复核", full: "亚米/2 m 高分复核与样本层" },
    "L8_permits_boundary": { code: "L8", label: "许可与红线边界", full: "矿权/采砂许可与蓝线台账层" }
  };

  var TERMS = {
    P1: { title: "一级高优", summary: "变化面积大、裸土增强明显且有采掘形迹，优先安排核查。" },
    P2: { title: "二级关注", summary: "存在可疑变化但证据尚不完整，纳入关注清单。" },
    P3: { title: "三级常规", summary: "弱变化或远离矿带，按常规频次复核。" },
    Q: { title: "资料待补", summary: "缺少有效观测或许可资料，暂不宜定性，先补资料。" },
    F02: { title: "新增开采面识别", summary: "高分影像上新增的裸露开采面，需结合坑口与堆料判读。" },
    F06: { title: "新增便道识别", summary: "为运输或设备进场新辟的道路痕迹，常与采掘活动伴生。" },
    F07: { title: "机具与堆料预检", summary: "影像中可辨的挖掘机、破碎机或堆料场，仅作预检线索。" },
    N01: { title: "农田耕作干扰", summary: "翻耕、清表、收割等农事活动会造成相似裸土变化，优先排误。" },
    N02: { title: "季节性植被变化", summary: "物候与降水导致的植被波动，不等同人为开挖。" },
    Q01: { title: "影像质量不合格", summary: "云量、阴影或分辨率不足，无法支撑定性判断。" },
    BC1: { title: "时序基线不一致", summary: "两期影像季节或传感器差异过大，需重选基线。" },
    BC2: { title: "影像配准偏差", summary: "两期影像未对准，边缘伪变化可能被误判为新增图斑。" },
    BC3: { title: "云阴影干扰", summary: "云与阴影造成暗像元，需掩膜后再比较。" },
    BC4: { title: "地形阴影干扰", summary: "山体阴影导致反射率下降，易与裸土混淆。" },
    BC5: { title: "水体边界变化", summary: "河道水位涨落造成岸线变化，不等于采砂。" },
    BC6: { title: "建成区扩张干扰", summary: "施工与城镇扩张形成裸地，需结合用地手续排除。" },
    "ΔBSI": { title: "裸土增强幅度", summary: "两期裸土指数之差，正值越大裸土增加越明显。" },
    LOS: { title: "雷达视线向形变", summary: "InSAR 沿卫星视线方向的位移，不是垂直沉降。" },
    GSD: { title: "影像分辨率", summary: "单个像元对应的地面尺寸，数值越小越清晰。" },
    CUSUM: { title: "累积和突变检测", summary: "用累积偏差识别时序上的持续变化起点。" },
    E0: { title: "基线证据层", summary: "事件成立所依据的原始观测与台账证据。" },
    AHP: { title: "层次分析法", summary: "多因子权重排序方法，只用于排序不用于定性。" }
  };

  var ENUMS = {
    draft_requires_legal_review: "需法制复核",
    stopped_fail_safe: "安全停机",
    agentarts_studio_preview: "华为云 Studio 预览",
    agentarts_runtime: "华为云 AI",
    local_multi: "免费工作流",
    "valid=true · deep=true": "完整性校验通过 · 逐文件深校",
    "valid=false · deep=true": "完整性校验未通过 · 逐文件深校",
    "valid=true": "完整性校验通过",
    "valid=false": "完整性校验未通过",
    "deep=true": "逐文件深校",
    "deep=false": "仅链头校验",
    review_status: "复核状态",
    mining_belt: "矿带",
    gap_stop: "观测缺口",
    need_more: "资料待补",
    exclude: "建议排除",
    retain: "保留候选",
    pending: "进行中",
    valid: "有效观测",
    gap: "观测缺口",
    conflict: "观测冲突"
  };

  var GATES = {
    gap_stop: "观测缺口，停止定性",
    exclude: "核对反证后排除",
    retain: "保留候选，交人工核查",
    need_more: "证据不足，先补资料",
    pending: "进行中",
    unverified: "来源未核实",
    stopped: "本次已停止"
  };

  var PRIORITY = { P1: "一级高优", P2: "二级关注", P3: "三级常规", Q: "资料待补" };

  function esc(value) {
    return String(value == null ? "" : value);
  }

  function humanize(text) {
    var out = esc(text);
    Object.keys(ENUMS).forEach(function (key) {
      if (key.indexOf(" ") >= 0 || key === "valid" || key === "gap" || key === "conflict") {
        out = out.split(key).join(ENUMS[key]);
      } else {
        out = out.replace(new RegExp("(?<![A-Za-z0-9_])" + key.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "(?![A-Za-z0-9_])", "g"), ENUMS[key]);
      }
    });
    return out;
  }

  function tool(name) { return TOOL_LABELS[name] || "平台只读工具"; }

  function layer(code) {
    var text = esc(code);
    if (LAYERS[text]) return LAYERS[text];
    var m = /^L([1-8])(?:_|$)/i.exec(text);
    if (!m) return null;
    var key = Object.keys(LAYERS).filter(function (k) { return k.indexOf("L" + m[1] + "_") === 0; })[0];
    return key ? LAYERS[key] : null;
  }

  function slotId(code) {
    var text = esc(code).toUpperCase();
    if (LAYERS[text]) return text;
    var m = /^L[1-8]/.exec(text);
    if (!m) return "";
    return Object.keys(LAYERS).filter(function (k) { return k.indexOf(m[0] + "_") === 0; })[0] || m[0];
  }

  function term(code) { return TERMS[esc(code).toUpperCase()] || null; }

  function priority(code) { return PRIORITY[esc(code).toUpperCase()] || "资料待补"; }

  function gate(code) { return GATES[code] || "需要人工研判"; }

  window.SiteGlossary = {
    TOOL_LABELS: TOOL_LABELS,
    LAYERS: LAYERS,
    TERMS: TERMS,
    ENUMS: ENUMS,
    GATES: GATES,
    PRIORITY: PRIORITY,
    humanize: humanize,
    tool: tool,
    layer: layer,
    slotId: slotId,
    term: term,
    priority: priority,
    gate: gate
  };
})();