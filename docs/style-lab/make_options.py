"""把四张 /sixg 皮肤截图拼成 2×2 总览图，便于一眼对比。"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
CELL_W, CELL_H = 683, 384
PAD = 14
LABEL_H = 40
COLS, ROWS = 2, 2

ITEMS = [
    ("e", "E · OPS 监控台", "Grafana 77.8k★ + Netdata 81.4k★ · 石墨底 / 扁平 / 琥珀告警"),
    ("f", "F · HUD 座舱", "arwes 7.6k★ · 荧光绿 / 切角 / 扫描线"),
    ("g", "G · 指挥大屏", "DataV 9.7k★ + ECharts 67.7k★ · 深海军蓝 / 发光描边 / 金色重点"),
    ("h", "H · 霓虹矩阵", "three.js 118.1k★ + deck.gl 14.8k★ · 紫黑底 / 品红×青 / 透视网格"),
]


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    for name in (("msyhbd.ttc" if bold else "msyh.ttc"), "simhei.ttf", "segoeui.ttf"):
        path = Path("C:/Windows/Fonts") / name
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


title_font = font(19, True)
sub_font = font(12)

width = PAD + COLS * (CELL_W + PAD)
height = PAD + ROWS * (CELL_H + LABEL_H + PAD)
canvas = Image.new("RGB", (width, height), "#0a0d12")
draw = ImageDraw.Draw(canvas)

for idx, (key, title, sub) in enumerate(ITEMS):
    col, row = idx % COLS, idx // COLS
    x = PAD + col * (CELL_W + PAD)
    y = PAD + row * (CELL_H + LABEL_H + PAD)
    shot = Image.open(HERE / f"sixg-skin-{key}.png").convert("RGB").resize((CELL_W, CELL_H), Image.LANCZOS)
    draw.text((x + 2, y + 2), title, font=title_font, fill="#eaf2ff")
    draw.text((x + 2, y + 24), sub, font=sub_font, fill="#8ea2bb")
    canvas.paste(shot, (x, y + LABEL_H))
    draw.rectangle([x, y + LABEL_H, x + CELL_W - 1, y + LABEL_H + CELL_H - 1], outline="#243040")

out = HERE / "sixg-skin-options.png"
canvas.save(out, optimize=True)
print(f"wrote {out} {canvas.size}")