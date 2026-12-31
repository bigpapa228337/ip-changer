# -*- coding: utf-8 -*-
"""
Общие вещи IP Changer: конфиг, пути, публичный IP, геолокация,
Telnet-управление интерфейсом роутера, горячие клавиши, звук.
"""
from __future__ import annotations

import ctypes
import ipaddress
import json
import logging
import os
import platform
import re
import socket
import sys
import threading
import time
import urllib.request
from logging.handlers import RotatingFileHandler

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

if IS_WINDOWS:
    import winsound
    from ctypes import wintypes
else:  # Linux / macOS: Windows-модули не нужны
    winsound = None  # type: ignore[assignment]
    wintypes = None  # type: ignore[assignment]

try:  # репозиторий GitHub подставляется CI при сборке релиза (build_info.py)
    from build_info import UPDATE_REPO as BUILT_UPDATE_REPO  # type: ignore
except Exception:  # pragma: no cover - в исходниках без build_info.py
    BUILT_UPDATE_REPO = ""

APP_NAME = "IPChanger"
APP_TITLE = "IP Changer"
APP_VERSION = "3.1.0"
MUTEX_NAME = "Local\\IPChanger_SingleInstance_v2"
HOTKEY_CLASS = "IPChanger.HotkeyWindow.v2"
HOTKEY_ID = 1
GITHUB_URL = f"https://github.com/{BUILT_UPDATE_REPO}" if BUILT_UPDATE_REPO else "https://github.com"

DEFAULT_CONFIG = {
    # Тип роутера:
    #   "keenetic" — Keenetic/Netcraze (NDMS: telnet или SSH, up/down интерфейса);
    #   "openwrt"  — OpenWrt/ImmortalWrt (SSH: ubus/ifup/ifdown);
    #   "ssh"      — универсальный драйвер: свои SSH-команды статуса/вкл/выкл;
    #   "none"     — без роутера, только VPN компьютера.
    "router_driver": "keenetic",
    "router_protocol": "telnet",
    "router_host": "192.168.1.1",
    "router_telnet_port": 23,
    "router_ssh_port": 22,
    "router_login": "admin",
    "router_password": "",
    "router_interface": "Wireguard0",
    "router_ssh_key": "",
    "router_status_cmd": "",
    "router_up_cmd": "",
    "router_down_cmd": "",
    # Режим «Переподключить интернет» (главный): переподключение интернета (WAN)
    # на роутере одной попыткой, без всякого VPN. Новый IP не обязателен.
    # router_wan_interface: имя WAN-интерфейса; пусто — определить автоматически
    # (Keenetic — по таблице маршрутов, OpenWrt — «wan»).
    "router_wan_interface": "",
    # Для «Другого роутера» (SSH): свои команды переподключения WAN;
    # пусто — используются ifdown <wan> / ifup <wan>.
    "router_wan_down_cmd": "",
    "router_wan_up_cmd": "",
    # Как сбрасывать IP на активном роутере в режиме «Переподключить интернет»:
    #   "internet" — переподключить WAN (down → пауза → up) — по умолчанию;
    #   "reboot"   — перезагрузить роутер (помогает, если провайдер/роутер держит тот же IP);
    #   "auto"     — сначала переподключить WAN, а если IP не изменился — перезагрузить роутер.
    "router_reset_method": "internet",
    "router_reboot_cmd": "",
    # Несколько роутеров: список профилей и id активного. Если список пуст —
    # создаётся один профиль из полей router_* ниже (обратная совместимость).
    "routers": [],
    "active_router": "",
    "hotkey": "ctrl+alt+r",
    "hotkey_router": "ctrl+alt+w",
    "notifications": True,
    "sound": True,
    # Способ смены IP при нажатии «Сменить IP» (выбирается в окне, сохраняется в runtime.json):
    #   "double" — двойной VPN: VPN компьютера работает через VPN роутера (Wireguard0).
    #              Если VPN роутера выключен, программа сама включит его как транспорт;
    #              «Вернуть основной IP» или выход потом выключают и его.
    #   "direct" — напрямую, без VPN роутера (если VPN роутера был включён — выключается).
    #   "router" — переподключить интернет: главный способ по умолчанию. Один раз
    #              перезагружает интернет (WAN) на роутере; VPN компьютера не нужен,
    #              VPN роутера выключается. Тот же IP после переподключения — не ошибка.
    "ip_change_mode": "router",
    # Зеркала публичной подписки FreeProxyList (файлы mirror/{N}.txt), в порядке приоритета.
    "subscription_mirrors": [12, 23, 5, 3, 1, 14, 10, 19, 22, 20, 16, 18],
    # Дополнительные бесплатные источники (полные URL TXT/Base64-списков и подписок):
    # списки igareck/vpn-configs-for-russia (black / white CIDR и SNI, Reality, VLESS, SS).
    "extra_subscription_urls": [
        "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/Export/Base64/PROXIES_ONLY/BLACK_SS+All_RUS_base64.txt",
        "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/Export/Base64/PROXIES_ONLY/BLACK_VLESS_RUS_base64.txt",
        "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/Export/Base64/PROXIES_ONLY/BLACK_VLESS_RUS_mobile_base64.txt",
        "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/Export/Base64/PROXIES_ONLY/Vless-Reality-White-Lists-Rus-Mobile-base64.txt",
        "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/Export/Base64/PROXIES_ONLY/WHITE-CIDR-RU-all-base64.txt",
        "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/Export/Base64/PROXIES_ONLY/WHITE-CIDR-RU-checked-base64.txt",
        "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/Export/Base64/PROXIES_ONLY/WHITE-SNI-RU-all-base64.txt",
    ],
    # Резервная (личная платная) подписка: пробуется только если бесплатные серверы не сработали.
    # Ссылки задаются в config.json (например, одна ссылка на личную подписку).
    "reserve_subscription_urls": [],
    "subscription_max_age_minutes": 15,
    "probe_workers": 14,
    "probe_timeout_sec": 4.0,
    # Обновления (GitHub Releases). Пустой update_repo — берётся из build_info.py
    # (автоматически заполняется CI релиза). На Linux обновление ставится само,
    # на Windows и Android — всплывает вопрос «Обновить / Позже».
    "update_repo": "",
    "auto_update": True,
    "update_check_hours": 6,
    # Автосброс лимита бесплатной модели OpenCode (DeepSeek V4.1 Flash 1214 Free):
    # фоновая слежка за логом OpenCode, смена IP (сначала роутер, затем локальный
    # прокси) и повторная отправка последнего запроса. См. limit_autopilot.py.
    "autopilot_enabled": True,
}

ROUTER_DRIVERS = ("keenetic", "openwrt", "ssh", "none")
ROUTER_DRIVER_LABELS = {
    "keenetic": "Keenetic / Netcraze (NDMS)",
    "openwrt": "OpenWrt / ImmortalWrt (SSH)",
    "ssh": "Другой роутер (SSH-команды)",
    "none": "Без роутера (только ПК)",
}
ROUTER_RESET_METHODS = ("internet", "reboot", "auto")
ROUTER_RESET_LABELS = {
    "internet": "Переподключение интернета (WAN)",
    "reboot": "Перезагрузка роутера",
    "auto": "Переподключение, при том же IP — перезагрузка",
}
# Соответствие полей профиля роутера ключам config.json (router_*).
ROUTER_PROFILE_CFG_KEYS = {
    "driver": "router_driver", "protocol": "router_protocol", "host": "router_host",
    "telnet_port": "router_telnet_port", "ssh_port": "router_ssh_port",
    "ssh_key": "router_ssh_key", "login": "router_login", "password": "router_password",
    "interface": "router_interface", "wan_interface": "router_wan_interface",
    "status_cmd": "router_status_cmd", "up_cmd": "router_up_cmd", "down_cmd": "router_down_cmd",
    "wan_down_cmd": "router_wan_down_cmd", "wan_up_cmd": "router_wan_up_cmd",
    "reboot_cmd": "router_reboot_cmd", "reset_method": "router_reset_method",
}

log = logging.getLogger("ipchanger")


# --------------------------------------------------------------------------
# Пути, конфиг, логирование
# --------------------------------------------------------------------------
def app_dir() -> str:
    """Папка, рядом с которой лежит exe (или исходник)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(relative: str) -> str:
    """Путь к ресурсу, упакованному внутрь exe (--add-data)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, relative)


def data_dir() -> str:
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or app_dir()
        return os.path.join(base, APP_NAME)
    if IS_MACOS:
        return os.path.join(os.path.expanduser("~/Library/Application Support"), APP_NAME)
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, APP_NAME)


def config_dir() -> str:
    """Папка с config.json: на Windows — рядом с exe (portable), на Linux — XDG."""
    if IS_WINDOWS:
        return app_dir()
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, APP_NAME)


def config_path() -> str:
    """Путь к действующему config.json (на Linux — пользовательский, с запасным рядом)."""
    primary = os.path.join(config_dir(), "config.json")
    if os.path.isfile(primary):
        return primary
    legacy = os.path.join(app_dir(), "config.json")
    if not IS_WINDOWS and os.path.isfile(legacy):
        return legacy
    return primary


def save_config(cfg: dict) -> str:
    """Сохраняет настройки в config.json (не логирует секреты)."""
    path = config_path()
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    data = {key: cfg.get(key, default) for key, default in DEFAULT_CONFIG.items()}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def update_repo(cfg: dict | None = None) -> str:
    """Репозиторий GitHub для обновлений: config.json → update_repo, иначе build_info."""
    slug = ""
    if isinstance(cfg, dict):
        slug = str(cfg.get("update_repo") or "").strip()
    slug = slug or str(BUILT_UPDATE_REPO or "").strip()
    slug = re.sub(r"^https?://github\.com/", "", slug, flags=re.I).strip("/")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
        return slug
    return ""


def open_folder(path: str) -> None:
    """Открывает папку в файловом менеджере (Проводник / xdg-open / Finder)."""
    os.makedirs(path, exist_ok=True)
    if IS_WINDOWS:
        os.startfile(path)  # type: ignore[attr-defined]
    elif IS_MACOS:
        import subprocess
        subprocess.Popen(["open", path])
    else:
        import subprocess
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def log_dir() -> str:
    return data_dir()


def ensure_data_dir() -> str:
    d = data_dir()
    os.makedirs(d, exist_ok=True)
    return d


def setup_logging() -> str:
    try:
        d = log_dir()
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "ipchanger.log")
        if not any(isinstance(h, RotatingFileHandler) for h in log.handlers):
            handler = RotatingFileHandler(path, maxBytes=768 * 1024, backupCount=2, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
            log.addHandler(handler)
            log.setLevel(logging.INFO)
        return path
    except Exception:
        return ""


def _as_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "да", "вкл")
    return default


def _clean_router_profile(src: dict, idx: int, default_reset: str = "internet") -> dict:
    """Нормализует один профиль роутера (без секретов в логах)."""
    src = src if isinstance(src, dict) else {}
    driver = str(src.get("driver") or "keenetic").strip().lower()
    if driver not in ROUTER_DRIVERS:
        driver = "keenetic"
    protocol = str(src.get("protocol") or "telnet").strip().lower()
    if protocol not in ("telnet", "ssh"):
        protocol = "telnet"
    if driver in ("openwrt", "ssh"):
        protocol = "ssh"
    if driver == "none":
        protocol = "telnet"
    ports: dict[str, int] = {}
    for key, default in (("telnet_port", 23), ("ssh_port", 22)):
        try:
            ports[key] = max(1, min(65535, int(src.get(key, default))))
        except Exception:
            ports[key] = default
    host = str(src.get("host") or "").strip() or "192.168.1.1"
    login = str(src.get("login") or "").strip() or "admin"
    password = str(src.get("password") or "").strip()
    iface = str(src.get("interface", "Wireguard0") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", iface):
        log.warning("Некорректное имя VPN-интерфейса в профиле роутера, использую Wireguard0")
        iface = "Wireguard0"
    wan = str(src.get("wan_interface") or "").strip()
    if wan and not re.fullmatch(r"[A-Za-z0-9_.@-]{1,40}", wan):
        wan = ""
    reset = str(src.get("reset_method") or default_reset or "internet").strip().lower()
    if reset not in ROUTER_RESET_METHODS:
        reset = "internet"
    pid = re.sub(r"[^A-Za-z0-9_-]", "", str(src.get("id") or ""))[:32] or f"router{idx + 1}"
    name = re.sub(r"\s+", " ", str(src.get("name") or "")).strip()[:48] or f"Роутер {idx + 1}"
    return {
        "id": pid, "name": name, "driver": driver, "protocol": protocol,
        "host": host, "telnet_port": ports["telnet_port"], "ssh_port": ports["ssh_port"],
        "ssh_key": str(src.get("ssh_key") or "").strip(), "login": login, "password": password,
        "interface": iface, "wan_interface": wan,
        "status_cmd": str(src.get("status_cmd") or "").strip(),
        "up_cmd": str(src.get("up_cmd") or "").strip(),
        "down_cmd": str(src.get("down_cmd") or "").strip(),
        "wan_down_cmd": str(src.get("wan_down_cmd") or "").strip(),
        "wan_up_cmd": str(src.get("wan_up_cmd") or "").strip(),
        "reboot_cmd": str(src.get("reboot_cmd") or "").strip(),
        "reset_method": reset,
    }


def router_profiles(cfg: dict) -> list[dict]:
    """Список профилей роутеров из конфига (минимум один — из полей router_*)."""
    raw = cfg.get("routers")
    profiles: list[dict] = []
    seen: set[str] = set()
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            p = _clean_router_profile(item, len(profiles),
                                      str(cfg.get("router_reset_method") or "internet"))
            base_id, n = p["id"], 2
            while p["id"] in seen:
                p["id"] = f"{base_id}_{n}"
                n += 1
            seen.add(p["id"])
            profiles.append(p)
    if not profiles:
        legacy = {
            "id": "router1", "name": "Роутер 1",
            "driver": cfg.get("router_driver"), "protocol": cfg.get("router_protocol"),
            "host": cfg.get("router_host"), "telnet_port": cfg.get("router_telnet_port"),
            "ssh_port": cfg.get("router_ssh_port"), "ssh_key": cfg.get("router_ssh_key"),
            "login": cfg.get("router_login"), "password": cfg.get("router_password"),
            "interface": cfg.get("router_interface"), "wan_interface": cfg.get("router_wan_interface"),
            "status_cmd": cfg.get("router_status_cmd"), "up_cmd": cfg.get("router_up_cmd"),
            "down_cmd": cfg.get("router_down_cmd"), "wan_down_cmd": cfg.get("router_wan_down_cmd"),
            "wan_up_cmd": cfg.get("router_wan_up_cmd"), "reboot_cmd": cfg.get("router_reboot_cmd"),
            "reset_method": cfg.get("router_reset_method"),
        }
        profiles = [_clean_router_profile(legacy, 0, str(cfg.get("router_reset_method") or "internet"))]
    return profiles


def router_profile(cfg: dict) -> dict:
    """Активный профиль роутера."""
    profiles = router_profiles(cfg)
    active = str(cfg.get("active_router") or "")
    for p in profiles:
        if p["id"] == active:
            return p
    return profiles[0]


def apply_router_profile(cfg: dict, profile: dict) -> dict:
    """Делает профиль активным и синхронизирует поля router_* (ими пользуется весь код)."""
    cfg["active_router"] = profile["id"]
    for pkey, ckey in ROUTER_PROFILE_CFG_KEYS.items():
        cfg[ckey] = profile.get(pkey)
    return cfg


def set_active_router(cfg: dict, router_id: str) -> bool:
    """Переключает активный роутер по id (без запуска сети)."""
    for p in router_profiles(cfg):
        if p["id"] == router_id:
            cfg["routers"] = router_profiles(cfg)
            apply_router_profile(cfg, p)
            return True
    return False


def normalize_router_profiles(cfg: dict) -> dict:
    """Нормализует список роутеров и синхронизирует активный профиль с router_*."""
    profiles = router_profiles(cfg)
    active = str(cfg.get("active_router") or "")
    chosen = next((p for p in profiles if p["id"] == active), profiles[0])
    cfg["routers"] = profiles
    return apply_router_profile(cfg, chosen)


def update_active_router_profile(cfg: dict) -> dict:
    """Сохраняет текущие поля router_* в активный профиль списка routers[].

    Нужна после редактирования настроек в окне: иначе normalize_router_profiles()
    при загрузке затрёт изменения старым профилем из routers[].
    """
    profiles = router_profiles(cfg)
    active = str(cfg.get("active_router") or "")
    cur = next((p for p in profiles if p["id"] == active), profiles[0])
    raw = {pkey: cfg.get(ckey) for pkey, ckey in ROUTER_PROFILE_CFG_KEYS.items()}
    raw["id"] = cur["id"]
    raw["name"] = cur.get("name") or "Роутер 1"
    updated = _clean_router_profile(raw, 0, str(cfg.get("router_reset_method") or "internet"))
    cfg["routers"] = [updated if p["id"] == cur["id"] else p for p in profiles]
    return apply_router_profile(cfg, updated)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    path = config_path()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                user = json.load(fh)
            if isinstance(user, dict):
                for key in DEFAULT_CONFIG:
                    if key in user:
                        cfg[key] = user[key]
        except Exception as exc:
            log.warning("Не удалось прочитать config.json (%s), использую настройки по умолчанию", exc)
    # валидация/нормализация
    driver = str(cfg.get("router_driver") or "keenetic").strip().lower()
    cfg["router_driver"] = driver if driver in ROUTER_DRIVERS else "keenetic"
    protocol = str(cfg.get("router_protocol") or "telnet").strip().lower()
    cfg["router_protocol"] = protocol if protocol in ("telnet", "ssh") else "telnet"
    for key, default, lo, hi in (("router_telnet_port", 23, 1, 65535), ("router_ssh_port", 22, 1, 65535)):
        try:
            cfg[key] = max(lo, min(hi, int(cfg.get(key, default))))
        except Exception:
            cfg[key] = default
    for key in ("router_host", "router_login", "router_password", "router_ssh_key",
                "router_status_cmd", "router_up_cmd", "router_down_cmd", "update_repo",
                "router_wan_interface", "router_wan_down_cmd", "router_wan_up_cmd",
                "router_reboot_cmd"):
        cfg[key] = str(cfg.get(key) or "").strip()
    reset_method = str(cfg.get("router_reset_method") or "internet").strip().lower()
    cfg["router_reset_method"] = reset_method if reset_method in ROUTER_RESET_METHODS else "internet"
    if not cfg["router_host"]:
        cfg["router_host"] = "192.168.1.1"
    if not cfg["router_login"]:
        cfg["router_login"] = "admin"
    iface = str(cfg.get("router_interface", "Wireguard0")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", iface):
        log.warning("Некорректное имя интерфейса %r, использую Wireguard0", iface)
        iface = "Wireguard0"
    cfg["router_interface"] = iface
    wan = str(cfg.get("router_wan_interface") or "").strip()
    cfg["router_wan_interface"] = wan if re.fullmatch(r"[A-Za-z0-9_.@-]{1,40}", wan or "") else ""
    # Несколько роутеров: нормализуем профили и синхронизируем активный с router_*.
    normalize_router_profiles(cfg)
    for key in ("notifications", "sound", "auto_update"):
        cfg[key] = _as_bool(cfg.get(key), bool(DEFAULT_CONFIG[key]))
    change_mode = str(cfg.get("ip_change_mode") or "router").strip().lower()
    cfg["ip_change_mode"] = change_mode if change_mode in ("double", "direct", "router") else "router"

    # список зеркал
    mirrors = cfg.get("subscription_mirrors")
    clean: list[int] = []
    if isinstance(mirrors, str):
        mirrors = re.split(r"[,\s]+", mirrors)
    if isinstance(mirrors, (list, tuple)):
        for item in mirrors:
            try:
                n = int(item)
            except Exception:
                continue
            if 1 <= n <= 26 and n not in clean:
                clean.append(n)
    cfg["subscription_mirrors"] = clean or list(DEFAULT_CONFIG["subscription_mirrors"])

    # списки дополнительных URL (бесплатные источники и резервная личная подписка)
    def _clean_urls(key: str) -> list[str]:
        val = cfg.get(key)
        urls: list[str] = []
        if isinstance(val, str):
            val = re.split(r"[\s,]+", val.strip())
        if isinstance(val, (list, tuple)):
            for item in val:
                u = str(item or "").strip()
                if u.startswith(("http://", "https://")) and u not in urls:
                    urls.append(u)
        return urls

    cfg["extra_subscription_urls"] = _clean_urls("extra_subscription_urls")
    cfg["reserve_subscription_urls"] = _clean_urls("reserve_subscription_urls")

    def _clamp_int(key: str, lo: int, hi: int) -> None:
        try:
            val = int(cfg.get(key, DEFAULT_CONFIG[key]))
        except Exception:
            val = int(DEFAULT_CONFIG[key])
        cfg[key] = max(lo, min(hi, val))

    _clamp_int("subscription_max_age_minutes", 2, 1440)
    _clamp_int("probe_workers", 4, 24)
    _clamp_int("update_check_hours", 1, 168)
    try:
        cfg["probe_timeout_sec"] = max(2.0, min(10.0, float(cfg.get("probe_timeout_sec", 4.0))))
    except Exception:
        cfg["probe_timeout_sec"] = 4.0
    cfg["hotkey"] = str(cfg.get("hotkey") or "").strip()
    cfg["hotkey_router"] = str(cfg.get("hotkey_router") or "").strip()
    return cfg


# --------------------------------------------------------------------------
# Публичный IP и геоданные
# --------------------------------------------------------------------------
def _http_text(url: str, timeout: float, ua: str = "") -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": ua or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) IPChanger/2.0",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(65536).decode("utf-8", "replace")


def get_public_ip(timeout: float = 5.0) -> str | None:
    """Публичный IP, который видят сайты (обычное прямое подключение, без прокси)."""
    errors = []
    for url, kind in (
        ("https://api.ipify.org?format=json", "ipify"),
        ("https://www.cloudflare.com/cdn-cgi/trace", "trace"),
        ("https://ipv4.icanhazip.com/", "icanhazip"),
    ):
        try:
            text = _http_text(url, timeout=timeout,
                              ua="Mozilla/5.0 (Windows NT 10.0; Win64; x64) IPChanger/2.0")
            ip = None
            if kind == "ipify":
                ip = str(json.loads(text).get("ip", "")).strip()
            elif kind == "trace":
                for line in text.splitlines():
                    if line.startswith("ip="):
                        ip = line[3:].strip()
                        break
            else:
                ip = text.strip()
            ipaddress.ip_address(ip)  # проверка, что это действительно IP
            return ip
        except Exception as exc:
            errors.append(f"{kind}: {type(exc).__name__}: {exc}")
    log.info("Не удалось определить публичный IP (%s)", "; ".join(errors))
    return None


def get_ip_info(ip: str, timeout: float = 3.5) -> dict | None:
    """Страна/город/провайдер для IP. Возвращает dict или None."""
    try:
        ipaddress.ip_address(ip)
    except Exception:
        return None
    try:
        text = _http_text(
            f"http://ip-api.com/json/{ip}?fields=status,country,countryCode,city,isp&lang=ru",
            timeout=timeout,
        )
        d = json.loads(text)
        if d.get("status") == "success":
            return {
                "country": str(d.get("country") or "").strip(),
                "cc": str(d.get("countryCode") or "").strip(),
                "city": str(d.get("city") or "").strip(),
                "isp": str(d.get("isp") or "").strip(),
            }
    except Exception:
        pass
    try:
        text = _http_text(f"https://ipwho.is/{ip}?lang=ru", timeout=timeout)
        d = json.loads(text)
        if d.get("success", True):
            conn = d.get("connection") if isinstance(d.get("connection"), dict) else {}
            return {
                "country": str(d.get("country") or "").strip(),
                "cc": str(d.get("country_code") or "").strip(),
                "city": str(d.get("city") or "").strip(),
                "isp": str(conn.get("isp") or conn.get("org") or "").strip(),
            }
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------
# Telnet CLI роутера (Netcraze / Keenetic NDMS)
# --------------------------------------------------------------------------
class RouterError(Exception):
    pass


_ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Za-z0-9]")
_PROMPT_RE = re.compile(rb"\(config[^)]*\)>\s*$")


class RouterTelnet:
    def __init__(self, host: str, port: int, login: str, password: str, timeout: float = 6.0,
                 auth_timeout: float = 8.0):
        self.host = host
        self.port = port
        self.login_name = login
        self.password = password
        self.timeout = timeout
        # Сколько ждать ответа на этапе входа (Login/Password/приглашение CLI).
        self.auth_timeout = float(auth_timeout)
        self.sock: socket.socket | None = None
        self.buf = b""

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _negotiate(self, data: bytes) -> bytes:
        out = bytearray()
        i = 0
        while i < len(data):
            b = data[i]
            if b == 255 and i + 2 < len(data):
                cmd, opt = data[i + 1], data[i + 2]
                # Отказываемся от всех опций telnet (эхо/режим символов и т.п.)
                if cmd == 253:      # DO   -> WONT
                    self.sock.sendall(bytes([255, 252, opt]))
                elif cmd == 251:    # WILL -> DONT
                    self.sock.sendall(bytes([255, 254, opt]))
                elif cmd == 254:    # DONT -> WONT
                    self.sock.sendall(bytes([255, 252, opt]))
                elif cmd == 252:    # WONT -> DONT
                    self.sock.sendall(bytes([255, 254, opt]))
                i += 3
            else:
                out.append(b)
                i += 1
        return bytes(out)

    def _read_more(self, timeout: float = 0.25) -> bool:
        assert self.sock is not None
        self.sock.settimeout(timeout)
        try:
            chunk = self.sock.recv(65536)
        except socket.timeout:
            return False
        except OSError as exc:
            raise RouterError(f"Обрыв связи с роутером: {exc}") from exc
        if not chunk:
            return False
        self.buf += _ANSI_RE.sub(b"", self._negotiate(chunk))
        return True

    def _read_until(self, marker: bytes, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while marker not in self.buf and time.monotonic() < deadline:
            self._read_more(0.25)
        pos = self.buf.find(marker)
        if pos < 0:
            raise RouterError("Роутер не ответил на этапе входа (telnet)")
        out = self.buf[: pos + len(marker)]
        self.buf = self.buf[pos + len(marker):]
        return out

    def _read_prompt(self, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        match = None
        while time.monotonic() < deadline:
            match = _PROMPT_RE.search(self.buf)
            if match:
                break
            self._read_more(0.25)
        match = _PROMPT_RE.search(self.buf)
        if not match:
            raise RouterError("Роутер не ответил (нет приглашения CLI)")
        out = self.buf[: match.end()]
        self.buf = self.buf[match.end():]
        return out.decode("utf-8", "replace").replace("\r", "")

    def _send(self, text: str) -> None:
        assert self.sock is not None
        self.sock.sendall(text.encode("utf-8") + b"\r\n")

    def connect(self) -> None:
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as exc:
            raise RouterError(f"Роутер {self.host}:{self.port} недоступен: {exc}") from exc
        try:
            auth_to = self.auth_timeout or 8.0
            self._read_until(b"Login: ", auth_to)
            self._send(self.login_name)
            self._read_until(b"Password: ", auth_to)
            self._send(self.password)
            self._read_prompt(auth_to)
        except RouterError:
            self.close()
            raise

    def cmd(self, text: str, timeout: float = 8.0) -> str:
        self._send(text)
        return self._read_prompt(timeout)

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


def router_driver(cfg: dict) -> str:
    driver = str(cfg.get("router_driver") or "keenetic").strip().lower()
    return driver if driver in ROUTER_DRIVERS else "keenetic"


def router_enabled(cfg: dict) -> bool:
    return router_driver(cfg) != "none"


def router_protocol(cfg: dict) -> str:
    """Протокол управления: keenetic — telnet/ssh, openwrt/ssh — всегда ssh."""
    driver = router_driver(cfg)
    if driver in ("openwrt", "ssh"):
        return "ssh"
    proto = str(cfg.get("router_protocol") or "telnet").strip().lower()
    return proto if proto in ("telnet", "ssh") else "telnet"


def _router_conn(cfg: dict, timeout: float = 6.0) -> RouterTelnet:
    return RouterTelnet(
        str(cfg["router_host"]),
        int(cfg["router_telnet_port"]),
        str(cfg["router_login"]),
        str(cfg["router_password"]),
        timeout=timeout,
    )


class RouterSSH:
    """SSH-клиент для роутеров (OpenWrt, Keenetic по SSH, универсальные команды).

    Использует paramiko (уже входит в релизную сборку). На роутере должен быть
    включён SSH; логин/пароль или ключ задаются в настройках программы.
    """

    def __init__(self, cfg: dict, timeout: float = 7.0):
        self.host = str(cfg.get("router_host") or "")
        self.port = int(cfg.get("router_ssh_port") or 22)
        self.login_name = str(cfg.get("router_login") or "")
        self.password = str(cfg.get("router_password") or "")
        self.key_path = str(cfg.get("router_ssh_key") or "").strip()
        self.timeout = timeout
        self.client = None
        self.chan = None
        self.buf = b""

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def connect(self) -> None:
        try:
            import paramiko  # type: ignore
        except Exception as exc:
            raise RouterError("SSH-клиент недоступен в этой сборке (нужен paramiko)") from exc
        key_path = os.path.expanduser(self.key_path) if self.key_path else ""
        if not key_path and not self.password:
            raise RouterError("не задан пароль или SSH-ключ роутера (откройте «Настроить»)")
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kwargs = dict(hostname=self.host, port=self.port, username=self.login_name,
                      timeout=self.timeout, banner_timeout=self.timeout, auth_timeout=self.timeout,
                      look_for_keys=False, allow_agent=False)
        try:
            if key_path:
                client.connect(key_filename=key_path, passphrase=self.password or None, **kwargs)
            else:
                client.connect(password=self.password, **kwargs)
        except Exception as exc:
            try:
                client.close()
            except Exception:
                pass
            raise RouterError(f"SSH {self.host}:{self.port} недоступен: {str(exc)[:180]}") from exc
        self.client = client

    def exec(self, command: str, timeout: float = 8.0) -> tuple[int, str, str]:
        assert self.client is not None
        try:
            _stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
            out = stdout.read(256 * 1024).decode("utf-8", "replace")
            err = stderr.read(64 * 1024).decode("utf-8", "replace")
            rc = stdout.channel.recv_exit_status()
        except Exception as exc:
            raise RouterError(f"SSH-команда не выполнена: {str(exc)[:160]}") from exc
        return int(rc), out, err

    def close(self) -> None:
        if self.chan is not None:
            try:
                self.chan.close()
            except Exception:
                pass
            self.chan = None
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None


class _KeeneticSSH(RouterSSH):
    """Интерактивная CLI-сессия NDMS (Keenetic/Netcraze) поверх SSH."""

    def _read_prompt(self, timeout: float) -> str:
        assert self.client is not None
        if self.chan is None:
            try:
                self.chan = self.client.invoke_shell(width=220, height=60)
            except Exception as exc:
                raise RouterError(f"Не удалось открыть SSH-сессию: {str(exc)[:160]}") from exc
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.chan.recv_ready():
                chunk = self.chan.recv(65536)
                if chunk:
                    self.buf += _ANSI_RE.sub(b"", chunk).replace(b"\r", b"")
            match = _PROMPT_RE.search(self.buf)
            if match:
                out = self.buf[: match.end()]
                self.buf = self.buf[match.end():]
                return out.decode("utf-8", "replace")
            if self.chan.exit_status_ready() and not self.chan.recv_ready():
                break
            time.sleep(0.05)
        raise RouterError("Роутер не ответил (нет приглашения CLI по SSH)")

    def login(self, timeout: float = 9.0) -> None:
        self._read_prompt(timeout)

    def cmd(self, text: str, timeout: float = 8.0) -> str:
        assert self.chan is not None
        try:
            self.chan.send(text + "\n")
        except Exception as exc:
            raise RouterError(f"Обрыв SSH-сессии: {str(exc)[:160]}") from exc
        return self._read_prompt(timeout)


def _parse_interface(text: str) -> dict:
    data: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        for key in ("link:", "connected:", "state:"):
            if s.startswith(key) and key[:-1] not in data:
                data[key[:-1]] = s.split(":", 1)[1].strip()
    return {
        "link": data.get("link", "?"),
        "connected": data.get("connected", "?"),
        "state": data.get("state", "?"),
        "on": data.get("connected") == "yes" or data.get("link") == "up",
        "driver": "keenetic",
    }


def _keenetic_commands(cfg: dict, cmds: list[tuple[str, float]]) -> list[str]:
    """Выполняет команды NDMS через telnet или SSH, возвращает ответы."""
    iface = cfg["router_interface"]
    if router_protocol(cfg) == "ssh":
        with _KeeneticSSH(cfg) as ssh:
            ssh.login()
            return [ssh.cmd(cmd, timeout=timeout) for cmd, timeout in cmds]
    with _router_conn(cfg) as rt:
        return [rt.cmd(cmd, timeout=timeout) for cmd, timeout in cmds]


def _openwrt_exec(cfg: dict, command: str, timeout: float = 10.0) -> tuple[int, str, str]:
    with RouterSSH(cfg) as ssh:
        return ssh.exec(command, timeout=timeout)


def _parse_json_up(text: str) -> bool | None:
    """Ищет "up": true/false в JSON-ответе ubus/ifstatus."""
    text = text.strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
        if isinstance(data, dict) and "up" in data:
            return bool(data.get("up"))
    except Exception:
        pass
    match = re.search(r'"up"\s*:\s*(true|false)', text, re.I)
    if match:
        return match.group(1).lower() == "true"
    return None


def _openwrt_status(cfg: dict, iface: str | None = None) -> dict:
    iface = iface or cfg["router_interface"]
    rc, out, err = _openwrt_exec(
        cfg,
        f"ubus call network.interface.{iface} status 2>/dev/null || ifstatus {iface} 2>/dev/null",
        timeout=9.0,
    )
    up = _parse_json_up(out)
    if up is None:
        # запасной вариант — состояние сетевого устройства
        rc2, out2, err2 = _openwrt_exec(
            cfg, f"ip link show dev {iface} 2>&1 || ifconfig {iface} 2>&1", timeout=8.0)
        text = (out2 + "\n" + err2).lower()
        if "does not exist" in text or "not found" in text or "no such device" in text:
            raise RouterError(f"На роутере нет интерфейса {iface}")
        up = bool(re.search(r"state up\b|<[^>]*\bup\b[^>]*>|flags=\d+<[^>]*\bup\b", text))
    state = "up" if up else "down"
    return {"link": state, "connected": "yes" if up else "no", "state": state,
            "on": bool(up), "driver": "openwrt"}


def _openwrt_set_power(cfg: dict, turn_on: bool, iface: str | None = None) -> None:
    iface = iface or cfg["router_interface"]
    action = "up" if turn_on else "down"
    rc, out, err = _openwrt_exec(
        cfg,
        f"ubus call network.interface.{iface} {action} >/dev/null 2>&1 || if{action} {iface}",
        timeout=12.0,
    )
    if rc != 0:
        msg = (err or out).strip()[:200] or f"код {rc}"
        raise RouterError(f"OpenWrt отклонил команду {action}: {msg}")


def _parse_generic_state(text: str) -> bool:
    """Разбирает ответ универсальной команды статуса: up/down, on/off, 1/0, true/false, JSON \"up\"."""
    low = text.strip().lower()
    if not low:
        raise RouterError("команда статуса ничего не вывела")
    json_up = _parse_json_up(low)
    if json_up is not None:
        return json_up
    on_words = {"up", "on", "enabled", "running", "active", "true", "1", "yes", "connected"}
    off_words = {"down", "off", "disabled", "stopped", "inactive", "false", "0", "no", "disconnected"}
    for line in low.splitlines():
        tokens = line.strip().strip(".:!").split()
        if not tokens:
            continue
        s = tokens[0]
        if s in on_words:
            return True
        if s in off_words:
            return False
    if re.search(r"\bstate up\b|<[^>]*\bup\b[^>]*>", low):
        return True
    if re.search(r"\bstate down\b|\bdown\b", low) and not re.search(r"\bup\b|\brunning\b|\bactive\b", low):
        return False
    has_on = any(re.search(rf"\b{re.escape(w)}\b", low) for w in on_words)
    has_off = any(re.search(rf"\b{re.escape(w)}\b", low) for w in off_words)
    if has_on and not has_off:
        return True
    if has_off and not has_on:
        return False
    raise RouterError("не удалось разобрать ответ команды статуса (нужно up/down, on/off, 1/0 или JSON \"up\")")


def _generic_status(cfg: dict) -> dict:
    command = str(cfg.get("router_status_cmd") or "").strip()
    if not command:
        raise RouterError("не задана SSH-команда статуса (откройте «Настроить»)")
    rc, out, err = _openwrt_exec(cfg, command, timeout=9.0)
    if rc != 0 and not out.strip():
        raise RouterError(f"команда статуса вернула код {rc}: {(err or '').strip()[:160]}")
    on = _parse_generic_state(out or err)
    state = "up" if on else "down"
    return {"link": state, "connected": "yes" if on else "no", "state": state,
            "on": bool(on), "driver": "ssh"}


def router_status(cfg: dict) -> dict:
    driver = router_driver(cfg)
    if driver == "none":
        return {"link": "n/a", "connected": "no", "state": "disabled", "on": False,
                "driver": "none"}
    if driver == "keenetic":
        iface = cfg["router_interface"]
        out = _keenetic_commands(cfg, [(f"show interface {iface}", 8.0)])[0]
        return _parse_interface(out)
    if driver == "openwrt":
        return _openwrt_status(cfg)
    return _generic_status(cfg)


def _keenetic_iface_cmd(cfg: dict, iface: str, turn_on: bool, timeout: float = 8.0) -> None:
    """Keenetic NDMS: interface <iface> → up/down → exit."""
    _i, out, _e = _keenetic_commands(cfg, [
        (f"interface {iface}", timeout),
        ("up" if turn_on else "down", timeout),
        ("exit", timeout),
    ])
    bad = ("not found", "unknown command", "invalid", "error", "failed", "denied")
    if any(word in out.lower() for word in bad):
        raise RouterError(f"Роутер отклонил команду: {out.strip()[:200]}")


def router_set_power(cfg: dict, turn_on: bool) -> None:
    """Включает/выключает существующий VPN-интерфейс. Настройки (ключи, адреса, WAN) не меняются."""
    driver = router_driver(cfg)
    if driver == "none":
        if turn_on:
            raise RouterError("роутер не используется (режим «Только ПК»)")
        return
    if driver == "keenetic":
        _keenetic_iface_cmd(cfg, cfg["router_interface"], turn_on)
        return
    if driver == "openwrt":
        _openwrt_set_power(cfg, turn_on)
        return
    # универсальный SSH-драйвер
    command = str(cfg.get("router_up_cmd" if turn_on else "router_down_cmd") or "").strip()
    if not command:
        raise RouterError("не задана SSH-команда включения/выключения VPN (откройте «Настроить»)")
    rc, out, err = _openwrt_exec(cfg, command, timeout=12.0)
    if rc != 0:
        raise RouterError(f"SSH-команда вернула код {rc}: {(err or out).strip()[:180]}")


# --------------------------------------------------------------------------
# Режим «Переподключить интернет» (главный): переподключение интернета (WAN)
# на роутере одной попыткой, без VPN компьютера и без VPN роутера.
# --------------------------------------------------------------------------
_VPN_IFACE_RE = re.compile(
    r"^(wireguard|openvpn|sstp|l2tp|pptp|eoip|ipsec|tun|tap|wg|vpn|amnezia|outline|singbox|clash)",
    re.I,
)


def _wan_from_routes(text: str, exclude=()) -> str:
    """Определяет WAN-интерфейс по таблице маршрутов Keenetic (show ip route).

    Берёт интерфейс, через который идёт больше всего маршрутов с реальным
    шлюзом (не 0.0.0.0), исключая VPN-интерфейсы и заданный интерфейс.
    """
    skip = {str(x).lower() for x in exclude if x}
    counts: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        dest, gw, iface = parts[0], parts[1], parts[2]
        if "/" not in dest or gw == "0.0.0.0":
            continue
        if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", gw):
            continue
        if iface.lower() in skip or _VPN_IFACE_RE.match(iface):
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,40}", iface):
            continue
        counts[iface] = counts.get(iface, 0) + 1
    if not counts:
        return ""
    return max(counts.items(), key=lambda kv: kv[1])[0]


def router_wan_name(cfg: dict) -> str:
    """Имя WAN-интерфейса роутера: из настроек или автоопределение."""
    driver = router_driver(cfg)
    if driver == "none":
        raise RouterError("роутер не используется (режим «Только ПК»)")
    wan = str(cfg.get("router_wan_interface") or "").strip()
    if wan:
        return wan
    if driver == "openwrt":
        return "wan"
    if driver == "keenetic":
        out = _keenetic_commands(cfg, [("show ip route", 9.0)])[0]
        wan = _wan_from_routes(out, exclude=(cfg.get("router_interface") or "",))
        if not wan:
            raise RouterError("не удалось определить интернет-интерфейс (WAN) на роутере — "
                              "укажите его в «Настроить» → «WAN-интерфейс»")
        return wan
    raise RouterError("не задан WAN-интерфейс роутера — укажите его в «Настроить» "
                      "(или SSH-команды переподключения WAN в config.json)")


def router_wan_status(cfg: dict, wan: str | None = None) -> bool:
    """Поднят ли WAN-интерфейс (link/connected)."""
    driver = router_driver(cfg)
    wan = wan or router_wan_name(cfg)
    if driver == "keenetic":
        out = _keenetic_commands(cfg, [(f"show interface {wan}", 8.0)])[0]
        st = _parse_interface(out)
        return st["connected"] == "yes" or st["state"] == "up" or st["link"] == "up"
    if driver == "openwrt":
        return bool(_openwrt_status(cfg, wan)["on"])
    return True


def router_reconnect_wan(cfg: dict, wan: str | None = None) -> tuple[bool, str]:
    """Переподключает интернет (WAN) на роутере: down → пауза → up.

    Возвращает (успех, текст ошибки). Настройки провайдера (логин/пароль PPPoE,
    VLAN, IP) не меняются — только переподключение существующего интерфейса.
    """
    driver = router_driver(cfg)
    if driver == "none":
        return False, "роутер не используется (режим «Только ПК»)"
    try:
        wan = wan or router_wan_name(cfg)
    except Exception as exc:
        return False, str(exc)[:220]
    try:
        if driver == "keenetic":
            _keenetic_iface_cmd(cfg, wan, False, 9.0)
            time.sleep(3.0)
            _keenetic_iface_cmd(cfg, wan, True, 9.0)
        elif driver == "openwrt":
            _openwrt_set_power(cfg, False, wan)
            time.sleep(3.0)
            _openwrt_set_power(cfg, True, wan)
        else:
            down_cmd = str(cfg.get("router_wan_down_cmd") or "").strip() or f"ifdown {wan}"
            up_cmd = str(cfg.get("router_wan_up_cmd") or "").strip() or f"ifup {wan}"
            rc, out, err = _openwrt_exec(cfg, down_cmd, timeout=12.0)
            if rc != 0 and not (out or "").strip():
                raise RouterError(f"команда переподключения вернула код {rc}: {(err or '').strip()[:160]}")
            time.sleep(3.0)
            rc, out, err = _openwrt_exec(cfg, up_cmd, timeout=12.0)
            if rc != 0 and not (out or "").strip():
                raise RouterError(f"команда включения WAN вернула код {rc}: {(err or '').strip()[:160]}")
    except Exception as exc:
        return False, str(exc)[:220]
    log.info("WAN-интерфейс %s переподключён на роутере (%s)", wan, driver)
    return True, ""


def router_reboot(cfg: dict) -> tuple[bool, str]:
    """Перезагружает роутер (для провайдеров, которые не меняют IP после WAN-переподключения).

    Keenetic/Netcraze: CLI-команда «system reboot» (telnet/SSH).
    OpenWrt/ImmortalWrt: SSH-команда «reboot» (или router_reboot_cmd).
    Другой роутер: router_reboot_cmd (по умолчанию «reboot»).
    Настройки роутера не меняются. Возвращает (успех, текст ошибки).
    """
    driver = router_driver(cfg)
    if driver == "none":
        return False, "роутер не используется (режим «Только ПК»)"
    if driver == "keenetic":
        out = ""
        try:
            out = _keenetic_commands(cfg, [("system reboot", 7.0)])[0]
        except Exception as exc:
            # При перезагрузке роутер обычно обрывает сессию, не прислав приглашение.
            log.info("Keenetic: сессия закрылась после команды перезагрузки (%s)", str(exc)[:120])
        bad = ("not found", "unknown command", "invalid", "error", "failed", "denied", "syntax")
        if out and any(word in out.lower() for word in bad):
            return False, f"роутер отклонил команду перезагрузки: {out.strip()[:180]}"
        log.info("Роутер Keenetic перезагружается по команде (system reboot)")
        return True, ""
    cmd = str(cfg.get("router_reboot_cmd") or "").strip()
    if driver == "openwrt":
        cmd = cmd or "reboot"
    if not cmd:
        cmd = "reboot"
    try:
        rc, out, err = _openwrt_exec(cfg, cmd, timeout=9.0)
    except Exception as exc:
        # Обрыв SSH сразу после команды reboot — штатное поведение.
        log.info("SSH: сессия закрылась после команды перезагрузки (%s)", str(exc)[:120])
        return True, ""
    if rc != 0 and not (out or "").strip():
        return False, f"SSH-команда перезагрузки вернула код {rc}: {(err or '').strip()[:160]}"
    log.info("Роутер перезагружается по SSH-команде (%s)", driver)
    return True, ""


def wait_router_state(cfg: dict, target_on: bool, timeout: float) -> tuple[bool, dict | None, Exception | None]:
    """Ждёт, пока интерфейс роутера реально перейдёт в нужное состояние."""
    deadline = time.monotonic() + timeout
    last_st = None
    last_err: Exception | None = None
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(0.7, max(0.05, left)))
        try:
            last_st = router_status(cfg)
            last_err = None
            if bool(last_st["on"]) == bool(target_on):
                return True, last_st, None
        except Exception as exc:
            last_err = exc
            log.info("Ожидание состояния роутера: %s", exc)
    return False, last_st, last_err


def apply_router_power(cfg: dict, turn_on: bool) -> tuple[bool, dict | None, str]:
    """Отправляет up/down (с повтором при сбое) и ждёт смены состояния.
    Возвращает (успех, статус, текст ошибки)."""
    last_err = ""
    for attempt in (1, 2):
        try:
            router_set_power(cfg, turn_on)
            ok, st, err = wait_router_state(cfg, turn_on, 30.0 if turn_on else 18.0)
            if ok:
                return True, st, ""
            last_err = f"роутер не сменил состояние за отведённое время ({err or 'таймаут'})"
            if attempt == 1:
                time.sleep(0.8)
                continue
        except Exception as exc:
            last_err = str(exc)
            if attempt == 1:
                time.sleep(0.8)
                continue
    return False, None, last_err


# --------------------------------------------------------------------------
# Переключение роутера одной операцией (CLI/совместимость)
# --------------------------------------------------------------------------
def toggle_core(cfg: dict, progress=None) -> dict:
    """Переключает состояние туннеля роутера и дожидается смены публичного IP."""

    def emit(event: str, **data):
        if progress is not None:
            try:
                progress(event, **data)
            except Exception:
                log.exception("progress callback error")

    result = {
        "target_on": None,
        "state_before": None,
        "before_ip": None,
        "after_ip": None,
        "connected": False,
        "ip_changed": False,
        "success": False,
    }

    ip_box: dict[str, str | None] = {"ip": None}

    def _fetch_before_ip():
        try:
            ip_box["ip"] = get_public_ip(timeout=4.0)
        except Exception:
            log.exception("Не удалось получить IP до операции")

    ip_thread = threading.Thread(target=_fetch_before_ip, name="BeforeIP", daemon=True)
    ip_thread.start()

    st = router_status(cfg)
    before_on = bool(st["on"])
    target = not before_on
    result["state_before"] = before_on
    result["target_on"] = target
    emit("state_before", vpn_on=before_on, target=target)

    ip_thread.join(timeout=6.0)
    before_ip = ip_box["ip"]
    result["before_ip"] = before_ip
    emit("ip_before", ip=before_ip)

    router_set_power(cfg, target)
    emit("command_sent", target=target)

    connected, _st2, _err = wait_router_state(cfg, target, 28.0 if target else 16.0)
    result["connected"] = connected
    emit("state_changed", connected=connected, target=target)

    after_ip = None
    if connected:
        ip_deadline = time.monotonic() + 16.0
        while True:
            after_ip = get_public_ip(timeout=4.0)
            if after_ip:
                result["after_ip"] = after_ip
                if before_ip is None or after_ip != before_ip:
                    break
            left = ip_deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(0.7, left))
    result["after_ip"] = after_ip
    result["ip_changed"] = bool(before_ip and after_ip and before_ip != after_ip)
    result["success"] = bool(connected and after_ip is not None and (before_ip is None or result["ip_changed"]))
    emit("done", result=result)
    return result


# --------------------------------------------------------------------------
# Горячая клавиша (Win32 RegisterHotKey)
# --------------------------------------------------------------------------
def parse_hotkey(spec: str) -> tuple[int, int, str]:
    """'ctrl+alt+r' -> (modifiers, vk, 'Ctrl+Alt+R')."""
    mods = 0
    vk = None
    names = []
    parts = [p.strip().lower() for p in str(spec).replace(" ", "").split("+") if p.strip()]
    if not parts:
        raise ValueError("пустая горячая клавиша")
    for p in parts:
        if p in ("ctrl", "control"):
            mods |= 0x0002
            names.append("Ctrl")
        elif p == "alt":
            mods |= 0x0001
            names.append("Alt")
        elif p == "shift":
            mods |= 0x0004
            names.append("Shift")
        elif p in ("win", "super", "cmd"):
            mods |= 0x0008
            names.append("Win")
        elif re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", p):
            vk = 0x6F + int(p[1:])
            names.append(p.upper())
        elif len(p) == 1 and (p.isalpha() or p.isdigit()):
            vk = ord(p.upper())
            names.append(p.upper())
        elif p in ("space", "insert", "delete", "home", "end", "pageup", "pagedown", "pause"):
            vk = {"space": 0x20, "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23,
                  "pageup": 0x21, "pagedown": 0x22, "pause": 0x13}[p]
            names.append(p.capitalize())
        else:
            raise ValueError(f"неизвестная клавиша: {p}")
    if vk is None:
        raise ValueError("в горячей клавише нет основной клавиши (например, R или F9)")
    return mods, vk, "+".join(names)


class HotkeyListener(threading.Thread):
    """Создаёт скрытое окно, регистрирует глобальную горячую клавишу и слушает её."""

    def __init__(self, mods: int, vk: int, callback):
        super().__init__(name="HotkeyListener", daemon=True)
        self.mods = mods
        self.vk = vk
        self.callback = callback
        self.hwnd = None
        self.registered = False
        self.error = None
        self.ready = threading.Event()
        self._wndproc_ref = None
        self._class_name = f"{HOTKEY_CLASS}.{id(self)}"
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_api()

    def _configure_api(self):
        u = self._user32
        self._WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                                           wintypes.WPARAM, wintypes.LPARAM)
        u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.DefWindowProcW.restype = ctypes.c_ssize_t
        u.RegisterClassW.argtypes = [ctypes.c_void_p]
        u.RegisterClassW.restype = wintypes.ATOM
        u.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        u.UnregisterClassW.restype = wintypes.BOOL
        u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                      wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        u.CreateWindowExW.restype = wintypes.HWND
        u.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        u.RegisterHotKey.restype = wintypes.BOOL
        u.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        u.UnregisterHotKey.restype = wintypes.BOOL
        u.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        u.GetMessageW.restype = wintypes.BOOL
        u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.DispatchMessageW.restype = ctypes.c_ssize_t
        u.DestroyWindow.argtypes = [wintypes.HWND]
        u.PostQuitMessage.argtypes = [ctypes.c_int]
        u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.PostMessageW.restype = wintypes.BOOL
        k = self._kernel32
        k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k.GetModuleHandleW.restype = wintypes.HMODULE

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == 0x0312:  # WM_HOTKEY
            threading.Thread(target=self._safe_callback, name="HotkeyAction", daemon=True).start()
            return 0
        if msg == 0x0010:  # WM_CLOSE
            self._user32.DestroyWindow(hwnd)
            return 0
        if msg == 0x0002:  # WM_DESTROY
            self._user32.PostQuitMessage(0)
            return 0
        return self._user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _safe_callback(self):
        try:
            self.callback()
        except Exception:
            log.exception("Ошибка обработки горячей клавиши")

    def run(self):
        u = self._user32
        try:
            class WNDCLASSW(ctypes.Structure):
                _fields_ = [
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", self._WNDPROC),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE),
                    ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                ]

            self._wndproc_ref = self._WNDPROC(self._wndproc)
            hinst = self._kernel32.GetModuleHandleW(None)
            wc = WNDCLASSW()
            wc.style = 0
            wc.lpfnWndProc = self._wndproc_ref
            wc.cbClsExtra = 0
            wc.cbWndExtra = 0
            wc.hInstance = hinst
            wc.hIcon = None
            wc.hCursor = None
            wc.hbrBackground = None
            wc.lpszMenuName = None
            wc.lpszClassName = self._class_name
            u.RegisterClassW(ctypes.byref(wc))
            self.hwnd = u.CreateWindowExW(0, self._class_name, "IPChanger Hotkey", 0, 0, 0, 0, 0,
                                          None, None, hinst, None)
            if not self.hwnd:
                self.error = f"CreateWindowExW failed: {ctypes.get_last_error()}"
                return
            # MOD_NOREPEAT = 0x4000 — не повторять при удержании клавиши
            ok = u.RegisterHotKey(self.hwnd, HOTKEY_ID, self.mods | 0x4000, self.vk)
            self.registered = bool(ok)
            if not ok:
                self.error = f"RegisterHotKey failed: {ctypes.get_last_error()}"
                log.warning("Не удалось зарегистрировать горячую клавишу: %s", self.error)
            self.ready.set()
            msg = wintypes.MSG()
            while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                u.TranslateMessage(ctypes.byref(msg))
                u.DispatchMessageW(ctypes.byref(msg))
            if self.registered and self.hwnd:
                u.UnregisterHotKey(self.hwnd, HOTKEY_ID)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            log.exception("Ошибка потока горячей клавиши")
        finally:
            self.ready.set()
            self.hwnd = None

    def stop(self):
        hwnd = self.hwnd
        if hwnd:
            self._user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE


# --------------------------------------------------------------------------
# Звук и Win32-мелочи
# --------------------------------------------------------------------------
def play_sound(kind: str, enabled: bool) -> None:
    if not enabled or winsound is None:
        return
    try:
        if kind == "start":
            winsound.Beep(760, 50)
        elif kind == "on":
            winsound.Beep(880, 70)
            winsound.Beep(1245, 110)
        elif kind == "off":
            winsound.Beep(1245, 70)
            winsound.Beep(880, 110)
        else:
            winsound.Beep(300, 220)
    except Exception:
        pass


def message_box(text: str, title: str, flags: int = 0x40) -> None:
    if not IS_WINDOWS:
        try:
            import tkinter as tk
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            if flags == 0x10:
                messagebox.showerror(title, text)
            elif flags == 0x30:
                messagebox.showwarning(title, text)
            else:
                messagebox.showinfo(title, text)
            root.destroy()
        except Exception:
            log.info("%s: %s", title, text)
        return
    try:
        fn = ctypes.WinDLL("user32").MessageBoxW
        fn.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
        fn.restype = ctypes.c_int
        fn(None, text, title, flags)
    except Exception:
        pass


_SINGLE_INSTANCE_HANDLE = None


def acquire_single_instance():
    """Не даёт запустить две копии. Возвращает handle или None, если уже запущено."""
    global _SINGLE_INSTANCE_HANDLE
    if not IS_WINDOWS:
        # Linux/macOS: flock на файле блокировки в папке данных
        try:
            import fcntl
            os.makedirs(ensure_data_dir(), exist_ok=True)
            fh = open(os.path.join(data_dir(), "ipchanger.lock"), "w")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                return None
            _SINGLE_INSTANCE_HANDLE = fh
            return fh
        except Exception:
            log.debug("Не удалось создать файл блокировки", exc_info=True)
            return True
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    handle = k32.CreateMutexW(None, False, MUTEX_NAME)
    err = ctypes.get_last_error()
    if err == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


def tk_hotkey_sequence(spec: str) -> str:
    """'ctrl+alt+r' -> '<Control-Alt-r>' для локальных горячих клавиш Tk (Linux)."""
    parts = [p.strip().lower() for p in str(spec or "").replace(" ", "").split("+") if p.strip()]
    if not parts:
        return ""
    mods: list[str] = []
    key = ""
    for p in parts:
        if p in ("ctrl", "control"):
            mod = "Control"
        elif p == "alt":
            mod = "Alt"
        elif p == "shift":
            mod = "Shift"
        elif p in ("win", "super", "meta"):
            mod = "Mod4" if IS_LINUX else "Command"
        else:
            key = p
            continue
        if mod not in mods:
            mods.append(mod)
    if not key:
        return ""
    if len(key) == 1 or re.fullmatch(r"f([1-9]|1[0-2])", key):
        key_name = key.upper() if len(key) == 1 else key.upper()
    elif key in ("space", "tab", "return", "escape"):
        key_name = key
    else:
        return ""
    return "<" + "-".join(mods + [key_name]) + ">"
