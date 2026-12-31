# -*- coding: utf-8 -*-
"""Генерирует баннер репозитория assets/banner.png (1280×520).

Запуск:  python tools/make_banner.py
Нужен Pillow и шрифты Segoe UI (Windows). На других ОС можно указать свои шрифты
через переменные окружения BANNER_FONT / BANNER_FONT_BOLD / BANNER_FONT_MONO.
"""
from __future__ import annotations

import math
import os
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "assets")
W, H = 1280, 520
S = 2  # суперсэмплинг для гладкого текста и скруглений


def first_existing(paths: list[str], default: str) -> str:
    env = os.environ.get(default)
    if env and os.path.isfile(env):
        return env
    for p in paths:
        if os.path.isfile(p):
            return p
    return paths[0]


FONT_DIR = r"C:\Windows\Fonts"
F_BOLD = first_existing([
    os.path.join(FONT_DIR, "segoeuib.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
], "BANNER_FONT_BOLD")
F_SEMI = first_existing([
    os.path.join(FONT_DIR, "seguisb.ttf"),
    os.path.join(FONT_DIR, "segoeuib.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
], "BANNER_FONT")
F_REG = first_existing([
    os.path.join(FONT_DIR, "segoeui.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
], "BANNER_FONT")
F_MONO = first_existing([
    os.path.join(FONT_DIR, "consolab.ttf"),
    os.path.join(FONT_DIR, "consola.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
], "BANNER_FONT_MONO")


def px(v: float) -> int:
    return int(round(v * S))


def font(path: str, size: float) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, max(6, px(size)))


def make_background() -> Image.Image:
    """Тёмно-синий градиент с мягкими синими/фиолетовыми засветками (1280×520)."""
    c1 = (6, 10, 25)
    c2 = (15, 23, 58)
    glows = [
        (1080.0, 70.0, 420.0, (86, 54, 240), 0.42),   # фиолетовая справа сверху
        (160.0, 470.0, 380.0, (32, 104, 255), 0.30),  # синяя слева снизу
        (640.0, 560.0, 420.0, (38, 70, 200), 0.16),
    ]
    data = []
    for y in range(H):
        for x in range(W):
            t = 0.60 * (x / W) + 0.40 * (y / H)
            r = c1[0] + (c2[0] - c1[0]) * t
            g = c1[1] + (c2[1] - c1[1]) * t
            b = c1[2] + (c2[2] - c1[2]) * t
            for cx, cy, sigma, col, strength in glows:
                d2 = (x - cx) ** 2 + (y - cy) ** 2
                if d2 < (sigma * 2.2) ** 2:
                    a = strength * math.exp(-d2 / (2.0 * sigma * sigma))
                    r += (col[0] - r) * a
                    g += (col[1] - g) * a
                    b += (col[2] - b) * a
            data.append((int(max(0, min(255, r))), int(max(0, min(255, g))), int(max(0, min(255, b)))))
    img = Image.new("RGB", (W, H))
    img.frombytes(bytes(v for p in data for v in p))
    return img


def rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return m


def paste_icon(canvas: Image.Image, x: float, y: float, size: float, radius: float) -> None:
    icon_path = os.path.join(ASSETS, "app.png")
    icon = Image.open(icon_path).convert("RGBA").resize((px(size), px(size)), Image.LANCZOS)
    # мягкое свечение под иконкой
    glow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.rounded_rectangle((px(x - 10), px(y - 6), px(x + size + 10), px(y + size + 14)),
                         radius=px(radius + 12), fill=(91, 124, 250, 150))
    glow = glow.filter(ImageFilter.GaussianBlur(px(22)))
    canvas.alpha_composite(glow)
    mask = rounded_mask(icon.size, px(radius))
    canvas.paste(icon, (px(x), px(y)), mask)


def text_w(draw: ImageDraw.ImageDraw, text: str, fnt: ImageFont.FreeTypeFont) -> int:
    box = draw.textbbox((0, 0), text, font=fnt)
    return box[2] - box[0]


def pill(draw: ImageDraw.ImageDraw, x: float, y: float, text: str, fnt, fg, fill, outline=None,
         pad_x: float = 16, h: float = 38) -> float:
    w = text_w(draw, text, fnt) / S
    draw.rounded_rectangle((px(x), px(y), px(x + w + pad_x * 2), px(y + h)), radius=px(h / 2),
                           fill=fill, outline=outline, width=px(1.4) if outline else 0)
    bbox = draw.textbbox((0, 0), text, font=fnt)
    th = bbox[3] - bbox[1]
    draw.text((px(x + pad_x), px(y + h / 2) - th / 2 - bbox[1]), text, font=fnt, fill=fg)
    return x + w + pad_x * 2


def build() -> str:
    base = make_background().resize((W * S, H * S), Image.BICUBIC).convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)

    # тонкая сетка
    for gx in range(0, W + 1, 40):
        d.line((px(gx), 0, px(gx), px(H)), fill=(255, 255, 255, 9), width=1)
    for gy in range(0, H + 1, 40):
        d.line((0, px(gy), px(W), px(gy)), fill=(255, 255, 255, 9), width=1)

    # иконка
    paste_icon(overlay, 66, 98, 170, 40)

    # верхняя подпись
    f_eyebrow = font(F_SEMI, 17)
    f_title = font(F_BOLD, 84)
    f_sub = font(F_SEMI, 29)
    f_pill = font(F_SEMI, 17)
    f_small = font(F_REG, 16.5)
    f_card_label = font(F_SEMI, 13.5)
    f_card_ip_old = font(F_MONO, 27)
    f_card_ip_new = font(F_BOLD, 42)
    f_card_ok = font(F_SEMI, 17)
    f_card_stat = font(F_SEMI, 15.5)

    x0 = 272
    d.text((px(x0), px(84)), "WINDOWS  ·  LINUX  ·  ANDROID", font=f_eyebrow, fill=(125, 211, 252, 255))
    d.text((px(x0 - 3), px(106)), "IP Changer", font=f_title, fill=(255, 255, 255, 255))
    d.text((px(x0), px(212)), "Смена публичного IP в один клик", font=f_sub, fill=(215, 226, 255, 255))

    # чипсы
    cy1, cy2 = 272, 320
    cx = x0
    cx = pill(d, cx, cy1, "Keenetic / OpenWrt", f_pill, (255, 226, 160, 255),
              (255, 194, 75, 30), (255, 194, 75, 120)) + 10
    cx = pill(d, cx, cy1, "sing-box TUN", f_pill, (191, 219, 254, 255),
              (91, 124, 250, 40), (91, 124, 250, 130)) + 10
    cx = pill(d, cx, cy1, "VLESS · XHTTP", f_pill, (196, 181, 253, 255),
              (124, 92, 255, 45), (124, 92, 255, 140)) + 10
    cx = x0
    cx = pill(d, cx, cy2, "Автопоиск роутера", f_pill, (167, 243, 208, 255),
              (52, 211, 153, 28), (52, 211, 153, 110)) + 10
    cx = pill(d, cx, cy2, "Без повторных проверок", f_pill, (203, 213, 225, 255),
              (148, 163, 184, 26), (148, 163, 184, 90)) + 10

    # предупреждение внизу слева
    d.text((px(x0), px(392)), "Только для сброса лимита DeepSeek V4.1 Flash 1214 Free",
           font=f_small, fill=(147, 164, 212, 255))
    d.text((px(x0), px(418)), "Бесплатные серверы — никуда не входите",
           font=f_small, fill=(252, 165, 165, 240))

    # ---- карточка справа ----
    cx1, cy1c, cx2, cy2c = 838, 84, 1218, 408
    # тень
    shadow = Image.new("RGBA", overlay.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (px(cx1 + 4), px(cy1c + 16), px(cx2 + 4), px(cy2c + 16)), radius=px(28), fill=(0, 0, 0, 150))
    overlay.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(px(18))))
    d.rounded_rectangle((px(cx1), px(cy1c), px(cx2), px(cy2c)), radius=px(28),
                        fill=(15, 23, 55, 244), outline=(64, 82, 150, 210), width=px(1.5))
    # верхняя строка карточки
    d.ellipse((px(cx1 + 24), px(cy1c + 27), px(cx1 + 38), px(cy1c + 41)), fill=(52, 211, 153, 255))
    d.text((px(cx1 + 48), px(cy1c + 22)), "IP изменён", font=f_card_ok, fill=(134, 239, 172, 255))
    ver = "v3.1.0"
    vw = text_w(d, ver, f_card_label) / S
    d.text((px(cx2 - 24 - vw), px(cy1c + 25)), ver, font=f_card_label, fill=(125, 140, 190, 255))
    d.line((px(cx1 + 22), px(cy1c + 58), px(cx2 - 22), px(cy1c + 58)), fill=(255, 255, 255, 24), width=px(1))

    # было
    d.text((px(cx1 + 26), px(cy1c + 76)), "БЫЛО", font=f_card_label, fill=(125, 140, 190, 255))
    d.text((px(cx1 + 26), px(cy1c + 96)), "198.51.100.24", font=f_card_ip_old, fill=(165, 180, 252, 230))
    # стрелка
    d.text((px(cx1 + 26), px(cy1c + 132)), "↓", font=font(F_BOLD, 25), fill=(255, 194, 75, 255))
    # стало
    d.text((px(cx1 + 62), px(cy1c + 128)), "СТАЛО", font=f_card_label, fill=(125, 140, 190, 255))
    d.text((px(cx1 + 24), px(cy1c + 164)), "203.0.113.7", font=f_card_ip_new, fill=(255, 255, 255, 255))
    # галочка в круге
    chk_cx, chk_cy = cx2 - 48, cy1c + 190
    d.ellipse((px(chk_cx - 19), px(chk_cy - 19), px(chk_cx + 19), px(chk_cy + 19)),
              fill=(52, 211, 153, 36), outline=(52, 211, 153, 190), width=px(1.6))
    d.line((px(chk_cx - 8), px(chk_cy + 1), px(chk_cx - 2), px(chk_cy + 7), px(chk_cx + 9), px(chk_cy - 6)),
           fill=(134, 239, 172, 255), width=px(3.2), joint="curve")

    d.line((px(cx1 + 22), px(cy1c + 238), px(cx2 - 22), px(cy1c + 238)), fill=(255, 255, 255, 24), width=px(1))
    # нижние мини-статы
    d.text((px(cx1 + 26), px(cy1c + 252)), "ПОДКЛЮЧЕНИЕ", font=f_card_label, fill=(125, 140, 190, 255))
    d.text((px(cx1 + 26), px(cy1c + 272)), "sing-box TUN", font=f_card_stat, fill=(226, 232, 255, 255))
    d.text((px(cx1 + 200), px(cy1c + 252)), "ПРОТОКОЛ", font=f_card_label, fill=(125, 140, 190, 255))
    d.text((px(cx1 + 200), px(cy1c + 272)), "VLESS · XHTTP", font=f_card_stat, fill=(226, 232, 255, 255))

    # нижняя подпись под карточкой
    cap = "Роутер или VPN · новый IP подтверждён"
    cw = text_w(d, cap, f_card_label) / S
    d.text((px((cx1 + cx2) / 2 - cw / 2), px(cy2c + 16)), cap, font=f_card_label, fill=(125, 140, 190, 230))

    out = Image.alpha_composite(base, overlay).convert("RGB").resize((W, H), Image.LANCZOS)
    os.makedirs(ASSETS, exist_ok=True)
    path = os.path.join(ASSETS, "banner.png")
    out.save(path, "PNG", optimize=True)
    return path


if __name__ == "__main__":
    p = build()
    print("saved", p, os.path.getsize(p))
