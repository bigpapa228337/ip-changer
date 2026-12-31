# -*- coding: utf-8 -*-
"""Генерация иконки приложения IPChanger (assets/app.ico + preview.png)."""
from __future__ import annotations

import math
import os
from PIL import Image, ImageDraw, ImageFilter, ImageFont

SIZE = 1024
BASE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(BASE, "assets")
os.makedirs(ASSETS, exist_ok=True)


def lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def make_gradient():
    c1 = (37, 99, 235)    # #2563EB
    c2 = (79, 70, 229)    # #4F46E5
    c3 = (124, 58, 237)   # #7C3AED
    img = Image.new("RGB", (SIZE, SIZE))
    px = img.load()
    for y in range(SIZE):
        for x in range(SIZE):
            t = (x + y) / (2.0 * (SIZE - 1))
            if t < 0.5:
                col = lerp(c1, c2, t * 2)
            else:
                col = lerp(c2, c3, (t - 0.5) * 2)
            px[x, y] = col
    return img


def rounded_mask(radius):
    mask = Image.new("L", (SIZE, SIZE), 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle((0, 0, SIZE - 1, SIZE - 1), radius=radius, fill=255)
    return mask


def arrow_points(y_center, thickness, direction):
    """Стрелка-обменник. direction=+1 — вправо, -1 — влево."""
    half = thickness // 2
    head_w = 180
    head_h = 150
    if direction > 0:
        x_tail = 205
        x_neck = 640
        x_tip = 835
        pts = [
            (x_tail, y_center - half),
            (x_neck, y_center - half),
            (x_neck, y_center - head_h),
            (x_tip, y_center),
            (x_neck, y_center + head_h),
            (x_neck, y_center + half),
            (x_tail, y_center + half),
        ]
    else:
        x_tail = 819
        x_neck = 384
        x_tip = 189
        pts = [
            (x_tail, y_center - half),
            (x_neck, y_center - half),
            (x_neck, y_center - head_h),
            (x_tip, y_center),
            (x_neck, y_center + head_h),
            (x_neck, y_center + half),
            (x_tail, y_center + half),
        ]
    return pts


def draw_rounded_polygon(img, pts, fill):
    """Рисует полигон со слегка скруглёнными углами (через маску + фильтр)."""
    mask = Image.new("L", (SIZE, SIZE), 0)
    md = ImageDraw.Draw(mask)
    md.polygon(pts, fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(10))
    mask = mask.point(lambda v: 255 if v > 128 else int(v * 2) if v > 40 else 0)
    layer = Image.new("RGBA", (SIZE, SIZE), fill + (0,))
    layer.putalpha(mask)
    img.alpha_composite(layer)


def main():
    grad = make_gradient().convert("RGBA")

    # Мягкий блик в верхней части
    highlight = Image.new("RGBA", (SIZE, SIZE), (255, 255, 255, 0))
    hd = ImageDraw.Draw(highlight)
    hd.ellipse((-250, -520, SIZE + 250, 430), fill=(255, 255, 255, 34))
    highlight = highlight.filter(ImageFilter.GaussianBlur(60))
    grad.alpha_composite(highlight)

    draw = ImageDraw.Draw(grad)

    # Верхняя стрелка — белая, вправо
    draw_rounded_polygon(grad, arrow_points(372, 104, +1), (255, 255, 255))
    # Нижняя стрелка — янтарная, влево
    draw_rounded_polygon(grad, arrow_points(652, 104, -1), (251, 191, 36))

    # Надпись IP в центре
    draw = ImageDraw.Draw(grad)
    font = None
    for name in ("segoeuib.ttf", "arialbd.ttf", "bahnschrift.ttf"):
        p = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", name)
        if os.path.exists(p):
            try:
                font = ImageFont.truetype(p, 150)
                break
            except Exception:
                pass
    if font is not None:
        txt = "IP"
        bbox = draw.textbbox((0, 0), txt, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        # тень
        draw.text(((SIZE - tw) / 2 - bbox[0] + 4, (SIZE - th) / 2 - bbox[1] + 6), txt,
                  font=font, fill=(20, 20, 70, 110))
        draw.text(((SIZE - tw) / 2 - bbox[0], (SIZE - th) / 2 - bbox[1]), txt,
                  font=font, fill=(255, 255, 255, 255))

    # Обрезаем по скруглённому квадрату
    mask = rounded_mask(220)
    grad.putalpha(mask)

    # Тонкая внутренняя обводка для объёма
    border = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    bd = ImageDraw.Draw(border)
    bd.rounded_rectangle((14, 14, SIZE - 15, SIZE - 15), radius=208, outline=(255, 255, 255, 42), width=10)
    grad.alpha_composite(border)

    preview = grad.resize((512, 512), Image.LANCZOS)
    preview.save(os.path.join(ASSETS, "preview.png"))

    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
    grad.resize((256, 256), Image.LANCZOS).save(
        os.path.join(ASSETS, "app.ico"),
        format="ICO",
        sizes=sizes,
    )
    print("Saved:", os.path.join(ASSETS, "app.ico"), os.path.join(ASSETS, "preview.png"))


if __name__ == "__main__":
    main()
