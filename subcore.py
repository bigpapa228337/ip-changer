# -*- coding: utf-8 -*-
"""
Ядро работы с подписками: загрузка списка конфигов, разбор share-ссылок
(vless / vmess / trojan / ss / hysteria2 / socks / http) в outbound-объекты
sing-box, проверка узлов и подбор рабочего.

Используется как программой IP Changer, так и отладочными скриптами.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit, parse_qs, unquote

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

# Активные тестовые процессы sing-box (чтобы можно было быстро прервать перебор)
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_PROCS: set = set()


def kill_active_probes() -> None:
    with _ACTIVE_LOCK:
        procs = list(_ACTIVE_PROCS)
    for p in procs:
        try:
            p.kill()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Загрузка подписки
# ---------------------------------------------------------------------------
def _b64decode_any(s: str) -> bytes | None:
    s = s.strip()
    if not s:
        return None
    s2 = re.sub(r"\s+", "", s)
    for candidate in (s2, s2.replace("-", "+").replace("_", "/")):
        candidate += "=" * (-len(candidate) % 4)
        try:
            return base64.b64decode(candidate, validate=False)
        except Exception:
            continue
    return None


def decode_subscription(text: str) -> str:
    """Если подписка в base64 — декодирует. Возвращает текст со ссылками."""
    stripped = text.strip()
    if not stripped:
        return ""
    # уже обычный список ссылок?
    if "://" in stripped[:4096] or "\n" in stripped[:4096]:
        return text
    raw = _b64decode_any(stripped)
    if raw is None:
        return text
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", "replace")


def fetch_url(url: str, timeout: float = 25.0, user_agent: str | None = None,
              insecure: bool = False) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": user_agent or UA,
        "Accept": "*/*",
        "Cache-Control": "no-cache",
    })
    kwargs: dict = {}
    if insecure and url.lower().startswith("https://"):
        # Личные панели 3x-ui нередко отдают подписку с самоподписанным
        # сертификатом (Happ это допускает) — для резервной ссылки проверку
        # сертификата отключаем.
        kwargs["context"] = ssl._create_unverified_context()
    with urllib.request.urlopen(req, timeout=timeout, **kwargs) as resp:
        raw = resp.read(64 * 1024 * 1024)
    return raw.decode("utf-8", "replace")


def _reserve_candidates(url: str) -> list[tuple[str, bool]]:
    """Варианты загрузки личной подписки 3x-ui/Happ: (url, insecure).

    Ссылка из Happ может быть без порта подписки (обычно 2096) — тогда
    пробуем и стандартный порт, и :2096 с самоподписанным сертификатом.
    """
    try:
        u = urlsplit(url)
        port = u.port
    except Exception:
        return [(url, False)]
    if u.scheme.lower() not in ("http", "https") or not u.hostname:
        return [(url, False)]
    path_q = u.path or "/"
    if u.query:
        path_q += "?" + u.query
    out: list[tuple[str, bool]] = [(url, bool(u.scheme.lower() == "https" and port == 2096))]
    seen = {c for c, _ in out}
    if u.scheme.lower() == "https":
        if port != 2096:
            cand = f"https://{u.hostname}:2096{path_q}"
            if cand not in seen:
                out.append((cand, True))
                seen.add(cand)
        if port == 2096:
            cand = f"https://{u.hostname}{path_q}"
            if cand not in seen:
                out.append((cand, False))
    return out


def fetch_reserve(url: str, timeout: float = 20.0) -> str:
    """Загрузка личной резервной подписки (3x-ui / Happ).

    Возвращает текст подписки со ссылками. В сообщении об ошибке нет адреса
    подписки и её пути — только причина (HTTP 404, SSL, таймаут и т. п.).
    """
    errors: list[str] = []
    for cand, insecure in _reserve_candidates(url):
        try:
            text = fetch_url(cand, timeout=timeout, user_agent="Happ/2.0", insecure=insecure)
        except urllib.error.HTTPError as exc:
            errors.append(f"HTTP {exc.code}")
            continue
        except Exception as exc:
            reason = getattr(exc, "reason", exc)
            low = str(reason).lower()
            if isinstance(reason, ssl.SSLError) or "certificate" in low or "ssl" in low:
                errors.append("SSL")
            elif isinstance(exc, (TimeoutError, socket.timeout)) or "timed out" in low:
                errors.append("таймаут")
            else:
                errors.append(type(exc).__name__)
            continue
        if extract_links(text):
            return text
        errors.append("нет ссылок")
    uniq = list(dict.fromkeys(errors)) or ["нет ответа"]
    raise RuntimeError("резервная подписка недоступна (" + ", ".join(uniq) + ")")


def extract_links(text: str) -> list[str]:
    """Вытаскивает ссылки из текста (обычного или base64)."""
    decoded = decode_subscription(text)
    links: list[str] = []
    seen: set[str] = set()
    for line in decoded.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("//"):
            continue
        # Бывает, что несколько ссылок склеены без переноса строк.
        parts = re.split(r"\s+(?=[a-zA-Z][a-zA-Z0-9+.-]*://)", s)
        for p in parts:
            p = p.strip()
            if "://" not in p:
                continue
            # отрезаем возможный мусор после фрагмента
            if p not in seen:
                seen.add(p)
                links.append(p)
    # Иногда подписка целиком в base64 без переносов, но с "://" внутри после декодирования.
    if not links and "://" not in decoded:
        raw = _b64decode_any(decoded)
        if raw:
            return extract_links(raw.decode("utf-8", "replace"))
    return links


def fetch_subscription(url: str, timeout: float = 25.0) -> list[str]:
    return extract_links(fetch_url(url, timeout=timeout))


# ---------------------------------------------------------------------------
# Разбор share-ссылок в outbound sing-box
# ---------------------------------------------------------------------------
def _qdict(u) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(u.query).items()}


def _int_port(v) -> int | None:
    try:
        p = int(str(v).strip())
        return p if 1 <= p <= 65535 else None
    except Exception:
        return None


def _split_hostport(s: str) -> tuple[str | None, int | None]:
    try:
        u = urlsplit("x://" + s)
        return u.hostname, _int_port(u.port)
    except Exception:
        return None, None


def _xhttp_transport(q: dict) -> dict:
    """XHTTP / SplitHTTP из VLESS-ссылки Xray → transport для sing-box-extended.

    Поддерживаются параметры ссылки Xray/Happ: path, host, mode, extra (JSON),
    xPaddingBytes, xmux, scMaxEachPostBytes, scMinPostsIntervalMs и т. п.
    Ядро sing-box-extended требует непустой x_padding_bytes (по умолчанию 100-1000).
    """
    def num_range(value, default: str = "") -> str:
        text = str(value or "").strip()
        if re.fullmatch(r"\d{1,9}(?:-\d{1,9})?", text):
            return text
        return default

    mode = str(q.get("mode") or "auto").strip().lower()
    if mode not in ("auto", "packet-up", "stream-up", "stream-one"):
        mode = "auto"
    extra: dict = {}
    raw_extra = str(q.get("extra") or "").strip()
    if raw_extra:
        try:
            if raw_extra.startswith("{"):
                parsed = json.loads(raw_extra)
            else:
                dec = _b64decode_any(raw_extra)
                parsed = json.loads(dec.decode("utf-8", "replace")) if dec else {}
            if isinstance(parsed, dict):
                extra = parsed
        except Exception:
            extra = {}

    def pick(*names):
        for nm in names:
            if nm in q and str(q.get(nm) or "").strip() != "":
                return q.get(nm)
            if nm in extra and str(extra.get(nm) or "").strip() != "":
                return extra.get(nm)
        return ""

    tr: dict = {"type": "xhttp", "path": str(pick("path") or "/")[:400], "mode": mode}
    if not tr["path"].startswith("/"):
        tr["path"] = "/" + tr["path"]
    host = str(pick("host") or "").strip()
    if host:
        tr["host"] = host[:253]
    pad = num_range(pick("xPaddingBytes", "x_padding_bytes"), "100-1000")
    if pad in ("0", "0-0"):
        pad = "100-1000"
    tr["x_padding_bytes"] = pad

    sc_max = str(pick("scMaxEachPostBytes", "sc_max_each_post_bytes") or "").strip()
    if re.fullmatch(r"\d{1,9}", sc_max) and int(sc_max) > 0:
        tr["sc_max_each_post_bytes"] = int(sc_max)
    sc_min = str(pick("scMinPostsIntervalMs", "sc_min_posts_interval_ms") or "").strip()
    if re.fullmatch(r"\d{1,9}", sc_min):
        tr["sc_min_posts_interval_ms"] = int(sc_min)
    method = str(pick("uplinkHttpMethod", "uplink_http_method") or "").strip().upper()
    if method in ("POST", "PUT", "GET"):
        tr["uplink_http_method"] = method

    raw_xmux = extra.get("xmux") if isinstance(extra.get("xmux"), dict) else {}
    xmux: dict = {}
    # camelCase из Xray extra и snake_case из sing-box-extended
    for camel, snake, mode_val in (
        ("maxConcurrency", "max_concurrency", "range"),
        ("maxConnections", "max_connections", "int"),
        ("cMaxReuseTimes", "c_max_reuse_times", "int"),
        ("hMaxRequestTimes", "h_max_request_times", "range"),
        ("hMaxReusableSecs", "h_max_reusable_secs", "range"),
        ("hKeepAlivePeriod", "h_keep_alive_period", "int"),
    ):
        val = raw_xmux.get(camel, raw_xmux.get(snake, q.get(f"xmux.{camel}", q.get(f"xmux.{snake}", ""))))
        if mode_val == "range":
            v = num_range(val)
            if v:
                xmux[snake] = v
        else:
            sval = str(val or "").strip()
            if re.fullmatch(r"\d{1,9}", sval):
                xmux[snake] = int(sval)
    if xmux:
        tr["xmux"] = xmux
    return tr


def parse_vless(link: str):
    u = urlsplit(link)
    q = _qdict(u)
    server, port, uuid = u.hostname, _int_port(u.port), unquote(u.username or "")
    if not server or not port or not uuid:
        return None
    sec = q.get("security", "").lower()
    net = (q.get("type") or "tcp").lower()
    if net in ("kcp", "quic", "http3"):
        return None
    if net == "splithttp":
        net = "xhttp"
    ob = {"type": "vless", "tag": "proxy", "server": server, "server_port": port, "uuid": uuid}
    if q.get("flow") in ("xtls-rprx-vision", "xtls-rprx-vision-udp443"):
        ob["flow"] = q["flow"]
    if sec in ("reality", "tls"):
        tls = {"enabled": True}
        sni = q.get("sni") or q.get("peer") or q.get("host") or server
        tls["server_name"] = sni
        if q.get("fp"):
            tls["utls"] = {"enabled": True, "fingerprint": q["fp"]}
        elif sec == "reality":
            tls["utls"] = {"enabled": True, "fingerprint": "chrome"}
        if q.get("alpn"):
            tls["alpn"] = [a for a in q["alpn"].split(",") if a]
        elif net == "xhttp":
            # XHTTP работает по HTTP/2 (h2) или HTTP/1.1; Xray выбирает h2 автоматически.
            tls["alpn"] = ["h2", "http/1.1"]
        if sec == "reality":
            if not q.get("pbk"):
                return None
            tls["reality"] = {"enabled": True, "public_key": q["pbk"], "short_id": q.get("sid", "")}
        else:
            if q.get("allowInsecure") in ("1", "true") or q.get("insecure") in ("1", "true"):
                tls["insecure"] = True
        ob["tls"] = tls
    if net == "ws":
        tr = {"type": "ws", "path": q.get("path") or "/"}
        if q.get("host"):
            tr["headers"] = {"Host": q["host"]}
        ob["transport"] = tr
    elif net == "httpupgrade":
        tr = {"type": "httpupgrade", "path": q.get("path") or "/"}
        if q.get("host"):
            tr["headers"] = {"Host": q["host"]}
        ob["transport"] = tr
    elif net == "xhttp":
        ob["transport"] = _xhttp_transport(q)
    elif net in ("http", "h2"):
        tr = {"type": "http", "path": q.get("path") or "/"}
        if q.get("host"):
            tr["host"] = [q["host"]]
        ob["transport"] = tr
    elif net == "grpc":
        ob["transport"] = {"type": "grpc", "service_name": q.get("serviceName", "")}
    elif net in ("tcp", "raw", ""):
        if (q.get("headerType") or "").lower() == "http":
            ob["transport"] = {"type": "http", "path": [q.get("path") or "/"],
                               "host": [q.get("host") or server]}
    else:
        return None
    return ob, {"proto": "vless", "sec": sec or "none", "net": net, "server": server, "port": port,
                "label": unquote(u.fragment), "link": link}


def parse_vmess(link: str):
    try:
        body = link.split("://", 1)[1].split("#", 1)[0]
        raw = _b64decode_any(body)
        if raw is None:
            return None
        d = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None
    server = str(d.get("add", "")).strip()
    port = _int_port(d.get("port"))
    uuid = str(d.get("id", "")).strip()
    if not server or not port or not uuid:
        return None
    net = str(d.get("net", "tcp")).lower()
    if net in ("kcp", "quic", "xhttp"):
        return None
    tls_flag = str(d.get("tls", "")).lower()
    try:
        aid = int(d.get("aid") or 0)
    except Exception:
        aid = 0
    ob = {"type": "vmess", "tag": "proxy", "server": server, "server_port": port, "uuid": uuid,
          "security": str(d.get("scy") or d.get("security") or "auto"), "alter_id": aid}
    if tls_flag in ("tls", "reality"):
        tls = {"enabled": True, "server_name": str(d.get("sni") or d.get("host") or server)}
        if d.get("fp"):
            tls["utls"] = {"enabled": True, "fingerprint": str(d["fp"])}
        if d.get("alpn"):
            tls["alpn"] = [a for a in str(d["alpn"]).split(",") if a]
        if tls_flag == "reality" and d.get("pbk"):
            tls["reality"] = {"enabled": True, "public_key": str(d["pbk"]), "short_id": str(d.get("sid", ""))}
        elif tls_flag == "tls" and str(d.get("allowInsecure", "")).lower() in ("1", "true"):
            tls["insecure"] = True
        ob["tls"] = tls
    path = str(d.get("path") or "/") or "/"
    host = str(d.get("host") or "")
    if net == "ws":
        tr = {"type": "ws", "path": path}
        if host:
            tr["headers"] = {"Host": host}
        ob["transport"] = tr
    elif net == "httpupgrade":
        tr = {"type": "httpupgrade", "path": path}
        if host:
            tr["headers"] = {"Host": host}
        ob["transport"] = tr
    elif net == "grpc":
        ob["transport"] = {"type": "grpc", "service_name": path}
    elif net in ("h2", "http"):
        ob["transport"] = {"type": "http", "path": path, "host": [host] if host else []}
    elif net in ("tcp", "raw"):
        if str(d.get("type") or "").lower() == "http":
            ob["transport"] = {"type": "http", "path": [path], "host": [host] if host else []}
    else:
        return None
    return ob, {"proto": "vmess", "sec": tls_flag or "none", "net": net, "server": server, "port": port,
                "label": unquote(str(d.get("ps", ""))), "link": link}


def parse_trojan(link: str):
    u = urlsplit(link)
    q = _qdict(u)
    server, port, pw = u.hostname, _int_port(u.port), unquote(u.username or "")
    if not server or not port or not pw:
        return None
    sec = (q.get("security") or "tls").lower()
    tls: dict = {"enabled": sec != "none"}
    if tls["enabled"]:
        tls["server_name"] = q.get("sni") or q.get("peer") or q.get("host") or server
        if q.get("fp"):
            tls["utls"] = {"enabled": True, "fingerprint": q["fp"]}
        if q.get("alpn"):
            tls["alpn"] = [a for a in q["alpn"].split(",") if a]
        if q.get("allowInsecure") in ("1", "true") or q.get("insecure") in ("1", "true"):
            tls["insecure"] = True
    ob = {"type": "trojan", "tag": "proxy", "server": server, "server_port": port, "password": pw, "tls": tls}
    net = (q.get("type") or "tcp").lower()
    if net == "ws":
        tr = {"type": "ws", "path": q.get("path") or "/"}
        if q.get("host"):
            tr["headers"] = {"Host": q["host"]}
        ob["transport"] = tr
    elif net == "grpc":
        ob["transport"] = {"type": "grpc", "service_name": q.get("serviceName", "")}
    elif net in ("tcp", "raw", ""):
        pass
    else:
        return None
    return ob, {"proto": "trojan", "sec": sec, "net": net, "server": server, "port": port,
                "label": unquote(u.fragment), "link": link}


_SS_METHODS = {
    "aes-128-gcm", "aes-192-gcm", "aes-256-gcm",
    "chacha20-ietf-poly1305", "xchacha20-ietf-poly1305",
    "2022-blake3-aes-128-gcm", "2022-blake3-aes-256-gcm", "2022-blake3-chacha20-poly1305",
    "aes-128-ctr", "aes-192-ctr", "aes-256-ctr",
    "aes-128-cfb", "aes-192-cfb", "aes-256-cfb",
    "rc4-md5", "chacha20-ietf", "xchacha20", "none",
}


def parse_ss(link: str):
    body = link.split("://", 1)[1]
    body, _, frag = body.partition("#")
    if "?" in body:
        body, _, query = body.partition("?")
        if "plugin=" in query:
            return None  # плагины (v2ray-plugin/obfs) не поддерживаем
    if "@" in body:
        userinfo, hostport = body.rsplit("@", 1)
        if ":" not in userinfo:
            raw = _b64decode_any(userinfo)
            if raw is None:
                return None
            userinfo = raw.decode("utf-8", "replace")
        method, _, pw = userinfo.partition(":")
    else:
        raw = _b64decode_any(body)
        if raw is None:
            return None
        dec = raw.decode("utf-8", "replace")
        creds, _, hostport = dec.rpartition("@")
        method, _, pw = creds.partition(":")
    method = method.strip().lower()
    server, port = _split_hostport(hostport)
    if not server or not port or method not in _SS_METHODS:
        return None
    ob = {"type": "shadowsocks", "tag": "proxy", "server": server, "server_port": port,
          "method": method, "password": pw}
    return ob, {"proto": "ss", "sec": method, "net": "-", "server": server, "port": port,
                "label": unquote(frag), "link": link}


def parse_hy2(link: str):
    u = urlsplit(link)
    q = _qdict(u)
    server, port, pw = u.hostname, _int_port(u.port), unquote(u.username or "")
    if port is None and u.scheme.lower() in ("hy2", "hysteria2"):
        port = 443  # в ссылках hy2 порт по умолчанию может опускаться
    if not server or not port:
        return None
    if not pw:
        pw = q.get("auth") or q.get("password") or ""
    if not pw:
        # бывает hy2://host:port?password=...
        return None
    tls = {"enabled": True, "server_name": q.get("sni") or q.get("peer") or server}
    if q.get("insecure") in ("1", "true") or q.get("allowInsecure") in ("1", "true"):
        tls["insecure"] = True
    if q.get("alpn"):
        tls["alpn"] = [a for a in q["alpn"].split(",") if a]
    ob = {"type": "hysteria2", "tag": "proxy", "server": server, "server_port": port,
          "password": pw, "tls": tls}
    obfs = (q.get("obfs") or "").lower()
    if obfs == "salamander" and q.get("obfs-password"):
        ob["obfs"] = {"type": "salamander", "password": q["obfs-password"]}
    for key, sk in (("upmbps", "up_mbps"), ("downmbps", "down_mbps")):
        try:
            if q.get(key):
                ob[sk] = int(float(q[key]))
        except Exception:
            pass
    return ob, {"proto": "hy2", "sec": "tls", "net": "quic", "server": server, "port": port,
                "label": unquote(u.fragment), "link": link}


def parse_tuic(link: str):
    u = urlsplit(link)
    q = _qdict(u)
    server, port = u.hostname, _int_port(u.port)
    uuid, pw = unquote(u.username or ""), unquote(u.password or "")
    if not server or not port or not uuid or not pw:
        return None
    tls: dict = {"enabled": True, "server_name": q.get("sni") or server}
    if q.get("alpn"):
        tls["alpn"] = [a for a in unquote(q["alpn"]).split(",") if a]
    if q.get("allow_insecure") in ("1", "true") or q.get("insecure") in ("1", "true"):
        tls["insecure"] = True
    ob = {"type": "tuic", "tag": "proxy", "server": server, "server_port": port,
          "uuid": uuid, "password": pw, "tls": tls}
    if q.get("congestion_control"):
        ob["congestion_control"] = q["congestion_control"]
    if q.get("udp_relay_mode"):
        ob["udp_relay_mode"] = q["udp_relay_mode"]
    return ob, {"proto": "tuic", "sec": "tls", "net": "quic", "server": server, "port": port,
                "label": unquote(u.fragment), "link": link}


def parse_plain_proxy(link: str):
    u = urlsplit(link)
    scheme = u.scheme.lower()
    if scheme not in ("http", "https", "socks", "socks5", "socks5h"):
        return None
    server, port = u.hostname, _int_port(u.port)
    if not server or not port:
        return None
    if scheme.startswith("socks"):
        ob = {"type": "socks", "tag": "proxy", "server": server, "server_port": port, "version": "5"}
    else:
        ob = {"type": "http", "tag": "proxy", "server": server, "server_port": port}
        if scheme == "https":
            ob["tls"] = {"enabled": True, "server_name": server, "insecure": True}
    if u.username:
        ob["username"] = unquote(u.username)
        if u.password:
            ob["password"] = unquote(u.password)
    return ob, {"proto": scheme, "sec": "none", "net": "-", "server": server, "port": port,
                "label": unquote(u.fragment), "link": link}


_PARSERS = {
    "vless": parse_vless,
    "vmess": parse_vmess,
    "trojan": parse_trojan,
    "ss": parse_ss,
    "hy2": parse_hy2,
    "hysteria2": parse_hy2,
    "tuic": parse_tuic,
    "http": parse_plain_proxy,
    "https": parse_plain_proxy,
    "socks": parse_plain_proxy,
    "socks5": parse_plain_proxy,
    "socks5h": parse_plain_proxy,
}


def parse_node(link: str):
    """link -> (outbound_dict, meta_dict) или None."""
    try:
        scheme = link.split("://", 1)[0].lower()
    except Exception:
        return None
    parser = _PARSERS.get(scheme)
    if parser is None:
        return None
    try:
        res = parser(link)
    except Exception:
        return None
    if not res:
        return None
    ob, meta = res
    meta["key"] = node_key(ob)
    meta["family"] = family_key(ob)
    meta["priority"] = node_priority(meta)
    return ob, meta


def link_skip_reason(link: str) -> str:
    """Короткая причина, почему ссылка не разобрана (для статистики и логов)."""
    try:
        scheme = link.split("://", 1)[0].lower()
    except Exception:
        return "?"
    if scheme == "vmess":
        try:
            body = link.split("://", 1)[1].split("#", 1)[0]
            raw = _b64decode_any(body)
            d = json.loads(raw.decode("utf-8", "replace")) if raw else {}
            net = str(d.get("net") or "").lower()
        except Exception:
            net = ""
        return f"{scheme}:{net}" if net in ("xhttp", "splithttp", "kcp", "quic") else scheme
    if scheme in ("vless", "trojan"):
        try:
            net = (_qdict(urlsplit(link)).get("type") or "").lower()
        except Exception:
            net = ""
        if net in ("kcp", "quic", "http3"):
            return f"{scheme}:{net}"
        if scheme == "trojan" and net in ("xhttp", "splithttp"):
            return f"{scheme}:{net}"
    return scheme or "?"


# ---------------------------------------------------------------------------
# Проверка узла через sing-box
# ---------------------------------------------------------------------------
def make_client_config(outbound: dict, port: int) -> dict:
    """Минимальный конфиг sing-box: mixed-прокси на 127.0.0.1:port -> outbound."""
    return {
        "log": {"level": "error"},
        "inbounds": [{
            "type": "mixed", "tag": "in",
            "listen": "127.0.0.1", "listen_port": int(port),
        }],
        "outbounds": [outbound],
        "route": {"final": "proxy"},
    }


def _wait_port(port: int, proc: subprocess.Popen, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                return True
        except OSError:
            time.sleep(0.07)
    return False


def _parse_ip_response(body: str) -> str | None:
    body = body.strip()
    if not body:
        return None
    if body.startswith("{"):
        try:
            ip = str(json.loads(body).get("ip", "")).strip()
            if ip:
                return ip
        except Exception:
            return None
    if len(body) <= 64 and re.fullmatch(r"[0-9a-fA-F:.]+", body):
        return body
    for line in body.splitlines():
        if line.startswith("ip="):
            return line[3:].strip()
    return None


def probe_via_proxy(port: int, timeout: float = 5.0) -> tuple[str | None, str | None]:
    """Запрос публичного IP через локальный HTTP-прокси sing-box.
    Общий дедлайн на все попытки, чтобы перебор шёл быстро.
    Возвращает (ip, None) при успехе или (None, текст ошибки)."""
    proxy = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    deadline = time.monotonic() + max(0.5, timeout)
    last = "timeout"
    for url in ("https://api.ipify.org?format=json", "http://api.ipify.org?format=json",
                "https://www.cloudflare.com/cdn-cgi/trace"):
        left = deadline - time.monotonic()
        if left < 0.35:
            break
        try:
            with opener.open(url, timeout=left) as resp:
                data = resp.read(4096).decode("utf-8", "replace")
            ip = _parse_ip_response(data)
            if ip:
                try:
                    import ipaddress
                    ipaddress.ip_address(ip)
                    return ip, None
                except ValueError:
                    last = "bad-ip"
        except Exception as exc:
            last = f"{type(exc).__name__}: {str(exc)[:80]}"
    return None, last


def test_node(singbox_exe: str, outbound: dict, port: int, workdir: str,
              timeout: float = 5.0, idx: int = 0) -> tuple[str | None, str | None]:
    """Запускает sing-box с одним узлом и проверяет, что через него реально
    меняется публичный IP. Возвращает (exit_ip, error)."""
    cfg = make_client_config(outbound, port)
    cfg_path = os.path.join(workdir, f"probe_{idx}_{int(time.time() * 1000) % 1000000}.json")
    with open(cfg_path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False)
    creation = 0
    if os.name == "nt":
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen([singbox_exe, "run", "-c", cfg_path],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            cwd=os.path.dirname(singbox_exe), creationflags=creation)
    with _ACTIVE_LOCK:
        _ACTIVE_PROCS.add(proc)
    try:
        if not _wait_port(port, proc, timeout=2.0):
            return None, f"inbound-failed rc={proc.poll()}"
        return probe_via_proxy(port, timeout=timeout)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_PROCS.discard(proc)
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass
        try:
            os.remove(cfg_path)
        except OSError:
            pass


def test_many(singbox_exe: str, nodes: list[tuple[dict, dict]], workdir: str,
              workers: int = 10, timeout: float = 5.0, base_port: int = 21000,
              stop_after: int | None = None, progress=None):
    """Параллельно проверяет узлы. Возвращает список (outbound, meta, exit_ip)."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    os.makedirs(workdir, exist_ok=True)
    lock = threading.Lock()
    results: list[tuple[dict, dict, str]] = []
    state = {"tested": 0, "ok": 0, "cancelled": False}

    def worker(item, port):
        if state["cancelled"] and stop_after:
            return
        ob, meta = item
        try:
            ip, err = test_node(singbox_exe, ob, port, workdir, timeout=timeout, idx=port)
        except Exception as exc:
            ip, err = None, f"{type(exc).__name__}: {exc}"
        with lock:
            state["tested"] += 1
            if ip:
                state["ok"] += 1
                results.append((ob, meta, ip))
                if stop_after and len(results) >= stop_after:
                    state["cancelled"] = True
            if progress:
                try:
                    progress(state["tested"], len(nodes), state["ok"], meta, ip)
                except Exception:
                    pass

    # каждому узлу — свой локальный порт, чтобы проверки не пересекались
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = []
        for i, item in enumerate(nodes):
            if state["cancelled"] and stop_after:
                break
            futures.append(pool.submit(worker, item, base_port + i))
        for f in futures:
            try:
                f.result()
            except Exception:
                pass
    return results


# ---------------------------------------------------------------------------
# Подбор рабочего узла «первый успешный» + конфиг TUN
# ---------------------------------------------------------------------------
def node_key(outbound: dict) -> str:
    """Стабильный ключ узла (без тега)."""
    ob = {k: v for k, v in outbound.items() if k != "tag"}
    raw = json.dumps(ob, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:20]


def family_key(outbound: dict) -> str:
    """«Семья» узлов одного провайдера: всё одинаково, кроме адреса сервера.
    Если один узел семьи заработал, остальные проверяем первыми."""
    ob = {k: v for k, v in outbound.items() if k not in ("tag", "server")}
    raw = json.dumps(ob, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def node_priority(meta: dict) -> int:
    """Чем меньше число, тем раньше проверяем (сначала самые живучие варианты)."""
    proto, sec, net = meta.get("proto"), meta.get("sec"), meta.get("net")
    if proto == "vless":
        if sec == "reality" and net in ("tcp", "raw"):
            return 0
        if sec == "reality" and net == "grpc":
            return 1
        if net == "xhttp":
            # VLESS XHTTP поддерживается ядром sing-box-extended; проверяем после Reality TCP/gRPC.
            return 2 if sec == "reality" else 4
        if sec == "reality" and net not in ("tcp", "raw", "grpc", "xhttp"):
            return 2
        if sec == "reality":
            return 2
        if sec == "tls":
            return 4
        return 7
    if proto in ("hy2", "tuic"):
        return 3
    if proto == "trojan":
        return 5
    if proto == "vmess":
        return 6
    if proto == "ss":
        return 8
    return 9


def find_working(singbox_exe: str, candidates: list[tuple[dict, dict]], workdir: str,
                 workers: int = 10, timeout: float = 4.5, base_port: int = 23000,
                 accept=None, progress=None, max_tests: int | None = None,
                 stop_event: threading.Event | None = None,
                 exclude_keys: set | None = None, tested_sink: set | None = None):
    """Параллельно проверяет кандидатов и возвращает первого подходящего:
    (outbound, meta, exit_ip) или None.

    accept(exit_ip, meta) -> bool позволяет отбросить узлы с неподходящим
    выходным IP (например, совпадающим с текущим).
    exclude_keys — ключи узлов, которые уже проверяли (пропускаются).
    tested_sink — множество, куда добавляются ключи всех проверенных узлов.
    progress(tested, total_hint, meta, exit_ip, found) вызывается после каждой проверки.
    """
    import queue

    exclude_keys = exclude_keys if exclude_keys is not None else set()
    os.makedirs(workdir, exist_ok=True)
    external_stop = stop_event
    cancel_event = threading.Event()

    def should_stop() -> bool:
        return cancel_event.is_set() or (external_stop is not None and external_stop.is_set())

    q: "queue.Queue" = queue.Queue()
    total_queued = 0
    for item in candidates:
        ob, meta = item
        key = meta.get("key") or node_key(ob)
        if key in exclude_keys:
            continue
        q.put((key, item))
        total_queued += 1
    if total_queued == 0:
        return None

    lock = threading.Lock()
    state = {"tested": 0, "found": 0, "tested_keys": []}
    result: dict = {"value": None}

    def worker(worker_id: int):
        port = base_port + worker_id
        while not should_stop():
            with lock:
                if max_tests is not None and state["tested"] >= max_tests:
                    break
                try:
                    key, (ob, meta) = q.get_nowait()
                except queue.Empty:
                    break
                state["tested"] += 1
                tested_now = state["tested"]
                if tested_sink is not None:
                    tested_sink.add(key)
            try:
                ip, err = test_node(singbox_exe, ob, port, workdir, timeout=timeout, idx=port)
            except Exception:
                ip = None
            accepted = bool(ip) and (accept is None or accept(ip, meta))
            found_now = False
            if ip:
                with lock:
                    state["found"] += 1
                    if accepted and result["value"] is None:
                        result["value"] = (ob, meta, ip)
                        found_now = True
                if found_now:
                    cancel_event.set()
                    kill_active_probes()
            if progress:
                try:
                    progress(tested_now, total_queued, meta, ip, state["found"])
                except Exception:
                    pass
            if found_now:
                break

    threads = [threading.Thread(target=worker, args=(i,), name=f"ProbeWorker{i}", daemon=True)
               for i in range(max(1, min(workers, total_queued)))]
    for t in threads:
        t.start()
    # ждём завершения всех воркеров (при находке они быстро сворачиваются)
    for t in threads:
        while t.is_alive():
            t.join(timeout=0.2)
            if result["value"] is not None:
                # даём воркерам немного времени, но не ждём полный таймаут
                for t2 in threads:
                    t2.join(timeout=0.15)
                break
        if result["value"] is not None:
            break
    if result["value"] is None and not should_stop():
        for t in threads:
            t.join(timeout=0.5)
    return result["value"]


def build_tun_config(outbound: dict, interface_name: str = "IPChanger",
                     mtu: int = 1400) -> dict:
    """Полный конфиг sing-box для TUN-режима: весь трафик ПК идёт через узел."""
    proxy = dict(outbound)
    proxy["tag"] = "proxy"
    return {
        "log": {"level": "info", "timestamp": True},
        "dns": {
            "servers": [
                {"type": "https", "tag": "dns-remote", "server": "1.1.1.1", "detour": "proxy"},
                {"type": "udp", "tag": "dns-direct", "server": "1.1.1.1"},
            ],
            "final": "dns-remote",
        },
        "inbounds": [{
            "type": "tun", "tag": "tun-in",
            "interface_name": interface_name,
            # IPv6-адрес на TUN тоже нужен: иначе при наличии IPv6 у провайдера
            # часть трафика (и проверка IP) может уйти мимо туннеля.
            "address": ["172.19.0.1/30", "fdfe:dcba:9876::1/126"],
            "mtu": mtu,
            "auto_route": True,
            "strict_route": True,
            "stack": "system",
        }],
        "outbounds": [proxy, {"type": "direct", "tag": "direct"}],
        "route": {
            "rules": [
                {"action": "sniff"},
                {"protocol": "dns", "action": "hijack-dns"},
                {"ip_is_private": True, "outbound": "direct"},
            ],
            "final": "proxy",
            "auto_detect_interface": True,
            "default_domain_resolver": "dns-direct",
        },
    }
