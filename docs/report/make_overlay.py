# -*- coding: utf-8 -*-
"""生成“区域双时相变化检测报告”叠加图（1920×1080）。

底图为演示数据 data/sixg_demo/after.png（Sentinel-2 L2A，1024×512），
检测框与指标取自 docs/style-lab/demo_payload.json 的 outage 场景，
与页面 /sixg 展示的是同一份数据。
"""
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent.parent
OUT = ROOT / "docs" / "report" / "img" / "detection-overlay.png"
BASE = ROOT / "data" / "sixg_demo" / "after.png"
PAYLOAD = ROOT / "docs" / "style-lab" / "demo_payload.json"

W, H = 1920, 1080
BG = (6, 18, 29)
INK = (232, 240, 248)
DIM = (150, 170, 190)
AMBER = (255, 190, 85)
CYAN = (56, 225, 255)
LINE = (38, 62, 84)

FONT = "C:/Windows/Fonts/msyh.ttc"
FONT_B = "C:/Windows/Fonts/msyhbd.ttc"


def f(size, bold=False):
    return ImageFont.truetype(FONT_B if bold else FONT, size)


def main():
    d = json.loads(PAYLOAD.read_text(encoding="utf-8"))["outage"]["detection"]
    src = Image.open(BASE).convert("RGB")
    img_w, img_h = 1480, 740
    canvas = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(canvas)

    # 顶部标题栏
    draw.text((40, 26), "天枢 · 区域双时相变化检测报告（叠加图）", font=f(38, True), fill=INK)
    draw.text((40, 76), "内蒙古大青山区域 · Sentinel-2 L2A · 10 m 分辨率 · WGS84 / UTM 49N",
              font=f(20), fill=DIM)
    draw.text((W - 40 - 520, 34), "模型 CD-Multi-Feature", font=f(22, True), fill=CYAN)
    draw.text((W - 40 - 520, 66), "双时相变化检测 + 语义分割 · 推理 412.6 ms", font=f(19), fill=DIM)
    draw.line([(40, 104), (W - 40, 104)], fill=LINE, width=1)

    # 主图
    ox, oy = 40, 120
    canvas.paste(src.resize((img_w, img_h), Image.LANCZOS), (ox, oy))
    sx, sy = img_w / src.width, img_h / src.height

    overlay = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    for p in d["patches"]:
        x, y, w, h = p["bbox"]
        x0, y0 = x * sx, y * sy
        x1, y1 = (x + w) * sx, (y + h) * sy
        color = AMBER if "采矿" in p["class"] else CYAN
        od.rectangle([x0, y0, x1, y1], fill=color + (46,), outline=color + (255,), width=3)
        label = f'{p["id"]}  {p["confidence"]:.2f} · {p["area_ha"]:.1f} ha'
        tw = od.textlength(label, font=f(19, True))
        ly = y0 - 28 if y0 - 28 > 2 else y1 + 4
        od.rectangle([x0, ly - 2, x0 + tw + 12, ly + 24], fill=(6, 18, 29, 220))
        od.text((x0 + 6, ly), label, font=f(19, True), fill=color + (255,))
    canvas.paste(Image.alpha_composite(canvas.crop((ox, oy, ox + img_w, oy + img_h)).convert("RGBA"),
                                       overlay).convert("RGB"), (ox, oy))
    draw.rectangle([ox, oy, ox + img_w, oy + img_h], outline=LINE, width=2)

    # 右侧指标卡
    px = 1552
    pw = W - 40 - px
    draw.text((px, 120), "检测摘要", font=f(22, True), fill=INK)
    cards = [
        ("候选图斑", f'{d["metrics"]["ai_patches"]} 处'),
        ("高置信（≥0.85）", f'{d["metrics"]["high_confidence"]} 处'),
        ("平均置信度", f'{d["metrics"]["mean_confidence"]:.2f}'),
        ("变化总面积", f'{d["metrics"]["total_area_ha"]:.1f} 公顷'),
        ("抑制误检", f'{d["metrics"]["suppressed"]} 处'),
    ]
    y = 160
    for k, v in cards:
        draw.rectangle([px, y, px + pw, y + 58], fill=(11, 26, 40), outline=LINE, width=1)
        draw.text((px + 14, y + 9), k, font=f(17), fill=DIM)
        draw.text((px + 14, y + 28), v, font=f(25, True), fill=CYAN)
        y += 66

    # 图斑列表
    y += 18
    draw.text((px, y), "图斑清单", font=f(20, True), fill=INK)
    y += 32
    for p in d["patches"]:
        color = AMBER if "采矿" in p["class"] else CYAN
        draw.rectangle([px, y, px + 10, y + 10], fill=color)
        draw.text((px + 20, y - 4), f'{p["id"]}  {p["class"]}', font=f(17, True), fill=INK)
        draw.text((px + 20, y + 18), f'置信 {p["confidence"]:.2f} · {p["area_ha"]:.1f} ha',
                  font=f(16), fill=DIM)
        y += 52

    # 图例
    ly = 892
    draw.rectangle([40, ly, 118, ly + 16], fill=AMBER)
    draw.text((128, ly - 3), "疑似采矿/取土", font=f(18), fill=INK)
    draw.rectangle([300, ly, 378, ly + 16], fill=CYAN)
    draw.text((388, ly - 3), "裸土/建设扰动", font=f(18), fill=INK)
    draw.text((540, ly - 3), "检测框内标注为：编号 置信度 · 变化面积", font=f(18), fill=DIM)

    # 页脚说明
    draw.line([(40, 936), (W - 40, 936)], fill=LINE, width=1)
    notes = [
        "前时相 2023-10-08，复拍 2025-09-27，均为 Sentinel-2 L2A（ESA/Copernicus，CC BY-SA 3.0 IGO）；云量 0.65% / 3.5%。",
        "检测口径：粗筛 24 个候选 → 语义分割与多特征复核 6 个，阈值 0.28；面积按 10 m 像元折算，置信度为模型输出。",
        "用途说明：AI 辅助研判结果，需经人工复核后方可作为线索；不构成行政或刑事认定。",
    ]
    ty = 952
    for n in notes:
        draw.text((40, ty), n, font=f(17), fill=DIM)
        ty += 28

    OUT.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(OUT, "PNG")
    print(f"saved {OUT} {canvas.size}")


if __name__ == "__main__":
    main()