# -*- coding: utf-8 -*-
"""
Графический интерфейс IP Changer: настоящее окно (Tkinter) + значок в трее
(pystray) + глобальные горячие клавиши.

Потокобезопасность: backend и pystray работают в своих потоках и кладут
события в очередь self.q; главный поток Tk разбирает её в _poll().
"""
from __future__ import annotations

import math
import os
import queue
import random
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import messagebox, ttk

import common
import router_setup
import updater
from common import (
    APP_NAME,
    APP_TITLE,
    APP_VERSION,
    HotkeyListener,
    log,
    parse_hotkey,
    play_sound,
    resource_path,
)

# ---------------------------------------------------------------------------
# Палитра: тёмная новогодняя тема (ночь, гирлянда, снег, золото)
# ---------------------------------------------------------------------------
BG = "#070B1C"
BG_MID = "#0B1230"
BG_LOW = "#080D22"
CARD = "#121A38"
CARD_BORDER = "#28325F"
CARD_HI = "#1A2450"
TEXT = "#F1F5FF"
TEXT_SOFT = "#C7D2F0"
MUTED = "#8B9BC9"
ACCENT = "#6D4AE0"
ACCENT_HOVER = "#8260FF"
ACCENT_DISABLED = "#2A3160"
GOLD = "#FFD166"
GOLD_SOFT = "#FFE6A7"
GREEN = "#34D399"
GREEN_DARK = "#86EFC9"
GREEN_BG = "#0F3B2E"
CYAN = "#67E8F9"
FONT = "Segoe UI" if common.IS_WINDOWS else "DejaVu Sans"
MONO = "Consolas" if common.IS_WINDOWS else "DejaVu Sans Mono"

STATUS_STYLES = {
    "work": {"bg": "#171F4A", "border": "#4B5BD6", "accent": "#7C6CFF", "title": "#DDE4FF",
             "detail": "#B9C4EE", "glyph": "…"},
    "ok": {"bg": "#0E3328", "border": "#1F8F6A", "accent": "#22C55E", "title": "#A7F3D0",
           "detail": "#B7E4D2", "glyph": "✓"},
    "warn": {"bg": "#33280F", "border": "#9A7420", "accent": "#F59E0B", "title": "#FDE68A",
             "detail": "#EAD7A2", "glyph": "!"},
    "error": {"bg": "#3A1620", "border": "#B03A4E", "accent": "#F87171", "title": "#FECACA",
              "detail": "#F3C4CB", "glyph": "!"},
    "idle": {"bg": "#141C3E", "border": "#2B3768", "accent": "#8B9BC9", "title": "#E6ECFF",
             "detail": "#A9B7E0", "glyph": "i"},
}

LOG_COLORS = {
    "ts": "#6F80B3",
    "info": "#D6E4FF",
    "ok": "#6EE7B7",
    "warn": "#FCD34D",
    "err": "#FCA5A5",
}

# Огни гирлянды
GARLAND_COLORS = ("#FFD166", "#FF6B6B", "#5EEAD4", "#A78BFA", "#F472B6", "#86EFAC")
LOG_BG = "#060A18"


def _hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _mix(c1: str, c2: str, t: float) -> str:
    a = _hex_to_rgb(c1)
    b = _hex_to_rgb(c2)
    return "#%02x%02x%02x" % tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def _clip(text: object, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class App:
    """Окно приложения. Всё рисование — на одном Canvas фиксированной логической сетки 600×872."""

    def __init__(self, root: tk.Tk, cfg: dict, backend):
        self.root = root
        self.cfg = cfg
        self.backend = backend
        try:
            dpi = float(root.winfo_fpixels("1i"))
        except Exception:
            dpi = 96.0
        self._k = max(1.0, min(3.0, dpi / 96.0))
        self.W = self.P(600)
        self.H = self.P(872)
        self.q: "queue.Queue[tuple[str, dict]]" = queue.Queue()
        self.icon = None
        self._tray_thread: threading.Thread | None = None
        self._hotkeys: list[HotkeyListener] = []
        self._hover: str | None = None
        self._hit: list[tuple[int, int, int, int, str]] = []
        self._redraw_pending = False
        self._quitting = False
        self._destroyed = False

        # ---- новогодняя анимация (снег, звёзды, гирлянда, пульс статуса) ----
        self._anim_t = 0.0
        self._anim_last = time.monotonic()
        self._anim_ids: dict = {}
        self._primary_rect: tuple[int, int, int, int] | None = None
        rng = random.Random(2027)
        self._snow: list[dict] = []
        for i in range(30):
            flake = i < 14
            self._snow.append({
                "flake": flake,
                "x": rng.uniform(4, 596),
                "y": rng.uniform(0, 872),
                "r": rng.uniform(2.4, 5.0) if flake else rng.uniform(0.9, 2.0),
                "vy": rng.uniform(16, 40) if flake else rng.uniform(9, 24),
                "amp": rng.uniform(5, 22),
                "ph": rng.uniform(0, 6.283),
                "sp": rng.uniform(0.45, 1.25),
                "spin": rng.uniform(-0.9, 0.9),
                "stip": rng.choice(("gray50", "gray25", "gray50")),
                "col": rng.choice(("#FFFFFF", "#D7E4FF", "#BFD3FF", "#EAF2FF")),
            })
        self._stars: list[dict] = []
        star_cols = ("#FFE6A7", "#BFDBFE", "#FDE68A", "#C4B5FD", "#A5F3FC")
        for _ in range(13):
            self._stars.append({
                "x": rng.uniform(10, 590), "y": rng.uniform(8, 862),
                "r": rng.uniform(2.2, 4.6), "ph": rng.uniform(0, 6.283),
                "sp": rng.uniform(0.7, 2.0), "col": rng.choice(star_cols),
            })
        self._garland: list[dict] = []
        for i in range(18):
            self._garland.append({
                "ph": rng.uniform(0, 6.283), "sp": rng.uniform(1.6, 2.8),
                "col": GARLAND_COLORS[i % len(GARLAND_COLORS)],
            })
        self._hidden_tip_shown = False
        self._tray_title = ""
        self._tray_title_at = 0.0
        self._tray_title_pending = False
        # ---- окна настроек и обновлений ----
        self._settings_win: tk.Toplevel | None = None
        self._settings_vars: dict = {}
        self._settings_widgets: dict = {}
        self._settings_check_label = None
        self._settings_busy = False
        self._router_autoconfig_running = False
        self._router_autoconfig_tried = False
        self._update_dialog: tk.Toplevel | None = None
        self._update_dialog_widgets: dict = {}
        self._update_checking = False
        self._update_installing = False
        self._update_info: dict | None = None
        # Автосброс лимита OpenCode (limit_autopilot.AutopilotController)
        self._autopilot = None
        self._icon_photo = None
        self.state = dict(backend.snapshot())
        self.state.setdefault("server_label", "")
        self.hotkey_text = str(cfg.get("hotkey") or "").strip() or "не задана"
        self.hotkey_router_text = str(cfg.get("hotkey_router") or "").strip() or "не задана"
        for spec, attr in ((cfg.get("hotkey"), "hotkey_text"), (cfg.get("hotkey_router"), "hotkey_router_text")):
            try:
                _m, _v, pretty = parse_hotkey(spec)
                setattr(self, attr, pretty)
            except Exception:
                pass

        # ---- окно ----
        root.title(f"{APP_TITLE} — смена публичного IP")
        root.configure(bg=BG)
        root.resizable(False, False)
        ico = resource_path("assets/app.ico")
        if not os.path.isfile(ico):
            ico = os.path.join(common.app_dir(), "assets", "app.ico")
        self._ico = ico
        if common.IS_WINDOWS:
            try:
                root.iconbitmap(default=ico)
            except Exception:
                log.debug("iconbitmap failed", exc_info=True)
        else:
            # На Linux iconbitmap (.ico) не работает — ставим PNG-иконку через Pillow
            try:
                from PIL import Image, ImageTk
                img = Image.open(ico)
                try:
                    big = max(img.ico.sizes())
                    img.size = big
                except Exception:
                    pass
                img = img.convert("RGBA").resize((96, 96), Image.LANCZOS)
                self._icon_photo = ImageTk.PhotoImage(img)
                root.iconphoto(True, self._icon_photo)
            except Exception:
                log.debug("iconphoto failed", exc_info=True)
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.bind("<Escape>", lambda e: self._on_close())
        root.update_idletasks()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        x = max(0, (sw - self.W) // 2 - self.P(24))
        y = max(0, (sh - self.H) // 2 - self.P(24))
        root.geometry(f"{self.W}x{self.H}+{x}+{y}")

        # ---- шрифты ----
        self._mf = tkfont.Font(family=FONT, size=-self.P(10), weight="bold")

        # ---- иконка в шапке ----
        self._header_img = None
        try:
            from PIL import Image, ImageTk
            img = Image.open(ico)
            # В .ico несколько размеров — берём самый крупный кадр и уменьшаем сглаженно
            try:
                big = max(img.ico.sizes())
                img.size = big
            except Exception:
                pass
            img = img.convert("RGBA")
            side = max(16, self.P(44))
            img = img.resize((side, side), Image.LANCZOS)
            self._header_img = ImageTk.PhotoImage(img)
        except Exception:
            log.debug("header icon failed", exc_info=True)

        # ---- холст ----
        self.canvas = tk.Canvas(root, width=self.W, height=self.H, bg=BG, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Button-1>", self._on_click)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Leave>", self._on_leave)

        # ---- журнал (живёт внутри тёмной панели на холсте) ----
        self.log_text = tk.Text(
            self.canvas, bg=LOG_BG, fg=LOG_COLORS["info"], bd=0, highlightthickness=0,
            font=(MONO, -self.P(11)), wrap="word", state="disabled", cursor="arrow",
            padx=0, pady=0, spacing1=0, spacing3=1, insertwidth=0, selectbackground="#2A3A78",
            selectforeground="#F8FAFC",
        )
        for tag, color in LOG_COLORS.items():
            self.log_text.tag_configure(tag, foreground=color)
        self.canvas.bind("<MouseWheel>", self._on_mousewheel)

        self._append_log("info", f"IP Changer {APP_VERSION} запущен")

    # ------------------------------------------------------------------
    # Масштабирование и шрифты
    # ------------------------------------------------------------------
    def P(self, v: float) -> int:
        return int(round(v * self._k))

    def F(self, px: float, bold: bool = False, family: str = FONT) -> tuple:
        return (family, -max(7, self.P(px)), "bold" if bold else "normal")

    # ------------------------------------------------------------------
    # Примитивы рисования
    # ------------------------------------------------------------------
    @staticmethod
    def _rr(c: tk.Canvas, x1: float, y1: float, x2: float, y2: float, r: float, fill: str):
        r = max(0.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
        pts = [
            x1 + r, y1, x1 + r, y1,
            x2 - r, y1, x2 - r, y1,
            x2, y1, x2, y1 + r,
            x2, y1 + r, x2, y2 - r,
            x2, y2 - r, x2, y2,
            x2 - r, y2, x2 - r, y2,
            x1 + r, y2, x1 + r, y2,
            x1, y2, x1, y2 - r,
            x1, y2 - r, x1, y1 + r,
            x1, y1 + r, x1, y1,
        ]
        c.create_polygon(pts, smooth=True, splinesteps=24, fill=fill, outline=fill, width=1)

    def _card(self, c: tk.Canvas, x1: float, y1: float, x2: float, y2: float, r: float,
              fill: str, border: str | None = None, highlight: bool = False):
        if border:
            self._rr(c, x1, y1, x2, y2, r, border)
            b = max(1, self.P(1))
            self._rr(c, x1 + b, y1 + b, x2 - b, y2 - b, max(0.0, r - b), fill)
            if highlight:
                # тонкий блик по верхней кромке — «стеклянный» вид
                hy = y1 + b + max(1, self.P(1))
                c.create_line(x1 + r, hy, x2 - r, hy, fill="#4A5A9C", width=max(1, self.P(1)),
                              stipple="gray50")
        else:
            self._rr(c, x1, y1, x2, y2, r, fill)

    def _button(self, key: str, x1: int, y1: int, x2: int, y2: int, text: str,
                enabled: bool, style: str, font: tuple, radius: float):
        c = self.canvas
        P = self.P
        hovered = bool(enabled and self._hover == key)
        if style == "primary":
            if enabled:
                bg = ACCENT_HOVER if hovered else ACCENT
                border = GOLD
                fg = "#FFFFFF"
            else:
                bg, border, fg = ACCENT_DISABLED, "#3A4578", "#7C89B8"
            self._card(c, x1, y1, x2, y2, radius, bg, border)
            if enabled:
                # глянцевый блик сверху и «ледяная» кромка снизу
                self._rr(c, x1 + P(3), y1 + P(3), x2 - P(3), y1 + (y2 - y1) * 0.52,
                         max(0.0, radius - P(3)), _mix(bg, "#FFFFFF", 0.16))
                c.create_line(x1 + radius, y2 - P(2), x2 - radius, y2 - P(2),
                              fill=GOLD_SOFT, width=max(1, P(1)), stipple="gray50")
            c.create_text((x1 + x2) / 2.0, (y1 + y2) / 2.0 - P(1), text=text, font=font, fill=fg)
            if enabled:
                self._primary_rect = (x1, y1, x2, y2)
        else:
            if enabled:
                bg = "#243066" if hovered else CARD_HI
                border = GOLD if hovered else "#3E4F92"
                fg = GOLD_SOFT if hovered else "#D7E0FF"
            else:
                bg, border, fg = "#111834", "#232D58", "#5F6E9E"
            self._card(c, x1, y1, x2, y2, radius, bg, border)
            c.create_text((x1 + x2) / 2.0, (y1 + y2) / 2.0 - P(1), text=text, font=font, fill=fg)
        if enabled:
            self._hit.append((x1, y1, x2, y2, key))

    # ------------------------------------------------------------------
    # Перерисовка
    # ------------------------------------------------------------------
    def _schedule_redraw(self) -> None:
        if self._redraw_pending or self._destroyed:
            return
        self._redraw_pending = True
        try:
            self.root.after(16, self._do_redraw)
        except tk.TclError:
            pass

    def _do_redraw(self) -> None:
        if self._destroyed:
            return
        self._redraw_pending = False
        self._draw()

    def _vgrad(self, c: tk.Canvas, x1: float, y1: float, x2: float, y2: float,
               top: str, bottom: str, strips: int = 36) -> None:
        for i in range(strips):
            t = i / max(1, strips - 1)
            ys = y1 + (y2 - y1) * i / strips
            ye = y1 + (y2 - y1) * (i + 1) / strips
            c.create_rectangle(x1, ys, x2, ye, fill=_mix(top, bottom, t), outline="")

    def _draw(self) -> None:
        c = self.canvas
        try:
            c.delete("all")
        except tk.TclError:
            return
        self._hit.clear()
        self._anim_ids = {}
        self._primary_rect = None
        st = self.state
        P = self.P
        W = self.W
        H = self.H
        busy = bool(st.get("busy"))
        action = st.get("busy_action")
        connected = bool(st.get("pc_connected"))
        ip = st.get("public_ip")

        # ================= ФОН (ночное небо) =================
        self._vgrad(c, 0, 0, W, H * 0.52, "#070B1C", BG_MID, 26)
        self._vgrad(c, 0, H * 0.52, W, H, BG_MID, BG_LOW, 26)

        # ================= ШАПКА =================
        header_h = P(108)
        strips = 64
        for i in range(strips):
            t = i / (strips - 1)
            xs = int(round(i * W / strips))
            xe = int(round((i + 1) * W / strips))
            if t < 0.55:
                col = _mix("#0A1030", "#1A1E52", t / 0.55)
            else:
                col = _mix("#1A1E52", "#2B1A5E", (t - 0.55) / 0.45)
            c.create_rectangle(xs, 0, xe, header_h, fill=col, outline="")
        # северное сияние (приглушённые «полупрозрачные» пятна, чтобы не спорить
        # с ёлкой, луной и гирляндой)
        c.create_oval(W - P(340), -P(74), W - P(30), P(72), fill="#123B5E", outline="", stipple="gray25")
        c.create_oval(W - P(190), -P(44), W + P(70), P(98), fill="#33246E", outline="", stipple="gray50")
        c.create_oval(-P(80), -P(56), P(160), P(64), fill="#232B6E", outline="", stipple="gray25")

        # луна с ореолом
        mx, my, mr = W - P(46), P(38), P(14)
        c.create_oval(mx - P(27), my - P(27), mx + P(27), my + P(27), outline=GOLD, width=max(1, P(1)),
                      stipple="gray50")
        c.create_oval(mx - mr - P(5), my - mr - P(5), mx + mr + P(5), my + mr + P(5), fill=GOLD_SOFT,
                      outline="", stipple="gray25")
        c.create_oval(mx - mr, my - mr, mx + mr, my + mr, fill="#FFE9B0", outline="")
        c.create_oval(mx - P(6), my - P(6), mx - P(1), my - P(1), fill="#F3CF7E", outline="")
        c.create_oval(mx + P(2), my + P(2), mx + P(6), my + P(6), fill="#F3CF7E", outline="")
        c.create_oval(mx - P(2), my + P(6), mx + P(1), my + P(9), fill="#F3CF7E", outline="")

        # маленькая ёлочка с игрушками
        tx, ty = W - P(116), P(16)
        c.create_rectangle(tx - P(3), ty + P(42), tx + P(3), ty + P(49), fill="#7C4A1E", outline="")
        c.create_polygon(tx, ty, tx - P(11), ty + P(18), tx + P(11), ty + P(18),
                         fill="#0F5132", outline="#34D399", width=max(1, P(1)))
        c.create_polygon(tx, ty + P(8), tx - P(15), ty + P(30), tx + P(15), ty + P(30),
                         fill="#116149", outline="#34D399", width=max(1, P(1)))
        c.create_polygon(tx, ty + P(19), tx - P(19), ty + P(43), tx + P(19), ty + P(43),
                         fill="#0F5132", outline="#34D399", width=max(1, P(1)))
        self._star4(c, tx, ty - P(2), P(5), GOLD)
        for ox, oy, ocol in ((-6, 15, "#FF6B6B"), (6, 16, "#FFD166"), (-8, 27, "#5EEAD4"),
                             (7, 28, "#F472B6"), (0, 37, "#FFD166"), (-11, 38, "#A78BFA"),
                             (11, 39, "#86EFAC")):
            c.create_oval(tx + P(ox) - P(2), ty + P(oy) - P(2), tx + P(ox) + P(2), ty + P(oy) + P(2),
                          fill=ocol, outline="")
        # поздравительная надпись
        c.create_text(tx - P(30), ty + P(28), text="С Новым\nгодом!", anchor="e", justify="right",
                      fill=GOLD_SOFT, font=self.F(9.5, True))

        if self._header_img is not None:
            c.create_image(P(22), P(13), image=self._header_img, anchor="nw")
            tx0 = P(22) + P(44) + P(12)
        else:
            tx0 = P(26)
        c.create_text(tx0 + P(1), P(37), text=APP_TITLE, anchor="w", fill="#3A2F8A", font=self.F(24, True))
        c.create_text(tx0, P(36), text=APP_TITLE, anchor="w", fill="#FFFFFF", font=self.F(24, True))
        c.create_text(tx0 + P(1), P(63), text="Смена публичного IP в один клик  ·  Новый год", anchor="w",
                      fill="#C9D4FF", font=self.F(11.5))
        c.create_text(W - P(22), P(74), text=f"v{APP_VERSION}", anchor="e", fill="#B9C4EE", font=self.F(9.8))

        # ================= КАРТОЧКА IP =================
        x1, y1, x2, y2 = P(24), P(82), P(576), P(236)
        self._card(c, x1, y1, x2, y2, P(18), CARD, CARD_BORDER, highlight=True)
        self._flake(c, x1 + P(29), P(105), P(5), CYAN, max(1, P(1)))
        c.create_text(x1 + P(42), P(105), text="ТЕКУЩИЙ ПУБЛИЧНЫЙ IP", anchor="w", fill=MUTED,
                      font=self.F(10, True))

        # пилюля состояния ПК-VPN (справа сверху)
        if connected:
            if st.get("auto_transport"):
                pill_text, pill_bg, pill_border, pill_fg, dot_col = (
                    "VPN ПК: двойной VPN", GREEN_BG, "#1F8F6A", GREEN_DARK, GREEN)
            else:
                pill_text, pill_bg, pill_border, pill_fg, dot_col = (
                    "VPN ПК включён", GREEN_BG, "#1F8F6A", GREEN_DARK, GREEN)
        elif busy and action == "change":
            pill_text, pill_bg, pill_border, pill_fg, dot_col = (
                "Подключение…", "#3A2C10", "#9A7420", "#FDE68A", "#FBBF24")
        else:
            pill_text, pill_bg, pill_border, pill_fg, dot_col = (
                "VPN ПК выключен", "#1A2350", "#2B3768", "#A9B7E0", "#7C8DB8")
        self._mf.configure(size=-P(10))
        pw = self._mf.measure(pill_text) + P(34)
        ph = P(24)
        px2 = x2 - P(18)
        px1 = px2 - pw
        py1 = P(105) - ph // 2
        py2 = py1 + ph
        self._card(c, px1, py1, px2, py2, ph / 2.0, pill_bg, pill_border)
        c.create_oval(px1 + P(11), P(105) - P(3), px1 + P(17), P(105) + P(3), fill=dot_col, outline="")
        c.create_text(px1 + P(23), P(105) - P(1), text=pill_text, anchor="w", fill=pill_fg, font=self.F(10, True))

        # большой IP (с мягкой цветной тенью)
        ip_text = ip or "—"
        if len(ip_text) <= 15:
            ip_px = 32
        elif len(ip_text) <= 24:
            ip_px = 24
        else:
            ip_px = 17
        c.create_text(x1 + P(20) + P(1.5), P(146) + P(1.5), text=ip_text, anchor="w", fill="#3B2E8A",
                      font=self.F(ip_px, True))
        c.create_text(x1 + P(20), P(146), text=ip_text, anchor="w", fill="#F8FAFF", font=self.F(ip_px, True))

        # геолокация
        geo = st.get("geo")
        geo_loading = bool(st.get("geo_loading"))
        if geo:
            place = ", ".join(p for p in (str(geo.get("country") or "").strip(),
                                         str(geo.get("city") or "").strip()) if p)
            isp = str(geo.get("isp") or "").strip()
            geo_text = place + (f"  ·  {isp}" if isp else "")
            if not geo_text.strip():
                geo_text = "Геоданные недоступны"
            geo_col = TEXT_SOFT
        elif geo_loading and ip:
            geo_text, geo_col = "Определяю страну, город и провайдера…", MUTED
        elif ip:
            geo_text, geo_col = "Геоданные недоступны", MUTED
        else:
            geo_text, geo_col = "Определяю текущий IP…", MUTED
        c.create_text(x1 + P(22), P(186), text=_clip(geo_text, 64), anchor="w", fill=geo_col, font=self.F(12))

        # строка про сервер / туннель
        if connected:
            label = _clip(st.get("server_label") or "сервер выбран автоматически", 36)
            how = "через VPN роутера (двойной VPN)" if st.get("auto_transport") else "напрямую"
            srv_text = f"Сервер: {label}  ·  {how}"
            srv_col = TEXT_SOFT
        elif busy and action == "change":
            srv_text = "Подбираю рабочий сервер автоматически…"
            srv_col = MUTED
        elif st.get("router_on") is True:
            srv_text = "VPN компьютера выключен · работает только VPN роутера"
            srv_col = MUTED
        else:
            srv_text = "VPN выключен — интернет идёт напрямую"
            srv_col = MUTED
        c.create_text(x1 + P(22), P(212), text=_clip(srv_text, 86), anchor="w", fill=srv_col,
                      font=self.F(10.5, connected))

        # ================= КНОПКИ =================
        by1, by2 = P(250), P(302)
        cmode = str(st.get("change_mode") or "router")
        if busy:
            if cmode == "router":
                p_text = "Переподключаю интернет…" if action == "change" else "⇄  Переподключить интернет"
            else:
                p_text = "Подбираю сервер…" if action == "change" else "⇄  Сменить IP"
            p_enabled = False
        else:
            if cmode == "router":
                p_text = "⇄  Переподключить интернет"
            else:
                p_text = "⇄  Сменить IP ещё раз" if connected else "⇄  Сменить IP"
            p_enabled = True
        self._button("primary", P(24), by1, P(340), by2, p_text, p_enabled, "primary",
                     self.F(14, True), P(16))
        if busy and action == "disconnect":
            s_text, s_enabled = "Возвращаю…", False
        else:
            s_text = "Вернуть основной IP"
            s_enabled = (not busy) and (connected or st.get("router_on") is True
                                        or bool(st.get("router_auto_on")))
        self._button("disconnect", P(356), by1, P(508), by2, s_text, s_enabled, "secondary",
                     self.F(11.5, True), P(16))
        self._button("refresh", P(524), by1, P(576), by2, "⟳", not busy, "secondary",
                     self.F(19, True), P(16))

        # ================= СПОСОБ СМЕНЫ IP =================
        mx1, my1, mx2, my2 = P(24), P(312), P(576), P(390)
        self._card(c, mx1, my1, mx2, my2, P(16), CARD, CARD_BORDER, highlight=True)
        self._star4(c, mx1 + P(25), my1 + P(21), P(4.6), GOLD)
        c.create_text(mx1 + P(37), my1 + P(21), text="СПОСОБ СМЕНЫ IP", anchor="w", fill=MUTED,
                      font=self.F(10, True))
        seg_y1, seg_y2 = my1 + P(8), my1 + P(34)
        seg_cy = (seg_y1 + seg_y2) / 2.0
        seg_right = mx2 - P(18)
        router_ok = common.router_enabled(self.cfg)
        seg_on = (not busy) and router_ok
        # Слева направо: главный способ «Переподключить интернет», затем остальные.
        for key, val, label, seg_w in (("mode_double", "double", "Двойной VPN", P(130)),
                                       ("mode_direct", "direct", "Напрямую", P(92)),
                                       ("mode_router", "router", "Переподключить интернет", P(182))):
            xb2 = seg_right
            xb1 = xb2 - seg_w
            seg_right = xb1 - P(6)
            selected = (cmode == val) and router_ok
            if selected:
                sbg = ACCENT_HOVER if (self._hover == key and not busy) else ACCENT
                sbd = GOLD
                sfg = "#FFFFFF"
            else:
                if seg_on and self._hover == key:
                    sbg, sbd, sfg = "#243066", GOLD, GOLD_SOFT
                else:
                    sbg = "#1A2450" if seg_on else "#151C3C"
                    sbd = "#2F3C74" if router_ok else "#232D58"
                    sfg = ("#A9B7E0" if seg_on else "#5F6E9E") if router_ok else "#4E5C8A"
            self._card(c, xb1, seg_y1, xb2, seg_y2, (seg_y2 - seg_y1) / 2.0, sbg, sbd)
            if selected:
                c.create_oval(xb1 + P(10), seg_cy - P(3.5), xb1 + P(17), seg_cy + P(3.5),
                              fill=GOLD, outline="")
                c.create_text((xb1 + xb2) / 2.0 + P(5), seg_cy - P(1), text=label, fill=sfg,
                              font=self.F(10.5, selected))
            else:
                c.create_text((xb1 + xb2) / 2.0, seg_cy - P(1), text=label, fill=sfg,
                              font=self.F(10.5, selected))
            if seg_on:
                self._hit.append((xb1, seg_y1, xb2, seg_y2, key))
        ron_m = st.get("router_on")
        rauto_m = bool(st.get("router_auto_on")) and ron_m is True
        if not router_ok:
            hint_m = "Роутер не используется — VPN только на этом компьютере (смена IP напрямую)."
        elif cmode == "router":
            hint_m = ("Главный способ: одно переподключение интернета на роутере (WAN), без попыток "
                      "и без VPN. Если провайдер вернёт тот же IP — это не ошибка.")
        elif cmode == "direct":
            hint_m = ("Без VPN роутера: если он включён — программа выключит его, "
                      "затем проверит белые списки РФ.")
        elif ron_m is False:
            hint_m = "VPN роутера выключен — при смене IP программа включит его сама."
        elif ron_m is True and rauto_m:
            hint_m = "VPN роутера включён как транспорт — «Вернуть основной IP» выключит и его."
        elif ron_m is True:
            hint_m = "VPN роутера включён вручную — смена IP пойдёт через него (двойной VPN)."
        else:
            hint_m = "VPN компьютера работает через VPN роутера (двойной VPN)."
        c.create_text(mx1 + P(18), my1 + P(44), text=hint_m, anchor="nw", fill="#8FA0D0",
                      font=self.F(9.8), width=mx2 - mx1 - P(36))

        # ================= ПОЛОСА СТАТУСА =================
        kind = str(st.get("status_kind") or "idle")
        sty = STATUS_STYLES.get(kind, STATUS_STYLES["idle"])
        sx1, sy1, sx2, sy2 = P(24), P(400), P(576), P(476)
        self._card(c, sx1, sy1, sx2, sy2, P(16), sty["bg"], sty["border"], highlight=True)
        cx, cy = sx1 + P(25), sy1 + P(23)
        c.create_oval(cx - P(13), cy - P(13), cx + P(13), cy + P(13),
                      fill=_mix(sty["accent"], sty["bg"], 0.72), outline="")
        c.create_oval(cx - P(10), cy - P(10), cx + P(10), cy + P(10), fill=sty["accent"], outline="")
        c.create_text(cx, cy - P(1), text=sty["glyph"], fill="#FFFFFF", font=self.F(12, True))
        c.create_text(sx1 + P(46), sy1 + P(23), text=_clip(st.get("status") or "Готово", 48), anchor="w",
                      fill=sty["title"], font=self.F(12.5, True))
        detail = st.get("detail") or ""
        if detail:
            c.create_text(sx1 + P(46), sy1 + P(37), text=_clip(detail, 160), anchor="nw",
                          fill=sty.get("detail", TEXT_SOFT), font=self.F(10), width=sx2 - sx1 - P(46) - P(16))

        # ================= КАРТОЧКА РОУТЕРА =================
        rx1, ry1, rx2, ry2 = P(24), P(486), P(576), P(578)
        self._card(c, rx1, ry1, rx2, ry2, P(16), CARD, CARD_BORDER, highlight=True)
        ron = st.get("router_on")
        rauto = bool(st.get("router_auto_on")) and ron is True
        rname = str(st.get("router_name") or "Wireguard0")
        driver = common.router_driver(self.cfg)
        rbusy = busy and action == "router"
        c.create_text(rx1 + P(22), ry1 + P(22), text="VPN роутера", anchor="w", fill=TEXT,
                      font=self.F(13.5, True))
        # ссылка «Настроить» — открывает окно настроек роутера и обновлений
        set_hover = self._hover == "settings"
        c.create_text(rx1 + P(130), ry1 + P(22), text="⚙ Настроить", anchor="w",
                      fill=GOLD_SOFT if set_hover else CYAN, font=self.F(10, True))
        if not busy:
            self._hit.append((rx1 + P(124), int(ry1 + P(9)), rx1 + P(214), int(ry1 + P(35)), "settings"))
        self._flake(c, rx2 - P(30), ry1 + P(22), P(4.5), "#8FA0D0", max(1, P(1)))
        if not router_ok:
            c.create_oval(rx1 + P(24), ry1 + P(45) - P(4), rx1 + P(32), ry1 + P(45) + P(4), fill="#7C8DB8", outline="")
            c.create_text(rx1 + P(40), ry1 + P(45), text="Роутер не используется (режим «Только ПК»)", anchor="w",
                          fill="#A9B7E0", font=self.F(10.5))
            c.create_text(rx1 + P(22), ry1 + P(67), text="VPN компьютера работает напрямую, без VPN роутера",
                          anchor="w", fill="#8FA0D0", font=self.F(9.8))
        else:
            if ron is True:
                state_txt, dot_col, title_col = "включён", GREEN, GREEN_DARK
            elif ron is False:
                state_txt, dot_col, title_col = "выключен", "#7C8DB8", "#A9B7E0"
            else:
                state_txt, dot_col, title_col = "состояние неизвестно", "#FBBF24", "#FDE68A"
            c.create_oval(rx1 + P(24), ry1 + P(45) - P(4), rx1 + P(32), ry1 + P(45) + P(4), fill=dot_col, outline="")
            c.create_text(rx1 + P(40), ry1 + P(45), text=f"Интерфейс {rname} · {state_txt}", anchor="w",
                          fill="#A9B7E0", font=self.F(10.5))
            if rauto:
                c.create_text(rx1 + P(40), ry1 + P(67), text="Включён автоматически как транспорт для VPN компьютера",
                              anchor="w", fill=GOLD, font=self.F(9.8))
            else:
                driver_txt = _clip(
                    f"{common.ROUTER_DRIVER_LABELS.get(driver, driver)} · {self.cfg.get('router_host', '')}"
                    f" · {common.router_protocol(self.cfg)}", 72)
                c.create_text(rx1 + P(22), ry1 + P(67), text=driver_txt, anchor="w", fill="#7F90C2",
                              font=self.F(9.5))

            # переключатель
            sw_enabled = not busy
            sw_w, sw_h = P(52), P(28)
            sw_x2 = rx2 - P(22)
            sw_x1 = sw_x2 - sw_w
            sw_cy = (ry1 + ry2) / 2.0
            sw_y1 = sw_cy - sw_h / 2.0
            sw_y2 = sw_cy + sw_h / 2.0
            if rbusy:
                lbl, lbl_col = "…", MUTED
            elif ron is True:
                lbl, lbl_col = "Вкл", GREEN
            elif ron is False:
                lbl, lbl_col = "Выкл", MUTED
            else:
                lbl, lbl_col = "?", GOLD
            c.create_text(sw_x1 - P(10), sw_cy - P(1), text=lbl, anchor="e", fill=lbl_col,
                          font=self.F(10.5, True))
            sw_hover = bool(sw_enabled and self._hover == "router")
            if ron is True:
                track = "#16A34A" if sw_hover else "#22C55E"
            elif ron is False:
                track = "#3A4A85" if sw_hover else "#2B3766"
            else:
                track = "#3A3350"
            if not sw_enabled and not rbusy:
                track = "#1E274E"
            self._card(c, sw_x1, sw_y1, sw_x2, sw_y2, sw_h / 2.0, track)
            knob_r = sw_h / 2.0 - P(3.5)
            knob_cx = (sw_x2 - sw_h / 2.0) if ron is True else (sw_x1 + sw_h / 2.0)
            knob_fill = "#FFE08A" if ron is True else ("#7C8DB8" if not sw_enabled else "#D7E0FF")
            c.create_oval(knob_cx - knob_r, sw_cy - knob_r, knob_cx + knob_r, sw_cy + knob_r,
                          fill=knob_fill, outline="#FFF3C4" if ron is True else "#8FA0D0")
            if sw_enabled:
                self._hit.append((sw_x1 - P(62), int(sw_y1 - P(8)), sw_x2 + P(6), int(sw_y2 + P(8)), "router"))

        # ================= ПРЕДУПРЕЖДЕНИЕ =================
        wx1, wy1, wx2, wy2 = P(24), P(588), P(576), P(674)
        self._card(c, wx1, wy1, wx2, wy2, P(14), "#2A200E", "#7A5A1E", highlight=True)
        icx, icy = wx1 + P(26), (wy1 + wy2) / 2.0
        c.create_oval(icx - P(13), icy - P(13), icx + P(13), icy + P(13), fill=GOLD, outline="", stipple="gray25")
        c.create_oval(icx - P(10), icy - P(10), icx + P(10), icy + P(10), fill=GOLD, outline="")
        c.create_text(icx, icy - P(1), text="!", fill="#3B2A08", font=self.F(13, True))
        c.create_text(wx1 + P(46), wy1 + P(20), text="Бесплатные серверы — никуда не входите",
                      anchor="w", fill=GOLD_SOFT, font=self.F(11, True))
        c.create_text(wx1 + P(46), wy1 + P(40), text="Только для сброса лимита DeepSeek V4.1 Flash 1214 Free.",
                      anchor="w", fill="#EAD7A2", font=self.F(10))
        c.create_text(wx1 + P(46), wy1 + P(58), text="Серверы чужие: банки, почта, личные аккаунты — не входить.",
                      anchor="w", fill="#EAD7A2", font=self.F(10))

        # ================= ЖУРНАЛ =================
        lx1, ly1, lx2, ly2 = P(24), P(684), P(576), P(834)
        self._card(c, lx1, ly1, lx2, ly2, P(16), LOG_BG, "#253063", highlight=True)
        self._flake(c, lx1 + P(28), ly1 + P(18), P(4.5), "#7DD3FC", max(1, P(1)))
        c.create_text(lx1 + P(40), ly1 + P(18), text="ЖУРНАЛ СОБЫТИЙ", anchor="w", fill="#9FB3E8",
                      font=self.F(10, True))
        # ссылка «Проверить обновления» в шапке журнала
        upd_hover = self._hover == "updates"
        upd_txt = "Обновление…" if self._update_installing else "⟳ Проверить обновления"
        c.create_text(lx2 - P(16), ly1 + P(18), text=upd_txt, anchor="e",
                      fill=GOLD_SOFT if upd_hover else CYAN, font=self.F(9.8, True))
        if not self._update_installing and not busy:
            self._hit.append((lx2 - P(156), int(ly1 + P(5)), lx2 - P(8), int(ly1 + P(31)), "updates"))
        tw = lx2 - lx1 - P(40)
        th = ly2 - ly1 - P(32) - P(12)
        c.create_window(lx1 + P(20), ly1 + P(32), anchor="nw", window=self.log_text, width=tw, height=th)

        # ================= ПОДВАЛ (снежный сугроб) =================
        c.create_polygon(0, H, 0, P(850), P(70), P(842), P(160), P(860), P(250), P(840),
                         P(350), P(858), P(450), P(842), P(540), P(858), W, P(846), W, H,
                         smooth=True, fill="#0C1330", outline="")
        c.create_polygon(0, H, 0, P(862), P(110), P(852), P(230), P(866), P(360), P(850),
                         P(480), P(864), P(590), P(852), W, P(862), W, H,
                         smooth=True, fill="#111A3E", outline="")
        mode_word = "напрямую" if (cmode == "direct" or not router_ok) else "двойной VPN"
        if common.IS_WINDOWS:
            foot = (f"{self.hotkey_text} — сменить IP ({mode_word})   ·   {self.hotkey_router_text} — VPN роутера   ·   "
                    f"закрытие окна — в трей")
        else:
            foot = (f"{self.hotkey_text} — сменить IP ({mode_word})   ·   {self.hotkey_router_text} — VPN роутера   ·   "
                    f"окно можно свернуть в трей")
        c.create_text(W / 2.0, P(854), text=foot, fill="#B9C4EE", font=self.F(9.8))

        # ================= АНИМИРОВАННЫЙ СЛОЙ =================
        self._draw_anim_layer(c, P, W, H)

    # ------------------------------------------------------------------
    # Новогодняя анимация: снег, звёзды, гирлянда, пульс статуса, искорки
    # ------------------------------------------------------------------
    @staticmethod
    def _flake(c: tk.Canvas, x: float, y: float, r: float, color: str, width: int = 1) -> None:
        for k in range(3):
            a = math.pi * k / 3.0 + math.pi / 6.0
            dx, dy = math.cos(a) * r, math.sin(a) * r
            c.create_line(x - dx, y - dy, x + dx, y + dy, fill=color, width=width, capstyle="round")

    @staticmethod
    def _star4(c: tk.Canvas, x: float, y: float, r: float, fill: str, **kw):
        pts = []
        for i in range(8):
            a = -math.pi / 2 + i * math.pi / 4
            rr = r if i % 2 == 0 else r * 0.38
            pts.extend((x + math.cos(a) * rr, y + math.sin(a) * rr))
        return c.create_polygon(pts, fill=fill, outline="", **kw)

    def _draw_anim_layer(self, c: tk.Canvas, P, W: int, H: int) -> None:
        ids: dict = {}
        k = self._k

        # --- гирлянда по верхней кромке окна ---
        y0, depth = P(3), P(8)
        segs = 72
        pts = []
        for i in range(segs + 1):
            x = W * i / segs
            y = y0 + depth * abs(math.sin(3.0 * math.pi * x / W))
            pts.extend((x, y))
        c.create_line(*pts, fill="#3B4C86", width=max(1, P(1)), smooth=True)
        bulbs = []
        n = len(self._garland)
        for i, g in enumerate(self._garland):
            x = W * (i + 0.5) / n
            y = y0 + depth * abs(math.sin(3.0 * math.pi * x / W)) + P(4)
            glow = c.create_oval(x - P(5), y - P(5), x + P(5), y + P(5), fill=g["col"], outline="",
                                 stipple="gray50")
            core = c.create_oval(x - P(2.6), y - P(2.6), x + P(2.6), y + P(2.6), fill=g["col"], outline="")
            bulbs.append((glow, core, x, y, g))
        ids["garland"] = bulbs

        # --- мерцающие звёзды ---
        stars = []
        for s in self._stars:
            iid = self._star4(c, s["x"] * k, s["y"] * k, s["r"] * k, s["col"])
            stars.append((iid, s))
        ids["stars"] = stars

        # --- падающий снег ---
        snow = []
        for p in self._snow:
            if p["flake"]:
                items = [c.create_line(0, 0, 1, 1, fill=p["col"], width=max(1, P(1)), capstyle="round")
                         for _ in range(3)]
                snow.append(items)
            else:
                rr = max(1.0, p["r"] * k)
                items = [c.create_oval(0, 0, rr * 2, rr * 2, fill=p["col"], outline="", stipple=p["stip"])]
                snow.append(items)
        ids["snow"] = snow

        # --- пульс статуса во время работы ---
        if self.state.get("busy"):
            kind = str(self.state.get("status_kind") or "work")
            sty = STATUS_STYLES.get(kind, STATUS_STYLES["work"])
            cx, cy = P(24 + 25), P(400 + 23)
            ring = c.create_oval(0, 0, 1, 1, outline=sty["accent"], width=max(1, P(2)))
            ids["pulse"] = (ring, cx, cy, sty["accent"], sty["bg"])

        # --- искорки на главной кнопке ---
        if self._primary_rect:
            x1, y1, x2, y2 = self._primary_rect
            sp = [self._star4(c, 0, 0, P(4.2), "#FFE9A8") for _ in range(3)]
            ids["sparkle"] = (sp, x1, y1, x2, y2)

        self._anim_ids = ids
        self._anim_update(0.0)

    def _anim_update(self, dt: float) -> None:
        ids = self._anim_ids
        if not ids:
            return
        c = self.canvas
        P = self.P
        k = self._k
        t = self._anim_t
        try:
            # снег
            snow_ids = ids.get("snow") or []
            for i, p in enumerate(self._snow):
                if i >= len(snow_ids):
                    break
                p["y"] += p["vy"] * dt
                p["ph"] += p["sp"] * dt
                if p["y"] > 882:
                    p["y"] = -10.0
                    p["x"] = (p["x"] + 113.0) % 600.0
                x = (p["x"] + math.sin(p["ph"]) * p["amp"]) * k
                y = p["y"] * k
                items = snow_ids[i]
                if p["flake"]:
                    ang = p["spin"] * t + i * 0.7
                    r = p["r"] * k
                    for j, iid in enumerate(items):
                        a = ang + j * math.pi / 3.0
                        dx, dy = math.cos(a) * r, math.sin(a) * r
                        c.coords(iid, x - dx, y - dy, x + dx, y + dy)
                else:
                    rr = max(1.0, p["r"] * k)
                    c.coords(items[0], x - rr, y - rr, x + rr, y + rr)

            # звёзды
            for iid, s in ids.get("stars") or []:
                w = 0.55 + 0.45 * math.sin(t * s["sp"] + s["ph"])
                rr = s["r"] * k * (0.55 + 0.55 * w)
                x, y = s["x"] * k, s["y"] * k
                pts = []
                for j in range(8):
                    a = -math.pi / 2 + j * math.pi / 4
                    q = rr if j % 2 == 0 else rr * 0.38
                    pts.extend((x + math.cos(a) * q, y + math.sin(a) * q))
                c.coords(iid, *pts)
                c.itemconfigure(iid, fill=_mix("#3A467A", s["col"], max(0.0, min(1.0, w))))

            # гирлянда
            for glow, core, _x, _y, g in ids.get("garland") or []:
                w = 0.5 + 0.5 * math.sin(t * g["sp"] + g["ph"])
                col = _mix(_mix(g["col"], "#1A2350", 0.55), g["col"], w)
                c.itemconfigure(glow, fill=col)
                c.itemconfigure(core, fill=_mix(col, "#FFFFFF", 0.25 + 0.35 * w))

            # пульс статуса
            pulse = ids.get("pulse")
            if pulse:
                ring, cx, cy, accent, bgc = pulse
                ph = (t * 1.1) % 1.0
                r = P(11) + P(10) * ph
                c.coords(ring, cx - r, cy - r, cx + r, cy + r)
                c.itemconfigure(ring, outline=_mix(accent, bgc, ph))

            # искорки на кнопке
            sp = ids.get("sparkle")
            if sp:
                items, x1, y1, x2, y2 = sp
                span = max(1, (x2 - x1) - P(34))
                for j, iid in enumerate(items):
                    fx = (t * 0.16 + j / len(items)) % 1.0
                    x = x1 + P(17) + span * fx
                    y = y1 + P(9) + P(3) * math.sin(t * 2.2 + j * 1.7)
                    rr = P(3.6) * (0.65 + 0.35 * math.sin(t * 3.0 + j))
                    pts = []
                    for q in range(8):
                        a = -math.pi / 2 + q * math.pi / 4
                        rad = rr if q % 2 == 0 else rr * 0.38
                        pts.extend((x + math.cos(a) * rad, y + math.sin(a) * rad))
                    c.coords(iid, *pts)
        except tk.TclError:
            pass

    def _anim_tick(self) -> None:
        if self._destroyed:
            return
        try:
            now = time.monotonic()
            dt = now - self._anim_last
            self._anim_last = now
            if dt < 0 or dt > 0.25:
                dt = 0.0
            self._anim_t += dt
            visible = True
            try:
                visible = self.root.state() != "withdrawn"
            except tk.TclError:
                visible = False
            if visible and not self._quitting and dt > 0:
                self._anim_update(dt)
        except Exception:
            log.debug("Ошибка анимации", exc_info=True)
        if not self._destroyed:
            try:
                self.root.after(55, self._anim_tick)
            except tk.TclError:
                pass


    # ------------------------------------------------------------------
    # Ввод
    # ------------------------------------------------------------------
    def _hit_key(self, x: int, y: int) -> str | None:
        for (x1, y1, x2, y2, key) in reversed(self._hit):
            if x1 <= x <= x2 and y1 <= y <= y2:
                return key
        return None

    def _on_click(self, event) -> None:
        if self._quitting or self._destroyed:
            return
        key = self._hit_key(event.x, event.y)
        if not key:
            return
        if key == "primary":
            if str(self.backend.snapshot().get("change_mode")) == "router":
                self.backend.start_reconnect_internet("кнопка")
            else:
                self.backend.start_change_ip("кнопка")
        elif key == "disconnect":
            self.backend.start_disconnect("кнопка")
        elif key == "refresh":
            self.backend.start_refresh()
        elif key == "router":
            self._user_toggle_router()
        elif key == "mode_double":
            if common.router_enabled(self.cfg):
                self.backend.set_change_mode("double")
        elif key == "mode_direct":
            if common.router_enabled(self.cfg):
                self.backend.set_change_mode("direct")
        elif key == "mode_router":
            if common.router_enabled(self.cfg):
                self.backend.set_change_mode("router")
        elif key == "settings":
            self._open_settings()
        elif key == "updates":
            if not self._update_installing:
                self._check_updates(manual=True)

    def _on_motion(self, event) -> None:
        key = self._hit_key(event.x, event.y)
        if key != self._hover:
            self._hover = key
            try:
                self.canvas.configure(cursor="hand2" if key else "")
            except tk.TclError:
                pass
            self._schedule_redraw()

    def _on_leave(self, _event=None) -> None:
        if self._hover is not None:
            self._hover = None
            try:
                self.canvas.configure(cursor="")
            except tk.TclError:
                pass
            self._schedule_redraw()

    def _on_mousewheel(self, event) -> None:
        try:
            self.log_text.yview_scroll(int(-event.delta / 120), "units")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Журнал
    # ------------------------------------------------------------------
    def _append_log(self, level: str, text: str) -> None:
        t = self.log_text
        level = level if level in ("ok", "warn", "err") else "info"
        try:
            t.configure(state="normal")
            t.insert("end", time.strftime("%H:%M:%S"), ("ts",))
            t.insert("end", "  " + " ".join(str(text).split()) + "\n", (level,))
            lines = int(t.index("end-1c").split(".")[0])
            if lines > 400:
                t.delete("1.0", f"{lines - 400}.0")
            t.configure(state="disabled")
            t.see("end")
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # События из очереди (backend / трей / горячие клавиши)
    # ------------------------------------------------------------------
    def _poll(self) -> None:
        if self._destroyed:
            return
        try:
            for _ in range(300):
                try:
                    kind, data = self.q.get_nowait()
                except queue.Empty:
                    break
                self._handle_event(kind, data)
        except Exception:
            log.exception("Ошибка обработки события интерфейса")
        if not self._destroyed:
            try:
                self.root.after(50, self._poll)
            except tk.TclError:
                pass

    def _handle_event(self, kind: str, data: dict) -> None:
        if self._destroyed:
            return
        if kind == "state":
            if self._quitting:
                return
            self.state.update(data)
            self._schedule_redraw()
            self._update_tray_title()
        elif kind == "log":
            self._append_log(str(data.get("level") or "info"), str(data.get("text") or ""))
        elif kind == "notify":
            if not self._quitting:
                self._notify_tray(str(data.get("title") or APP_TITLE), str(data.get("msg") or ""))
        elif kind == "sound":
            if not self._quitting and self.cfg.get("sound", True):
                threading.Thread(target=play_sound, args=(str(data.get("sound") or ""), True),
                                 name="Sound", daemon=True).start()
        elif kind == "auto_reconnect":
            if not self._quitting:
                self._auto_reconnect(str(data.get("reason") or ""))
        elif kind == "tray":
            self._handle_tray(str(data.get("action") or ""))
        elif kind == "update_check_result":
            self._on_update_check_result(data)
        elif kind == "update_progress":
            self._on_update_progress(data)
        elif kind == "update_ready":
            self._on_update_ready(data)
        elif kind == "update_restart":
            self._on_update_restart(data)
        elif kind == "update_failed":
            self._on_update_failed(data)
        elif kind == "update_launch_failed":
            self._on_update_launch_failed(data)
        elif kind == "settings_check":
            self._on_settings_check(data)
        elif kind == "router_setup":
            self._on_router_setup(data)
        elif kind == "router_autoconfig":
            self._on_router_autoconfig(data)

    def _handle_tray(self, action: str) -> None:
        if action == "show":
            self._show_window()
        elif action == "settings":
            self._open_settings()
        elif action == "updates":
            if not self._update_installing:
                self._check_updates(manual=True)
        elif action == "change":
            if not self._quitting:
                self.backend.start_change_ip("трей / горячая клавиша")
        elif action == "disconnect":
            if not self._quitting:
                self.backend.start_disconnect("трей / горячая клавиша")
        elif action == "router":
            if not self._quitting:
                self._user_toggle_router()
        elif action == "mode_double":
            if not self._quitting and common.router_enabled(self.cfg):
                self.backend.set_change_mode("double")
        elif action == "mode_direct":
            if not self._quitting and common.router_enabled(self.cfg):
                self.backend.set_change_mode("direct")
        elif action == "mode_router":
            if not self._quitting and common.router_enabled(self.cfg):
                self.backend.set_change_mode("router")
        elif action == "refresh":
            if not self._quitting:
                self.backend.start_refresh()
        elif action == "logs":
            self._open_logs()
        elif action == "quit":
            self._request_quit()
        elif action == "quit_done":
            self._finish_quit()

    def _auto_reconnect(self, reason: str) -> None:
        if reason:
            self._append_log("warn", f"Автопереподключение: {reason}")
        if self._quitting or self._destroyed:
            return

        def attempt(tries: int) -> None:
            if self._quitting or self._destroyed:
                return
            if self.backend.start_change_ip("автопереподключение", quiet=True):
                return
            if tries > 0:
                try:
                    self.root.after(2000, lambda: attempt(tries - 1))
                except tk.TclError:
                    pass
        attempt(4)

    # ------------------------------------------------------------------
    # Действия пользователя
    # ------------------------------------------------------------------
    def _user_toggle_router(self) -> None:
        if self._quitting or self._destroyed:
            return
        st = self.state
        if st.get("busy"):
            return
        if not common.router_enabled(self.cfg):
            self._open_settings()
            return
        if (st.get("router_on") is True and st.get("pc_connected")
                and (st.get("auto_transport") or st.get("router_auto_on"))):
            ok = self._ask_yesno(
                "VPN роутера",
                "VPN компьютера сейчас работает через VPN роутера.\n\n"
                "Если выключить VPN роутера, VPN компьютера тоже отключится, "
                "и публичный IP вернётся к обычному.\n\nВыключить VPN роутера?",
            )
            if not ok:
                return
        self.backend.start_toggle_router()

    def _ask_yesno(self, title: str, text: str) -> bool:
        was_hidden = False
        try:
            was_hidden = self.root.state() == "withdrawn"
        except tk.TclError:
            pass
        if was_hidden:
            self._show_window()
        try:
            return bool(messagebox.askyesno(title, text, parent=self.root, icon="warning"))
        finally:
            if was_hidden and not self._quitting and not self._destroyed:
                try:
                    self.root.withdraw()
                except tk.TclError:
                    pass

    # ------------------------------------------------------------------
    # Окно настроек: роутер (Keenetic / OpenWrt / SSH / без роутера) и обновления
    # ------------------------------------------------------------------
    def _close_settings(self, force: bool = False) -> None:
        win = self._settings_win
        self._settings_win = None
        self._settings_vars = {}
        self._settings_widgets = {}
        self._settings_check_label = None
        self._settings_busy = False
        self._settings_sync = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _open_settings(self) -> None:
        if self._quitting or self._destroyed:
            return
        if self._settings_win is not None:
            try:
                self._settings_win.deiconify()
                self._settings_win.lift()
                self._settings_win.focus_force()
                return
            except tk.TclError:
                self._settings_win = None
        cfg = self.cfg
        win = tk.Toplevel(self.root)
        self._settings_win = win
        win.title("Настройки — " + APP_TITLE)
        win.configure(bg=BG)
        win.resizable(False, False)
        win.transient(self.root)
        try:
            if common.IS_WINDOWS and os.path.isfile(getattr(self, "_ico", "")):
                win.iconbitmap(default=self._ico)
        except Exception:
            pass
        # тёмные стили ttk
        style = ttk.Style(win)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Dark.TCombobox", fieldbackground=LOG_BG, background=CARD_HI, foreground=TEXT,
                        arrowcolor=GOLD, bordercolor=CARD_BORDER, lightcolor=LOG_BG, darkcolor=LOG_BG,
                        selectbackground=ACCENT, selectforeground="#FFFFFF", padding=4)
        style.map("Dark.TCombobox",
                  fieldbackground=[("readonly", LOG_BG), ("disabled", "#0D1330")],
                  foreground=[("readonly", TEXT), ("disabled", "#5F6E9E")],
                  arrowcolor=[("disabled", "#4E5C8A")])
        style.configure("Dark.TCheckbutton", background=CARD, foreground=TEXT_SOFT, focuscolor=CARD,
                        indicatorcolor=CARD_HI)
        style.map("Dark.TCheckbutton", background=[("active", CARD)],
                  indicatorcolor=[("selected", GOLD), ("!selected", CARD_HI)])
        win.option_add("*TCombobox*Listbox*Background", CARD_HI)
        win.option_add("*TCombobox*Listbox*Foreground", TEXT)
        win.option_add("*TCombobox*Listbox*selectBackground", ACCENT)
        win.option_add("*TCombobox*Listbox*selectForeground", "#FFFFFF")

        v: dict = {}
        wd: dict = {}
        self._settings_vars = v
        self._settings_widgets = wd
        key_to_label = dict(common.ROUTER_DRIVER_LABELS)
        label_to_key = {label: key for key, label in key_to_label.items()}

        def add_entry(parent, label, var, show=""):
            row = tk.Frame(parent, bg=CARD)
            row.pack(fill="x", pady=3)
            tk.Label(row, text=label, bg=CARD, fg=TEXT_SOFT, width=27, anchor="w",
                     font=(FONT, 10)).pack(side="left")
            e = tk.Entry(row, textvariable=var, show=show, bg=LOG_BG, fg=TEXT, insertbackground=TEXT,
                         disabledbackground="#0D1330", disabledforeground="#5F6E9E", relief="flat",
                         highlightthickness=1, highlightbackground=CARD_BORDER, highlightcolor=GOLD,
                         font=(FONT, 10))
            e.pack(side="left", fill="x", expand=True, ipady=3)
            return e

        def add_combo(parent, label, var, values):
            row = tk.Frame(parent, bg=CARD)
            row.pack(fill="x", pady=3)
            tk.Label(row, text=label, bg=CARD, fg=TEXT_SOFT, width=27, anchor="w",
                     font=(FONT, 10)).pack(side="left")
            cb = ttk.Combobox(row, textvariable=var, values=values, state="readonly",
                              style="Dark.TCombobox", font=(FONT, 10))
            cb.pack(side="left", fill="x", expand=True)
            return cb

        head = tk.Frame(win, bg=BG, padx=18, pady=12)
        head.pack(fill="x")
        tk.Label(head, text="⚙  Настройки", bg=BG, fg=GOLD, font=(FONT, 14, "bold"),
                 anchor="w").pack(fill="x")
        tk.Label(head, text="Роутер для «Двойного VPN» и обновления программы.",
                 bg=BG, fg=TEXT_SOFT, font=(FONT, 10), anchor="w").pack(fill="x", pady=(2, 0))

        # Прокручиваемая область: на экранах 1080p и меньше все карточки настроек
        # не помещаются целиком, а кнопки «Сохранить / Отмена» должны быть всегда видны.
        body_wrap = tk.Frame(win, bg=BG)
        body_wrap.pack(fill="both", expand=True)
        body = tk.Canvas(body_wrap, bg=BG, highlightthickness=0, bd=0)
        body.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(body_wrap, orient="vertical", command=body.yview)
        inner = tk.Frame(body, bg=BG)
        inner_id = body.create_window((0, 0), window=inner, anchor="nw")

        def _settings_scroll(delta: int) -> None:
            try:
                body.yview_scroll(delta * 3, "units")
            except tk.TclError:
                pass

        def _settings_on_wheel(event):
            _settings_scroll(-1 if event.delta > 0 else 1)
            return "break"

        # --- карточка роутера ---
        rc = tk.Frame(inner, bg=CARD, highlightbackground=CARD_BORDER, highlightthickness=1, padx=16, pady=10)
        rc.pack(fill="x", padx=16, pady=(0, 8))
        tk.Label(rc, text="РОУТЕР", bg=CARD, fg=MUTED, font=(FONT, 10, "bold"),
                 anchor="w").pack(fill="x", pady=(0, 4))
        key_now = common.router_driver(cfg)
        host_now = str(cfg.get("router_host") or "").strip()
        if not host_now or (host_now == common.DEFAULT_CONFIG["router_host"]
                            and not cfg.get("router_password")):
            # Первый запуск: сразу подставляем реальный шлюз (роутер) из сети.
            try:
                gw = router_setup.default_gateways()
            except Exception:
                gw = []
            if gw:
                host_now = gw[0]
        if not host_now:
            host_now = "192.168.1.1"
        v["driver_label"] = tk.StringVar(value=key_to_label.get(key_now, key_to_label["keenetic"]))
        v["protocol"] = tk.StringVar(value=common.router_protocol(cfg))
        v["host"] = tk.StringVar(value=host_now)
        v["iface"] = tk.StringVar(value=str(cfg.get("router_interface") or "Wireguard0"))
        v["wan"] = tk.StringVar(value=str(cfg.get("router_wan_interface") or ""))
        v["login"] = tk.StringVar(value=str(cfg.get("router_login") or "admin"))
        v["password"] = tk.StringVar(value=str(cfg.get("router_password") or ""))
        v["telnet_port"] = tk.StringVar(value=str(cfg.get("router_telnet_port") or 23))
        v["ssh_port"] = tk.StringVar(value=str(cfg.get("router_ssh_port") or 22))
        v["ssh_key"] = tk.StringVar(value=str(cfg.get("router_ssh_key") or ""))
        v["status_cmd"] = tk.StringVar(value=str(cfg.get("router_status_cmd") or ""))
        v["up_cmd"] = tk.StringVar(value=str(cfg.get("router_up_cmd") or ""))
        v["down_cmd"] = tk.StringVar(value=str(cfg.get("router_down_cmd") or ""))
        v["wan_down_cmd"] = tk.StringVar(value=str(cfg.get("router_wan_down_cmd") or ""))
        v["wan_up_cmd"] = tk.StringVar(value=str(cfg.get("router_wan_up_cmd") or ""))
        v["reboot_cmd"] = tk.StringVar(value=str(cfg.get("router_reboot_cmd") or ""))
        v["found"] = tk.StringVar(value="")
        v["_found_map"] = {}
        v["_found_ips"] = []
        reset_now = str(cfg.get("router_reset_method") or "internet")
        if reset_now not in common.ROUTER_RESET_METHODS:
            reset_now = "internet"
        v["reset_label"] = tk.StringVar(value=common.ROUTER_RESET_LABELS[reset_now])

        # 1) Поиск роутера и автонастройка — пользователю нужны только логин и пароль.
        find_row = tk.Frame(rc, bg=CARD)
        find_row.pack(fill="x", pady=(0, 4))
        find_btn = tk.Button(find_row, text="🔍 Найти роутер и настроить", command=self._settings_find_router,
                             bg=ACCENT, fg="#FFFFFF", activebackground=ACCENT_HOVER,
                             activeforeground="#FFFFFF", disabledforeground="#8B93C7", relief="flat",
                             bd=0, font=(FONT, 10, "bold"), padx=14, pady=5, cursor="hand2",
                             highlightthickness=0)
        find_btn.pack(side="left")
        self._settings_check_label = tk.Label(find_row, text="", bg=CARD, fg=CYAN, font=(FONT, 10),
                                              anchor="w", justify="left", wraplength=self.P(330))
        self._settings_check_label.pack(side="left", padx=(12, 0), fill="x", expand=True)
        wd["find_btn"] = find_btn

        found_row = tk.Frame(rc, bg=CARD)
        found_row.pack(fill="x", pady=3)
        tk.Label(found_row, text="Найденные роутеры", bg=CARD, fg=TEXT_SOFT, width=27, anchor="w",
                 font=(FONT, 10)).pack(side="left")
        found_cb = ttk.Combobox(found_row, textvariable=v["found"], values=[], state="disabled",
                                style="Dark.TCombobox", font=(FONT, 10))
        found_cb.pack(side="left", fill="x", expand=True)
        wd["found"] = found_cb

        def on_found_pick(_event=None):
            ip = (v.get("_found_map") or {}).get(v["found"].get(), "")
            if ip:
                v["host"].set(ip)
                info = (v.get("_found_info") or {}).get(ip) or {}
                hint = router_setup.router_label(info) if info else ip
                lbl = self._settings_check_label
                if lbl is not None:
                    try:
                        lbl.configure(text=f"Выбран {hint}. Введите логин и пароль, затем «Проверить связь и настроить».",
                                      fg=CYAN)
                    except tk.TclError:
                        pass

        found_cb.bind("<<ComboboxSelected>>", on_found_pick)

        wd["host"] = add_entry(rc, "Адрес роутера (IP)", v["host"])
        wd["login"] = add_entry(rc, "Логин", v["login"])
        wd["password"] = add_entry(rc, "Пароль", v["password"], show="•")
        tk.Label(rc, text=("Нажмите «Найти роутер и настроить» — программа сама найдёт роутер в сети, "
                           "определит его тип, VPN- и WAN-интерфейс. Нужны только логин и пароль; "
                           "IP подставляется автоматически."),
                 bg=CARD, fg=MUTED, font=(FONT, 9), anchor="w", justify="left",
                 wraplength=self.P(530)).pack(fill="x", pady=(4, 0))

        adv_state = {"open": False}
        adv_btn = tk.Button(rc, text="▸ Дополнительные настройки (тип, интерфейсы, порты, сброс IP)",
                            command=lambda: toggle_adv(), bg=CARD, fg=TEXT_SOFT,
                            activebackground=CARD_HI, activeforeground=GOLD_SOFT, relief="flat", bd=0,
                            font=(FONT, 9, "bold"), anchor="w", padx=0, pady=4, cursor="hand2",
                            highlightthickness=0)
        adv_btn.pack(fill="x", pady=(6, 0))
        wd["adv_btn"] = adv_btn
        adv = tk.Frame(rc, bg=CARD)

        wd["driver"] = add_combo(adv, "Тип роутера", v["driver_label"],
                                 [key_to_label[k] for k in common.ROUTER_DRIVERS])
        wd["protocol"] = add_combo(adv, "Протокол управления", v["protocol"], ["telnet", "ssh"])
        wd["iface"] = add_entry(adv, "VPN-интерфейс", v["iface"])
        wd["wan"] = add_entry(adv, "WAN-интерфейс (для сброса интернета)", v["wan"])
        wd["reset_method"] = add_combo(adv, "Сброс IP на роутере", v["reset_label"],
                                       [common.ROUTER_RESET_LABELS[k] for k in common.ROUTER_RESET_METHODS])
        wd["telnet_port"] = add_entry(adv, "Telnet-порт (Keenetic)", v["telnet_port"])
        wd["ssh_port"] = add_entry(adv, "SSH-порт", v["ssh_port"])
        wd["ssh_key"] = add_entry(adv, "SSH-ключ (путь, необязательно)", v["ssh_key"])
        wd["status_cmd"] = add_entry(adv, "Команда статуса (SSH)", v["status_cmd"])
        wd["up_cmd"] = add_entry(adv, "Команда включения (SSH)", v["up_cmd"])
        wd["down_cmd"] = add_entry(adv, "Команда выключения (SSH)", v["down_cmd"])
        wd["wan_down_cmd"] = add_entry(adv, "Команда WAN down (SSH)", v["wan_down_cmd"])
        wd["wan_up_cmd"] = add_entry(adv, "Команда WAN up (SSH)", v["wan_up_cmd"])
        wd["reboot_cmd"] = add_entry(adv, "Команда перезагрузки (SSH)", v["reboot_cmd"])

        tk.Label(adv, text=("Keenetic/Netcraze — telnet (порт 23) или SSH, интерфейс как в веб-интерфейсе "
                            "(например Wireguard0). OpenWrt/ImmortalWrt — SSH, имя интерфейса из "
                            "/etc/config/network (например wg0). «Другой роутер» — свои SSH-команды: статус "
                            "должен выводить up/down, on/off, 1/0 или JSON с \"up\".\n"
                            "Сброс IP: «Переподключение интернета» — одно переподключение WAN; «Перезагрузка "
                            "роутера» — если провайдер возвращает тот же IP; «Переподключение, при том же IP — "
                            "перезагрузка» — авто. WAN-интерфейс можно оставить пустым (Keenetic: определится "
                            "сам, OpenWrt: wan). Программа не меняет настройки роутера (WAN, ключи, конфиг VPN) — "
                            "только включает/выключает интерфейсы, переподключает WAN и перезагружает роутер."),
                 bg=CARD, fg=MUTED, font=(FONT, 9), anchor="w", justify="left",
                 wraplength=self.P(530)).pack(fill="x", pady=(8, 0))

        chk_row = tk.Frame(rc, bg=CARD)
        chk_row.pack(fill="x", pady=(6, 0))
        chk_btn = tk.Button(chk_row, text="Проверить связь и настроить", command=self._settings_check_router,
                            bg=CARD_HI, fg=TEXT, activebackground="#243066", activeforeground=GOLD_SOFT,
                            disabledforeground="#5F6E9E", relief="flat", bd=0, font=(FONT, 10, "bold"),
                            padx=14, pady=5, cursor="hand2", highlightthickness=0)
        chk_btn.pack(side="left")
        tk.Label(chk_row, text="Вход по логину и паролю, определение интерфейсов и проверка VPN.",
                 bg=CARD, fg=MUTED, font=(FONT, 9), anchor="w").pack(side="left", padx=(12, 0))
        wd["check_btn"] = chk_btn

        def toggle_adv(force_open: bool | None = None) -> None:
            want = (not adv_state["open"]) if force_open is None else bool(force_open)
            adv_state["open"] = want
            if want:
                adv.pack(fill="x", pady=(2, 0))
                adv_btn.configure(text="▾ Дополнительные настройки (скрыть)")
            else:
                adv.pack_forget()
                adv_btn.configure(text="▸ Дополнительные настройки (тип, интерфейсы, порты, сброс IP)")

        # --- карточка резервной подписки ---
        rc2 = tk.Frame(inner, bg=CARD, highlightbackground=CARD_BORDER, highlightthickness=1, padx=16, pady=10)
        rc2.pack(fill="x", padx=16, pady=(0, 8))
        tk.Label(rc2, text="РЕЗЕРВНАЯ (ЛИЧНАЯ) ПОДПИСКА", bg=CARD, fg=MUTED, font=(FONT, 10, "bold"),
                 anchor="w").pack(fill="x", pady=(0, 4))
        reserve_now = [str(u) for u in (cfg.get("reserve_subscription_urls") or []) if str(u).strip()]
        v["reserve_urls"] = tk.StringVar(value=" ".join(reserve_now))
        wd["reserve_urls"] = add_entry(rc2, "Ссылка из Happ / 3x-ui", v["reserve_urls"])
        tk.Label(rc2, text=("Используется только если бесплатные серверы не сработали. Вставьте ссылку "
                            "подписки из Happ (несколько ссылок — через пробел). Ссылка хранится только "
                            "в вашем config.json и не попадает в логи. Пусто — резерв не используется."),
                 bg=CARD, fg=MUTED, font=(FONT, 9), anchor="w", justify="left",
                 wraplength=self.P(530)).pack(fill="x", pady=(4, 0))

        # --- карточка автосброса лимита OpenCode ---
        ac = tk.Frame(inner, bg=CARD, highlightbackground=CARD_BORDER, highlightthickness=1, padx=16, pady=10)
        ac.pack(fill="x", padx=16, pady=(0, 8))
        tk.Label(ac, text="АВТОСБРОС ЛИМИТА OPENCODE", bg=CARD, fg=MUTED, font=(FONT, 10, "bold"),
                 anchor="w").pack(fill="x", pady=(0, 4))
        v["autopilot"] = tk.BooleanVar(value=bool(cfg.get("autopilot_enabled", True)))
        wd["autopilot_cb"] = ttk.Checkbutton(
            ac, text="Автоматически сбрасывать лимит DeepSeek V4.1 Flash 1214 Free",
            variable=v["autopilot"], style="Dark.TCheckbutton")
        wd["autopilot_cb"].pack(anchor="w", pady=(2, 0))
        tk.Label(ac, text=("Программа следит за логом OpenCode. При ошибке «Free usage limit reached» "
                           "меняет IP (сначала переподключением роутера, затем через локальный прокси), "
                           "перезапускает службу OpenCode и повторно отправляет последний запрос. "
                           "Логины, ссылки и тексты запросов в журнал не пишутся. Журнал: "
                           "logs/autopilot.log в папке данных."),
                 bg=CARD, fg=MUTED, font=(FONT, 9), anchor="w", justify="left",
                 wraplength=self.P(530)).pack(fill="x", pady=(4, 0))

        # --- карточка обновлений ---
        uc = tk.Frame(inner, bg=CARD, highlightbackground=CARD_BORDER, highlightthickness=1, padx=16, pady=10)
        uc.pack(fill="x", padx=16, pady=(0, 8))
        tk.Label(uc, text="ОБНОВЛЕНИЯ (GITHUB RELEASES)", bg=CARD, fg=MUTED, font=(FONT, 10, "bold"),
                 anchor="w").pack(fill="x", pady=(0, 4))
        v["update_repo"] = tk.StringVar(value=str(cfg.get("update_repo") or ""))
        wd["update_repo"] = add_entry(uc, "Репозиторий (owner/repo)", v["update_repo"])
        v["auto_update"] = tk.BooleanVar(value=bool(cfg.get("auto_update", True)))
        wd["auto_cb"] = ttk.Checkbutton(uc, text="Проверять обновления автоматически",
                                        variable=v["auto_update"], style="Dark.TCheckbutton")
        wd["auto_cb"].pack(anchor="w", pady=(6, 0))
        tk.Label(uc, text=("Windows: при каждом открытии программы, если вышла новая версия, появляется окно "
                           "«Обновить / Позже». Linux: обновление скачивается и ставится само, программа "
                           "перезапускается. Пустое поле — используется репозиторий из сборки (CI)."),
                 bg=CARD, fg=MUTED, font=(FONT, 9), anchor="w", justify="left",
                 wraplength=self.P(530)).pack(fill="x", pady=(4, 0))

        # --- кнопки ---
        btns = tk.Frame(win, bg=BG, padx=16, pady=10)
        btns.pack(fill="x")
        tk.Button(btns, text="Отмена", command=self._close_settings, bg=CARD_HI, fg=TEXT,
                  activebackground="#243066", activeforeground=GOLD_SOFT, relief="flat", bd=0,
                  font=(FONT, 10, "bold"), padx=18, pady=6, cursor="hand2",
                  highlightthickness=0).pack(side="right", padx=(8, 0))
        tk.Button(btns, text="Сохранить", command=self._save_settings, bg=ACCENT, fg="#FFFFFF",
                  activebackground=ACCENT_HOVER, activeforeground="#FFFFFF", relief="flat", bd=0,
                  font=(FONT, 10, "bold"), padx=20, pady=6, cursor="hand2",
                  highlightthickness=0).pack(side="right")

        syncing = {"busy": False}

        def sync(*_args):
            if syncing["busy"]:
                return
            syncing["busy"] = True
            try:
                key = label_to_key.get(v["driver_label"].get(), "keenetic")
                proto_cb = wd["protocol"]
                busy = bool(self._settings_busy)
                if key == "none":
                    proto_cb.configure(state="disabled")
                    wd["reset_method"].configure(state="disabled")
                    for name in ("host", "iface", "wan", "login", "password", "ssh_key", "telnet_port",
                                 "ssh_port", "status_cmd", "up_cmd", "down_cmd", "wan_down_cmd",
                                 "wan_up_cmd", "reboot_cmd"):
                        wd[name].configure(state="disabled")
                    wd["find_btn"].configure(state="disabled")
                    wd["found"].configure(state="disabled")
                    wd["check_btn"].configure(state="disabled")
                    return
                if key == "keenetic":
                    proto_cb.configure(state="readonly")
                    proto = v["protocol"].get() if v["protocol"].get() in ("telnet", "ssh") else "telnet"
                    if v["protocol"].get() != proto:
                        v["protocol"].set(proto)
                else:
                    v["protocol"].set("ssh")
                    proto_cb.configure(state="disabled")
                    proto = "ssh"
                for name in ("host", "iface", "wan", "login", "password"):
                    wd[name].configure(state="normal")
                wd["reset_method"].configure(state="readonly")
                wd["telnet_port"].configure(state="normal" if (key == "keenetic" and proto == "telnet")
                                            else "disabled")
                for name in ("ssh_port", "ssh_key"):
                    wd[name].configure(state="normal" if proto == "ssh" else "disabled")
                for name in ("status_cmd", "up_cmd", "down_cmd", "wan_down_cmd", "wan_up_cmd",
                             "reboot_cmd"):
                    wd[name].configure(state="normal" if key == "ssh" else "disabled")
                wd["find_btn"].configure(state="disabled" if busy else "normal")
                wd["found"].configure(state="readonly" if (v.get("_found_ips") and not busy) else "disabled")
                wd["check_btn"].configure(state="disabled" if busy else "normal")
            finally:
                syncing["busy"] = False

        v["driver_label"].trace_add("write", sync)
        v["protocol"].trace_add("write", sync)
        self._settings_sync = sync
        sync()

        # Ограничиваем высоту области карточек высотой экрана; если всё помещается —
        # прокрутка не нужна (scrollregion = размер содержимого).
        win.update_idletasks()
        inner_w, inner_h = inner.winfo_reqwidth(), inner.winfo_reqheight()
        max_body_h = max(240, win.winfo_screenheight() - 280)
        body_h = min(inner_h, max_body_h)
        body.configure(width=inner_w, height=body_h, scrollregion=(0, 0, inner_w, inner_h))
        body.itemconfigure(inner_id, width=inner_w)
        if inner_h > body_h + 2:
            sb.pack(side="right", fill="y")
            body.configure(yscrollcommand=sb.set)
            win.bind("<MouseWheel>", _settings_on_wheel)
            win.bind("<Button-4>", lambda e: _settings_scroll(-1))
            win.bind("<Button-5>", lambda e: _settings_scroll(1))

        win.protocol("WM_DELETE_WINDOW", self._close_settings)
        win.bind("<Escape>", lambda e: self._close_settings())
        win.update_idletasks()
        try:
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
            rw, rh = self.root.winfo_width(), self.root.winfo_height()
            ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            x = max(0, min(sw - ww, rx + (rw - ww) // 2))
            y = max(0, min(sh - wh, ry + (rh - wh) // 2))
            win.geometry(f"+{x}+{y}")
            win.lift()
            win.focus_force()
        except tk.TclError:
            pass

    def _collect_settings(self) -> dict:
        """Собирает значения из окна настроек в словарь config.json (с проверкой)."""
        v = self._settings_vars
        if not v:
            raise ValueError("окно настроек закрыто")
        key_to_label = dict(common.ROUTER_DRIVER_LABELS)
        label_to_key = {label: key for key, label in key_to_label.items()}
        key = label_to_key.get(v["driver_label"].get(), "keenetic")
        cand = dict(self.cfg)
        cand["router_driver"] = key
        proto = v["protocol"].get() if v["protocol"].get() in ("telnet", "ssh") else "telnet"
        if key in ("openwrt", "ssh"):
            proto = "ssh"
        cand["router_protocol"] = proto
        for name, cfg_key in (("host", "router_host"), ("iface", "router_interface"),
                              ("wan", "router_wan_interface"),
                              ("login", "router_login"), ("ssh_key", "router_ssh_key"),
                              ("status_cmd", "router_status_cmd"), ("up_cmd", "router_up_cmd"),
                              ("down_cmd", "router_down_cmd"),
                              ("wan_down_cmd", "router_wan_down_cmd"),
                              ("wan_up_cmd", "router_wan_up_cmd"),
                              ("reboot_cmd", "router_reboot_cmd")):
            cand[cfg_key] = v[name].get().strip()
        reset_label = v["reset_label"].get() if "reset_label" in v else ""
        reset_method = next((k for k, label in common.ROUTER_RESET_LABELS.items()
                             if label == reset_label), "internet")
        cand["router_reset_method"] = reset_method
        cand["router_password"] = v["password"].get()
        for name, cfg_key, default in (("telnet_port", "router_telnet_port", 23),
                                       ("ssh_port", "router_ssh_port", 22)):
            try:
                cand[cfg_key] = max(1, min(65535, int(str(v[name].get()).strip() or default)))
            except ValueError:
                cand[cfg_key] = default
        reserve_raw = v["reserve_urls"].get() if "reserve_urls" in v else ""
        reserve_list: list[str] = []
        for line in str(reserve_raw).replace(",", " ").split():
            item = line.strip()
            if not item:
                continue
            if not item.lower().startswith(("http://", "https://")):
                raise ValueError("Ссылка резервной подписки должна начинаться с http:// или https://")
            if item not in reserve_list:
                reserve_list.append(item)
        cand["reserve_subscription_urls"] = reserve_list
        cand["update_repo"] = v["update_repo"].get().strip()
        cand["auto_update"] = bool(v["auto_update"].get())
        if "autopilot" in v:
            cand["autopilot_enabled"] = bool(v["autopilot"].get())
        if key != "none":
            if not cand["router_host"]:
                raise ValueError("Укажите адрес роутера.")
            if not cand["router_login"]:
                raise ValueError("Укажите логин роутера.")
            if cand["router_protocol"] == "ssh" and not (cand["router_password"] or cand["router_ssh_key"]):
                raise ValueError("Для SSH укажите пароль или путь к SSH-ключу.")
            if cand["router_protocol"] == "telnet" and not cand["router_password"]:
                raise ValueError("Для telnet укажите пароль роутера.")
            if key == "ssh" and not (cand["router_status_cmd"] and cand["router_up_cmd"]
                                     and cand["router_down_cmd"]):
                raise ValueError("Для «Другого роутера» задайте все три SSH-команды: статус, включение, выключение.")
        if cand["update_repo"]:
            import re as _re
            slug = _re.sub(r"^https?://github\.com/", "", cand["update_repo"], flags=_re.I).strip("/")
            if not _re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
                raise ValueError("Репозиторий обновлений указывается как owner/repo (например ivanov/ip-changer).")
            cand["update_repo"] = slug
        # Сохраняем изменённые поля активного роутера в список профилей routers[],
        # чтобы load_config() не затёр их старым профилем.
        cand = common.update_active_router_profile(cand)
        return cand

    def _set_settings_busy(self, busy: bool, text: str | None = None) -> None:
        """Блокирует кнопки настроек роутера на время поиска/проверки и обновляет подпись."""
        self._settings_busy = bool(busy)
        lbl = self._settings_check_label
        if lbl is not None:
            try:
                if text is not None:
                    lbl.configure(text=text, fg=CYAN)
            except tk.TclError:
                pass
        cb = getattr(self, "_settings_sync", None)
        if callable(cb):
            try:
                cb()
            except Exception:
                pass

    def _settings_find_router(self) -> None:
        """Ищет роутеры в локальной сети и сразу настраивает выбранный (если есть логин/пароль)."""
        if self._settings_win is None or self._settings_busy:
            return
        v = self._settings_vars
        if not v:
            return
        login = v["login"].get().strip()
        password = v["password"].get()
        ssh_key = v["ssh_key"].get().strip() if "ssh_key" in v else ""
        host = v["host"].get().strip()
        base_cfg = dict(self.cfg)
        self._set_settings_busy(True, "Ищу роутеры в локальной сети…")

        def progress(text: str) -> None:
            self.q.put(("router_setup", {"progress": text}))

        def worker():
            try:
                routers = router_setup.discover_routers(progress=progress)
            except Exception as exc:
                log.info("Поиск роутеров не удался: %s", str(exc)[:160])
                routers = []
            chosen = None
            if routers:
                # Если введённый адрес есть среди найденных — берём его, иначе лучший.
                chosen = next((r for r in routers if r.get("ip") == host), None) or routers[0]
                host_use = chosen["ip"]
            else:
                host_use = host
            data: dict = {"routers": routers, "host": host_use, "found": chosen, "check": False}
            if host_use and login and (password or ssh_key):
                probe = dict(base_cfg)
                probe.update({"router_host": host_use, "router_login": login,
                              "router_password": password, "router_ssh_key": ssh_key})
                if chosen and chosen.get("driver") == "openwrt":
                    probe["router_protocol"] = "ssh"
                data["setup"] = router_setup.auto_configure_router(
                    probe, host=host_use, routers=routers, progress=progress)
            else:
                data["need_creds"] = True
            self.q.put(("router_setup", data))

        threading.Thread(target=worker, name="RouterDiscovery", daemon=True).start()

    def _apply_router_fields(self, setup: dict) -> bool:
        """Переносит результат автонастройки в поля окна настроек. Пароли не трогает."""
        if not setup or not setup.get("ok") or not setup.get("fields"):
            return False
        fields = setup.get("fields") or {}
        v = self._settings_vars
        if not v:
            return False
        key_to_label = dict(common.ROUTER_DRIVER_LABELS)
        drv = fields.get("router_driver")
        if drv in key_to_label and "driver_label" in v:
            v["driver_label"].set(key_to_label[drv])
        if fields.get("router_protocol") in ("telnet", "ssh") and "protocol" in v:
            v["protocol"].set(fields["router_protocol"])
        mapping = {"router_host": "host", "router_interface": "iface",
                   "router_wan_interface": "wan", "router_telnet_port": "telnet_port",
                   "router_ssh_port": "ssh_port"}
        for key, vname in mapping.items():
            if vname in v and fields.get(key) not in (None, ""):
                v[vname].set(str(fields[key]))
        cb = getattr(self, "_settings_sync", None)
        if callable(cb):
            try:
                cb()
            except Exception:
                pass
        return True

    def _on_router_setup(self, data: dict) -> None:
        """Результат поиска роутера / проверки связи (приходит из рабочего потока)."""
        if "progress" in data and "routers" not in data and "setup" not in data:
            lbl = self._settings_check_label
            if lbl is not None and self._settings_win is not None:
                try:
                    lbl.configure(text=str(data.get("progress") or ""), fg=CYAN)
                except tk.TclError:
                    pass
            return
        win = self._settings_win
        v = self._settings_vars
        if win is None or not v:
            self._settings_busy = False
            return
        routers = data.get("routers")
        if isinstance(routers, list):
            v["_found_ips"] = [str(r.get("ip") or "") for r in routers if r.get("ip")]
            v["_found_info"] = {str(r.get("ip")): r for r in routers}
            v["_found_map"] = {str(r.get("label") or ""): str(r.get("ip") or "") for r in routers}
            cb = self._settings_widgets.get("found")
            if cb is not None:
                try:
                    cb.configure(values=[str(r.get("label") or r.get("ip")) for r in routers])
                except tk.TclError:
                    pass
        chosen = data.get("found")
        if isinstance(chosen, dict) and chosen.get("ip"):
            v["host"].set(str(chosen["ip"]))
            v["found"].set(str(chosen.get("label") or router_setup.router_label(chosen)))
        setup = data.get("setup")
        applied = self._apply_router_fields(setup) if setup else False
        text = ""
        color = CYAN
        if setup:
            ok = bool(setup.get("ok")) and applied
            text = str(setup.get("message") or ("Роутер настроен." if ok else "Не удалось настроить роутер."))
            if ok:
                color = GOLD if setup.get("warn") else GREEN_DARK
                if data.get("check"):
                    self._append_log("ok", "Роутер: " + text)
            else:
                color = "#FCA5A5"
        elif data.get("need_creds"):
            if isinstance(chosen, dict):
                text = (f"Найден: {chosen.get('label')}. Введите логин и пароль и нажмите "
                        "«Проверить связь и настроить».")
            else:
                text = ("Роутеры в сети не найдены. Проверьте Wi-Fi/кабель или введите IP роутера "
                        "вручную и нажмите «Проверить связь и настроить».")
                color = GOLD
        self._set_settings_busy(False, text or "")
        lbl = self._settings_check_label
        if lbl is not None:
            try:
                lbl.configure(fg=color)
            except tk.TclError:
                pass

    def _settings_check_router(self) -> None:
        if self._settings_win is None or self._settings_busy:
            return
        try:
            cand = self._collect_settings()
        except ValueError as exc:
            self._on_settings_check({"text": str(exc), "ok": False})
            return
        driver = cand.get("router_driver")
        if driver == "none":
            self._on_settings_check({"text": "Режим «Только ПК»: роутер не используется, VPN только на компьютере.",
                                     "ok": True})
            return
        self._set_settings_busy(True, "Проверяю роутер и настраиваю подключение…")
        snapshot = dict(cand)

        def worker():
            if driver in ("keenetic", "openwrt"):
                try:
                    res = router_setup.auto_configure_router(snapshot, host=snapshot.get("router_host"))
                except Exception as exc:
                    res = {"ok": False, "message": f"Ошибка проверки: {str(exc)[:220]}", "fields": {}}
                if res.get("ok"):
                    merged = dict(snapshot)
                    merged.update(res.get("fields") or {})
                    try:
                        st = common.router_status(merged)
                        state = "VPN включён" if st.get("on") else "VPN выключен"
                        iface = merged.get("router_interface") or "-"
                        res["message"] = (f"Связь есть: {state} (VPN-интерфейс {iface}). "
                                          + (res.get("message") or ""))
                    except Exception as exc:
                        # Вход выполнен и роутер распознан, но состояние VPN-интерфейса
                        # прочитать не удалось — показываем предупреждение, не теряя настройки.
                        res["warn"] = str(exc)[:180]
                        res["message"] = ((res.get("message") or "")
                                          + f" Проверка VPN: {str(exc)[:180]}")
                self.q.put(("router_setup", {"setup": res, "check": True}))
                return
            # «Другой роутер» — только проверка связи по заданным SSH-командам.
            try:
                st = common.router_status(snapshot)
                state = "VPN включён" if st.get("on") else "VPN выключен"
                text = f"Связь есть: {state} (VPN-интерфейс {snapshot.get('router_interface')})."
                self.q.put(("settings_check", {"text": text, "ok": True}))
            except Exception as exc:
                self.q.put(("settings_check", {"text": f"Нет связи: {str(exc)[:220]}", "ok": False}))

        threading.Thread(target=worker, name="SettingsCheck", daemon=True).start()

    def _on_settings_check(self, data: dict) -> None:
        lbl = self._settings_check_label
        if lbl is None or self._settings_win is None:
            self._settings_busy = False
            return
        try:
            lbl.configure(text=str(data.get("text") or ""), fg=GREEN_DARK if data.get("ok") else "#FCA5A5")
        except tk.TclError:
            pass
        # Сообщение пришло из рабочего потока — снимаем блокировку кнопок.
        self._set_settings_busy(False)

    # ------------------------------------------------------------------
    # Фоновая автонастройка роутера (логин/пароль уже сохранены)
    # ------------------------------------------------------------------
    def _maybe_autoconfigure_router(self, announce: bool = False, reset: bool = False) -> None:
        """Сама определяет тип роутера и интерфейсы, если они ещё не настроены.

        Запускается после сохранения настроек и при старте программы. Пользователю
        достаточно ввести логин и пароль — VPN- и WAN-интерфейс подставятся сами.
        """
        if self._destroyed or self._quitting or self._router_autoconfig_running:
            return
        if reset:
            self._router_autoconfig_tried = False
        if self._router_autoconfig_tried:
            return
        cfg = self.cfg
        driver = common.router_driver(cfg)
        if driver not in ("keenetic", "openwrt"):
            return
        if not (cfg.get("router_host") and cfg.get("router_login")
                and (cfg.get("router_password") or cfg.get("router_ssh_key"))):
            return
        looks_unconfigured = (not cfg.get("router_wan_interface")
                              or (driver == "openwrt"
                                  and str(cfg.get("router_interface") or "Wireguard0") == "Wireguard0"))
        if not looks_unconfigured:
            return
        self._router_autoconfig_tried = True
        self._router_autoconfig_running = True
        snapshot = dict(cfg)

        def worker():
            try:
                res = router_setup.auto_configure_router(snapshot, host=snapshot.get("router_host"))
            except Exception as exc:
                res = {"ok": False, "message": str(exc)[:200], "fields": {}}
            finally:
                self._router_autoconfig_running = False
            out = dict(res or {})
            out["announce"] = bool(announce)
            self.q.put(("router_autoconfig", out))

        threading.Thread(target=worker, name="RouterAutoConfig", daemon=True).start()

    def _on_router_autoconfig(self, data: dict) -> None:
        if self._destroyed or self._quitting:
            return
        res = data or {}
        if not res.get("ok") or not res.get("fields"):
            msg = str(res.get("message") or "").strip()
            if msg:
                log.info("Автонастройка роутера: %s", msg)
                if res.get("announce"):
                    self._append_log("warn", "Роутер: " + msg)
            return
        fields = res.get("fields") or {}
        cfg = dict(self.cfg)
        changed = False
        for key, value in fields.items():
            if value not in (None, "") and cfg.get(key) != value:
                cfg[key] = value
                changed = True
        cfg = common.update_active_router_profile(cfg)
        try:
            common.save_config(cfg)
            new_cfg = common.load_config()
        except Exception:
            log.exception("Не удалось сохранить автонастройки роутера")
            return
        self.cfg.clear()
        self.cfg.update(new_cfg)
        try:
            self.backend.update_config(new_cfg)
        except Exception:
            log.exception("Не удалось применить автонастройки роутера")
        if changed or res.get("announce"):
            parts: list[str] = []
            if new_cfg.get("router_interface"):
                parts.append(f"VPN-интерфейс {new_cfg['router_interface']}")
            if new_cfg.get("router_wan_interface"):
                parts.append(f"WAN {new_cfg['router_wan_interface']}")
            drv = common.ROUTER_DRIVER_LABELS.get(common.router_driver(new_cfg), "")
            tail = f" ({', '.join(parts)})" if parts else ""
            self._append_log("ok", f"Роутер настроен автоматически: {drv}{tail}.")
            log.info("Роутер настроен автоматически: %s%s", drv, tail)
        self._schedule_redraw()

    def _save_settings(self) -> None:
        try:
            cand = self._collect_settings()
        except ValueError as exc:
            messagebox.showwarning("Настройки", str(exc), parent=self._settings_win or self.root)
            return
        try:
            common.save_config(cand)
            new_cfg = common.load_config()
        except Exception as exc:
            log.exception("Не удалось сохранить настройки")
            messagebox.showerror("Настройки", f"Не удалось сохранить config.json:\n{exc}",
                                 parent=self._settings_win or self.root)
            return
        self._close_settings()
        self.cfg.clear()
        self.cfg.update(new_cfg)
        try:
            self.backend.update_config(new_cfg)
        except Exception:
            log.exception("Не удалось применить настройки")
        try:
            self._sync_autopilot(restart=True)
        except Exception:
            log.exception("Не удалось применить настройку автосброса лимита OpenCode")
        drv = common.router_driver(self.cfg)
        reserve_n = len([u for u in (self.cfg.get("reserve_subscription_urls") or []) if str(u).strip()])
        self._append_log("ok", f"Настройки сохранены (роутер: {common.ROUTER_DRIVER_LABELS.get(drv, drv)}; "
                               f"резервная подписка: {'задана' if reserve_n else 'не задана'}).")
        self._schedule_redraw()
        # Если тип/интерфейсы ещё не определены — донастроим роутер в фоне
        # (пользователю достаточно было ввести логин и пароль).
        try:
            self._maybe_autoconfigure_router(announce=True, reset=True)
        except Exception:
            log.debug("фоновая автонастройка роутера не запущена", exc_info=True)
        try:
            if not self.state.get("busy"):
                self.backend.start_refresh()
        except Exception:
            log.debug("refresh после сохранения настроек не запущен", exc_info=True)

    def _open_logs(self) -> None:
        try:
            common.open_folder(common.log_dir())
        except Exception:
            log.exception("Не удалось открыть папку с логами")

    def _show_window(self) -> None:
        if self._destroyed:
            return
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        except tk.TclError:
            pass

    def _on_close(self) -> None:
        if self._quitting or self._destroyed:
            return
        if self.icon is None:
            # Трея нет (например, на Linux без системного лотка) — закрытие окна
            # должно завершать программу, иначе окно было бы не вернуть.
            self._request_quit()
            return
        try:
            self.root.withdraw()
        except tk.TclError:
            return
        if not self._hidden_tip_shown:
            self._hidden_tip_shown = True
            self._notify_tray(APP_TITLE, f"Программа свёрнута в трей.\n{self.hotkey_text} — сменить IP.\n"
                                         "Выход — через меню значка возле часов.")

    # ------------------------------------------------------------------
    # Трей
    # ------------------------------------------------------------------
    def _tray_change_text(self, item=None) -> str:
        if self.state.get("busy"):
            return "Выполняю…"
        mode = {"router": "переподключить интернет", "direct": "напрямую"}.get(
            str(self.state.get("change_mode")), "двойной VPN")
        return f"Сменить IP ({mode})  ({self.hotkey_text})"

    def _tray_router_text(self, item=None) -> str:
        if not common.router_enabled(self.cfg):
            return "Настроить роутер…"
        if self.state.get("busy"):
            return "VPN роутера…"
        ron = self.state.get("router_on")
        if ron is True:
            return f"Выключить VPN роутера  ({self.hotkey_router_text})"
        if ron is False:
            return f"Включить VPN роутера  ({self.hotkey_router_text})"
        return f"VPN роутера  ({self.hotkey_router_text})"

    def _tray_status_text(self, item=None) -> str:
        st = self.state
        ip = st.get("public_ip") or "…"
        pc = "вкл" if st.get("pc_connected") else "выкл"
        ron = st.get("router_on")
        rtxt = "вкл" if ron is True else ("выкл" if ron is False else "?")
        return f"IP: {ip}  ·  VPN ПК: {pc}  ·  роутер: {rtxt}"

    def _notify_tray(self, title: str, msg: str) -> None:
        if self.icon is None or not self.cfg.get("notifications", True):
            return
        icon = self.icon

        def send():
            time.sleep(0.15)
            try:
                icon.notify(msg, title)
            except Exception:
                log.debug("tray notify failed", exc_info=True)
        threading.Thread(target=send, name="TrayNotify", daemon=True).start()

    def _setup_tray(self) -> None:
        try:
            self._setup_tray_inner()
        except Exception:
            # Без трея программа продолжает работать обычным окном
            log.warning("Значок в трее недоступен — работаю без него", exc_info=True)
            self.icon = None
            self._tray_thread = None

    def _setup_tray_inner(self) -> None:
        import pystray
        from PIL import Image
        ico = getattr(self, "_ico", "")
        if not ico or not os.path.isfile(ico):
            ico = resource_path("assets/app.ico")
        if not os.path.isfile(ico):
            ico = os.path.join(common.app_dir(), "assets", "app.ico")
        try:
            image = Image.open(ico)
            try:
                image.size = max(image.ico.sizes())
            except Exception:
                pass
            image = image.convert("RGBA")
        except Exception:
            image = Image.new("RGBA", (64, 64), (79, 70, 229, 255))
        app = self

        def post(action: str):
            return lambda icon, item: app.q.put(("tray", {"action": action}))

        def back_enabled(item=None) -> bool:
            return not bool(app.state.get("busy")) and not app._quitting

        def disconnect_enabled(item=None) -> bool:
            st = app.state
            return ((not bool(st.get("busy"))) and
                    (bool(st.get("pc_connected")) or st.get("router_on") is True
                     or bool(st.get("router_auto_on"))))

        def mode_enabled(item=None) -> bool:
            return back_enabled(item) and common.router_enabled(app.cfg)

        menu = pystray.Menu(
            pystray.MenuItem("Открыть окно", post("show"), default=True),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda item: app._tray_change_text(), post("change"), enabled=back_enabled),
            pystray.MenuItem(
                "Способ смены IP",
                pystray.Menu(
                    pystray.MenuItem("Двойной VPN (через VPN роутера)", post("mode_double"),
                                     checked=lambda item: app.state.get("change_mode") == "double",
                                     radio=True, enabled=mode_enabled),
                    pystray.MenuItem("Напрямую (без VPN роутера)", post("mode_direct"),
                                     checked=lambda item: app.state.get("change_mode") == "direct",
                                     radio=True, enabled=mode_enabled),
                    pystray.MenuItem("Переподключить интернет (главный способ, без VPN)",
                                     post("mode_router"),
                                     checked=lambda item: app.state.get("change_mode") == "router",
                                     radio=True, enabled=mode_enabled),
                ),
            ),
            pystray.MenuItem(lambda item: "Возвращаю…" if app.state.get("busy")
                             else "Вернуть основной IP (выключить VPN)",
                             post("disconnect"), enabled=disconnect_enabled),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda item: app._tray_router_text(), post("router"), enabled=back_enabled),
            pystray.MenuItem(lambda item: app._tray_status_text(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Обновить статус", post("refresh"), enabled=back_enabled),
            pystray.MenuItem("Настройки…", post("settings")),
            pystray.MenuItem("Проверить обновления", post("updates")),
            pystray.MenuItem("Открыть папку с логами", post("logs")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Выход", post("quit")),
        )
        self.icon = pystray.Icon(APP_NAME, image, APP_TITLE, menu=menu)
        self._tray_thread = threading.Thread(target=self._run_tray, name="TrayIcon", daemon=True)
        self._tray_thread.start()
        self._update_tray_title()

    def _run_tray(self) -> None:
        try:
            self.icon.run()
        except Exception:
            log.exception("Ошибка значка в трее")

    def _update_tray_title(self) -> None:
        if self._destroyed or self.icon is None:
            return
        st = self.state
        ip = st.get("public_ip") or "…"
        pc = "вкл" if st.get("pc_connected") else "выкл"
        ron = st.get("router_on")
        rtxt = "вкл" if ron is True else ("выкл" if ron is False else "?")
        title = f"{APP_TITLE} · IP {ip} · VPN ПК: {pc} · роутер: {rtxt}"
        if title == self._tray_title:
            return
        now = time.monotonic()
        if now - self._tray_title_at < 0.9:
            if not self._tray_title_pending:
                self._tray_title_pending = True
                try:
                    self.root.after(950, self._flush_tray_title)
                except tk.TclError:
                    pass
            return
        self._apply_tray_title(title)

    def _flush_tray_title(self) -> None:
        self._tray_title_pending = False
        self._update_tray_title()

    def _apply_tray_title(self, title: str) -> None:
        self._tray_title = title
        self._tray_title_at = time.monotonic()
        try:
            self.icon.title = title
        except Exception:
            log.debug("tray title failed", exc_info=True)

    # ------------------------------------------------------------------
    # Горячие клавиши
    # ------------------------------------------------------------------
    def _setup_hotkeys(self) -> None:
        specs = (
            (self.cfg.get("hotkey"), "change", "смены IP"),
            (self.cfg.get("hotkey_router"), "router", "VPN роутера"),
        )
        if not common.IS_WINDOWS:
            # Linux/macOS: глобальные горячие клавиши требуют прав/сайдкаров,
            # поэтому вешаем те же сочетания на окно программы (работают, когда
            # окно в фокусе); в трее и кнопками всё доступно всегда.
            for spec, action, what in specs:
                seq = common.tk_hotkey_sequence(spec)
                if not seq:
                    continue
                try:
                    self.root.bind_all(seq, lambda e, a=action: (self.q.put(("tray", {"action": a})), "break")[1])
                except tk.TclError as exc:
                    msg = f"Не удалось назначить клавишу для {what} ({spec!r}): {exc}"
                    log.warning(msg)
                    self._append_log("warn", msg)
            return
        for spec, action, what in specs:
            if not str(spec or "").strip():
                continue
            try:
                mods, vk, text = parse_hotkey(spec)
            except Exception as exc:
                msg = f"Горячая клавиша для {what} задана неверно ({spec!r}): {exc}"
                log.warning(msg)
                self._append_log("warn", msg)
                continue
            lst = HotkeyListener(mods, vk, (lambda a=action: self.q.put(("tray", {"action": a}))))
            lst.start()
            lst.ready.wait(3.0)
            if lst.registered:
                self._hotkeys.append(lst)
            else:
                msg = (f"Не удалось занять клавишу {text} ({lst.error or 'занята другой программой'}). "
                       "Пользуйтесь окном, треем или измените настройку в config.json.")
                log.warning(msg)
                self._append_log("warn", msg)

    # ------------------------------------------------------------------
    # Запуск и завершение
    # ------------------------------------------------------------------
    def start(self) -> None:
        self.root.deiconify()
        self._draw()
        self._setup_tray()
        self._setup_hotkeys()
        self._poll()
        try:
            self.root.after(55, self._anim_tick)
        except tk.TclError:
            pass
        try:
            self.root.after(100, self._bootstrap)
        except tk.TclError:
            pass

    def _bootstrap(self) -> None:
        if self._destroyed or self._quitting:
            return
        try:
            self.backend.start_refresh()
        except Exception:
            log.exception("Не удалось запустить первичную проверку")
        try:
            self.backend.prepare_subscription_async()
        except Exception:
            log.exception("Не удалось запустить подготовку подписки")
        try:
            self.backend.start_monitor()
        except Exception:
            log.exception("Не удалось запустить мониторинг")
        try:
            self.root.after(1100, lambda: self._notify_tray(
                f"{APP_TITLE} запущен",
                f"Сменить IP: {self.hotkey_text}\nVPN роутера: {self.hotkey_router_text}"))
        except tk.TclError:
            pass
        # Если логин/пароль роутера уже сохранены, а интерфейсы ещё не определены —
        # определяем тип роутера и интерфейсы в фоне (один раз за запуск).
        try:
            self.root.after(1500, self._maybe_autoconfigure_router)
        except tk.TclError:
            pass
        # Автосброс лимита OpenCode: фоновый наблюдатель за логом OpenCode.
        try:
            self.root.after(3500, self._sync_autopilot)
        except tk.TclError:
            pass
        # Автоматическая проверка обновлений: при каждом запуске (чтобы окно
        # «Обновить / Позже» появлялось при открытии приложения) и далее периодически.
        try:
            self.root.after(2500, lambda: self._maybe_auto_update(startup=True))
            self.root.after(600_000, self._update_periodic_tick)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # Автосброс лимита OpenCode
    # ------------------------------------------------------------------
    def _stop_autopilot(self) -> None:
        ctl = self._autopilot
        if ctl is None:
            return
        try:
            ctl.stop()
        except Exception:
            log.debug("не удалось остановить автопилот лимитов", exc_info=True)

    def _sync_autopilot(self, restart: bool = False) -> None:
        """Запускает/останавливает фоновый автосброс лимита OpenCode по настройке."""
        if self._destroyed or self._quitting:
            return
        try:
            import limit_autopilot
        except Exception:
            log.exception("Модуль автосброса лимита недоступен")
            return
        if self._autopilot is None:
            self._autopilot = limit_autopilot.AutopilotController(echo=False)
        ctl = self._autopilot
        if not bool(self.cfg.get("autopilot_enabled", True)):
            if ctl.is_running():
                ctl.stop()
                self._append_log("info", "Автосброс лимита OpenCode выключен.")
            return
        if ctl.is_running() and not restart:
            return
        if ctl.is_running():
            ctl.stop()
        conf: dict = {}
        try:
            conf = limit_autopilot.load_autopilot_config(common.data_dir())
            timeout = float(conf.get("router_timeout", 240))
        except Exception:
            timeout = 240.0
        router_fn = None
        if bool(conf.get("router_first", True)):
            router_fn = lambda: limit_autopilot.router_reset_via_app(timeout=timeout)
        if ctl.start(self.cfg, router_reset_fn=router_fn):
            self._append_log("info", "Автосброс лимита OpenCode включён: слежу за логом OpenCode.")
        else:
            self._append_log("warn", f"Автосброс лимита OpenCode не запущен ({ctl.status}).")

    # ------------------------------------------------------------------
    # Обновления
    # ------------------------------------------------------------------
    def _maybe_auto_update(self, startup: bool = False) -> None:
        """Проверка обновлений через интернет.

        startup=True (при открытии приложения) — проверяем всегда, даже если
        недавно уже проверяли или пользователь ранее нажал «Позже». Тогда окно
        «Обновить / Позже» всплывает при каждом запуске, пока вышла новая версия.
        Периодическая проверка в течение сессии — не чаще update_check_hours.
        """
        if self._destroyed or self._quitting:
            return
        if not self.cfg.get("auto_update", True):
            return
        if not startup:
            try:
                hours = float(self.cfg.get("update_check_hours", 6) or 6)
            except Exception:
                hours = 6.0
            if updater.last_check_at() and (time.time() - updater.last_check_at()) < hours * 3600:
                return
        self._check_updates(manual=False)

    def _update_periodic_tick(self) -> None:
        if self._destroyed:
            return
        self._maybe_auto_update()
        try:
            self.root.after(600_000, self._update_periodic_tick)
        except tk.TclError:
            pass

    def _check_updates(self, manual: bool = False) -> None:
        if self._quitting or self._destroyed or self._update_checking:
            return
        repo = common.update_repo(self.cfg)
        if not repo:
            if manual:
                msg = ("Репозиторий обновлений не настроен.\n\nУкажите owner/repo в окне «Настройки» "
                       "(раздел «Обновления») или используйте сборку с GitHub Actions — в ней "
                       "репозиторий уже прописан.")
                self._append_log("warn", "Обновления: не задан репозиторий (update_repo).")
                messagebox.showinfo("Обновления", msg, parent=self.root)
            return
        if manual:
            self._append_log("info", "Проверяю обновления на GitHub…")
        self._update_checking = True

        def worker():
            try:
                info = updater.check_for_update(self.cfg)
                updater.mark_checked()
                self.q.put(("update_check_result", {"info": info, "manual": manual, "error": None}))
            except Exception as exc:
                log.warning("Проверка обновлений не удалась: %s", exc)
                self.q.put(("update_check_result", {"info": None, "manual": manual,
                                                    "error": str(exc)[:220]}))

        threading.Thread(target=worker, name="UpdateCheck", daemon=True).start()

    def _on_update_check_result(self, data: dict) -> None:
        self._update_checking = False
        if self._quitting or self._destroyed:
            return
        manual = bool(data.get("manual"))
        err = data.get("error")
        info = data.get("info")
        if err:
            self._append_log("warn" if manual else "info", f"Не удалось проверить обновления: {err}")
            if manual:
                messagebox.showinfo("Обновления", f"Не удалось проверить обновления:\n{err}", parent=self.root)
            return
        if not info:
            if manual:
                self._append_log("ok", f"Обновлений нет: установлена последняя версия v{APP_VERSION}.")
                messagebox.showinfo("Обновления", f"У вас последняя версия: v{APP_VERSION}.", parent=self.root)
            return
        ver = str(info.get("version") or "")
        self._append_log("info", f"Доступно обновление v{ver} (установлена v{APP_VERSION}).")
        if common.IS_LINUX:
            # Linux: обновление ставится само, без вопросов, и программа перезапускается.
            if manual or self.cfg.get("auto_update", True):
                self._start_update_install(info, manual=manual)
        elif common.IS_WINDOWS:
            if not manual and not self.cfg.get("auto_update", True):
                return
            # «Позже» откладывает окно только до следующего запуска/проверки:
            # при каждом открытии приложения окно «Обновить / Позже» показывается снова.
            if updater.skipped_version() == ver:
                log.info("Обновление v%s ранее отложено — при новом запуске предлагаю снова", ver)
            self._show_update_dialog(info)

    def _start_update_install(self, info: dict, manual: bool = False) -> None:
        if self._update_installing or self._quitting or self._destroyed:
            return
        self._update_installing = True
        self._update_info = info
        ver = str(info.get("version") or "")
        self._append_log("info", f"Скачиваю обновление v{ver}…")
        self._schedule_redraw()

        def progress(done: int, total: int) -> None:
            self.q.put(("update_progress", {"done": done, "total": total, "version": ver}))

        def worker():
            try:
                if common.IS_WINDOWS:
                    path = updater.stage_windows_update(info, progress)
                    self.q.put(("update_ready", {"path": path, "info": info}))
                elif common.IS_LINUX:
                    staged = updater.stage_linux_update(info, progress)
                    updater.apply_linux_update(staged)
                    self.q.put(("update_restart", {"info": info}))
                else:
                    raise updater.UpdateError("автообновление поддерживается на Windows и Linux")
            except Exception as exc:
                log.exception("Ошибка загрузки/установки обновления")
                self.q.put(("update_failed", {"error": str(exc)[:300] or type(exc).__name__, "info": info,
                                              "manual": manual}))

        threading.Thread(target=worker, name="UpdateInstall", daemon=True).start()

    def _on_update_progress(self, data: dict) -> None:
        done = int(data.get("done") or 0)
        total = int(data.get("total") or 0)
        ver = str(data.get("version") or "")
        pct = int(done * 100 / total) if total > 0 else 0
        w = self._update_dialog_widgets
        if self._update_dialog is not None and w:
            try:
                w["progress"].configure(value=pct)
                if total > 0:
                    w["status"].configure(text=f"Скачиваю обновление v{ver}… {pct}%  "
                                               f"({done / 1048576:.1f} из {total / 1048576:.1f} МБ)")
                else:
                    w["status"].configure(text=f"Скачиваю обновление v{ver}… {done / 1048576:.1f} МБ")
            except tk.TclError:
                pass

    def _on_update_ready(self, data: dict) -> None:
        if self._quitting or self._destroyed:
            return
        info = data.get("info") or {}
        path = str(data.get("path") or "")
        self._append_log("ok", f"Обновление v{info.get('version', '')} скачано. Перезапускаю программу для установки…")
        w = self._update_dialog_widgets
        if self._update_dialog is not None and w:
            try:
                w["status"].configure(text="Скачано. Программа закроется и запустится уже в новой версии…")
                w["progress"].configure(value=100)
            except tk.TclError:
                pass
        self._begin_quit(update_exe=path)

    def _on_update_restart(self, data: dict) -> None:
        if self._quitting or self._destroyed:
            return
        info = data.get("info") or {}
        self._update_installing = False
        self._append_log("ok", f"Обновление v{info.get('version', '')} установлено. Перезапускаю программу…")
        self._begin_quit(restart_linux=True)

    def _on_update_failed(self, data: dict) -> None:
        self._update_installing = False
        if self._quitting or self._destroyed:
            return
        err = str(data.get("error") or "неизвестная ошибка")
        manual = bool(data.get("manual"))
        self._append_log("err", f"Не удалось установить обновление: {err}")
        self._schedule_redraw()
        w = self._update_dialog_widgets
        if self._update_dialog is not None and w:
            try:
                w["status"].configure(text=f"Не удалось обновить: {err}")
                w["progress"].configure(value=0)
                w["update_btn"].configure(state="normal")
                w["later_btn"].configure(state="normal")
            except tk.TclError:
                pass
        elif manual:
            messagebox.showerror("Обновления", f"Не удалось установить обновление:\n{err}", parent=self.root)

    def _on_update_launch_failed(self, data: dict) -> None:
        err = str(data.get("error") or "неизвестная ошибка")
        self._update_installing = False
        self._append_log("err", f"Не удалось запустить установку обновления: {err}")
        try:
            messagebox.showerror(
                "Обновления",
                "Не удалось запустить установку обновления автоматически:\n"
                f"{err}\n\nСкачайте новую версию вручную со страницы релизов GitHub.",
                parent=self.root)
        except tk.TclError:
            pass
        self.q.put(("tray", {"action": "quit_done"}))

    def _show_update_dialog(self, info: dict) -> None:
        if self._update_dialog is not None:
            try:
                self._update_dialog.lift()
                self._update_dialog.focus_force()
                return
            except tk.TclError:
                self._update_dialog = None
        try:
            if self.root.state() == "withdrawn":
                self._show_window()
        except tk.TclError:
            pass
        ver = str(info.get("version") or "")
        win = tk.Toplevel(self.root)
        self._update_dialog = win
        win.title("Доступно обновление — " + APP_TITLE)
        win.configure(bg=BG)
        win.resizable(False, False)
        win.transient(self.root)
        try:
            if common.IS_WINDOWS and os.path.isfile(getattr(self, "_ico", "")):
                win.iconbitmap(default=self._ico)
        except Exception:
            pass
        wrap = tk.Frame(win, bg=BG, padx=22, pady=18)
        wrap.pack(fill="both", expand=True)
        tk.Label(wrap, text=f"Доступно обновление  v{ver}", bg=BG, fg=GOLD, font=(FONT, 15, "bold"),
                 anchor="w").pack(fill="x")
        tk.Label(wrap, text=f"У вас установлена версия v{APP_VERSION}. Обновить сейчас?",
                 bg=BG, fg=TEXT_SOFT, font=(FONT, 10), anchor="w").pack(fill="x", pady=(4, 10))
        notes = str(info.get("notes") or "").strip() or "Исправления и улучшения."
        if len(notes) > 1400:
            notes = notes[:1400].rstrip() + "…"
        txt = tk.Text(wrap, width=56, height=9, bg=LOG_BG, fg=TEXT_SOFT, bd=0, highlightthickness=1,
                      highlightbackground=CARD_BORDER, font=(FONT, 10), wrap="word", padx=10, pady=8,
                      relief="flat")
        txt.insert("1.0", notes)
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True)
        status_var = tk.StringVar(value="")
        status_lbl = tk.Label(wrap, textvariable=status_var, bg=BG, fg=CYAN, font=(FONT, 10),
                              anchor="w", justify="left", wraplength=430)
        status_lbl.pack(fill="x", pady=(10, 4))
        style = ttk.Style(win)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Update.Horizontal.TProgressbar", troughcolor=CARD_HI, background=GOLD,
                        bordercolor=CARD_BORDER, lightcolor=GOLD, darkcolor=GOLD, thickness=8)
        bar = ttk.Progressbar(wrap, style="Update.Horizontal.TProgressbar", mode="determinate",
                              maximum=100, value=0)
        bar.pack(fill="x", pady=(0, 12))
        btns = tk.Frame(wrap, bg=BG)
        btns.pack(fill="x")

        def on_update() -> None:
            try:
                update_btn.configure(state="disabled")
                later_btn.configure(state="disabled")
            except tk.TclError:
                pass
            status_var.set("Скачиваю обновление…")
            self._start_update_install(info, manual=True)

        def on_later() -> None:
            if self._update_installing:
                return
            try:
                updater.set_skipped_version(ver)
            except Exception:
                pass
            self._append_log("info", f"Обновление v{ver} отложено до следующего раза.")
            self._close_update_dialog()

        later_btn = tk.Button(btns, text="Позже", command=on_later, bg=CARD_HI, fg=TEXT, activebackground="#243066",
                              activeforeground=GOLD_SOFT, relief="flat", bd=0, font=(FONT, 10, "bold"),
                              padx=20, pady=7, cursor="hand2", highlightthickness=0)
        later_btn.pack(side="right", padx=(8, 0))
        update_btn = tk.Button(btns, text="Обновить", command=on_update, bg=ACCENT, fg="#FFFFFF",
                               activebackground=ACCENT_HOVER, activeforeground="#FFFFFF", relief="flat", bd=0,
                               font=(FONT, 10, "bold"), padx=22, pady=7, cursor="hand2", highlightthickness=0)
        update_btn.pack(side="right")
        if self._update_installing:
            update_btn.configure(state="disabled")
            later_btn.configure(state="disabled")
        self._update_dialog_widgets = {"status": status_lbl, "progress": bar,
                                       "update_btn": update_btn, "later_btn": later_btn,
                                       "status_var": status_var}
        win.protocol("WM_DELETE_WINDOW", on_later)
        win.bind("<Escape>", lambda e: on_later())
        win.update_idletasks()
        try:
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
            rw, rh = self.root.winfo_width(), self.root.winfo_height()
            ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
            win.geometry(f"+{max(0, rx + (rw - ww) // 2)}+{max(0, ry + (rh - wh) // 2)}")
            win.lift()
            win.focus_force()
            win.attributes("-topmost", True)
            win.after(600, lambda: self._drop_topmost(win))
        except tk.TclError:
            pass

    @staticmethod
    def _drop_topmost(win) -> None:
        try:
            win.attributes("-topmost", False)
        except tk.TclError:
            pass

    def _close_update_dialog(self) -> None:
        win = self._update_dialog
        self._update_dialog = None
        self._update_dialog_widgets = {}
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _request_quit(self) -> None:
        if self._quitting or self._destroyed:
            return
        st = self.state
        if st.get("busy") or st.get("pc_connected") or st.get("router_auto_on"):
            text = ("Выйти из программы?\n\nVPN компьютера будет отключён, а VPN роутера, "
                    "включённый автоматически для двойного VPN, — выключен.")
            if st.get("busy"):
                text += "\n\nСейчас выполняется операция — она будет прервана."
            if not self._ask_yesno("Выход из IP Changer", text):
                return
        self._begin_quit()

    def _begin_quit(self, update_exe: str | None = None, restart_linux: bool = False) -> None:
        if self._quitting or self._destroyed:
            return
        self._quitting = True
        self._close_update_dialog()
        self._close_settings(force=True)
        self._stop_autopilot()
        self.state.update(busy=True, busy_action="quit", status="Завершаю работу…", status_kind="work",
                          detail="Отключаю VPN компьютера и возвращаю VPN роутера в исходное состояние…")
        self._schedule_redraw()
        try:
            if self.root.state() == "withdrawn":
                self.root.deiconify()
        except tk.TclError:
            pass

        def worker():
            try:
                self.backend.shutdown()
            except Exception:
                log.exception("Ошибка при завершении работы")
            if update_exe:
                # Windows: заменяем exe и перезапускаем программу уже в новой версии.
                try:
                    updater.launch_windows_update(update_exe)
                except Exception as exc:
                    log.exception("Не удалось запустить установку обновления")
                    self.q.put(("update_launch_failed", {"error": str(exc)[:300] or type(exc).__name__}))
                    return
                self.q.put(("tray", {"action": "quit_done"}))
                return
            if restart_linux:
                # Linux: файлы уже заменены — перезапускаем сами (os.execv).
                try:
                    log.info("Перезапуск после обновления…")
                    updater.restart_self()
                except Exception:
                    log.exception("Не удалось перезапустить программу после обновления")
            self.q.put(("tray", {"action": "quit_done"}))
        threading.Thread(target=worker, name="Shutdown", daemon=True).start()

    def _finish_quit(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        for hk in self._hotkeys:
            try:
                hk.stop()
            except Exception:
                pass
        self._hotkeys.clear()
        try:
            if self.icon is not None:
                self.icon.stop()
        except Exception:
            pass
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass


def run_gui(cfg: dict) -> int:
    """Создаёт окно и запускает главный цикл Tkinter."""
    import backend as backend_mod

    root = tk.Tk()
    root.withdraw()
    holder: dict = {}

    def emit(kind: str, **data) -> None:
        app = holder.get("app")
        if app is not None:
            app.q.put((kind, data))

    be = backend_mod.Backend(cfg, emit)
    app = App(root, cfg, be)
    holder["app"] = app
    app.start()
    root.mainloop()
    return 0

