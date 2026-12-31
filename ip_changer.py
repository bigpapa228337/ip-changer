# -*- coding: utf-8 -*-
"""
IP Changer 3.0.0 — смена публичного IP компьютера (только для сброса лимита
DeepSeek V4.1 Flash 1214 Free). Серверы бесплатные и чужие — никуда через
них не входите: банки, почта, личные аккаунты — не входить.

Работает на Windows и Linux (на Linux — то же окно с мышкой и тихое
автообновление, на Windows — окно «Обновить / Позже»).

Как это работает:
  * «Вернуть основной IP» — выключает VPN полностью: VPN компьютера и VPN
    роутера, если он был включён. Интернет возвращается на обычный IP провайдера.
  * «Сменить IP» — способ выбирается в окне (блок «Способ смены IP»):
      - «Переподключить интернет» (главный, по умолчанию): одно переподключение
        интернета (WAN) на роутере, без попыток и без VPN компьютера. Если
        провайдер вернул тот же IP — это не ошибка.
      - «Двойной VPN»: VPN компьютера работает через VPN роутера. Если VPN
        роутера выключен, программа сама включит его как транспорт, найдёт
        рабочий бесплатный сервер, поднимет его через встроенное ядро sing-box
        в режиме TUN и подтвердит смену публичного IP.
      - «Напрямую»: без VPN роутера (если он был включён — выключается).
        На некоторых провайдерах бесплатные серверы напрямую недоступны —
        тогда программа сообщит об ошибке и предложит «Двойной VPN».
    Подписка обновляется автоматически, серверы проверяются параллельно,
    ничего выбирать вручную не нужно.
  * Переключатель «VPN роутера» (или Ctrl+Alt+W) включает/выключает туннель
    роутера вручную. Настройки роутера (WAN, ключи, конфиг VPN) программа
    НЕ меняет — только включает/выключает уже созданный интерфейс.
  * «⚙ Настроить» — выбор роутера: Keenetic/Netcraze (telnet или SSH),
    OpenWrt/ImmortalWrt (SSH), другой роутер (свои SSH-команды) или «Только ПК»
    (без роутера). Там же задаётся репозиторий обновлений GitHub.
  * Обновления: Windows — окно «Обновить / Позже»; Linux — тихая установка
    и автоматический перезапуск.

Запуск без аргументов — окно программы (+ значок в трее, если доступен).
Служебные режимы (для проверки):
  --status        состояние роутера и текущий публичный IP
  --toggle        один раз переключить VPN роутера
  --change-ip     сменить IP без окна выбранным способом, затем отключить
  --version       версия программы
"""
from __future__ import annotations

import json
import os
import queue
import sys
import time

import common
from common import (
    APP_NAME,
    APP_TITLE,
    APP_VERSION,
    acquire_single_instance,
    get_public_ip,
    load_config,
    log,
    message_box,
    router_status,
    setup_logging,
    toggle_core,
)


# ---------------------------------------------------------------------------
# CLI-режимы (для проверки/отладки)
# ---------------------------------------------------------------------------
def cli_status(cfg: dict) -> int:
    drv = common.router_driver(cfg)
    if drv == "none":
        print("Роутер: не используется (режим «Только ПК»)")
    else:
        port = cfg["router_ssh_port"] if common.router_protocol(cfg) == "ssh" else cfg["router_telnet_port"]
        print(f"Роутер: {common.ROUTER_DRIVER_LABELS.get(drv, drv)}, "
              f"{cfg['router_host']}:{port} ({common.router_protocol(cfg)}), интерфейс: {cfg['router_interface']}")
        try:
            st = router_status(cfg)
            print(f"VPN роутера: {'включён' if st['on'] else 'выключен'}  "
                  f"(link={st['link']}, state={st['state']}, connected={st['connected']})")
        except Exception as exc:
            print(f"VPN роутера: ошибка — {exc}")
    ip = get_public_ip(timeout=6.0)
    print(f"Публичный IP: {ip or 'не удалось определить'}")
    return 0


def cli_toggle(cfg: dict) -> int:
    if not common.router_enabled(cfg):
        print("ОШИБКА: роутер не используется (режим «Только ПК») — включите роутер в настройках.")
        return 1

    def progress(event: str, **data):
        if event == "ip_before":
            print(f"IP до: {data.get('ip')}")
        elif event == "state_before":
            print(f"VPN роутера сейчас: {'включён' if data['vpn_on'] else 'выключен'} -> "
                  f"цель: {'включить' if data['target'] else 'выключить'}")
        elif event == "command_sent":
            print("Команда отправлена, жду смены состояния…")
        elif event == "state_changed":
            print("Состояние изменилось" if data["connected"] else "Состояние НЕ изменилось (таймаут)")
        elif event == "done":
            print("Готово")

    try:
        res = toggle_core(cfg, progress=progress)
    except Exception as exc:
        print(f"ОШИБКА: {exc}")
        return 1
    print(f"IP после: {res['after_ip']}  (изменился: {'да' if res['ip_changed'] else 'нет'})")
    print(f"Успех: {'да' if res['success'] else 'нет'}")
    return 0 if res["success"] else 2


def cli_change_ip(cfg: dict) -> int:
    """Полный цикл без GUI: проверка → смена IP → отключение → выход."""
    import backend as backend_mod

    setup_logging()
    q: "queue.Queue" = queue.Queue()

    def emit(kind: str, **data):
        q.put((kind, data))

    be = backend_mod.Backend(cfg, emit)

    def drain(duration: float) -> None:
        end = time.time() + duration
        while time.time() < end:
            try:
                kind, data = q.get(timeout=0.05)
            except queue.Empty:
                continue
            if kind == "log":
                print(f"[{data.get('level')}] {data.get('text')}", flush=True)
            elif kind == "notify":
                print(f"  >> {data.get('title')}: {str(data.get('msg')).replace(chr(10), ' / ')}", flush=True)
            elif kind == "state":
                if data.get("status"):
                    line = f"  · {data['status']}"
                    if data.get("detail"):
                        line += f" — {data['detail']}"
                    print(line, flush=True)
            elif kind == "auto_reconnect":
                print(f"  !! auto_reconnect: {data.get('reason')}", flush=True)

    def wait_idle(timeout: float) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            drain(0.15)
            if not be.snapshot().get("busy"):
                drain(0.1)
                return True
        return False

    def run_op(start_fn, timeout: float, what: str) -> bool:
        # _finish освобождает блокировку чуть позже события busy=False, поэтому пробуем несколько раз
        end = time.time() + 6.0
        while time.time() < end:
            if start_fn():
                return wait_idle(timeout)
            drain(0.1)
        print(f"Не удалось запустить: {what}", flush=True)
        return False

    print("=== Первичная проверка ===", flush=True)
    be.start_refresh()
    wait_idle(25.0)

    print("=== Смена IP ===", flush=True)
    t0 = time.time()
    finished = run_op(lambda: be.start_change_ip("cli", quiet=True), 240.0, "смена IP")
    snap = be.snapshot()
    connected = bool(snap.get("pc_connected"))
    exit_ip = snap.get("exit_ip")
    print(f"Смена IP: {'завершена' if finished else 'таймаут'} за {time.time() - t0:.1f} с; "
          f"подключено={connected}, выход={exit_ip}, роутер={snap.get('router_on')}", flush=True)

    print("=== Отключение VPN ПК ===", flush=True)
    run_op(lambda: be.start_disconnect("cli"), 90.0, "отключение")
    snap = be.snapshot()
    final_ip = get_public_ip(5.0)
    result = {
        "connected": connected,
        "exit_ip": exit_ip,
        "final_ip": final_ip,
        "router_on": snap.get("router_on"),
        "router_auto_on": snap.get("router_auto_on"),
    }
    print("ИТОГ:", json.dumps(result, ensure_ascii=False), flush=True)
    be.shutdown()
    ok = bool(connected and final_ip and snap.get("router_on") is False and not snap.get("router_auto_on"))
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def _fix_std_streams() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main() -> int:
    _fix_std_streams()
    args = [a.lower() for a in sys.argv[1:]]

    if "--version" in args:
        print(f"{APP_TITLE} {APP_VERSION}")
        return 0
    if "--help" in args or "-h" in args:
        print(__doc__)
        return 0

    setup_logging()
    cfg = load_config()

    # ---------- служебные CLI-режимы ----------
    if "--status" in args or "--toggle" in args or "--diagnose" in args:
        if "--status" in args or "--diagnose" in args:
            code = cli_status(cfg)
            if "--toggle" not in args:
                return code
        if "--toggle" in args:
            return cli_toggle(cfg)
        return 0
    if "--change-ip" in args:
        return cli_change_ip(cfg)

    # ---------- GUI ----------
    log.info("Запуск %s %s (frozen=%s, python=%s)", APP_NAME, APP_VERSION,
             getattr(sys, "frozen", False), sys.version.split()[0])
    mutex = acquire_single_instance()
    if mutex is None:
        message_box("IP Changer уже запущен.\nОкно программы — на панели задач, значок — в системном трее (возле часов).",
                    APP_TITLE, 0x40)
        return 0
    try:
        from ui import run_gui
        code = run_gui(cfg)
        log.info("Завершено (код %s)", code)
        return code
    except Exception as exc:
        log.exception("Критическая ошибка")
        message_box(f"Критическая ошибка IP Changer:\n{exc}", APP_TITLE, 0x10)
        return 1


if __name__ == "__main__":
    sys.exit(main())
