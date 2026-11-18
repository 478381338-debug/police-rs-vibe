# -*- coding: utf-8 -*-
"""生成《天枢》参赛自评报告 DOCX（含 6G 页面与关键页面截图）。

排版：A4、宋体五号正文、黑体标题、图注小五居中、表格三线感（Table Grid + 表头底纹）。
图片放在 docs/report/img/，由 make_overlay.py 与页面截图生成。
"""
from pathlib import Path

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

ROOT = Path(__file__).resolve().parent.parent.parent
IMG = ROOT / "docs" / "report" / "img"
OUT = ROOT / "docs" / "report" / "天枢-参赛自评报告.docx"

SONG = "宋体"
HEI = "黑体"
INK = RGBColor(0x1A, 0x1A, 0x1A)
GREY = RGBColor(0x66, 0x66, 0x66)


def cn(run, name=SONG, size=10.5, bold=False, color=INK):
    run.font.name = name
    run.font.size = Pt(size)
    run.bold = bold
    run.font.color.rgb = color
    run._element.rPr.rFonts.set(qn("w:eastAsia"), name)


def body(doc, text, indent=True, space_after=6, size=10.5, line=1.5):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.space_before = Pt(0)
    pf.space_after = Pt(space_after)
    pf.line_spacing = line
    if indent:
        pf.first_line_indent = Cm(0.74)
    r = p.add_run(text)
    cn(r, SONG, size)
    return p


def bullet(doc, text, size=10.5):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.left_indent = Cm(0.74)
    pf.first_line_indent = Cm(-0.0)
    pf.space_before = Pt(0)
    pf.space_after = Pt(3)
    pf.line_spacing = 1.45
    r = p.add_run("· " + text)
    cn(r, SONG, size)
    return p


def h1(doc, text):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(14)
    p.paragraph_format.space_after = Pt(6)
    p.paragraph_format.keep_with_next = True
    r = p.add_run(text)
    cn(r, HEI, 15, True)
    return p


def h2(doc, text):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(9)
    p.paragraph_format.space_after = Pt(4)
    p.paragraph_format.keep_with_next = True
    r = p.add_run(text)
    cn(r, HEI, 12, True)
    return p


def figure(doc, name, caption, width=16.0):
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(6)
    p.paragraph_format.space_after = Pt(2)
    p.paragraph_format.keep_with_next = True
    p.add_run().add_picture(str(IMG / name), width=Cm(width))
    c = doc.add_paragraph()
    c.alignment = WD_ALIGN_PARAGRAPH.CENTER
    c.paragraph_format.space_before = Pt(0)
    c.paragraph_format.space_after = Pt(10)
    r = c.add_run(caption)
    cn(r, SONG, 9, False, GREY)


def table(doc, headers, rows, widths=None):
    t = doc.add_table(rows=1, cols=len(headers))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = False
    tblPr = t._tbl.tblPr
    layout = OxmlElement("w:tblLayout")
    layout.set(qn("w:type"), "fixed")
    tblPr.append(layout)

    hdr = t.rows[0].cells
    # 表头跨页重复，并禁止单行被拆开
    trPr = t.rows[0]._tr.get_or_add_trPr()
    th = OxmlElement("w:tblHeader")
    th.set(qn("w:val"), "true")
    trPr.append(th)
    for i, h in enumerate(headers):
        hdr[i].text = ""
        p = hdr[i].paragraphs[0]
        p.paragraph_format.space_after = Pt(2)
        r = p.add_run(h)
        cn(r, HEI, 9, True)
        shd = OxmlElement("w:shd")
        shd.set(qn("w:fill"), "EAF2F8")
        hdr[i]._tc.get_or_add_tcPr().append(shd)
    for row in rows:
        cells = t.add_row().cells
        cant = OxmlElement("w:cantSplit")
        t.rows[-1]._tr.get_or_add_trPr().append(cant)
        for i, v in enumerate(row):
            cells[i].text = ""
            p = cells[i].paragraphs[0]
            p.paragraph_format.space_after = Pt(2)
            r = p.add_run(str(v))
            cn(r, SONG, 9)
    if widths:
        for row in t.rows:
            for i, w in enumerate(widths):
                row.cells[i].width = Cm(w)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)
    return t


def footer_page_number(section):
    p = section.footer.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r1 = p.add_run("— ")
    cn(r1, SONG, 9, False, GREY)
    run = p.add_run()
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = "PAGE"
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    run._r.append(fld_begin)
    run._r.append(instr)
    run._r.append(fld_end)
    cn(run, SONG, 9, False, GREY)
    r2 = p.add_run(" —")
    cn(r2, SONG, 9, False, GREY)


def cover(doc):
    for _ in range(4):
        doc.add_paragraph()
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run("首届人工智能＋6G 青年创新创业大赛 · 创新产品赛道")
    cn(r, SONG, 11, False, GREY)

    doc.add_paragraph()
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run("天枢")
    cn(r, HEI, 40, True)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(4)
    r = p.add_run("6G 空天地一体公共安全智能体")
    cn(r, HEI, 20, True)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(10)
    r = p.add_run("作品自评报告")
    cn(r, SONG, 14, False, GREY)

    for _ in range(8):
        doc.add_paragraph()
    meta = [
        ("作品名称", "天枢：6G 空天地一体公共安全智能体"),
        ("作品形态", "软件平台（Web ＋ 移动端 ＋ 桌面演示）"),
        ("参赛赛道", "创新产品"),
        ("报告日期", "2026 年 11 月 13 日"),
    ]
    t = doc.add_table(rows=0, cols=2)
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    for k, v in meta:
        cells = t.add_row().cells
        cells[0].width = Cm(4.0)
        cells[1].width = Cm(9.0)
        p0 = cells[0].paragraphs[0]
        r0 = p0.add_run(k)
        cn(r0, HEI, 10.5, True, GREY)
        p1 = cells[1].paragraphs[0]
        r1 = p1.add_run(v)
        cn(r1, SONG, 10.5)
    doc.add_page_break()


def main():
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
    sec.top_margin = Cm(2.4)
    sec.bottom_margin = Cm(2.4)
    sec.left_margin = Cm(2.6)
    sec.right_margin = Cm(2.6)

    st = doc.styles["Normal"]
    st.font.name = SONG
    st.font.size = Pt(10.5)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), SONG)

    cp = doc.core_properties
    cp.title = "天枢：6G 空天地一体公共安全智能体 — 作品自评报告"
    cp.author = "参赛团队"
    cp.subject = "首届人工智能+6G 青年创新创业大赛 创新产品赛道"

    footer_page_number(sec)
    cover(doc)

    # ------------------------------------------------------------------ 摘要
    h1(doc, "一、产品概述")
    h2(doc, "1.1 产品名称与定位")
    body(doc, "产品名称：天枢——6G 空天地一体公共安全智能体。")
    body(doc, "项目定位：面向自然资源执法、生态保护与应急处突的一体化遥感智能平台。它要解决的不是“看见”的问题，"
              "而是“看见之后怎么办”的问题——把卫星与无人机影像上的异常，变成一条可派单、可核查、可复核、可归档的完整案件，"
              "并让这条链路在弱网、断网、卫星切换等真实网络条件下仍然走得通。")

    h2(doc, "1.2 项目摘要")
    summary = (
        "天枢以公开卫星影像为数据底座，以自研的多特征变化检测模型为发现手段，以 6G 网络状态驱动的分级智能体为传输与决策中枢，"
        "构建了“发现—建案—核查—复核—归档”的公共安全业务闭环。平台接入哨兵二号、陆地卫星、中分辨率成像光谱仪、数字高程、"
        "土地覆盖与开源气象数据，在一张图上统一呈现 53 处历史异常、31 个高发点与 180 个风险格网，并用 AHP 七因子模型给出可解释的"
        "核查优先级。核心创新在于 AI 与 6G 的双向融合：网络侧把带宽、时延、切片负载实时告诉 AI，AI 据此在四档推理形态之间切换，"
        "弱网时只回传语义结果与候选瓦片，断网时在边缘完成推理并在链路恢复后回填，实测上行流量节省 50%—75%，端到端出线索约 300 毫秒。"
        "平台已完成从建案到证据链的工程化实现，证据以 SHA-256 逐环固定并可深度校验，具备演示、试点与二次开发条件。"
    )
    body(doc, summary)
    print("摘要字数:", len(summary))

    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(4)
    r = p.add_run("说明：本报告所有截图与数据均来自公开数据源与自建演示环境，案件、人员、坐标为演示数据，未使用任何非公开警务数据。")
    cn(r, SONG, 9, False, GREY)

    # ------------------------------------------------------------ 产品与技术
    h1(doc, "二、产品与技术方案")
    h2(doc, "2.1 产品功能与形态")
    body(doc, "平台由六个相互衔接的功能面构成，覆盖从区域研判到单案办结的完整链路：")
    bullet(doc, "遥感一张图：多源影像与矢量叠加，热点清单、风险格网、核查点详情与自然条件推演集中在同一屏；")
    bullet(doc, "案件工作台：从线索一键建案，服务端冻结当时的分数快照，支持派单、证据上传、复核三分支、归档、PDF 报告与二维码；")
    bullet(doc, "移动核查：到场码签到、现场拍照、离线队列，断网时先写本机、联网后自动同步并核对哈希；")
    bullet(doc, "空中办案：无人机同机位复拍，输出变化面积、置信度与变化类型，自动生成含根哈希与 HMAC 的证据包；")
    bullet(doc, "天枢 6G：四类网络场景下的全链路推演，展示网络指标如何驱动 AI 推理形态与回传策略；")
    bullet(doc, "多场景研判：生态警务、灾害应急、活动安保、线性巡护、部门协同五类业务视图。")
    body(doc, "部署形态为单机可运行的 Web 服务：后端 FastAPI 提供 REST 接口与瓦片代理，前端为静态页面，"
              "无需专用显卡即可完成演示；影像推理与证据校验在服务端完成，移动端只承担采集与同步。")

    figure(doc, "map-1-hotspot.jpg", "图 1  遥感一张图：核查点详情、七因子解释与双分数分离")

    h2(doc, "2.2 系统架构")
    body(doc, "系统分为三层。数据接入层负责 STAC 检索与瓦片代理，统一封装哨兵二号、陆地卫星、中分辨率成像光谱仪、"
              "数字高程、土地覆盖、气象与人口栅格，并对上游不可用时做本地磁盘缓存与备用源回退；")
    body(doc, "时空数据与算法层负责格网化风险评估、双时相变化检测、图斑后处理与置信度校准，所有分数都可展开到因子、权重与判据；")
    body(doc, "业务闭环层负责案件、任务、证据、复核与审计，证据文件在入库时计算 SHA-256，并按“逐环写入时固定”的方式串成证据链，"
              "链头哈希单独保存，可一键深度校验。")

    figure(doc, "workspace-1-case.jpg", "图 2  案件工作台：历史优先级与当前危险指数分离展示，任务与证据同屏")

    h2(doc, "2.3 AI 与 6G 的融合点")
    body(doc, "平台把 6G 当作可观测、可编排的资源，而不是一条被动的管道。融合体现在四个方向：")
    bullet(doc, "网络状态驱动推理形态：地面网在线时全量四瓦片回传、云端精算；基站退服时切换低轨卫星，降为语义回传；"
                "切片拥塞时按置信度排序只回传候选瓦片；完全断链时边缘自治推理，链路恢复后回填结果。")
    bullet(doc, "语义回传压缩：不再回传整幅影像，而是回传结构化语义（图斑位置、类别、置信度、面积），单条约 1.2 KB，"
                "配合候选瓦片可把上行压到全量的四分之一到一半。")
    bullet(doc, "切片与业务匹配：指挥指令走 URLLC 保底，影像回传走 eMBB，传感与终端状态走 mMTC，页面实时显示三类切片的占用比例。")
    bullet(doc, "AI 回馈网络：推理结果反向告诉网络哪些区域需要补传、哪些可以降采样，形成“AI 反馈—网络调整—再推理”的闭环。")

    figure(doc, "sixg-1-handover.jpg", "图 3  天枢 6G：卫星切换场景下的网络孪生、切片占用与全链路时间线")
    figure(doc, "sixg-2-outage.jpg", "图 4  天枢 6G：基站中断场景，业务在秒级切换至低轨卫星，回传降速但不断链")

    h2(doc, "2.4 核心指标与对比")
    body(doc, "下表为演示环境实测值与两种常见做法的对比。对比对象分别是“全量影像上云、云端统一推理”和“只做可视化、不做网络适配”的方案。")
    table(doc,
          ["指标", "天枢（实测）", "全量上云方案", "纯可视化方案"],
          [
              ["单次任务上行流量", "全量的 25%—50%（语义档约 1.2 KB/图斑）", "全量（4/4 瓦片）", "不涉及"],
              ["端到端出线索时延", "约 252—328 ms", "受回传带宽制约，通常数秒", "无"],
              ["断网可用性", "边缘自治，链路恢复后回填", "中断", "中断"],
              ["变化检测", "粗筛 24 → 复核 6，阈值 0.28", "同左", "无"],
              ["单幅推理耗时", "412.6 ms", "取决于云端排队", "无"],
              ["证据可信", "SHA-256 逐环固定，链头可校验", "通常无", "无"],
          ],
          widths=[3.6, 6.0, 3.5, 2.7])

    h2(doc, "2.5 标准衔接与兼容性")
    body(doc, "平台在概念与接口上向 3GPP 的 NTN、URLLC、网络切片方向对齐：场景划分对应地面网退服、非地面网络接入与切片资源竞争三类典型状态；"
              "接口层使用标准 HTTP/REST 与 STAC 目录协议，影像检索可直接对接兼容 STAC 的数据平台；"
              "地图侧使用 OGC 瓦片与 WGS84 坐标，便于与既有 GIS 系统对接。平台不绑定特定运营商或专网设备，"
              "网络指标以可配置的模拟源注入，接入真实网络探针后可平滑替换。")

    # ---------------------------------------------------------------- 创新性
    h1(doc, "三、技术创新性")
    h2(doc, "3.1 关键难点与突破")
    body(doc, "难点一：弱网与断网条件下，遥感业务如何不中断。常规做法是把影像传回云端再算，一旦链路退化就整体停摆。"
              "天枢把推理下沉到边缘，按网络状态在四档形态间切换，并用语义回传替代影像回传；断链期间结果暂存本地，恢复后按哈希核对回填，"
              "做到“断网不断业务”。")
    body(doc, "难点二：警情优先级如何既排得出、又说得清。平台把“历史核查优先级”和“当前危险指数”拆成两个分数，"
              "前者回答先查哪里，后者回答现在多危险，避免用一个混合分数误导判断；每个分数都能展开到七个因子的取值、权重与判据，"
              "并用四象限把两类分数组合成处置策略。")
    body(doc, "难点三：证据如何自证未被篡改。证据入库即计算 SHA-256，按写入顺序逐环固定并保存链头哈希，"
              "复核、归档均写入审计日志；移动端上传的原始文件保留字节、不做压缩，客户端哈希仅作预览、服务端重新计算。"
              "这条链不是法定电子取证，但足以支撑内部复核与事后追溯。")

    figure(doc, "workspace-2-evidence.jpg", "图 5  证据链：逐件 SHA-256、链头哈希与“链头一致”校验结果", width=15.0)

    h2(doc, "3.2 与同类方案对比")
    body(doc, "与通用三维地球或大屏可视化产品相比，天枢的差异不在渲染，而在业务闭环与网络适配：前者解决“看得震撼”，"
              "天枢解决“看得见之后谁去查、查完怎么定、定了怎么存”。与通用遥感变化检测服务相比，天枢把检测结果直接接入案件、"
              "任务与证据链，并针对弱网做了分级推理与语义回传，而不是只输出一张变化图。")

    h2(doc, "3.3 知识产权现状与计划")
    body(doc, "当前未申请专利。已形成的可保护成果包括：双分数风险评估与四象限处置方法、网络状态驱动的四档推理调度方法、"
              "证据逐环固定与链头校验流程。上述方法均已在代码中实现并可复现，计划以软件著作权方式先行登记，"
              "并围绕调度方法与证据链流程准备发明专利申请材料。本报告不对未取得的权利作任何宣称。")

    # ------------------------------------------------------------ 落地可行性
    h1(doc, "四、落地可行性与验证")
    h2(doc, "4.1 研发基础")
    body(doc, "平台的数据全部来自公开可信源，可在任意联网环境复现；算法侧只依赖 NumPy、Shapely、Rasterio 等通用库，"
              "不依赖专有模型权重；工程侧为单机服务，一条命令即可启动，便于在执法办案区的内网环境部署与演示。")

    h2(doc, "4.2 测试与验证结果")
    body(doc, "本轮验证覆盖四条主链路与四类网络场景，结果如下：")
    table(doc,
          ["验证项", "方法", "结果"],
          [
              ["一张图与风险评估", "31 个高发点、180 个格网全量渲染，逐点展开因子", "首屏加载正常，因子条与判据一致"],
              ["案件闭环", "建案→派单→证据上传→复核→归档→PDF/二维码", "全流程通过，快照分数与建案时一致"],
              ["移动核查", "到场码签到、拍照、离线队列、恢复同步", "签到成功，证据哈希服务端复算一致"],
              ["空中办案", "同机位复拍、变化检测、证据包生成", "48.9 公顷、置信 0.87、11 件证据、根哈希生成"],
              ["6G 四场景", "常态/基站中断/卫星切换/切片拥塞", "四场景均返回，指标与切片比例随场景变化"],
              ["弱网回传", "按场景统计回传瓦片与上行流量", "瓦片 4/4→1→2，上行节省 50%—75%"],
              ["端到端时延", "推理＋回传＋编排的合成计时", "约 252—328 ms，满足 1.5 s 的演示 SLA"],
          ],
          widths=[4.2, 7.0, 4.6])

    figure(doc, "aircase-1-compare.jpg", "图 6  空中办案：同机位对比（滑杆 74%），变化面积 48.9 公顷、置信度 0.87")
    figure(doc, "detection-overlay.png", "图 7  区域双时相变化检测报告叠加图：6 处候选、435.2 公顷、阈值 0.28")

    h2(doc, "4.3 产品成熟度自评")
    body(doc, "软件成熟度：内部测试与试运行阶段。核心链路已闭环，具备稳定的演示与试点条件；尚缺第三方测试报告与正式软著证书。"
              "硬件成熟度：不涉及自研硬件，平台运行于通用服务器与商用无人机采集的数据之上。")

    h2(doc, "4.4 试点与应用情况")
    body(doc, "目前为自建演示环境，尚未接入实战单位，也没有用户证明或试点协议。报告如实标注这一状态，"
              "不以“已落地”表述替代实际进展；下一步计划在具备数据使用授权的基层执法单位开展小范围试用。")

    # ---------------------------------------------------------------- 前景
    h1(doc, "五、应用前景与产业化")
    h2(doc, "5.1 目标场景与客户画像")
    body(doc, "第一类客户是自然资源与生态环境执法队伍，需求集中在盗采、取土、占耕、毁林等分散型违法行为的早发现；"
              "第二类是应急管理部门，需求是灾前风险格网与灾后快速评估；第三类是大型活动安保与线性设施巡护，"
              "需求是圈层管控与廊道巡检。三类客户的共同点是：辖区大、人手少、证据要求高。")

    h2(doc, "5.2 产业化路径")
    body(doc, "第一步，以单机版交付基层单位，按年授权，覆盖影像接入、风险评估与案件闭环；第二步，接入用户自有无人机与视频专网，"
              "把空中办案与移动核查纳入同一套证据链；第三步，与运营商 6G 试验网联合验证分级推理与语义回传，"
              "形成可复制的“网络＋算法＋业务”打包方案。")

    h2(doc, "5.3 效益预估")
    body(doc, "可直接测算的部分是外业与传输成本：以单次区域核查为例，语义回传把上行压到全量的四分之一到一半，"
              "在按流量计费的专网场景下成本同步下降；先查高发点、再查格网的排序方式减少了无效外业。"
              "间接效益在于证据与流程的规范化，减少复核争议与退查。上述测算基于演示数据，实际效益需试点验证。")

    # ---------------------------------------------------------------- 团队
    h1(doc, "六、团队与支撑条件")
    h2(doc, "6.1 团队分工")
    body(doc, "团队按角色分工：算法与数据负责风险评估、变化检测与指标口径；后端与平台负责接口、瓦片、证据链与部署；"
              "前端与交互负责一张图、工作台与 6G 推演界面；业务与文案负责场景梳理、法条口径与材料撰写；"
              "测试与演示负责全链路验证、录屏与答辩准备。各角色之间以接口文档与验收清单衔接，"
              "每轮改动均在演示环境回归四条主链路。")

    h2(doc, "6.2 支撑条件")
    body(doc, "现有条件包括：可联网的开发与演示环境、公开卫星影像与开源地理数据、商用无人机采集的演示数据、"
              "以及一套可重复执行的验证脚本。尚需补强的是第三方测试与真实网络环境下的外场验证。")

    # ---------------------------------------------------------------- 附录
    doc.add_page_break()
    h1(doc, "七、附录")
    h2(doc, "附录 A  关键页面截图")
    body(doc, "以下截图为 1920×1080 实际运行界面，数据为演示数据。")
    figure(doc, "ops-1-eco.jpg", "图 8  多场景研判·生态警务：线索列表与地图联动")
    figure(doc, "ops-2-emergency.jpg", "图 9  多场景研判·灾害应急：180 个风险格网与优先处置清单")
    figure(doc, "mobile-1-checkin.jpg", "图 10  移动核查：定位 0 米、签到成功与离线队列")

    h2(doc, "附录 B  数据许可与开源组件清单")
    body(doc, "平台只使用公开数据源，按各自许可署名使用；不采集、不存储非公开警务数据。")
    table(doc,
          ["数据源", "用途", "许可 / 条款"],
          [
              ["Sentinel-2 L2A（ESA/Copernicus）", "双时相变化检测主影像", "CC BY-SA 3.0 IGO"],
              ["Landsat 8/9（USGS）", "长时序补充影像", "公有领域"],
              ["MODIS（NASA）", "大范围植被与地表温度", "公有领域"],
              ["Copernicus DEM / AWS Terrain", "地形、相对航高与三维底图", "公开使用，需署名"],
              ["OpenStreetMap", "道路、行政边界与到达圈路网", "ODbL 1.0"],
              ["WorldPop", "人口分布辅助因子", "CC BY 4.0"],
              ["Open-Meteo", "降水、温度与干旱推演", "CC BY 4.0"],
              ["Esri World Imagery", "影像底图（含缓存回退）", "Esri 使用条款，界面署名"],
              ["OpenTopoMap", "地形底图备用源", "CC BY-SA"],
          ],
          widths=[6.2, 5.6, 4.0])

    table(doc,
          ["组件", "版本", "许可", "用途"],
          [
              ["FastAPI", "0.162.0", "MIT", "后端接口"],
              ["Uvicorn", "0.54.0", "BSD-3-Clause", "ASGI 服务"],
              ["requests", "2.34.2", "Apache-2.0", "上游数据与瓦片请求"],
              ["pystac-client", "0.9.1", "BSD-3-Clause", "STAC 目录检索"],
              ["planetary-computer", "1.0.0", "MIT", "公开影像目录接入"],
              ["Shapely", "2.2.0", "BSD-3-Clause", "几何运算"],
              ["NumPy", "2.5.4", "BSD-3-Clause", "数值计算"],
              ["Pillow", "13.0.0", "MIT-CMU", "影像读写与切片"],
              ["qrcode", "8.2", "BSD", "案件二维码"],
              ["python-multipart", "0.0.33", "Apache-2.0", "表单上传"],
              ["Rasterio", "1.4.3", "BSD-3-Clause", "栅格读写与重采样"],
              ["ECharts", "5.6.0", "Apache-2.0", "图表与网络孪生曲线"],
              ["echarts-gl", "1.x", "BSD-3-Clause", "三维图表"],
              ["globe.gl", "2.46.2", "MIT", "三维地球（内含 three.js）"],
              ["Leaflet", "1.9.4", "BSD-2-Clause", "二维地图"],
              ["Leaflet.markercluster", "1.x", "MIT", "点位聚合"],
              ["MapLibre GL JS", "4.7.1", "BSD-3-Clause", "矢量与三维地图"],
          ],
          widths=[4.6, 2.4, 3.4, 5.4])
    body(doc, "以上组件均以未修改的发行版形式使用，许可文本随代码仓库保留；数据源在界面与报告中均保留署名。", indent=True, size=9.5)

    h2(doc, "附录 C  自评打分表")
    body(doc, "按创新产品赛道评分标准逐项自评，分数偏保守，并在“差距与改进”列写明扣分原因。")
    table(doc,
          ["评分维度", "分值", "自评", "依据", "差距与改进"],
          [
              ["技术创新度", "35", "27",
               "AI×6G 双向融合，四档推理调度与语义回传已实现；双分数可解释模型；证据链自校验",
               "缺专利与第三方技术查新；模型为自研轻量结构，未做大规模精度对标"],
              ["产品设计与实现质量", "15", "12",
               "六端一体，四条主链路闭环；单机部署，瓦片与证据均有容错",
               "缺自动化测试与压测报告；移动端弱网切换依赖浏览器能力"],
              ["落地可行性", "15", "11",
               "公开数据可复现，单机可跑；四场景与全链路均有实测记录",
               "尚未接入试点单位，无用户证明；缺外场网络验证"],
              ["应用前景与产业价值", "15", "12",
               "三类客户画像清晰，产业化三步路径可执行，传输成本可测算",
               "市场规模未做定量调研；商业模式仍为授权制设想"],
              ["答辩表现", "10", "8", "材料齐备，演示视频 3 分 58 秒，可现场复现全链路", "现场问答与时间控制仍需演练"],
              ["团队协作", "10", "7", "角色分工明确，接口与验收清单衔接，改动均回归主链路", "缺正式的项目管理与版本发布节奏"],
              ["合计", "100", "77", "—", "—"],
          ],
          widths=[2.9, 1.3, 1.3, 5.3, 5.0])

    h2(doc, "附录 D  演示视频")
    body(doc, "片长 3 分 58 秒，1920×1080，H.264 + AAC，59.9 MB，符合“MP4、3—5 分钟、不超过 300 MB”的提交要求。"
              "内容依次为：片头、遥感一张图、案件工作台、移动核查、空中办案、天枢 6G、多场景研判、片尾。"
              "视频不出现参赛单位名称、标识与指导教师信息。")
    body(doc, "文件名：天枢-6G空天地一体公共安全智能体-演示.mp4（随作品一并提交）。", indent=False, size=9.5)

    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(16)
    r = p.add_run("本报告完")
    cn(r, SONG, 10, False, GREY)
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER

    doc.save(OUT)
    print("saved", OUT, round(OUT.stat().st_size / 1024 / 1024, 2), "MB")


if __name__ == "__main__":
    main()