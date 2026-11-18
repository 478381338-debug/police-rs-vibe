from PIL import Image, ImageDraw, ImageFont

W, H = 660, 371          # 单格图像尺寸（1366×768 等比缩小）
PAD, GAP, BAR = 20, 14, 54

items = [
    ("现状 · 左右中三栏并列", "docs/style-lab/layout-l0-current.png", "对照基准：地球只是中栏第一块面板"),
    ("方案 A · 全屏地球 HUD", "docs/style-lab/layout-l1.png", "地球铺满整页，左右玻璃浮栏 + 底部影像/图斑坞"),
    ("方案 B · 驾驶舱", "docs/style-lab/layout-l2.png", "顶部场景命令带 + 中部三栏 + 底部仪表轨"),
    ("方案 C · Bento 矩阵", "docs/style-lab/layout-l3.png", "7 块编号卡片 12 栅格混排，大小不一"),
]

font_cn = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 19)
font_sub = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 14)
font_en = ImageFont.truetype("C:/Windows/Fonts/consola.ttf", 15)

cols, rows = 2, 2
Wt = PAD * 2 + cols * W + (cols - 1) * GAP
Ht = PAD * 2 + rows * (BAR + H) + (rows - 1) * GAP

canvas = Image.new("RGB", (Wt, Ht), (8, 12, 18))
draw = ImageDraw.Draw(canvas)

for i, (title, path, desc) in enumerate(items):
    c, r = i % cols, i // cols
    x = PAD + c * (W + GAP)
    y = PAD + r * (BAR + H + GAP)
    tag = "对照" if i == 0 else f"方案 {'ABC'[i-1]}"
    draw.rectangle([x, y, x + W, y + BAR - 4], fill=(13, 26, 38))
    draw.text((x + 12, y + 17), tag, font=font_en, fill=(90, 200, 235))
    draw.text((x + 74, y + 6), title, font=font_cn, fill=(226, 240, 250))
    draw.text((x + 74, y + 31), desc, font=font_sub, fill=(126, 158, 180))
    img = Image.open(path).convert("RGB").resize((W, H), Image.LANCZOS)
    canvas.paste(img, (x, y + BAR))
    draw.rectangle([x, y + BAR, x + W, y + BAR + H], outline=(30, 62, 84), width=1)

canvas.save("docs/style-lab/sixg-layout-options.png", quality=92)
print("saved", canvas.size)
