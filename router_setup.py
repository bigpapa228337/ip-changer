# -*- coding: utf-8 -*-
"""
Автопоиск роутеров в локальной сети и автоматическая настройка подключения.

Пользователь вводит только адрес роутера (или нажимает «Найти роутер»), логин и
пароль. Программа сама находит роутер в сети, определяет его тип
(Keenetic/Netcraze, OpenWrt/ImmortalWrt), протокол управления (telnet/SSH),
VPN-интерфейс для переключения и WAN-интерфейс для сброса интернета.

Пароли, ключи и содержимое веб-страниц роутера никогда не пишутся в лог и не
возвращаются в результатах — только адреса, имена интерфейсов и названия моделей.
"""
from __future__ import annotations

import concurrent.futures as cf
import errno
import ipaddress
import json
import os
import re
import select
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

import common

log = common.log

# Частные адреса, по которым чаще всего живут роутеры (шлюз проверяется отдельно).
COMMON_ROUTER_IPS = (
    "192.168.0.1", "192.168.0.254", "192.168.1.1", "192.168.1.254",
    "192.168.2.1", "192.168.3.1", "192.168.8.1", "192.168.10.1",
    "192.168.11.1", "192.168.31.1", "192.168.50.1", "192.168.88.1",
    "192.168.100.1", "192.168.100.254", "192.168.123.1", "10.0.0.1",
    "10.0.0.138", "10.0.1.1", "172.16.0.1",
)

WEB_PORTS = (80, 443)
TELNET_PORTS = (23, 2323)
SSH_PORTS = (22,)
MGMT_PORTS = (80, 443, 23, 2323, 22)

_VPN_NAME_RE = re.compile(
    r"(wireguard|openvpn|sstp|l2tp|pptp|eoip|ipsec|amnezia|outline|singbox|sing-box|"
    r"clash|xray|vpn|(^|[^a-z])(wg|tun|tap)[0-9_]*([^a-z]|$))",
    re.I,
)

# Правила распознавания производителя по заголовкам/титулу/тексту веб-страницы.
_VENDOR_RULES = (
    (("keenetic", "netcraze", "ndms"), "Keenetic / Netcraze", "keenetic"),
    (("immortalwrt", "openwrt", "luci"), "OpenWrt / ImmortalWrt", "openwrt"),
    (("mikrotik", "routeros", "routerboard"), "MikroTik", ""),
    (("tp-link", "tplink", "tp_link", "archer", "tl-wr", "tl-mr", "cmlogin", "tplinklogin"),
     "TP-Link", ""),
    (("asuswrt", "asus", "rt-ac", "rt-ax"), "ASUS", ""),
    (("d-link", "dlink", "dir-300", "dir-6", "dir-8"), "D-Link", ""),
    (("zyxel", "keenetic"), "Zyxel", ""),
    (("huawei", "echolife", "hg824", "hg8010"), "Huawei", ""),
    (("xiaomi", "miwifi", "redmi"), "Xiaomi", ""),
    (("tenda",), "Tenda", ""),
    (("netgear", "nighthawk"), "NETGEAR", ""),
    (("ubiquiti", "unifi", "edgeos", "edgerouter"), "Ubiquiti", ""),
    (("mercusys",), "Mercusys", ""),
    (("totolink",), "Totolink", ""),
    (("sagemcom",), "Sagemcom", ""),
    (("eltex",), "Eltex", ""),
    (("linksys",), "Linksys", ""),
    (("cisco",), "Cisco", ""),
    (("beeline", "smartbox", "smart box"), "Beeline", ""),
)

# Слова, которые не могут быть именем интерфейса в выводе show interface.
_NOT_IFACE = {
    "interface", "interfaces", "name", "index", "link", "state", "connected",
    "description", "protocol", "type", "ip", "address", "mask", "mtu", "flags",
    "up", "down", "yes", "no", "enabled", "disabled", "summary", "all", "none",
    "total", "speed", "duplex", "mac", "id", "status", "network", "gateway",
    "destination", "netmask", "metric", "via", "dev", "default", "device",
}

class _NotSupported(Exception):
    """Устройство ответило, но это не поддерживаемая система (не NDMS/OpenWrt)."""


# --------------------------------------------------------------------------
# Сеть: шлюзы, локальные адреса, проверка портов
# --------------------------------------------------------------------------
def _is_private_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(str(ip).strip())
        return addr.version == 4 and addr.is_private and not addr.is_loopback
    except Exception:
        return False


def _valid_ipv4(value: str) -> bool:
    try:
        return ipaddress.ip_address(str(value).strip()).version == 4
    except Exception:
        return False


def _run_quiet(args: list[str], timeout: float = 4.0) -> str:
    """Запускает системную команду без окна и возвращает stdout (или пустую строку)."""
    kwargs: dict = {}
    if common.IS_WINDOWS:
        try:
            kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        except Exception:
            pass
    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout, **kwargs)
    except Exception:
        return ""
    raw = proc.stdout or b""
    for enc in ("cp866", "mbcs", "utf-8"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def _parse_route_windows(text: str) -> list[tuple[int, str]]:
    """Возвращает [(метрика, шлюз)] из вывода `route print -4` (только частные IPv4)."""
    found: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        if parts[0] != "0.0.0.0" or parts[1] != "0.0.0.0":
            continue
        gw, metric = parts[2], parts[4]
        if not (_valid_ipv4(gw) and _is_private_ip(gw)):
            continue
        try:
            m = int(metric)
        except ValueError:
            m = 9999
        if gw not in found or m < found[gw]:
            found[gw] = m
    return sorted(((m, gw) for gw, m in found.items()), key=lambda it: it[0])


def _parse_ipconfig_gateways(text: str) -> list[str]:
    """Запасной разбор `ipconfig`: строки шлюза содержат IPv4-адрес (любой язык Windows)."""
    out: list[str] = []
    for line in text.splitlines():
        low = line.lower()
        if ("шлюз" in low or "gateway" in low) and ":" in line:
            for ip in re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", line.split(":", 1)[1]):
                if _is_private_ip(ip) and ip not in out and not ip.startswith("0."):
                    out.append(ip)
    return out


def default_gateways() -> list[str]:
    """Основные шлюзы (роутеры) по умолчанию, сначала самый приоритетный.

    Возвращаются только частные IPv4-адреса. Ошибки сети/команд не считаются
    критичными: в худшем случае вернётся пустой список.
    """
    ordered: list[str] = []
    if common.IS_WINDOWS:
        rows = _parse_route_windows(_run_quiet(["route", "print", "-4"]))
        ordered.extend(gw for _m, gw in rows)
        if not ordered:
            ordered.extend(_parse_ipconfig_gateways(_run_quiet(["ipconfig"])))
    elif common.IS_MACOS:
        text = _run_quiet(["netstat", "-rn", "-f", "inet"])
        rows: list[tuple[int, str]] = []
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "default" and _valid_ipv4(parts[1]):
                if _is_private_ip(parts[1]):
                    rows.append((len(rows), parts[1]))
        ordered.extend(gw for _m, gw in rows)
    else:
        text = _run_quiet(["ip", "route", "show", "default"])
        rows = []
        for line in text.splitlines():
            m = re.search(r"\bvia\s+(\d{1,3}(?:\.\d{1,3}){3})", line)
            if not m or not _is_private_ip(m.group(1)):
                continue
            mm = re.search(r"\bmetric\s+(\d+)", line)
            rows.append((int(mm.group(1)) if mm else len(rows), m.group(1)))
        ordered.extend(gw for _m, gw in sorted(rows, key=lambda it: it[0]))
        if not ordered:
            # /proc/net/route: Destination=00000000, Gateway — little-endian hex
            try:
                with open("/proc/net/route", "r", encoding="ascii", errors="replace") as fh:
                    for line in fh.read().splitlines()[1:]:
                        parts = line.split()
                        if len(parts) < 4 or parts[1] != "00000000":
                            continue
                        try:
                            raw = int(parts[2], 16)
                            gw = ".".join(str((raw >> (8 * i)) & 0xFF) for i in range(4))
                        except ValueError:
                            continue
                        if _is_private_ip(gw):
                            ordered.append(gw)
            except OSError:
                pass
    # уникальные, в порядке приоритета
    result: list[str] = []
    for gw in ordered:
        if _valid_ipv4(gw) and gw not in result:
            result.append(gw)
    return result


def local_ipv4() -> str:
    """IPv4-адрес компьютера, через который идёт выход в интернет (или пусто)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(0.3)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        return ip if _valid_ipv4(ip) else ""
    except OSError:
        return ""
    finally:
        s.close()


def subnet_hosts(ip: str, limit: int = 254) -> list[str]:
    """Адреса /24 подсети для указанного IPv4 (без .0, .255 и самого ip)."""
    if not _valid_ipv4(ip):
        return []
    prefix = ip.rsplit(".", 1)[0]
    return [f"{prefix}.{n}" for n in range(1, min(255, limit + 1)) if f"{prefix}.{n}" != ip]


def tcp_open(ip: str, port: int, timeout: float = 0.35) -> bool:
    """Неблокирующая проверка TCP-порта с жёстким ограничением по времени."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setblocking(False)
    try:
        rc = s.connect_ex((ip, int(port)))
        if rc == 0:
            return True
        pending = {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY,
                   10035, 10036, 10037, getattr(errno, "WSAEWOULDBLOCK", 10035)}
        if rc not in pending:
            return False
        _r, w, x = select.select([], [s], [s], timeout)
        if not w and not x:
            return False
        return s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
    except (OSError, ValueError):
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def _open_ports(ip: str, ports, timeout: float = 0.35) -> list[int]:
    ports = list(ports)
    if not ports:
        return []
    with cf.ThreadPoolExecutor(max_workers=len(ports)) as pool:
        res = list(pool.map(lambda p: (p, tcp_open(ip, p, timeout)), ports))
    return [p for p, ok in res if ok]


# --------------------------------------------------------------------------
# Веб-отпечаток роутера
# --------------------------------------------------------------------------
def _http_fetch(ip: str, scheme: str, timeout: float) -> dict | None:
    url = f"{scheme}://{ip}/"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) IPChanger/3.1",
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Connection": "close",
    }
    req = urllib.request.Request(url, headers=headers)
    ctx = None
    if scheme == "https":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    status = None
    resp_headers: dict = {}
    raw = b""
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            status = getattr(r, "status", None)
            resp_headers = dict(r.headers.items())
            raw = r.read(64 * 1024)
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            resp_headers = dict(exc.headers.items()) if exc.headers else {}
            raw = exc.read(64 * 1024)
        except Exception:
            raw = b""
    except Exception as exc:
        # Некоторые страницы отдают кривой HTTP-ответ — попробуем прочитать тело сырьём.
        text = str(exc)
        if "BadStatusLine" not in type(exc).__name__ and "BadStatusLine" not in text:
            return None
        raw = text.encode("utf-8", "replace")
        resp_headers = {}
    body = raw.decode("utf-8", "replace")
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    if m:
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(1))).strip()[:120]
    server = ""
    auth = ""
    location = ""
    for k, val in resp_headers.items():
        lk = k.lower()
        if lk == "server":
            server = str(val)[:100]
        elif lk == "www-authenticate":
            auth = str(val)[:120]
        elif lk == "location":
            location = str(val)[:160]
    return {"status": status, "server": server, "auth": auth, "location": location,
            "title": title, "body": body[:24000], "scheme": scheme}


def classify_vendor(*parts: str) -> tuple[str, str]:
    """Определяет производителя и драйвер по тексту (титул, заголовки, начало страницы)."""
    blob = " ".join(str(p or "") for p in parts).lower()
    for keys, vendor, driver in _VENDOR_RULES:
        if any(k in blob for k in keys):
            return vendor, driver
    return "", ""


def _web_fingerprint(ip: str, ports: list[int], timeout: float = 1.2) -> dict:
    """Читает веб-интерфейс роутера (если открыт 80/443) и возвращает отпечаток."""
    schemes: list[str] = []
    if 80 in ports:
        schemes.append("http")
    if 443 in ports:
        schemes.append("https")
    info: dict = {"title": "", "server": "", "vendor": "", "driver": "", "scheme": ""}
    for scheme in schemes:
        got = _http_fetch(ip, scheme, timeout)
        if got is None:
            continue
        vendor, driver = classify_vendor(got.get("title", ""), got.get("server", ""),
                                         got.get("auth", ""), got.get("location", ""),
                                         got.get("body", ""))
        if got["title"] or got["server"] or vendor:
            info.update(title=got.get("title") or "", server=got.get("server") or "",
                        vendor=vendor, driver=driver, scheme=scheme)
            if vendor or got.get("title"):
                break
    return info


def _ports_text(ports: list[int]) -> str:
    parts: list[str] = []
    if 80 in ports or 443 in ports:
        parts.append("веб")
    if 23 in ports or 2323 in ports:
        parts.append("telnet")
    if 22 in ports:
        parts.append("SSH")
    return ", ".join(parts)


def router_label(item: dict) -> str:
    """Короткая подпись для списка найденных роутеров (без секретов)."""
    name = item.get("vendor") or "устройство в сети"
    ports = _ports_text(item.get("ports") or [])
    tail = f" ({ports})" if ports else ""
    gw = " · шлюз" if item.get("is_gateway") else ""
    return f"{item['ip']} — {name}{tail}{gw}"


def _score_router(item: dict) -> int:
    score = 0
    if item.get("is_gateway"):
        score += 100
    if item.get("vendor"):
        score += 30
    if item.get("driver"):
        # Роутер, который программа умеет настраивать сама (Keenetic/OpenWrt),
        # важнее неизвестного шлюза (например, чужого роутера провайдера).
        score += 110
    ports = item.get("ports") or []
    if 23 in ports or 2323 in ports:
        score += 18
    if 22 in ports:
        score += 10
    if 80 in ports or 443 in ports:
        score += 5
    if item.get("is_common"):
        score += 3
    return score


def discover_routers(timeout: float = 0.8, sweep_subnet: bool = True,
                     progress=None) -> list[dict]:
    """Ищет роутеры в локальной сети.

    Проверяет шлюз по умолчанию, типовые адреса роутеров и (по умолчанию) все
    адреса /24 подсети шлюза. Возвращает список словарей, отсортированный по
    вероятности «это роутер»: ip, vendor, driver, title, server, ports,
    is_gateway, label.
    """
    def note(text: str) -> None:
        if callable(progress):
            try:
                progress(text)
            except Exception:
                pass

    gateways = default_gateways()
    note("Определяю шлюз и проверяю роутеры…")

    candidates: dict[str, dict] = {}

    def add(ip: str, *, gateway: bool = False, common_ip: bool = False, sweep: bool = False) -> None:
        if not _valid_ipv4(ip) or not _is_private_ip(ip) or ip.startswith("127."):
            return
        cur = candidates.setdefault(ip, {"is_gateway": False, "is_common": False, "sweep": False})
        cur["is_gateway"] = cur["is_gateway"] or gateway
        cur["is_common"] = cur["is_common"] or common_ip
        cur["sweep"] = cur["sweep"] or sweep

    for gw in gateways:
        add(gw, gateway=True)
    for ip in COMMON_ROUTER_IPS:
        add(ip, common_ip=True)
    if sweep_subnet:
        bases = list(gateways)
        me = local_ipv4()
        if me and _is_private_ip(me) and me not in bases:
            bases.append(me)
        for base in bases[:3]:
            for host in subnet_hosts(base):
                add(host, sweep=True)

    # 1) Параллельно проверяем порты управления.
    jobs: list[tuple[str, int, float]] = []
    for ip, meta in candidates.items():
        direct = meta["is_gateway"] or meta["is_common"]
        t = timeout if direct else min(0.32, timeout)
        for port in MGMT_PORTS:
            jobs.append((ip, port, t))

    open_map: dict[str, set[int]] = {}
    if jobs:
        workers = min(256, max(16, len(jobs)))
        with cf.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(tcp_open, ip, port, t): (ip, port) for ip, port, t in jobs}
            for fut in cf.as_completed(futures):
                ip, port = futures[fut]
                try:
                    ok = fut.result()
                except Exception:
                    ok = False
                if ok:
                    open_map.setdefault(ip, set()).add(port)

    # 2) Отбираем кандидатов: шлюз/типовые адреса с любым портом управления;
    #    остальные — только если открыт веб/telnet (одного SSH на ПК недостаточно).
    shortlist: dict[str, dict] = {}
    for ip, ports in open_map.items():
        meta = candidates.get(ip) or {}
        direct = meta.get("is_gateway") or meta.get("is_common")
        if not direct and not (ports & {80, 443, 23, 2323}):
            continue
        shortlist[ip] = {
            "ip": ip, "ports": sorted(ports),
            "is_gateway": bool(meta.get("is_gateway")),
            "is_common": bool(meta.get("is_common")),
        }

    note("Читаю веб-интерфейсы найденных устройств…")

    # 3) Веб-отпечатки (параллельно).
    def web_job(ip: str, ports: list[int]) -> tuple[str, dict]:
        return ip, _web_fingerprint(ip, ports)

    web_results: dict[str, dict] = {}
    if shortlist:
        with cf.ThreadPoolExecutor(max_workers=min(16, len(shortlist))) as pool:
            futs = [pool.submit(web_job, ip, it["ports"]) for ip, it in shortlist.items()]
            for fut in cf.as_completed(futs):
                try:
                    ip, info = fut.result()
                    web_results[ip] = info
                except Exception:
                    continue

    routers: list[dict] = []
    for ip, item in shortlist.items():
        info = web_results.get(ip) or {}
        item.update({
            "vendor": info.get("vendor") or "",
            "driver": info.get("driver") or "",
            "title": info.get("title") or "",
            "server": info.get("server") or "",
            "scheme": info.get("scheme") or "",
        })
        # Устройства из общей подсети (не шлюз и не типовой адрес роутера) без
        # признаков роутера (титул/производитель/telnet) не показываем как роутеры.
        meta = candidates.get(ip) or {}
        if not (meta.get("is_gateway") or meta.get("is_common")):
            if not (item["vendor"] or item["title"] or (23 in item["ports"] or 2323 in item["ports"])):
                continue
        item["score"] = _score_router(item)
        item["label"] = router_label(item)
        routers.append(item)

    routers.sort(key=lambda it: (-it["score"], tuple(int(x) for x in it["ip"].split("."))))
    if not routers:
        note("Роутеры в сети не найдены.")
    else:
        note(f"Найдено устройств: {len(routers)}.")
    return routers


# --------------------------------------------------------------------------
# Автоматическая настройка: вход, определение системы и интерфейсов
# --------------------------------------------------------------------------
def _split_interfaces(text: str) -> list[str]:
    """Вытаскивает имена интерфейсов из вывода `show interface` Keenetic.

    Поддерживает и таблицу (`Wireguard0 up up WireGuard`), и подробные блоки
    (`id: Wireguard0`, `interface-name: Wireguard0`, заголовок `Wireguard0:`).
    """
    result: list[str] = []

    def add(name: str) -> None:
        if name and name.lower() not in _NOT_IFACE and name not in result \
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.@-]{0,39}", name):
            result.append(name)

    states = {"up", "down", "yes", "no", "connected", "disabled", "enabled", "true", "false"}
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        m = re.match(r"^(?:id|interface-name|interface)\s*:\s*([A-Za-z0-9_.@-]{1,40})\s*$", s, re.I)
        if m:
            add(m.group(1))
            continue
        m = re.match(r"^([A-Za-z][A-Za-z0-9_.@-]{1,39})\s*:\s*$", s)
        if m:
            add(m.group(1))
            continue
        parts = s.replace("\t", " ").split()
        # Строка таблицы: первый токен — имя, дальше есть признаки состояния.
        if len(parts) >= 2 and any(p.strip(":,;").lower() in states for p in parts[1:]):
            add(parts[0].strip(":,;"))
    return result


def _keenetic_vpn_ifaces(if_out: str, route_out: str, wan: str, current: str) -> list[str]:
    """Список VPN-интерфейсов Keenetic: сначала текущий и подключённые."""
    all_names = _split_interfaces(if_out)
    for line in (route_out or "").splitlines():
        parts = line.replace("\t", " ").split()
        if len(parts) >= 3:
            tok = parts[2].strip(":,;")
            if (re.fullmatch(r"[A-Za-z][A-Za-z0-9_.@-]{0,39}", tok)
                    and tok.lower() not in _NOT_IFACE and tok not in all_names):
                all_names.append(tok)
    names: list[str] = []
    for tok in all_names:
        if tok == wan or tok in names:
            continue
        if _VPN_NAME_RE.search(tok) and common._VPN_IFACE_RE.match(tok):
            names.append(tok)
    if not names:
        return []

    def rank(name: str) -> tuple[int, int]:
        is_current = 0 if (current and name == current) else 1
        connected = 0 if _iface_connected(if_out, name) else 1
        return (is_current, connected)

    names.sort(key=rank)
    return names


def _iface_connected(if_out: str, name: str) -> bool:
    """Есть ли признаки up/connected для интерфейса в выводе show interface."""
    text = if_out or ""
    for line in text.splitlines():
        parts = [p.strip(":,;") for p in line.replace("\t", " ").split()]
        if name not in parts:
            continue
        low = line.lower()
        if re.search(r"connected\s*:\s*no|link\s*:\s*down|state\s*:\s*down", low):
            continue
        if (re.search(r"connected\s*:\s*yes|link\s*:\s*up|state\s*:\s*up", low)
                or re.search(r"\b(up|connected|yes|enabled)\b", low)):
            if not re.search(r"\b(down|disconnected|disabled)\b", low):
                return True
    for block in re.split(r"\n\s*\n", text):
        if (re.search(rf"(?im)^\s*(?:id|interface-name|interface)\s*:\s*{re.escape(name)}\s*$", block)
                or re.search(rf"(?im)^\s*{re.escape(name)}\s*:\s*$", block)):
            low = block.lower()
            if re.search(r"connected\s*:\s*yes|link\s*:\s*up|state\s*:\s*up", low):
                return True
    return False


def _wan_from_routes_flex(route_out: str, exclude=()) -> str:
    """Как common._wan_from_routes, но принимает и таблицу из 3 колонок (dest gw iface)."""
    skip = {str(x).lower() for x in exclude if x}
    counts: dict[str, int] = {}
    for line in (route_out or "").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        dest, gw, iface = parts[0], parts[1], parts[2]
        if "/" not in dest or gw == "0.0.0.0":
            continue
        if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", gw):
            continue
        if iface.lower() in skip or common._VPN_IFACE_RE.match(iface):
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,40}", iface):
            continue
        counts[iface] = counts.get(iface, 0) + 1
    if not counts:
        return ""
    return max(counts.items(), key=lambda kv: kv[1])[0]


def _keenetic_wan(if_names: list[str], route_out: str, vpn_names: list[str],
                  current: str = "") -> str:
    """Определяет WAN-интерфейс Keenetic по таблице маршрутов или списку интерфейсов."""
    exclude = list(vpn_names) + ([current] if current else [])
    wan = common._wan_from_routes(route_out, exclude=exclude)
    if not wan:
        wan = _wan_from_routes_flex(route_out, exclude=exclude)
    if wan:
        return wan
    vpn_low = {n.lower() for n in vpn_names}
    fallback: list[str] = []
    for name in if_names:
        low = name.lower()
        if low in vpn_low or low in ("bridge0", "home", "guest", "lan", "loopback"):
            continue
        if _VPN_NAME_RE.search(name):
            continue
        if re.search(r"(isp|pppoe|usb|qmi|modem|wan|beeline|interface|lte|4g|5g)", low):
            fallback.append(name)
    if fallback:
        return fallback[0]
    return ""


def _looks_keenetic(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in ("ndms", "keenetic", "netcraze"))


def _as_ssh_error(host: str, port: int, exc: Exception) -> common.RouterError:
    """Превращает ошибку paramiko в понятное сообщение (без пароля)."""
    msg = str(exc)
    low = msg.lower()
    if any(k in low for k in ("authentication", "auth failed", "permission denied",
                              "password", "неверный")):
        return common.RouterError(f"SSH {host}:{port}: неверный логин или пароль")
    if "timed out" in low or "timeout" in low or "недоступен" in low:
        return common.RouterError(f"SSH {host}:{port}: нет связи ({msg[:120]})")
    return common.RouterError(f"SSH {host}:{port}: {msg[:150]}")


def _try_keenetic(host: str, proto: str, port: int, login: str, password: str,
                  ssh_key: str, cfg: dict) -> dict:
    """Пробует войти в Keenetic/Netcraze по telnet или SSH и определить интерфейсы."""
    trial = dict(cfg)
    trial.update({
        "router_host": host, "router_protocol": proto, "router_login": login,
        "router_password": password, "router_ssh_key": ssh_key,
        "router_interface": cfg.get("router_interface") or "Wireguard0",
    })
    if proto == "telnet":
        trial["router_telnet_port"] = port
        try:
            rt = common.RouterTelnet(host, port, login, password, timeout=5.0, auth_timeout=4.5)
            rt.connect()
        except common.RouterError as exc:
            msg = str(exc)
            if "недоступен" in msg or "Обрыв" in msg:
                raise common.RouterError(f"telnet {host}:{port}: {msg[:150]}") from exc
            raise common.RouterError(f"telnet {host}:{port}: неверный логин или пароль") from exc
        try:
            version = ""
            try:
                version = rt.cmd("show version", timeout=6.0)
            except common.RouterError:
                version = ""
            if not _looks_keenetic(version):
                # На NDMS show version содержит NDMS/Keenetic; запасная проверка —
                # характерный вывод show interface (link:/connected:/state:).
                if_out = rt.cmd("show interface", timeout=7.0)
                low = if_out.lower()
                if not (("connected:" in low and "link:" in low)
                        or re.search(r"\b(interface|link|state)\b.*\b(up|down)\b", low)):
                    raise _NotSupported("telnet отвечает, но это не NDMS")
            else:
                if_out = rt.cmd("show interface", timeout=7.0)
            route_out = rt.cmd("show ip route", timeout=7.0)
        except _NotSupported:
            raise
        except common.RouterError as exc:
            raise common.RouterError(f"telnet {host}:{port}: {str(exc)[:150]}") from exc
        finally:
            rt.close()
    else:
        trial["router_ssh_port"] = port
        try:
            with common._KeeneticSSH(trial) as ssh:
                try:
                    ssh.login(timeout=4.5)
                except common.RouterError as exc:
                    if "нет приглашения" in str(exc):
                        raise _NotSupported("SSH отвечает, но это не NDMS") from exc
                    raise _as_ssh_error(host, port, exc) from exc
                try:
                    version = ssh.cmd("show version", timeout=6.0)
                except common.RouterError as exc:
                    if "нет приглашения" in str(exc):
                        raise _NotSupported("SSH отвечает, но это не NDMS") from exc
                    raise
                if not _looks_keenetic(version):
                    raise _NotSupported("SSH отвечает, но это не NDMS")
                if_out = ssh.cmd("show interface", timeout=7.0)
                route_out = ssh.cmd("show ip route", timeout=7.0)
        except _NotSupported:
            raise
        except common.RouterError as exc:
            if str(exc).startswith("SSH "):
                raise
            raise _as_ssh_error(host, port, exc) from exc
    return _keenetic_fields(host, proto, port, if_out, route_out, cfg, trial["router_interface"])


def _keenetic_fields(host: str, proto: str, port: int, if_out: str, route_out: str,
                     cfg: dict, current_iface: str) -> dict:
    if_names = _split_interfaces(if_out + "\n" + route_out)
    # WAN ищем до VPN: имя WAN не должно попасть в VPN-кандидаты.
    rough_wan = _keenetic_wan(if_names, route_out, [], current="")
    vpn_names = _keenetic_vpn_ifaces(if_out, route_out, rough_wan, current_iface)
    wan = _keenetic_wan(if_names, route_out, vpn_names, current=current_iface) or rough_wan
    vpn = ""
    if current_iface and current_iface in vpn_names:
        vpn = current_iface
    elif vpn_names:
        connected = [n for n in vpn_names if _iface_connected(if_out, n)]
        vpn = (connected or vpn_names)[0]
    fields: dict = {
        "router_driver": "keenetic", "router_protocol": proto, "router_host": host,
    }
    if proto == "telnet":
        fields["router_telnet_port"] = port
    else:
        fields["router_ssh_port"] = port
    if vpn:
        fields["router_interface"] = vpn
    if wan:
        fields["router_wan_interface"] = wan
    via = f"telnet {host}:{port}" if proto == "telnet" else f"SSH {host}:{port}"
    parts = [f"Keenetic / Netcraze распознан ({via})."]
    if vpn:
        parts.append(f"VPN-интерфейс: {vpn}.")
    else:
        parts.append("VPN-интерфейс не найден — доступен сброс интернета (WAN) и VPN компьютера.")
    if wan:
        parts.append(f"WAN: {wan}.")
    else:
        parts.append("WAN определится при сбросе интернета.")
    return {"ok": True, "vendor": "Keenetic / Netcraze", "driver": "keenetic",
            "fields": fields, "message": " ".join(parts), "vpn_interfaces": vpn_names,
            "wan": wan, "interfaces": if_names}


def _openwrt_names(cfg: dict) -> tuple[list[str], dict[str, bool]]:
    """Имена сетевых интерфейсов OpenWrt (ubus dump или uci)."""
    names: list[str] = []
    ups: dict[str, bool] = {}
    rc, out, _err = common._openwrt_exec(
        cfg, "ubus call network.interface dump 2>/dev/null || true", timeout=8.0)
    data = None
    if out and out.strip().startswith("{"):
        try:
            data = json.loads(out)
        except Exception:
            data = None
    if isinstance(data, dict):
        for it in data.get("interface") or []:
            if not isinstance(it, dict):
                continue
            name = str(it.get("interface") or "").strip()
            if not name:
                continue
            if name not in names:
                names.append(name)
            up = it.get("up")
            ups[name] = bool(up) if isinstance(up, bool) else str(up).lower() in ("true", "1", "yes")
    if not names:
        rc, out, _err = common._openwrt_exec(
            cfg, "uci show network 2>/dev/null | grep '=interface' || true", timeout=7.0)
        for m in re.finditer(r"network\.([A-Za-z0-9_]+)=interface", out or ""):
            name = m.group(1)
            if name not in names:
                names.append(name)
        # запасной вариант: имена устройств
        if not names:
            rc, out, _err = common._openwrt_exec(
                cfg, "ls /sys/class/net 2>/dev/null || true", timeout=6.0)
            for tok in (out or "").split():
                if tok != "lo" and re.fullmatch(r"[A-Za-z0-9_.-]{1,30}", tok) and tok not in names:
                    names.append(tok)
    return names, ups


def _is_openwrt_vpn(name: str) -> bool:
    low = name.lower()
    if low in ("wan", "wan6", "lan", "loopback"):
        return False
    return bool(_VPN_NAME_RE.search(name)) or low.startswith(("wg", "wg_", "vpn", "tun", "tap"))


def _try_openwrt(host: str, port: int, login: str, password: str, ssh_key: str,
                 cfg: dict) -> dict:
    """Пробует войти в OpenWrt/ImmortalWrt по SSH и определить интерфейсы."""
    trial = dict(cfg)
    trial.update({
        "router_host": host, "router_protocol": "ssh", "router_ssh_port": port,
        "router_login": login, "router_password": password, "router_ssh_key": ssh_key,
    })
    try:
        with common.RouterSSH(trial, timeout=5.0) as ssh:
            _rc, out, err = ssh.exec(
                "cat /etc/openwrt_release 2>/dev/null; echo; ubus call system board 2>/dev/null || true",
                timeout=7.0)
            blob = (out or "") + "\n" + (err or "")
            low = blob.lower()
            if not any(k in low for k in ("openwrt", "immortalwrt", "lede")):
                raise _NotSupported("SSH отвечает, но это не OpenWrt")
    except _NotSupported:
        raise
    except common.RouterError as exc:
        msg = str(exc)
        if "не задан пароль" in msg:
            raise
        raise _as_ssh_error(host, port, exc) from exc

    names, ups = _openwrt_names(trial)
    vpn_names = [n for n in names if _is_openwrt_vpn(n)]
    current = cfg.get("router_interface") or ""
    vpn = ""
    if current and current in vpn_names:
        vpn = current
    elif vpn_names:
        up = [n for n in vpn_names if ups.get(n)]
        vpn = (up or vpn_names)[0]
    wan = ""
    if "wan" in names:
        wan = "wan"
    else:
        others = [n for n in names if n not in vpn_names and n.lower() not in
                  ("lan", "loopback", "wan6") and not n.lower().startswith("wan6")]
        up_others = [n for n in others if ups.get(n)]
        wan = (up_others or others or ["wan"])[0]
    fields: dict = {
        "router_driver": "openwrt", "router_protocol": "ssh", "router_host": host,
        "router_ssh_port": port,
    }
    if vpn:
        fields["router_interface"] = vpn
    if wan:
        fields["router_wan_interface"] = wan
    parts = [f"OpenWrt / ImmortalWrt распознан (SSH {host}:{port})."]
    if vpn:
        parts.append(f"VPN-интерфейс: {vpn}.")
    else:
        parts.append("VPN-интерфейс не найден — доступен сброс интернета (WAN) и VPN компьютера.")
    if wan:
        parts.append(f"WAN: {wan}.")
    return {"ok": True, "vendor": "OpenWrt / ImmortalWrt", "driver": "openwrt",
            "fields": fields, "message": " ".join(parts), "vpn_interfaces": vpn_names,
            "wan": wan, "interfaces": names}


def auto_configure_router(cfg: dict, host: str | None = None, timeout: float = 5.0,
                          routers: list[dict] | None = None, progress=None) -> dict:
    """Автоматически определяет роутер и его интерфейсы по логину и паролю.

    cfg — текущие настройки (router_host, router_login, router_password и т.д.).
    host — адрес роутера (по умолчанию из cfg; если пуст — лучший из routers).
    Возвращает словарь: ok, message, fields (готовые ключи config.json),
    vendor, driver, vpn_interfaces, wan, detail (технические причины ошибок).
    Пароль в результат и лог не попадает.
    """
    def note(text: str) -> None:
        if callable(progress):
            try:
                progress(text)
            except Exception:
                pass

    host = str(host or cfg.get("router_host") or "").strip()
    routers = routers or []
    if not host and routers:
        host = str(routers[0].get("ip") or "").strip()
    if not host:
        return {"ok": False, "message": "Не указан адрес роутера — нажмите «Найти роутер».", "fields": {}}
    if not _valid_ipv4(host) and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,120}", host):
        return {"ok": False, "message": "Некорректный адрес роутера.", "fields": {}}
    login = str(cfg.get("router_login") or "").strip()
    password = str(cfg.get("router_password") or "")
    ssh_key = str(cfg.get("router_ssh_key") or "").strip()
    if not login:
        return {"ok": False, "message": "Укажите логин роутера.", "fields": {}}
    if not (password or ssh_key):
        return {"ok": False, "message": "Укажите пароль роутера.", "fields": {}}

    note("Проверяю порты управления роутером…")
    open_ports = _open_ports(host, MGMT_PORTS, timeout=0.8)
    telnet_ports = [p for p in (int(cfg.get("router_telnet_port") or 23), 23, 2323)
                    if p in open_ports]
    telnet_ports = list(dict.fromkeys(telnet_ports))
    ssh_ports = [p for p in (int(cfg.get("router_ssh_port") or 22), 22) if p in open_ports]
    ssh_ports = list(dict.fromkeys(ssh_ports))

    # Порядок попыток зависит от выбранного протокола: сохраняем рабочую настройку,
    # если она уже верная, иначе пробуем всё доступное.
    prefer_ssh = common.router_protocol(cfg) == "ssh"
    plan: list[tuple[str, str, int]] = []
    ssh_plan = [("openwrt", "ssh", p) for p in ssh_ports] + [("keenetic", "ssh", p) for p in ssh_ports]
    telnet_plan = [("keenetic", "telnet", p) for p in telnet_ports]
    if prefer_ssh:
        plan = ssh_plan + telnet_plan
    else:
        plan = telnet_plan + ssh_plan

    if not plan:
        msg = (f"Роутер {host} не отвечает по telnet (23) и SSH (22). Включите telnet или SSH "
               "в веб-интерфейсе роутера (Keenetic: Управление → Telnet/SSH) и проверьте адрес.")
        return {"ok": False, "message": msg, "fields": {},
                "detail": f"open ports: {open_ports}"}

    errors: list[str] = []
    auth_failed = False
    ssh_responded = False
    telnet_responded = False
    for kind, proto, port in plan:
        note(f"Пробую {kind} {proto} {host}:{port}…")
        try:
            if kind == "keenetic":
                res = _try_keenetic(host, proto, port, login, password, ssh_key, cfg)
            else:
                ssh_responded = True
                res = _try_openwrt(host, port, login, password, ssh_key, cfg)
            res["detail"] = "; ".join(errors[-3:])
            log.info("Роутер распознан автоматически: %s, %s %s:%s, VPN=%s, WAN=%s",
                     res.get("driver"), proto, host, port,
                     res.get("fields", {}).get("router_interface") or "-",
                     res.get("fields", {}).get("router_wan_interface") or "-")
            return res
        except _NotSupported as exc:
            if proto == "telnet":
                telnet_responded = True
            errors.append(f"{kind}/{proto} {host}:{port}: {exc}")
            continue
        except common.RouterError as exc:
            msg = str(exc)
            errors.append(msg)
            if proto == "telnet":
                telnet_responded = True
            else:
                ssh_responded = True
            if "неверный логин или пароль" in msg:
                auth_failed = True
            continue
        except Exception as exc:  # noqa: BLE001 - не роняем автонастройку из-за транспорта
            errors.append(f"{kind}/{proto} {host}:{port}: {type(exc).__name__}: {str(exc)[:120]}")
            continue

    if auth_failed:
        message = (f"Не удалось войти в роутер {host}: неверный логин или пароль "
                   "(либо вход по telnet/SSH отключён в веб-интерфейсе роутера).")
    elif ssh_responded and not telnet_responded:
        message = (f"Роутер {host} отвечает по SSH, но система не распознана как "
                   "Keenetic/Netcraze или OpenWrt/ImmortalWrt. Выберите «Другой роутер» "
                   "и задайте SSH-команды вручную в дополнительных настройках.")
    else:
        message = (f"Не удалось настроить роутер {host} автоматически. Проверьте логин, пароль "
                   "и что telnet/SSH включён в его веб-интерфейсе.")
    log.info("Автонастройка роутера %s не удалась: %s", host, "; ".join(errors[-4:]))
    return {"ok": False, "message": message, "fields": {}, "detail": "; ".join(errors[-4:]),
            "vendor": "", "driver": "", "vpn_interfaces": [], "wan": ""}
