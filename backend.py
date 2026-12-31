# -*- coding: utf-8 -*-
"""
Логика IP Changer: подписка, кэш рабочих серверов, ядро sing-box (TUN),
подбор сервера, проверка IP, ротация при сбоях и независимое управление
VPN роутера.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import random
import re
import socket
import struct
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

import common
import subcore
from common import (
    APP_TITLE,
    apply_router_power,
    get_ip_info,
    get_public_ip,
    log,
    resource_path,
    router_status,
)

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class SubscriptionError(Exception):
    pass


class BackendError(Exception):
    pass


def _short(exc: object, limit: int = 220) -> str:
    text = str(exc).strip().replace("\n", " ")
    return text[:limit]


def _fmt_int(n: int) -> str:
    return f"{int(n):,}".replace(",", " ")


# ---------------------------------------------------------------------------
# Сброс старых TCP-соединений после поднятия туннеля
# ---------------------------------------------------------------------------
def _is_external_ip(ip: str) -> bool:
    """True для публичного IP (не loopback, не приватный, не 0.0.0.0)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return not (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_unspecified or addr.is_reserved)


def reset_external_tcp_connections(exclude_pids: set[int] | None = None,
                                   exclude_ips: set[str] | None = None) -> tuple[int, int]:
    """Принудительно закрывает установленные TCP-соединения с внешними адресами.

    Зачем: уже открытые соединения (OpenCode в командной строке, браузер,
    мессенджеры) после поднятия VPN-туннеля могут остаться на прежнем пути и
    держать старый публичный IP — тогда сайт/лимит не видит смены IP. Сброс
    заставляет программы переподключиться уже через туннель (то же самое
    происходит, когда выключаешь VPN на роутере). Возвращает (закрыто,
    не_удалось). Нужны права администратора (SetTcpEntry); без них вернёт
    (0, N).
    """
    if os.name != "nt":
        return 0, 0
    exclude_pids = set(exclude_pids or ())
    exclude_pids.add(os.getpid())
    exclude_ips = {str(ip) for ip in (exclude_ips or ()) if ip}
    try:
        import ctypes
        from ctypes import wintypes
        iphlpapi = ctypes.WinDLL("iphlpapi")
    except Exception:
        return 0, 0

    TCP_TABLE_OWNER_PID_ALL = 5
    AF_INET = 2
    MIB_TCP_STATE_ESTAB = 5
    MIB_TCP_STATE_DELETE_TCB = 12

    class MIB_TCPROW_OWNER_PID(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    class MIB_TCPROW(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
        ]

    killed = failed = 0
    try:
        iphlpapi.GetExtendedTcpTable.restype = wintypes.DWORD
        iphlpapi.SetTcpEntry.restype = wintypes.DWORD
        size = wintypes.DWORD(0)
        iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET,
                                     TCP_TABLE_OWNER_PID_ALL, 0)
        if size.value == 0:
            return 0, 0
        buf = ctypes.create_string_buffer(size.value)
        rc = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, AF_INET,
                                          TCP_TABLE_OWNER_PID_ALL, 0)
        if rc != 0:
            return 0, 0
        count = int(ctypes.c_uint32.from_buffer(buf).value)
        offset = ctypes.sizeof(ctypes.c_uint32)
        row_size = ctypes.sizeof(MIB_TCPROW_OWNER_PID)
        raw = buf.raw
        for i in range(count):
            start = offset + i * row_size
            if start + row_size > len(raw):
                break
            row = MIB_TCPROW_OWNER_PID.from_buffer_copy(raw[start:start + row_size])
            if row.dwState != MIB_TCP_STATE_ESTAB:
                continue
            if int(row.dwOwningPid) in exclude_pids:
                continue
            remote_ip = socket.inet_ntoa(struct.pack("<L", row.dwRemoteAddr))
            if not _is_external_ip(remote_ip) or remote_ip in exclude_ips:
                continue
            row2 = MIB_TCPROW(MIB_TCP_STATE_DELETE_TCB, row.dwLocalAddr, row.dwLocalPort,
                              row.dwRemoteAddr, row.dwRemotePort)
            res = iphlpapi.SetTcpEntry(ctypes.byref(row2))
            if res == 0:
                killed += 1
            else:
                failed += 1
    except Exception:
        log.debug("reset_external_tcp_connections failed", exc_info=True)
    return killed, failed


# ---------------------------------------------------------------------------
# Подписка
# ---------------------------------------------------------------------------
class SubscriptionStore:
    """Скачивает публичные зеркала подписки и дополнительные источники, декодирует и разбирает ссылки.

    Резервная (личная платная) подписка из ``reserve_subscription_urls`` скачивается отдельно
    и пробуется только тогда, когда бесплатные серверы не сработали.
    """

    URL_TMPL = "https://raw.githubusercontent.com/nikita29a/FreeProxyList/refs/heads/main/mirror/{}.txt"

    def __init__(self, store_dir: str, cfg: dict):
        self.dir = os.path.join(store_dir, "subs")
        self.meta_path = os.path.join(store_dir, "subs_meta.json")
        self.cfg = cfg
        self.mirrors = list(cfg.get("subscription_mirrors") or [])
        self.extra_urls: list[str] = self._clean_urls(cfg.get("extra_subscription_urls"))
        self.reserve_urls: list[str] = self._clean_urls(cfg.get("reserve_subscription_urls"))
        self.max_age = float(cfg.get("subscription_max_age_minutes", 15)) * 60.0
        self.refresh_lock = threading.Lock()
        self.mem_lock = threading.RLock()
        self._nodes: list[tuple[dict, dict]] | None = None
        self._info: str = ""
        self._stamp: float = 0.0
        self.last_sources: dict[str, dict] = {}

    @staticmethod
    def _clean_urls(value) -> list[str]:
        urls: list[str] = []
        if isinstance(value, str):
            value = re.split(r"[\s,]+", value.strip())
        if isinstance(value, (list, tuple)):
            for item in value:
                u = str(item or "").strip()
                if u.startswith(("http://", "https://")) and u not in urls:
                    urls.append(u)
        return urls

    @staticmethod
    def _url_hash(url: str) -> str:
        """Короткий хэш URL для кэша (сам адрес личной подписки не храним в meta)."""
        return hashlib.sha1(str(url).encode("utf-8")).hexdigest()[:16]

    # ---- состояние кэша ----
    def is_loaded_fresh(self) -> bool:
        with self.mem_lock:
            return self._nodes is not None and (time.time() - self._stamp) < self.max_age

    def _read_meta(self) -> dict:
        try:
            with open(self.meta_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_meta(self, meta: dict) -> None:
        try:
            os.makedirs(self.dir, exist_ok=True)
            tmp = self.meta_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(meta, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self.meta_path)
        except Exception:
            log.debug("Не удалось сохранить subs_meta.json", exc_info=True)

    def _file(self, key) -> str:
        return os.path.join(self.dir, f"{key}.txt")

    def _have_file(self, key) -> bool:
        try:
            return os.path.getsize(self._file(key)) > 256
        except OSError:
            return False

    def _is_fresh(self, key, meta: dict, now: float) -> bool:
        item = meta.get(str(key))
        if not isinstance(item, dict) or not self._have_file(key):
            return False
        try:
            fetched = float(item.get("fetched", 0))
        except Exception:
            fetched = 0.0
        if fetched > now + 300:  # часы перевели назад
            return False
        return (now - fetched) < self.max_age * 0.85

    # ---- загрузка ----
    def _download_key(self, key, url: str, min_len: int = 500,
                      min_links: int = 3, resilient: bool = False) -> tuple[object, dict]:
        text = (subcore.fetch_reserve(url, timeout=24.0) if resilient
                else subcore.fetch_url(url, timeout=28.0))
        if len(text) < min_len:
            raise SubscriptionError(f"{key}: слишком короткий ответ")
        links = subcore.extract_links(text)
        if len(links) < min_links:
            raise SubscriptionError(f"{key}: ссылки не найдены")
        os.makedirs(self.dir, exist_ok=True)
        path = self._file(key)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
        os.replace(tmp, path)
        return key, {"fetched": time.time(), "size": len(text.encode("utf-8", "replace")),
                     "links": len(links), "url_hash": self._url_hash(url)}

    def _download_mirror(self, mirror: int) -> tuple[int, dict]:
        return self._download_key(mirror, self.URL_TMPL.format(mirror))

    def _download_many(self, mirrors: list[int], meta_updates: dict[int, dict]) -> tuple[int, list[str]]:
        ok = 0
        errors: list[str] = []
        if not mirrors:
            return ok, errors
        with ThreadPoolExecutor(max_workers=min(4, len(mirrors))) as pool:
            futs = {pool.submit(self._download_mirror, m): m for m in mirrors}
            for fut in as_completed(futs):
                m = futs[fut]
                try:
                    _m, info = fut.result()
                    ok += 1
                    meta_updates[m] = info
                except Exception as exc:
                    errors.append(f"{m}: {_short(exc, 80)}")
        return ok, errors

    def _download_batch(self, pairs: list[tuple[str, str]], meta_updates: dict,
                        min_len: int = 40, min_links: int = 1,
                        max_workers: int = 4, resilient: bool = False) -> tuple[int, list[str]]:
        """Скачивает произвольные подписки по URL: ``pairs = [(ключ, url), ...]``."""
        ok = 0
        errors: list[str] = []
        if not pairs:
            return ok, errors
        with ThreadPoolExecutor(max_workers=min(max_workers, len(pairs))) as pool:
            futs = {pool.submit(self._download_key, key, url, min_len, min_links, resilient): key
                    for key, url in pairs}
            for fut in as_completed(futs):
                key = futs[fut]
                try:
                    _k, info = fut.result()
                    ok += 1
                    meta_updates[key] = info
                except Exception as exc:
                    errors.append(f"{key}: {_short(exc, 80)}")
        return ok, errors

    def _extra_pairs(self) -> list[tuple[str, str]]:
        return [(f"extra_{i}", url) for i, url in enumerate(self.extra_urls)]

    def refresh(self) -> tuple[list[tuple[dict, dict]], str]:
        """Скачивает устаревшие зеркала и дополнительные источники (параллельно) и пересобирает список узлов."""
        os.makedirs(self.dir, exist_ok=True)
        meta = self._read_meta()
        now = time.time()
        primary = self.mirrors[:4]
        fallback = self.mirrors[4:]
        need = [m for m in primary if not self._is_fresh(m, meta, now)]
        if not any(self._have_file(m) for m in primary):
            need = list(primary)

        meta_updates: dict = {}
        downloaded = 0
        errors: list[str] = []
        if need:
            downloaded, errors = self._download_many(need, meta_updates)
        # если совсем ничего не скачалось и нет ни одного файла — пробуем запасные зеркала
        if downloaded == 0 and not any(self._have_file(m) for m in self.mirrors):
            extra: list[int] = []
            for m in fallback:
                extra.append(m)
                if len(extra) >= 4:
                    break
            if extra:
                ok2, err2 = self._download_many(extra, meta_updates)
                downloaded += ok2
                errors.extend(err2)
                need.extend(extra)

        # дополнительные бесплатные источники (например, списки igareck и др.)
        extra_pairs = self._extra_pairs()
        extra_need = [(k, url) for k, url in extra_pairs if not self._is_fresh(k, meta, now)]
        if extra_need:
            ok_ex, err_ex = self._download_batch(extra_need, meta_updates, min_len=40, min_links=1)
            if ok_ex:
                log.info("Дополнительные источники: скачано %s из %s", ok_ex, len(extra_need))
            if err_ex:
                log.info("Часть дополнительных источников не скачалась: %s", "; ".join(err_ex[:4]))
            errors.extend(err_ex)

        if meta_updates:
            for m, info in meta_updates.items():
                meta[str(m)] = info
            self._write_meta(meta)

        sources = [m for m in self.mirrors if self._have_file(m)]
        sources += [k for k, _url in extra_pairs if self._have_file(k)]
        if not sources:
            detail = ("; ".join(errors[-3:])) if errors else "нет доступа к зеркалам"
            raise SubscriptionError(f"не удалось скачать подписку ({detail})")

        nodes, stats = self._build_nodes(sources)
        if not nodes:
            raise SubscriptionError("в подписке не нашлось поддерживаемых серверов")

        updated_times = []
        for m in sources:
            try:
                updated_times.append(float(meta.get(str(m), {}).get("fetched", 0)))
            except Exception:
                pass
        freshest = max(updated_times) if updated_times else now
        age = max(0.0, now - freshest)
        info = (f"Подписка: {_fmt_int(len(nodes))} серверов · источников: {len(sources)} · "
                f"обновлено {time.strftime('%H:%M', time.localtime(freshest))}")
        if age > self.max_age:
            info += " (кэш)"
        self.last_sources = stats
        log.info("Подписка обновлена: %s узлов, ссылок %s, источники %s, скачано зеркал %s",
                 len(nodes), stats.get("links"), sources, downloaded)
        if errors:
            log.info("Часть источников не скачалась: %s", "; ".join(errors[:4]))
        return nodes, info

    def get_reserve_candidates(self) -> tuple[list[tuple[dict, dict]], str]:
        """Резервная (личная платная) подписка. Вызывается, только если бесплатные серверы не сработали."""
        if not self.reserve_urls:
            return [], ""
        with self.refresh_lock:
            os.makedirs(self.dir, exist_ok=True)
            meta = self._read_meta()
            now = time.time()
            pairs = [(f"reserve_{i}", url) for i, url in enumerate(self.reserve_urls)]

            def meta_hash(key: str) -> str:
                return str((meta.get(str(key)) or {}).get("url_hash") or "")

            # Ссылка могла измениться — тогда старый файл не считаем свежим.
            need = [(k, url) for k, url in pairs
                    if not self._is_fresh(k, meta, now) or meta_hash(k) != self._url_hash(url)]
            meta_updates: dict = {}
            errors: list[str] = []
            if need:
                _ok, errors = self._download_batch(need, meta_updates, min_len=40, min_links=1,
                                                   max_workers=2, resilient=True)
                if meta_updates:
                    for k, info in meta_updates.items():
                        meta[str(k)] = info
                    self._write_meta(meta)
            # Используем только файл, скачанный именно по текущей ссылке (старый
            # кэш от другой/устаревшей ссылки не подставляем).
            keys = [k for k, url in pairs
                    if self._have_file(k) and meta_hash(k) == self._url_hash(url)]
            if not keys:
                detail = ("; ".join(errors[-2:])) if errors else "файл не скачан"
                hint = ""
                if "404" in detail:
                    hint = (". Ссылка устарела или панель на обслуживании — скопируйте свежую "
                            "ссылку из Happ и вставьте её в Настройки → Резервная подписка")
                raise SubscriptionError(f"резервная подписка недоступна ({detail}){hint}")
            nodes, stats = self._build_nodes(keys)
            if not nodes:
                raise SubscriptionError("в резервной подписке не нашлось поддерживаемых серверов")
            info = f"Резервная подписка: {_fmt_int(len(nodes))} серверов"
            skipped = stats.get("skipped") or {}
            xhttp = sum(int(v) for k, v in skipped.items()
                        if str(k).lower().endswith((":xhttp", ":splithttp")))
            if xhttp:
                info += f" · неподдержанных XHTTP-ссылок: {_fmt_int(xhttp)}"
            log.info("Резервная подписка: %s узлов, источников %s, пропущено %s",
                     len(nodes), len(keys), skipped)
            if errors:
                log.info("Резервная подписка: часть источников не скачалась: %s", "; ".join(errors[:2]))
            elif xhttp:
                log.info("Резервная подписка: %s XHTTP-ссылок пропущено (VLESS XHTTP поддерживается, "
                         "проверьте формат ссылки)", xhttp)
            return nodes, info

    def _build_nodes(self, sources: list) -> tuple[list[tuple[dict, dict]], dict]:
        seen: set[str] = set()
        nodes: list[tuple[dict, dict]] = []
        proto_counts: Counter = Counter()
        skip_counts: Counter = Counter()
        total_links = 0
        per_source: dict[str, dict] = {}
        for mirror in sources:
            path = self._file(mirror)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            links = subcore.extract_links(text)
            total_links += len(links)
            accepted = 0
            for link in links:
                parsed = subcore.parse_node(link)
                if not parsed:
                    skip_counts[subcore.link_skip_reason(link)] += 1
                    continue
                ob, meta = parsed
                key = meta.get("key") or subcore.node_key(ob)
                if key in seen:
                    continue
                seen.add(key)
                m = {k: v for k, v in meta.items() if k != "link"}
                m["key"] = key
                if "family" not in m:
                    m["family"] = subcore.family_key(ob)
                if "priority" not in m:
                    m["priority"] = subcore.node_priority(m)
                m["source"] = str(mirror)
                label = re.sub(r"\s+", " ", str(m.get("label") or "")).strip()
                label = "".join(ch if ch.isprintable() else " " for ch in label)[:90]
                m["label"] = label or f"{m.get('proto', '?')} {m.get('server', '')}:{m.get('port', '')}"
                nodes.append((ob, m))
                proto_counts[m.get("proto", "?")] += 1
                accepted += 1
            per_source[str(mirror)] = {"links": len(links), "accepted": accepted}
        stats = {
            "links": total_links,
            "supported": len(nodes),
            "protocols": dict(proto_counts.most_common()),
            "skipped": dict(skip_counts.most_common()),
            "sources": per_source,
        }
        return nodes, stats

    def get_candidates(self, force: bool = False) -> tuple[list[tuple[dict, dict]], str]:
        with self.refresh_lock:
            now = time.time()
            with self.mem_lock:
                if (not force and self._nodes is not None and
                        (now - self._stamp) < self.max_age):
                    return self._nodes, self._info
            nodes, info = self.refresh()
            with self.mem_lock:
                self._nodes = nodes
                self._info = info
                self._stamp = time.time()
            return nodes, info


# ---------------------------------------------------------------------------
# Кэш рабочих серверов
# ---------------------------------------------------------------------------
class WorkingCache:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self.entries: list[dict] = []
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return
        if not isinstance(data, list):
            return
        out: list[dict] = []
        for item in data:
            try:
                ob = item.get("outbound")
                meta = dict(item.get("meta") or {})
                if not isinstance(ob, dict) or "type" not in ob:
                    continue
                key = meta.get("key") or subcore.node_key(ob)
                meta["key"] = key
                meta["family"] = meta.get("family") or subcore.family_key(ob)
                meta["priority"] = meta.get("priority", subcore.node_priority(meta))
                meta.pop("link", None)
                out.append({
                    "key": key,
                    "outbound": ob,
                    "meta": meta,
                    "exit_ip": str(item.get("exit_ip") or ""),
                    "last_ok": float(item.get("last_ok") or 0),
                })
            except Exception:
                continue
        out.sort(key=lambda e: e.get("last_ok", 0), reverse=True)
        self.entries = out[:40]

    def _save_locked(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.entries, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception:
            log.debug("Не удалось сохранить working.json", exc_info=True)

    def list(self) -> list[dict]:
        with self.lock:
            return [dict(e) for e in self.entries]

    def add(self, outbound: dict, meta: dict, exit_ip: str) -> None:
        try:
            key = meta.get("key") or subcore.node_key(outbound)
            clean_meta = {k: v for k, v in meta.items() if k != "link"}
            clean_meta["key"] = key
            clean_meta["family"] = meta.get("family") or subcore.family_key(outbound)
            clean_meta["priority"] = meta.get("priority", subcore.node_priority(meta))
            entry = {
                "key": key,
                "outbound": outbound,
                "meta": clean_meta,
                "exit_ip": exit_ip,
                "last_ok": time.time(),
            }
            with self.lock:
                self.entries = [e for e in self.entries if e.get("key") != key]
                self.entries.insert(0, entry)
                self.entries = self.entries[:40]
                self._save_locked()
        except Exception:
            log.debug("Не удалось добавить узел в кэш", exc_info=True)


# ---------------------------------------------------------------------------
# Ядро sing-box в режиме TUN
# ---------------------------------------------------------------------------
class CoreManager:
    INTERFACE = "IPChanger"

    def __init__(self, singbox_exe: str, workdir: str):
        self.exe = singbox_exe
        self.workdir = workdir
        os.makedirs(self.workdir, exist_ok=True)
        self.config_path = os.path.join(self.workdir, "tun-config.json")
        self.log_path = os.path.join(self.workdir, "sing-box.log")
        self.pid_path = os.path.join(self.workdir, "core.pid")
        self._proc: subprocess.Popen | None = None
        self._log_fh = None
        self._cleanup_stale()

    # ---- вспомогательное ----
    def _read_log_tail(self, limit: int = 1800) -> str:
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            text = ANSI_RE.sub("", text)
            return text[-limit:].strip()
        except Exception:
            return ""

    def _cleanup_stale(self) -> None:
        """Убивает процесс sing-box, оставшийся от прошлого запуска (PID из core.pid)."""
        try:
            if not os.path.isfile(self.pid_path):
                return
            text = open(self.pid_path, "r", encoding="utf-8").read().strip()
            pid = int(text)
            if pid <= 0:
                os.remove(self.pid_path)
                return
            if os.name == "nt":
                r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                                   capture_output=True, text=True, timeout=5,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if "sing-box.exe" in (r.stdout or "").lower():
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True,
                                   timeout=6, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    log.info("Остановлен оставшийся процесс sing-box (PID %s) от прошлого запуска", pid)
                    time.sleep(0.5)
            else:
                # Linux/macOS: проверяем, что процесс действительно наш sing-box
                cmdline = ""
                try:
                    with open(f"/proc/{pid}/cmdline", "rb") as fh:
                        cmdline = fh.read().decode("utf-8", "replace").replace("\x00", " ")
                except OSError:
                    cmdline = ""
                if "sing-box" in cmdline:
                    try:
                        os.kill(pid, 9)
                        log.info("Остановлен оставшийся процесс sing-box (PID %s) от прошлого запуска", pid)
                        time.sleep(0.4)
                    except OSError:
                        pass
            try:
                os.remove(self.pid_path)
            except OSError:
                pass
        except Exception:
            log.debug("cleanup_stale не удался", exc_info=True)

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def pid(self) -> int | None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            return int(proc.pid)
        return None

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None
        try:
            os.remove(self.pid_path)
        except OSError:
            pass

    # ---- запуск и проверка ----
    def start_and_verify(self, outbound: dict, forbidden_ips: set[str] | None = None,
                         timeout: float = 10.0) -> tuple[bool, str | None, str, str]:
        """Запускает TUN с узлом и ждёт, пока публичный IP сменится на допустимый.
        Возвращает (успех, ip, хвост_лога, текст_ошибки)."""
        forbidden = set(forbidden_ips or set())
        self.stop()
        if not os.path.isfile(self.exe):
            name = os.path.basename(self.exe) or "sing-box"
            return False, None, "", f"не найдено ядро sing-box ({name})"
        try:
            cfg = subcore.build_tun_config(outbound, interface_name=self.INTERFACE)
            with open(self.config_path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, ensure_ascii=False, indent=1)
            self._log_fh = open(self.log_path, "w", encoding="utf-8", errors="replace")
            creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            proc = subprocess.Popen(
                [self.exe, "run", "-c", self.config_path],
                cwd=os.path.dirname(self.exe),
                stdin=subprocess.DEVNULL, stdout=self._log_fh, stderr=subprocess.STDOUT,
                creationflags=creation,
            )
            self._proc = proc
            try:
                with open(self.pid_path, "w", encoding="utf-8") as fh:
                    fh.write(str(proc.pid))
            except OSError:
                pass
        except Exception as exc:
            self.stop()
            return False, None, "", f"не удалось запустить sing-box: {_short(exc)}"

        deadline = time.monotonic() + max(3.0, timeout)
        last_ip: str | None = None
        try:
            while time.monotonic() < deadline:
                rc = proc.poll()
                if rc is not None:
                    tail = self._read_log_tail()
                    self.stop()
                    return False, last_ip, tail, f"sing-box завершился с кодом {rc}"
                left = deadline - time.monotonic()
                ip = get_public_ip(timeout=max(1.0, min(2.4, left)))
                if ip:
                    last_ip = ip
                    if ip not in forbidden:
                        return True, ip, "", ""
                time.sleep(0.3)
        except Exception as exc:
            self.stop()
            return False, last_ip, self._read_log_tail(), _short(exc)
        tail = self._read_log_tail()
        self.stop()
        if last_ip in forbidden:
            return False, last_ip, tail, "туннель не поднялся: IP не изменился"
        return False, last_ip, tail, "не удалось подтвердить смену IP за отведённое время"


# ---------------------------------------------------------------------------
# Основной сервис приложения
# ---------------------------------------------------------------------------
class Backend:
    def __init__(self, cfg: dict, emit):
        self.cfg = cfg
        self.emit = emit
        self.op_lock = threading.Lock()
        self.stop_event = threading.Event()
        self._runtime_lock = threading.Lock()
        self._dir = common.ensure_data_dir()
        self._runtime_path = os.path.join(self._dir, "runtime.json")
        self._runtime = self._read_runtime()
        self.router_auto_on = bool(self._runtime.get("router_auto_on", False))
        self.direct_blocked_at = float(self._runtime.get("direct_blocked_at") or 0.0)
        # Способ смены IP: "router" — переподключить интернет на роутере (главный,
        # по умолчанию): одно переподключение WAN без попыток и без VPN;
        # "double" — через VPN роутера (двойной VPN);
        # "direct" — напрямую, без VPN роутера.
        # Выбор сохраняется в runtime.json.
        mode = str(self._runtime.get("change_mode") or cfg.get("ip_change_mode") or "router").lower()
        self.change_mode = mode if mode in ("double", "direct", "router") else "router"

        if common.IS_WINDOWS:
            # Windows: ядро и DLL упакованы внутрь exe (PyInstaller --add-binary).
            self.singbox_exe = resource_path(os.path.join("bin", "sing-box.exe"))
        else:
            # Linux/macOS: ядро лежит рядом с программой (bin/sing-box), чтобы
            # сохранять права CAP_NET_ADMIN (setcap) между обновлениями.
            self.singbox_exe = os.path.join(common.app_dir(), "bin", "sing-box")
            if not os.path.isfile(self.singbox_exe):
                self.singbox_exe = resource_path(os.path.join("bin", "sing-box"))
        self.workdir = os.path.join(self._dir, "work")
        self.subs = SubscriptionStore(self._dir, cfg)
        self.wcache = WorkingCache(os.path.join(self._dir, "working.json"))
        # Серверы, уже проверенные в этом запуске программы (сбрасывается только
        # при перезапуске): ключи кандидатов и найденные рабочие серверы.
        # Повторные нажатия «Сменить IP» не проверяют их заново.
        self._probe_sessions: dict[str, dict] = {}
        # IP выхода, уже использованные в этом запуске: повторно на тот же IP
        # не подключаемся (лимит на нём уже исчерпан), даже после «Вернуть основной IP».
        self._session_exit_ips: set[str] = set()
        self.core = CoreManager(self.singbox_exe, self.workdir)

        self.current_node: tuple[dict, dict, str] | None = None
        self.current_exit_ip: str | None = None
        self.no_tunnel_ips: set[str] = set()
        self._health_fail = 0
        self._monitor: threading.Thread | None = None
        self.state: dict = {
            "public_ip": None,
            "geo": None,
            "geo_loading": True,
            "exit_ip": None,
            "pc_connected": False,
            "auto_transport": False,
            "router_on": None,
            "router_auto_on": False,
            "router_name": cfg.get("router_interface", "Wireguard0"),
            "busy": False,
            "busy_action": None,
            "status": "Проверяю состояние…",
            "status_kind": "work",
            "detail": "",
            "sub_info": "Подписка: загружаю…",
            "server_label": "",
            "server_addr": "",
            "change_mode": self.change_mode,
        }

    # ---- runtime.json ----
    def _read_runtime(self) -> dict:
        try:
            with open(self._runtime_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_runtime(self, **changes) -> None:
        with self._runtime_lock:
            self._runtime.update(changes)
            try:
                os.makedirs(self._dir, exist_ok=True)
                tmp = self._runtime_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(self._runtime, fh, ensure_ascii=False, indent=1)
                os.replace(tmp, self._runtime_path)
            except Exception:
                log.debug("Не удалось сохранить runtime.json", exc_info=True)

    # ---- события и состояние ----
    def _emit_state(self, **updates) -> None:
        with self._runtime_lock:
            self.state.update(updates)
        self.emit("state", **updates)

    def _log(self, level: str, text: str) -> None:
        if level == "ok":
            log.info("%s", text)
        elif level == "warn":
            log.warning("%s", text)
        elif level == "err":
            log.error("%s", text)
        else:
            log.info("%s", text)
        self.emit("log", level=level, text=text)

    def _sound(self, kind: str) -> None:
        self.emit("sound", sound=kind)

    def _notify(self, title: str, msg: str) -> None:
        self.emit("notify", title=title, msg=msg)

    def _snapshot(self) -> dict:
        with self._runtime_lock:
            return dict(self.state)

    def snapshot(self) -> dict:
        """Публичная копия состояния для интерфейса."""
        return self._snapshot()

    # ---- фоновая геолокация ----
    def _schedule_geo(self, ip: str) -> None:
        def worker():
            info = get_ip_info(ip, timeout=3.5)
            with self._runtime_lock:
                if self.state.get("public_ip") != ip:
                    return
                self.state["geo"] = info
                self.state["geo_loading"] = False
            self.emit("state", geo=info, geo_loading=False)
        threading.Thread(target=worker, name="GeoLookup", daemon=True).start()

    # ---- запуск фоновых задач ----
    def set_change_mode(self, mode: str) -> bool:
        """Выбор способа смены IP: «router» («Переподключить интернет» — главный,
        просто перезагрузить интернет на роутере), «double» (двойной VPN) или
        «direct» (напрямую)."""
        mode = str(mode or "").lower()
        if mode not in ("double", "direct", "router"):
            return False
        if self.op_lock.locked() or self.stop_event.is_set():
            return False
        self.change_mode = mode
        self._save_runtime(change_mode=mode)
        self._emit_state(change_mode=mode)
        self._log("info", "Способ смены IP: " + {
            "double": "двойной VPN (через VPN роутера)",
            "direct": "напрямую (без VPN роутера)",
            "router": "переподключить интернет на роутере (WAN down → up, без VPN)",
        }[mode])
        return True

    def start_refresh(self) -> bool:
        if not self._begin("refresh", quiet=True):
            return False
        return self._spawn(self._refresh_worker, True)

    def start_change_ip(self, reason: str = "кнопка", quiet: bool = False) -> bool:
        if not self._begin("change", quiet=quiet):
            return False
        return self._spawn(self._change_ip_worker, reason)

    def start_reconnect_internet(self, reason: str = "кнопка") -> bool:
        """Главная функция: переподключить интернет на роутере (одна попытка,
        WAN down → up, без ожидания нового IP)."""
        return self.start_change_ip(reason)

    def start_disconnect(self, reason: str = "кнопка") -> bool:
        if not self._begin("disconnect"):
            return False
        return self._spawn(self._disconnect_worker, reason)

    def start_return_main_ip(self, reason: str = "кнопка") -> bool:
        """Вернуть основной (провайдерский) IP: выключить VPN ПК и VPN роутера."""
        return self.start_disconnect(reason)

    def start_toggle_router(self) -> bool:
        if not self._begin("router"):
            return False
        return self._spawn(self._toggle_router_worker)

    def _begin(self, action: str, quiet: bool = False) -> bool:
        if self.stop_event.is_set():
            return False
        if not self.op_lock.acquire(blocking=False):
            if not quiet:
                self._notify(APP_TITLE, "Операция уже выполняется, подождите…")
            return False
        self._health_fail = 0
        self._emit_state(busy=True, busy_action=action)
        return True

    def _spawn(self, target, *args) -> bool:
        try:
            threading.Thread(target=target, args=args, daemon=True,
                             name=f"Op-{target.__name__}").start()
            return True
        except Exception as exc:
            log.exception("Не удалось запустить поток операции")
            self._emit_state(busy=False, busy_action=None, status="Ошибка запуска операции",
                             status_kind="error", detail=_short(exc))
            try:
                self.op_lock.release()
            except RuntimeError:
                pass
            return False

    def _finish(self) -> None:
        # Сначала освобождаем блокировку, потом сообщаем «не занято»: иначе
        # нажатие кнопки сразу после завершения операции может «не услышать» её.
        try:
            self.op_lock.release()
        except RuntimeError:
            pass
        self._emit_state(busy=False, busy_action=None)

    # ---- подписка на старте ----
    def prepare_subscription_async(self) -> None:
        if self.stop_event.is_set():
            return

        def worker():
            try:
                _nodes, info = self.subs.get_candidates()
                self._emit_state(sub_info=info)
                self._log("info", info)
            except Exception as exc:
                if self.stop_event.is_set():
                    return
                self._emit_state(sub_info="Подписка: недоступна")
                self._log("warn", f"Не удалось обновить подписку: {_short(exc)}")

        threading.Thread(target=worker, name="SubPrepare", daemon=True).start()

    # ---- проверка статуса ----
    def _refresh_worker(self, initial: bool = False) -> None:
        try:
            prev = self._snapshot()
            res: dict = {}

            def get_router():
                try:
                    res["router"] = router_status(self.cfg)
                    res["rerr"] = None
                except Exception as exc:
                    res["router"] = None
                    res["rerr"] = exc

            def get_ip():
                res["ip"] = get_public_ip(timeout=4.0)

            t1 = threading.Thread(target=get_router, daemon=True)
            t2 = threading.Thread(target=get_ip, daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=12.0)
            t2.join(timeout=12.0)

            updates: dict = {}
            router_err = res.get("rerr")
            if res.get("router") is not None:
                ron = bool(res["router"]["on"])
                updates["router_on"] = ron
                if self.router_auto_on and not ron:
                    self.router_auto_on = False
                    self._save_runtime(router_auto_on=False)
                updates["router_auto_on"] = bool(self.router_auto_on and ron)
                if router_err:
                    log.info("Роутер: %s", router_err)
            else:
                if initial:
                    updates["router_on"] = None
                log.info("Не удалось получить состояние роутера: %s", _short(router_err, 120))
                if initial:
                    self._log("warn", f"Роутер не ответил: {_short(router_err, 90)}. "
                                      "VPN роутера можно переключить позже.")

            ip = res.get("ip")
            ip_changed = bool(ip and ip != prev.get("public_ip"))
            if ip:
                updates["public_ip"] = ip
                if not prev.get("pc_connected"):
                    self.no_tunnel_ips.add(ip)
                if ip_changed or initial or prev.get("geo") is None:
                    updates["geo"] = None
                    updates["geo_loading"] = True
                if prev.get("pc_connected"):
                    self.current_exit_ip = ip
                    updates["exit_ip"] = ip
            if initial:
                updates["status"] = "Готово к смене IP"
                updates["status_kind"] = "idle"
                updates["detail"] = ""
            else:
                updates["status"] = "Статус обновлён"
                updates["status_kind"] = "idle"
                updates["detail"] = f"Текущий IP: {ip or 'не удалось определить'}"
            self._emit_state(**updates)
            if ip and (ip_changed or prev.get("geo") is None):
                self._schedule_geo(ip)
        except Exception as exc:
            log.exception("Ошибка обновления статуса")
            self._emit_state(status="Не удалось обновить статус", status_kind="error",
                             detail=_short(exc))
        finally:
            self._finish()

    # ---- вспомогательное для сети ----
    def _wait_ip_change(self, before_ip: str | None, timeout: float) -> str | None:
        deadline = time.monotonic() + timeout
        last: str | None = None
        while time.monotonic() < deadline and not self.stop_event.is_set():
            try:
                ip = get_public_ip(timeout=3.0)
            except Exception:
                ip = None
            if ip:
                last = ip
                if before_ip is None or ip != before_ip:
                    return ip
            time.sleep(0.55)
        return last if (last and last != before_ip) else None

    def _ordered_candidates(self, nodes: list[tuple[dict, dict]],
                            forbidden_ips: set[str],
                            prefer_extra: bool = False) -> list[tuple[dict, dict]]:
        """Порядок проверки: кэш рабочих → «семьи» рабочих → курируемые списки
        igareck extra_* (в режиме «Напрямую» — в первую очередь) → по приоритету
        протокола. Внутри приоритета сначала узлы зеркала 12 (самая высокая доля
        живых)."""
        rng = random.Random()
        cache = self.wcache.list()
        cached: list[tuple[dict, dict]] = []
        families: set[str] = set()
        for entry in cache:
            meta = entry.get("meta") or {}
            fam = meta.get("family")
            if fam:
                families.add(fam)
            if len(cached) >= 10:
                continue
            try:
                if entry.get("exit_ip") and entry["exit_ip"] in forbidden_ips:
                    continue
                ob = dict(entry["outbound"])
                m = dict(meta)
                m.pop("link", None)
                key = m.get("key") or subcore.node_key(ob)
                m["key"] = key
                m["family"] = m.get("family") or subcore.family_key(ob)
                m["priority"] = m.get("priority", subcore.node_priority(m))
                cached.append((ob, m))
            except Exception:
                continue

        family_nodes: list[tuple[dict, dict]] = []
        buckets: dict[tuple[int, int], list[tuple[dict, dict]]] = {}
        extra_buckets: dict[tuple[int, int], list[tuple[dict, dict]]] = {}
        seen: set[str] = set()
        for ob, meta in nodes:
            key = meta.get("key") or subcore.node_key(ob)
            if key in seen:
                continue
            seen.add(key)
            if meta.get("family") in families:
                family_nodes.append((ob, meta))
            else:
                pr = int(meta.get("priority", 9))
                src = 0 if str(meta.get("source")) == "12" else 1
                is_extra = str(meta.get("source", "")).startswith("extra_")
                if is_extra and prefer_extra:
                    extra_buckets.setdefault((pr, src), []).append((ob, meta))
                else:
                    buckets.setdefault((pr, src), []).append((ob, meta))

        rng.shuffle(family_nodes)
        ordered: list[tuple[dict, dict]] = []
        used: set[str] = set()

        def add(item: tuple[dict, dict]) -> None:
            key = item[1].get("key") or subcore.node_key(item[0])
            if key in used:
                return
            used.add(key)
            ordered.append(item)

        for item in cached:
            add(item)
        # Курируемые списки igareck (белые списки РФ) — сразу после кэша рабочих.
        for bucket_key in sorted(extra_buckets.keys()):
            lst = extra_buckets[bucket_key]
            rng.shuffle(lst)
            for item in lst:
                add(item)
        for item in family_nodes[:36]:
            add(item)
        for bucket_key in sorted(buckets.keys()):
            lst = buckets[bucket_key]
            rng.shuffle(lst)
            for item in lst:
                add(item)
        return ordered

    def _enable_router_transport(self, before_ip: str | None, forbidden_ips: set[str]) -> str | None:
        iface = self.cfg.get("router_interface", "Wireguard0")
        self._log("info", "Способ «Двойной VPN»: включаю VPN роутера как транспорт для VPN компьютера…")
        self._emit_state(status="Включаю VPN роутера (двойной VPN)…", status_kind="work",
                         detail="VPN компьютера пойдёт через VPN роутера. Это займёт ~10–15 секунд.")
        ok, _st, err = apply_router_power(self.cfg, True)
        if not ok:
            raise BackendError(f"не удалось включить VPN роутера как транспорт ({err or 'роутер не ответил'})")
        self.router_auto_on = True
        self._save_runtime(router_auto_on=True)
        self._emit_state(router_on=True, router_auto_on=True)
        self._log("info", f"VPN роутера включён (интерфейс {iface}). Ожидаю смену публичного IP…")
        ip = self._wait_ip_change(before_ip, 24.0)
        if not ip:
            raise BackendError("VPN роутера включён, но публичный IP не изменился. Проверьте VPN роутера.")
        self.no_tunnel_ips.add(ip)
        forbidden_ips.add(ip)
        self._log("ok", f"VPN роутера включён как транспорт (двойной VPN): {before_ip or '?'} → {ip}. "
                        "Кнопка «Вернуть основной IP» выключит и его.")
        return ip

    def _change_ip_router(self, baseline_ip: str | None, router_vpn_on: bool) -> None:
        """Способ «Переподключить интернет»: просто перезагрузить интернет.

        VPN компьютера не используется. Если на роутере включён VPN — выключаем
        его, чтобы интернет шёл от провайдера. Затем ОДИН раз переподключаем
        интернет-интерфейс (WAN) роутера (down → пауза → up) и ждём, пока
        интернет вернётся. Новый IP не обязателен: если провайдер вернул тот же
        адрес, это не ошибка. Настройки провайдера на роутере не меняются.
        """
        self._emit_state(pc_connected=False, auto_transport=False, exit_ip=None,
                         server_label="", server_addr="")
        if router_vpn_on:
            self._emit_state(status="Выключаю VPN роутера…", status_kind="work",
                             detail="Чтобы интернет шёл напрямую от провайдера.")
            self._log("info", "Способ «Переподключить интернет»: выключаю VPN роутера…")
            ok_off, _st_off, err_off = apply_router_power(self.cfg, False)
            if not ok_off:
                raise BackendError(
                    f"не удалось выключить VPN роутера ({err_off or 'роутер не ответил'}). "
                    "Выключите его переключателем и попробуйте снова."
                )
            self.router_auto_on = False
            self._save_runtime(router_auto_on=False)
            self._emit_state(router_on=False, router_auto_on=False)
            self._emit_state(status="Проверяю текущий IP…", status_kind="work", detail="")
            new_base = self._wait_ip_change(baseline_ip, 24.0)
            if new_base:
                baseline_ip = new_base
                self.no_tunnel_ips.add(new_base)
                self._emit_state(public_ip=new_base, geo=None, geo_loading=True)
                self._schedule_geo(new_base)
                self._log("info", f"VPN роутера выключен. IP провайдера: {baseline_ip}.")
            else:
                self._log("warn", "IP после выключения VPN роутера не изменился за 24 с — продолжаю.")
        if baseline_ip:
            self.no_tunnel_ips.add(baseline_ip)
        method = str(self.cfg.get("router_reset_method") or "internet").strip().lower()
        if method not in ("internet", "reboot", "auto"):
            method = "internet"

        def wait_net(seconds: float, status_text: str, detail_text: str) -> str | None:
            self._emit_state(status=status_text, status_kind="work", detail=detail_text)
            found: str | None = None
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline and not self.stop_event.is_set():
                try:
                    ip = get_public_ip(4.0)
                except Exception:
                    ip = None
                if ip:
                    found = ip
                    break
                time.sleep(1.0)
            return found

        def do_wan() -> str | None:
            try:
                wan = common.router_wan_name(self.cfg)
            except Exception as exc:
                raise BackendError(f"не удалось определить интернет-интерфейс на роутере ({_short(exc, 160)})")
            self._log("info", f"Способ «Переподключить интернет»: переподключаю интернет на роутере "
                              f"(интерфейс {wan}), текущий IP {baseline_ip or '?'}…")
            self._emit_state(status="Переподключаю интернет…", status_kind="work",
                             detail="Роутер заново подключается к провайдеру. VPN компьютера не используется.")
            ok, err = common.router_reconnect_wan(self.cfg, wan)
            if not ok:
                raise BackendError(f"не удалось переподключить интернет на роутере ({err})")
            if self.stop_event.is_set():
                raise BackendError("операция отменена")
            return wait_net(65.0, "Жду, пока интернет снова появится…", "Обычно занимает 10–40 секунд.")

        def do_reboot() -> str | None:
            self._log("info", f"Перезагружаю роутер ({common.router_driver(self.cfg)}), "
                              f"текущий IP {baseline_ip or '?'}…")
            self._emit_state(status="Перезагружаю роутер…", status_kind="work",
                             detail="Если переподключение не меняет IP, помогает перезагрузка. Обычно 1–2 минуты.")
            ok, err = common.router_reboot(self.cfg)
            if not ok:
                raise BackendError(f"не удалось перезагрузить роутер ({err})")
            self.router_auto_on = False
            self._save_runtime(router_auto_on=False)
            self._emit_state(router_on=None, router_auto_on=False)
            if self.stop_event.is_set():
                raise BackendError("операция отменена")
            return wait_net(200.0, "Жду перезагрузку роутера…",
                            "Роутер загружается и заново подключается к провайдеру.")

        used_reboot = method == "reboot"
        new_ip: str | None = do_reboot() if used_reboot else do_wan()
        if (method == "auto" and not self.stop_event.is_set()
                and (not new_ip or (baseline_ip and new_ip == baseline_ip))):
            if new_ip:
                self._log("warn", f"После переподключения IP остался прежним ({new_ip}) — перезагружаю роутер…")
            else:
                self._log("warn", "После переподключения интернет не вернулся — пробую перезагрузить роутер…")
            used_reboot = True
            try:
                new_ip = do_reboot()
            except BackendError as exc:
                if new_ip:
                    self._log("warn", f"Перезагрузка роутера не удалась: {_short(exc, 160)}")
                else:
                    raise
        if self.stop_event.is_set():
            raise BackendError("операция отменена")
        if not new_ip:
            raise BackendError(
                "интернет на роутере не вернулся за отведённое время — проверьте роутер и подключение к провайдеру"
            )
        self.no_tunnel_ips.add(new_ip)
        changed = bool(baseline_ip) and new_ip != baseline_ip
        how = "перезагрузка роутера" if used_reboot else "провайдер (роутер)"
        if changed:
            detail = f"{baseline_ip} → {new_ip} · {how}"
            self._log("ok", f"Сброс IP на роутере ({how}): {baseline_ip} → {new_ip}.")
            msg = f"Новый IP: {new_ip}"
        else:
            detail = f"IP не изменился: {new_ip} · {how}"
            self._log("ok", f"Сброс IP на роутере ({how}). IP остался прежним: {new_ip}.")
            msg = f"Роутер переподключён. IP остался прежним: {new_ip}"
        status_done = "Готово: роутер перезагружен" if used_reboot else "Готово: интернет переподключён"
        self._emit_state(
            public_ip=new_ip, geo=None, geo_loading=True, pc_connected=False, exit_ip=None,
            auto_transport=False, server_label="", server_addr="",
            status=status_done, status_kind="ok", detail=detail,
        )
        self._schedule_geo(new_ip)
        self._notify("Роутер перезагружен" if used_reboot else "Интернет переподключён", msg)
        self._sound("on")

    def _probe_session(self, scope: str) -> dict:
        """Состояние проверок серверов за текущий запуск для маршрута scope.

        scope: "direct" — проверка с IP провайдера, "router" — через VPN роутера.
        Хранится только в памяти процесса: после перезапуска серверы проверяются заново.
        """
        return self._probe_sessions.setdefault(scope, {"tested": set(), "working": []})

    def _session_cached_result(self, session: dict, forbidden: set[str]):
        """Ранее найденный в этом запуске рабочий сервер (без повторной проверки)."""
        for item in list(session.get("working") or []):
            try:
                ob, meta, ip = item
            except Exception:
                continue
            if ip and ip not in forbidden:
                return ob, meta, ip
        return None

    # ---- смена IP ----
    def _change_ip_worker(self, reason: str) -> None:
        snap = self._snapshot()
        was_connected = bool(snap.get("pc_connected"))
        prev_node = self.current_node if was_connected else None
        old_exit = (snap.get("exit_ip") or (prev_node[2] if prev_node else None)) if was_connected else None
        baseline_ip: str | None = None
        from_ip: str | None = old_exit
        transport_router = False
        router_on: bool | None = snap.get("router_on")
        forbidden: set[str] = set()
        tested_keys: set[str] = set()
        session: dict | None = None
        probed_before: set[str] = set()
        success = False
        try:
            self._health_fail = 0
            self._sound("start")
            self._log("info", f"Смена IP ({reason})…")

            # 1. Останавливаем текущий туннель, чтобы проверять серверы с обычного IP.
            if was_connected or self.core.is_running():
                self._emit_state(status="Отключаю текущий сервер…", status_kind="work", detail="")
                self._log("info", "Останавливаю текущее подключение VPN компьютера…")
                self.core.stop()
                self.current_node = None
                self.current_exit_ip = None
                self._emit_state(pc_connected=False, auto_transport=False, exit_ip=None,
                                 server_label="", server_addr="")
                time.sleep(0.6)
            else:
                self.current_node = None
                self.current_exit_ip = None

            # 2. Текущий публичный IP и состояние роутера — параллельно.
            self._emit_state(status="Проверяю текущий IP…", status_kind="work", detail="")
            res: dict = {}

            def get_router():
                try:
                    res["router"] = router_status(self.cfg)
                    res["rerr"] = None
                except Exception as exc:
                    res["router"] = None
                    res["rerr"] = exc

            def get_ip():
                res["ip"] = get_public_ip(timeout=4.0)

            t1 = threading.Thread(target=get_router, daemon=True)
            t2 = threading.Thread(target=get_ip, daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=12.0)
            t2.join(timeout=12.0)

            baseline_ip = res.get("ip") or get_public_ip(5.0)
            if baseline_ip:
                self.no_tunnel_ips.add(baseline_ip)
            if old_exit:
                self.no_tunnel_ips.add(old_exit)

            if res.get("router") is not None:
                router_on = bool(res["router"]["on"])
                self._emit_state(router_on=router_on)
                if self.router_auto_on and not router_on:
                    self.router_auto_on = False
                    self._save_runtime(router_auto_on=False)
                self._emit_state(router_auto_on=bool(self.router_auto_on and router_on))
            else:
                self._log("warn", f"Роутер не ответил: {_short(res.get('rerr'), 90)}. "
                                  "Пробую подключиться напрямую.")
                if router_on is None:
                    router_on = False
            # Без роутера (router_driver = "none") «Двойной VPN» невозможен —
            # работаем как «Напрямую» (только VPN компьютера).
            router_off_mode = not common.router_enabled(self.cfg)
            mode = "direct" if router_off_mode else self.change_mode
            self._emit_state(change_mode=mode)
            transport_router = bool(router_on) if not router_off_mode else False
            if router_off_mode:
                router_on = False
            from_ip = old_exit or baseline_ip
            if baseline_ip:
                self._emit_state(public_ip=baseline_ip, exit_ip=None, geo=None, geo_loading=True)
                self._schedule_geo(baseline_ip)

            # Режим «Переподключить интернет»: просто перезагружает интернет на
            # роутере (WAN down → up). VPN компьютера не поднимается, новый IP
            # не требуется — тот же адрес после переподключения не ошибка.
            if mode == "router":
                was_connected = False
                prev_node = None
                self._change_ip_router(baseline_ip, bool(transport_router))
                success = True
                return

            if not baseline_ip:
                raise BackendError("не удалось определить текущий публичный IP. Проверьте подключение к интернету")

            # Режим «Напрямую»: VPN роутера не используем. Если он сейчас включён —
            # выключаем его и работаем от обычного IP провайдера.
            if mode == "direct" and transport_router:
                self._emit_state(status="Выключаю VPN роутера…", status_kind="work",
                                 detail="Выбран способ «Напрямую» — смена IP без VPN роутера.")
                self._log("info", "Способ «Напрямую»: выключаю VPN роутера…")
                ok_off, _st_off, err_off = apply_router_power(self.cfg, False)
                if not ok_off:
                    raise BackendError(
                        f"не удалось выключить VPN роутера ({err_off or 'роутер не ответил'}). "
                        "Выключите его переключателем или выберите способ «Двойной VPN»."
                    )
                self.router_auto_on = False
                self._save_runtime(router_auto_on=False)
                self._emit_state(router_on=False, router_auto_on=False)
                transport_router = False
                router_on = False
                self._emit_state(status="Проверяю текущий IP…", status_kind="work", detail="")
                new_base = self._wait_ip_change(baseline_ip, 24.0)
                if new_base:
                    baseline_ip = new_base
                    from_ip = new_base
                    self.no_tunnel_ips.add(new_base)
                    self._emit_state(public_ip=new_base, geo=None, geo_loading=True)
                    self._schedule_geo(new_base)
                    self._log("info", f"VPN роутера выключен. Текущий IP: {baseline_ip}.")
                else:
                    self._log("warn", "IP после выключения VPN роутера не изменился за 24 с — продолжаю.")

            # 3. Подписка (из свежего кэша или скачиваем/обновляем).
            if not self.subs.is_loaded_fresh():
                self._emit_state(status="Обновляю подписку…", status_kind="work",
                                 detail="Скачиваю свежий список бесплатных серверов…")
            try:
                nodes, sub_info = self.subs.get_candidates()
            except Exception as exc:
                raise BackendError(f"не удалось загрузить подписку ({_short(exc, 160)})")
            self._emit_state(sub_info=sub_info)
            if not nodes:
                raise BackendError("в подписке не оказалось поддерживаемых серверов")
            self._log("info", f"{sub_info}. Ищу рабочий сервер…")

            # 4. Кандидаты и параллельная проверка.
            forbidden = set(self.no_tunnel_ips) | set(self._session_exit_ips)
            forbidden.add(baseline_ip)
            if old_exit:
                forbidden.add(old_exit)
            if self.stop_event.is_set():
                raise BackendError("операция отменена")

            def check_summary(tk: set, kk: set, before: set) -> tuple[str, bool]:
                """Текст «проверено X из Y» и признак «новых проверок не было»."""
                checked_n = len(tk & kk) if kk else len(tk)
                total_n = len(kk) if kk else checked_n
                new_n = len((tk - before) & kk) if kk else len(tk - before)
                reused_n = max(0, checked_n - new_n)
                text = f"проверено {checked_n} из {total_n}" if total_n else "проверено 0"
                if reused_n:
                    text += f", повторно не проверялись: {reused_n}"
                return text, bool(kk) and new_n == 0

            ordered = self._ordered_candidates(nodes, forbidden)
            # Все уникальные кандидаты, которые вообще рассматривались (бесплатные +
            # резервные) — чтобы честно писать «проверено X из Y».
            known_keys: set[str] = set()

            def remember(items) -> None:
                for ob, meta in items:
                    known_keys.add(meta.get("key") or subcore.node_key(ob))

            remember(ordered)
            prev_key = ""
            if prev_node:
                prev_key = prev_node[1].get("key") or subcore.node_key(prev_node[0])
            workers = int(self.cfg.get("probe_workers", 14))
            ptimeout = float(self.cfg.get("probe_timeout_sec", 4.0))
            base_port = random.randint(24500, 29000)
            workdir = os.path.join(self.workdir, "probe")
            os.makedirs(workdir, exist_ok=True)

            def progress(tested, total, meta, ip, found):
                # Запоздавшие события отменённых воркеров не должны затирать
                # статус «Подключаюсь…» и другие следующие шаги.
                cur_status = str(self._snapshot().get("status") or "")
                if not cur_status.startswith(("Проверяю", "Подбираю")):
                    return
                self._emit_state(detail=(
                    f"Проверено: {tested} · рабочих: {found} · "
                    f"{meta.get('proto', '?')} {meta.get('server')}:{meta.get('port')}"
                ))
                if ip:
                    self.emit("log", level="info",
                              text=f"Отвечает: {meta.get('proto', '?')} {meta.get('server')}:{meta.get('port')} → {ip} "
                                   f"(проверено {tested})")

            def accept(ip, meta):
                return ip not in forbidden

            def probe(max_tests: int | None, status_text: str, detail_text: str,
                      probe_workers: int | None = None):
                if self.stop_event.is_set():
                    return None
                self._emit_state(status=status_text, status_kind="work", detail=detail_text)
                return subcore.find_working(
                    self.singbox_exe, ordered, workdir,
                    workers=probe_workers or workers, timeout=ptimeout,
                    base_port=base_port, accept=accept, progress=progress, max_tests=max_tests,
                    stop_event=self.stop_event, exclude_keys=tested_keys, tested_sink=tested_keys,
                )

            reserve_attempted = False
            active_reserve = False

            def try_reserve() -> bool:
                """Готовит резервную (личную платную) подписку. True — если в ней есть кандидаты."""
                nonlocal reserve_attempted, active_reserve
                if reserve_attempted or self.stop_event.is_set():
                    return False
                reserve_attempted = True
                if not self.subs.reserve_urls:
                    return False
                self._emit_state(status="Проверяю резервную подписку…", status_kind="work",
                                 detail="Бесплатные серверы не сработали — пробую личную подписку…")
                self._log("warn", "Бесплатные серверы не сработали — пробую резервную (личную) подписку…")
                try:
                    rnodes, rinfo = self.subs.get_reserve_candidates()
                except Exception as exc:
                    self._log("warn", f"Резервная подписка недоступна: {_short(exc, 220)}")
                    return False
                if not rnodes:
                    self._log("warn", "В резервной подписке нет поддерживаемых серверов.")
                    return False
                self._emit_state(sub_info=rinfo)
                fresh = self._ordered_candidates(rnodes, forbidden)
                ordered.clear()
                ordered.extend(fresh)
                remember(fresh)
                active_reserve = True
                # Резервная подписка небольшая — проверяем ВСЕ её серверы, без лимита.
                self._log("info", f"{rinfo}. Проверяю все резервные серверы: {len(fresh)}.")
                return True

            def reserve_probe():
                if not try_reserve():
                    return None
                r = probe(None, "Проверяю резервную подписку…",
                          "Бесплатные серверы не сработали — проверяю личную подписку…")
                if self.stop_event.is_set():
                    raise BackendError("операция отменена")
                return r

            def connect_result(result):
                """Подключает найденный сервер и проверяет IP через TUN; при неудаче — следующий."""
                nonlocal success
                connect_attempts = 0
                while result is not None:
                    ob, meta, probe_ip = result
                    label = meta.get("label") or f"{meta.get('server')}:{meta.get('port')}"
                    self._emit_state(
                        status="Подключаюсь…", status_kind="work",
                        detail=f"{label} · {meta.get('server')}:{meta.get('port')} · выход {probe_ip}",
                    )
                    self._log("info", f"Найден рабочий сервер: {label} ({meta.get('proto', '?')} "
                                      f"{meta.get('server')}:{meta.get('port')}) → {probe_ip}. "
                                      "Подключаю VPN компьютера…")
                    ok, exit_ip, tail, err = self.core.start_and_verify(ob, forbidden_ips=forbidden, timeout=10.0)
                    if self.stop_event.is_set():
                        # Приложение закрывается — не оставляем поднятый туннель.
                        self.core.stop()
                        return success
                    if ok and exit_ip:
                        self.current_node = (ob, meta, exit_ip)
                        self.current_exit_ip = exit_ip
                        self.wcache.add(ob, meta, exit_ip)
                        self._session_exit_ips.add(exit_ip)
                        if session is not None:
                            # Запоминаем рабочий сервер за запуск: следующее нажатие
                            # «Сменить IP» сможет подключиться к нему без повторной проверки
                            # (если его IP выхода ещё не использован в этом запуске).
                            this_key = meta.get("key") or subcore.node_key(ob)
                            kept = [it for it in session["working"]
                                    if (it[1].get("key") or subcore.node_key(it[0])) != this_key]
                            kept.insert(0, (ob, meta, exit_ip))
                            session["working"][:] = kept[:12]
                        self._emit_state(
                            pc_connected=True, exit_ip=exit_ip, public_ip=exit_ip,
                            geo=None, geo_loading=True, auto_transport=bool(transport_router),
                            router_auto_on=bool(self.router_auto_on and router_on),
                            server_label=label,
                            server_addr=f"{meta.get('proto', '?')} {meta.get('server')}:{meta.get('port')}",
                        )
                        self._schedule_geo(exit_ip)
                        how = "через VPN роутера" if transport_router else "напрямую"
                        self._log("ok", f"VPN компьютера подключён ({how}): {from_ip} → {exit_ip}.")
                        if transport_router and self.router_auto_on:
                            self._log("info", "VPN роутера включён автоматически для двойного VPN. "
                                              "Кнопка «Вернуть основной IP» выключит и его.")
                        # Старые соединения (OpenCode в командной строке, браузер и т. п.)
                        # могли остаться на прежнем пути со старым IP — принудительно
                        # закрываем их, чтобы программы переподключились уже через туннель.
                        # Соединения самого sing-box и этого приложения не трогаем.
                        try:
                            sb_pid = getattr(self.core, "pid", lambda: None)()
                            closed, failed_reset = reset_external_tcp_connections(
                                exclude_pids={sb_pid} if sb_pid else set(),
                                exclude_ips={str(meta.get("server") or "")},
                            )
                            if closed:
                                self._log("info", f"Старые соединения сброшены ({closed}): OpenCode, браузер "
                                                  "и другие программы переподключатся уже через новый IP.")
                            elif failed_reset:
                                log.info("Старые соединения не сброшены (%s) — видимо, нет прав администратора",
                                         failed_reset)
                        except Exception:
                            log.debug("Сброс старых соединений не удался", exc_info=True)
                        success = True
                        self._emit_state(status="Готово: IP изменён", status_kind="ok",
                                         detail=f"{from_ip} → {exit_ip} · {label}")
                        self._notify("IP изменён", f"{from_ip} → {exit_ip}\n{label}")
                        self._sound("on")
                        break

                    self._log("warn", f"Сервер {meta.get('server')}:{meta.get('port')} ответил на проверке, "
                                      f"но туннель не поднялся: {err or 'неизвестная ошибка'}")
                    if tail:
                        log.info("sing-box: %s", tail[-900:])
                    self.core.stop()
                    connect_attempts += 1
                    if connect_attempts >= 3 or self.stop_event.is_set():
                        break
                    forbidden.add(probe_ip)
                    self._emit_state(status="Подбираю другой сервер…", status_kind="work",
                                     detail="Предыдущий сервер не поднял туннель. Проверяю следующий…")
                    result = probe(None if active_reserve else 36, "Подбираю другой сервер…",
                                   "Предыдущий сервер не поднял туннель. Проверяю следующий…")
                return success

            result = None
            if mode == "direct":
                # Режим «Напрямую»: VPN роутера не включаем ни при каких условиях.
                # Сначала проверяем курируемые списки igareck (белые списки РФ, SNI,
                # CIDR) — они как раз рассчитаны на прямое подключение через
                # российских провайдеров, затем остальную подписку. Проверяем
                # заметно больше серверов, чем раньше (раньше было всего 14).
                session = self._probe_session("direct")
                tested_keys = session["tested"]
                if prev_key:
                    tested_keys.add(prev_key)
                probed_before = set(tested_keys)
                result = self._session_cached_result(session, forbidden)
                if result is not None:
                    self._log("info", f"В этом запуске уже найден рабочий сервер "
                                      f"{result[1].get('server')}:{result[1].get('port')} → {result[2]} — "
                                      "подключаюсь без повторной проверки.")
                skip_direct = (time.time() - self.direct_blocked_at) < 300
                if not skip_direct:
                    ordered[:] = self._ordered_candidates(nodes, forbidden, prefer_extra=True)
                    if result is None:
                        direct_workers = min(20, workers + 4)
                        result = probe(220, "Проверяю серверы напрямую…",
                                       "Параллельная проверка бесплатных серверов (белые списки, VLESS/Reality)…",
                                       probe_workers=direct_workers)
                        if self.stop_event.is_set():
                            raise BackendError("операция отменена")
                    if result is None:
                        self.direct_blocked_at = time.time()
                        self._save_runtime(direct_blocked_at=self.direct_blocked_at)
                        self._log("warn", "Прямая проверка не нашла рабочих серверов "
                                          f"(проверено {len(tested_keys & known_keys)} из {len(known_keys)}, "
                                          f"новых проверок: {len((tested_keys - probed_before) & known_keys)}).")
                if result is None:
                    result = reserve_probe()
                if result is None:
                    checked_txt, no_new = check_summary(tested_keys, known_keys, probed_before)
                    if no_new:
                        raise BackendError(
                            f"все серверы уже проверены в этом запуске ({checked_txt}) — "
                            "перезапустите программу, чтобы проверить их заново."
                        )
                    if router_off_mode:
                        raise BackendError(
                            f"серверы недоступны ({checked_txt}). "
                            "Бесплатные серверы часто меняются — попробуйте ещё раз через минуту. "
                            "Для «Двойного VPN» подключите роутер в настройках."
                        )
                    raise BackendError(
                        "напрямую серверы недоступны. Выберите способ «Двойной VPN» — программа сама "
                        f"включит VPN роутера и сменит IP ({checked_txt})."
                    )
                transport_router = False
            else:
                # Режим «Двойной VPN»: VPN компьютера идёт через VPN роутера.
                session = self._probe_session("router")
                tested_keys = session["tested"]
                if prev_key:
                    tested_keys.add(prev_key)
                probed_before = set(tested_keys)
                if not transport_router:
                    # VPN роутера выключен — включаем его сами (выбран способ «Двойной VPN»).
                    self._enable_router_transport(baseline_ip, forbidden)
                    transport_router = True
                    router_on = True
                    if self.stop_event.is_set():
                        raise BackendError("операция отменена")
                if result is None:
                    result = self._session_cached_result(session, forbidden)
                    if result is not None:
                        self._log("info", f"В этом запуске уже найден рабочий сервер "
                                          f"{result[1].get('server')}:{result[1].get('port')} → {result[2]} — "
                                          "подключаюсь без повторной проверки.")
                if result is None:
                    result = probe(70, "Проверяю серверы через VPN роутера…",
                                   "VPN роутера включён как транспорт. Идёт параллельная проверка…")
                    if self.stop_event.is_set():
                        raise BackendError("операция отменена")
                if result is None:
                    result = reserve_probe()

            # 5. Подключаем найденный сервер и проверяем IP через TUN.
            connect_result(result)
            # Если бесплатные серверы не подняли туннель — последний шанс: резервная (личная) подписка.
            if not success and not self.stop_event.is_set() and not reserve_attempted:
                connect_result(reserve_probe())

            if not success:
                checked_txt, no_new = check_summary(tested_keys, known_keys, probed_before)
                if no_new:
                    raise BackendError(
                        f"все серверы уже проверены в этом запуске ({checked_txt}) — "
                        "перезапустите программу, чтобы проверить их заново."
                    )
                if transport_router:
                    raise BackendError(
                        f"не удалось найти рабочий сервер ({checked_txt}). "
                        "Бесплатные серверы часто меняются — попробуйте ещё раз через минуту."
                    )
                raise BackendError(
                    f"не удалось найти рабочий сервер ({checked_txt}). "
                    "Попробуйте ещё раз через минуту."
                )

        except Exception as exc:
            if self.stop_event.is_set():
                return
            err_text = _short(exc, 240)
            log.exception("Смена IP не удалась: %s", exc)
            if not isinstance(exc, BackendError):
                err_text = f"внутренняя ошибка: {type(exc).__name__}: {err_text}"
            # Пытаемся вернуть прежний сервер, если меняли IP из уже подключённого состояния.
            restored = False
            if was_connected and prev_node is not None:
                try:
                    self._emit_state(status="Пробую вернуть прежний сервер…", status_kind="warn",
                                     detail="Новый рабочий сервер не найден.")
                    self.core.stop()
                    ob0, meta0, _ip0 = prev_node
                    ok_r, ip_r, _tail_r, _err_r = self.core.start_and_verify(
                        ob0, forbidden_ips=set(self.no_tunnel_ips), timeout=9.0)
                    if ok_r and ip_r:
                        restored = True
                        self.current_node = (ob0, meta0, ip_r)
                        self.current_exit_ip = ip_r
                        tr_now = bool(router_on) if router_on is not None else bool(self._snapshot().get("router_on"))
                        self._emit_state(
                            pc_connected=True, exit_ip=ip_r, public_ip=ip_r, geo=None, geo_loading=True,
                            auto_transport=tr_now, router_auto_on=bool(self.router_auto_on and tr_now),
                            server_label=str(meta0.get("label") or ""),
                            server_addr=f"{meta0.get('proto', '?')} {meta0.get('server')}:{meta0.get('port')}",
                        )
                        self._schedule_geo(ip_r)
                        self._log("warn", f"Оставлен прежний сервер: IP {ip_r}.")
                        self._emit_state(status="Не удалось сменить сервер", status_kind="warn",
                                         detail=f"Оставлен прежний сервер · IP {ip_r}")
                        self._notify("IP не изменился", f"Не удалось найти новый сервер.\nОставлен прежний: {ip_r}")
                        self._sound("error")
                except Exception:
                    log.exception("Не удалось вернуть прежний сервер")
                    restored = False

            if not restored:
                try:
                    self.core.stop()
                except Exception:
                    pass
                self.current_node = None
                self.current_exit_ip = None
                # Если VPN роутера поднимали автоматически как транспорт — возвращаем ВЫКЛ.
                if self.router_auto_on:
                    self._emit_state(status="Возвращаю VPN роутера в исходное состояние…",
                                     status_kind="warn", detail="VPN роутера выключается…")
                    self._log("info", "Выключаю VPN роутера, включённый автоматически как транспорт…")
                    ok_off, _st_off, err_off = apply_router_power(self.cfg, False)
                    if ok_off:
                        self.router_auto_on = False
                        self._save_runtime(router_auto_on=False)
                        self._emit_state(router_on=False, router_auto_on=False)
                        self._log("info", "VPN роутера выключен.")
                    else:
                        self._log("warn", f"Не удалось выключить VPN роутера: {err_off or 'нет ответа'}")
                # Уточняем фактический публичный IP (IP роутера уже выключен).
                # После выключения Wireguard0 сеть роутера перестраивается 2–6 секунд.
                new_ip = None
                ip_deadline = time.monotonic() + 16.0
                while time.monotonic() < ip_deadline and not self.stop_event.is_set():
                    try:
                        new_ip = get_public_ip(4.0)
                    except Exception:
                        new_ip = None
                    if new_ip:
                        break
                    time.sleep(0.8)
                updates: dict = {"pc_connected": False, "auto_transport": False, "exit_ip": None,
                                 "server_label": "", "server_addr": "",
                                 "status": "Не удалось сменить IP", "status_kind": "error",
                                 "detail": err_text}
                if new_ip:
                    self.no_tunnel_ips.add(new_ip)
                    updates["public_ip"] = new_ip
                    updates["geo"] = None
                    updates["geo_loading"] = True
                with self._runtime_lock:
                    cur_router = self.state.get("router_on")
                updates["router_auto_on"] = bool(self.router_auto_on and cur_router)
                self._emit_state(**updates)
                if new_ip:
                    self._schedule_geo(new_ip)
                self._log("err", f"Сменить IP не удалось: {err_text}")
                self._notify("Не удалось сменить IP", err_text)
                self._sound("error")
        finally:
            self._finish()

    # ---- «Вернуть основной IP»: выключить VPN ПК и VPN роутера, вернуться к провайдеру ----
    def _disconnect_worker(self, reason: str) -> None:
        try:
            snap = self._snapshot()
            was_pc = bool(snap.get("pc_connected")) or self.core.is_running()
            ron_state = snap.get("router_on")
            router_iface = self.cfg.get("router_interface", "Wireguard0")
            self._log("info", f"Возврат основного IP ({reason})…")
            changed_any = False
            if was_pc or ron_state is True or self.router_auto_on:
                self._emit_state(status="Возвращаю основной IP…", status_kind="work",
                                 detail="Отключаю VPN компьютера и VPN роутера…")
            if was_pc:
                self._sound("start")
                self.core.stop()
                self.current_node = None
                self.current_exit_ip = None
                # Сразу убираем старый выходной IP из состояния: после остановки
                # туннеля текущим станет обычный IP (или IP роутера, если он включён).
                self._emit_state(pc_connected=False, auto_transport=False, exit_ip=None,
                                 public_ip=None, geo=None, geo_loading=True,
                                 server_label="", server_addr="",
                                 router_auto_on=bool(self.router_auto_on))
                time.sleep(0.7)
                self._log("info", "Туннель VPN компьютера остановлен.")
                changed_any = True

            # VPN роутера тоже выключаем — неважно, был он включён вручную или
            # автоматически. «Вернуть основной IP» всегда возвращает обычный IP.
            ron = ron_state
            if ron is None or (self.router_auto_on and ron is not True):
                try:
                    from_st = router_status(self.cfg)
                    ron = bool(from_st["on"])
                    self._emit_state(router_on=ron)
                except Exception:
                    ron = ron_state
            router_just_off = False
            if ron is True or self.router_auto_on:
                if not was_pc:
                    self._sound("start")
                self._emit_state(status="Выключаю VPN роутера…", status_kind="work",
                                 detail="Возвращаю обычный IP (интернет напрямую через роутер).")
                self._log("info", f"Выключаю VPN роутера (интерфейс {router_iface})…")
                ok, _st, err = apply_router_power(self.cfg, False)
                if ok:
                    self.router_auto_on = False
                    self._save_runtime(router_auto_on=False)
                    self._emit_state(router_on=False, router_auto_on=False)
                    self._log("ok", "VPN роутера выключен.")
                    router_just_off = True
                    changed_any = True
                else:
                    self._log("warn", f"Не удалось выключить VPN роутера: {err or 'нет ответа'}")
                    try:
                        cur = bool(router_status(self.cfg)["on"])
                    except Exception:
                        cur = ron
                    if cur is False:
                        self.router_auto_on = False
                        self._save_runtime(router_auto_on=False)
                    self._emit_state(router_on=cur, router_auto_on=bool(self.router_auto_on and cur))

            # Даём сети устояться (особенно после выключения VPN роутера)
            # и терпеливо определяем новый публичный IP.
            if router_just_off:
                time.sleep(1.2)
            ip = None
            ip_deadline = time.monotonic() + 18.0
            while time.monotonic() < ip_deadline and not self.stop_event.is_set():
                try:
                    ip = get_public_ip(4.0)
                except Exception:
                    ip = None
                if ip:
                    break
                time.sleep(0.8)
            if ip:
                self.no_tunnel_ips.add(ip)
                self._emit_state(public_ip=ip, geo=None, geo_loading=True)
                self._schedule_geo(ip)
            elif was_pc or router_just_off:
                self._emit_state(public_ip=None, geo=None, geo_loading=False)
            with self._runtime_lock:
                ron = self.state.get("router_on")
            self.router_auto_on = bool(self.router_auto_on and ron)
            self._emit_state(router_auto_on=self.router_auto_on)
            if changed_any:
                # Старые соединения (OpenCode, браузер и т. п.) могли остаться на
                # прежнем пути — закрываем их, чтобы они переподключились уже с
                # основным (провайдерским) IP.
                try:
                    closed, failed_reset = reset_external_tcp_connections()
                    if closed:
                        self._log("info", f"Старые соединения сброшены ({closed}): программы "
                                          "переподключатся уже с основным IP.")
                    elif failed_reset:
                        log.info("Старые соединения не сброшены (%s) — нет прав администратора",
                                 failed_reset)
                except Exception:
                    log.debug("Сброс старых соединений после отключения VPN не удался", exc_info=True)
                self._emit_state(status="Основной IP возвращён", status_kind="idle",
                                 detail=f"Текущий IP: {ip or 'не удалось определить'}")
                self._log("ok", f"Основной IP возвращён. Текущий IP: {ip or 'не удалось определить'}.")
                self._notify("Основной IP возвращён", f"Текущий IP: {ip or 'не удалось определить'}")
                self._sound("off")
            else:
                self._emit_state(status="VPN уже выключен", status_kind="idle",
                                 detail=f"Текущий IP: {ip or 'не удалось определить'}")
                self._log("info", f"VPN уже выключен. Текущий IP: {ip or 'не удалось определить'}.")
        except Exception as exc:
            log.exception("Ошибка отключения VPN компьютера")
            err_text = _short(exc)
            self._emit_state(status="Не удалось отключить VPN", status_kind="error", detail=err_text)
            self._log("err", f"Ошибка отключения: {err_text}")
            self._notify("Ошибка", err_text)
            self._sound("error")
        finally:
            self._finish()

    # ---- смена настроек без перезапуска ----
    def update_config(self, cfg: dict) -> None:
        """Применяет новые настройки (из окна «Настройки») к работающему приложению."""
        self.cfg.clear()
        self.cfg.update(cfg)
        try:
            subs = self.subs
            subs.mirrors = list(self.cfg.get("subscription_mirrors") or [])
            subs.extra_urls = subs._clean_urls(self.cfg.get("extra_subscription_urls"))
            subs.reserve_urls = subs._clean_urls(self.cfg.get("reserve_subscription_urls"))
            try:
                subs.max_age = float(self.cfg.get("subscription_max_age_minutes", 15) or 15) * 60.0
            except Exception:
                pass
        except Exception:
            log.debug("Не удалось обновить параметры подписки", exc_info=True)
        self._emit_state(router_name=self.cfg.get("router_interface", "Wireguard0"))

    # ---- VPN роутера (независимое переключение) ----
    def _toggle_router_worker(self) -> None:
        try:
            if not common.router_enabled(self.cfg):
                raise BackendError("роутер не используется (режим «Только ПК») — включите роутер в настройках")
            snap = self._snapshot()
            iface = self.cfg.get("router_interface", "Wireguard0")
            was_pc = bool(snap.get("pc_connected"))
            prev_ip = snap.get("public_ip")
            prev_exit = snap.get("exit_ip")
            cur = snap.get("router_on")
            if cur is None:
                try:
                    cur = bool(router_status(self.cfg)["on"])
                except Exception as exc:
                    raise BackendError(f"роутер недоступен ({_short(exc, 120)})")
                self._emit_state(router_on=cur)
            target = not bool(cur)
            self._sound("start")

            # Если выключаем роутер, а VPN компьютера работает через него — сначала останавливаем ПК-туннель.
            relies = bool(snap.get("auto_transport") or self.router_auto_on)
            stop_pc = (not target) and was_pc and relies
            if stop_pc:
                self._emit_state(status="Отключаю VPN компьютера…", status_kind="work", detail="")
                self._log("info", "VPN компьютера работает через VPN роутера — сначала останавливаю его…")
                self.core.stop()
                self.current_node = None
                self.current_exit_ip = None
                self._emit_state(pc_connected=False, auto_transport=False, exit_ip=None,
                                 public_ip=None, geo=None, geo_loading=True,
                                 server_label="", server_addr="")
                time.sleep(0.6)

            action_word = "Выключаю" if not target else "Включаю"
            self._emit_state(status=f"{action_word} VPN роутера…", status_kind="work",
                             detail=f"Интерфейс {iface}. Настройки роутера не меняются.")
            self._log("info", f"VPN роутера ({iface}): {action_word.lower()}…")
            if stop_pc or not was_pc:
                # Публичный IP сейчас изменится — не показываем старый как текущий.
                self._emit_state(public_ip=None, geo=None, geo_loading=True)
            ok, _st, err = apply_router_power(self.cfg, target)
            if not ok:
                raise BackendError(f"не удалось {'включить' if target else 'выключить'} VPN роутера "
                                   f"({err or 'роутер не ответил'})")
            self.router_auto_on = False
            self._save_runtime(router_auto_on=False)
            self._emit_state(router_on=target, router_auto_on=False)
            self._log("ok", f"VPN роутера {'включён' if target else 'выключен'}.")

            # Наблюдаем новый публичный IP, если туннель ПК сейчас не используется.
            new_ip = None
            pc_still = bool(self._snapshot().get("pc_connected"))
            if target:
                if not was_pc:
                    new_ip = self._wait_ip_change(prev_ip, 20.0)
            else:
                if stop_pc or not was_pc:
                    new_ip = self._wait_ip_change(prev_exit if stop_pc else prev_ip, 12.0)
            if new_ip:
                self.no_tunnel_ips.add(new_ip)
            updates: dict = {}
            if not pc_still and new_ip:
                updates.update(public_ip=new_ip, geo=None, geo_loading=True)
                self._schedule_geo(new_ip)
            elif not pc_still:
                updates.update(public_ip=None, geo=None, geo_loading=False)
            cur_ip_txt = new_ip or (self._snapshot().get("public_ip") or "не удалось определить")
            if target:
                status = "VPN роутера включён"
                detail = f"Текущий IP: {cur_ip_txt}"
                if pc_still:
                    detail += " · VPN компьютера остаётся включённым, проверяю соединение"
            else:
                status = "VPN роутера выключен"
                detail = f"Текущий IP: {cur_ip_txt}"
                if pc_still:
                    detail += " · VPN компьютера остаётся включённым, проверяю соединение"
            updates.update(status=status, status_kind="ok" if target else "idle", detail=detail)
            self._emit_state(**updates)
            self._notify(status, f"Текущий IP: {cur_ip_txt}")
            self._sound("on" if target else "off")
            # Если ПК-туннель оставался включён, через пару секунд проверим, что он жив.
            if pc_still:
                self._health_check_async(2.5)
        except Exception as exc:
            log.exception("Ошибка переключения VPN роутера")
            err_text = _short(exc)
            if not isinstance(exc, BackendError):
                err_text = f"внутренняя ошибка: {type(exc).__name__}: {err_text}"
            # уточняем фактическое состояние роутера
            try:
                cur2 = bool(router_status(self.cfg)["on"])
                self._emit_state(router_on=cur2, router_auto_on=bool(self.router_auto_on and cur2))
            except Exception:
                pass
            self._emit_state(status="Не удалось переключить VPN роутера", status_kind="error",
                             detail=err_text)
            self._log("err", f"VPN роутера: {err_text}")
            self._notify("Ошибка VPN роутера", err_text)
            self._sound("error")
        finally:
            self._finish()

    # ---- мониторинг и автопереподключение ----
    def start_monitor(self) -> None:
        if self._monitor is not None and self._monitor.is_alive():
            return
        self._monitor = threading.Thread(target=self._monitor_loop, name="HealthMonitor", daemon=True)
        self._monitor.start()

    def _monitor_loop(self) -> None:
        while not self.stop_event.wait(12.0):
            if not self._snapshot().get("pc_connected"):
                self._health_fail = 0
                continue
            if not self.op_lock.acquire(blocking=False):
                continue
            trigger: str | None = None
            try:
                if self._snapshot().get("pc_connected"):
                    trigger = self._health_check_locked()
            except Exception:
                log.exception("Ошибка проверки здоровья туннеля")
            finally:
                try:
                    self.op_lock.release()
                except RuntimeError:
                    pass
            # Событие отправляем после освобождения блокировки, чтобы UI успел
            # запустить переподключение без гонки «операция уже выполняется».
            if trigger and not self.stop_event.is_set():
                self.emit("auto_reconnect", reason=trigger)

    def _health_check_async(self, delay: float = 2.0) -> None:
        def worker():
            if self.stop_event.wait(max(0.0, delay)):
                return
            if not self.op_lock.acquire(blocking=False):
                return
            trigger: str | None = None
            try:
                if self._snapshot().get("pc_connected"):
                    trigger = self._health_check_locked()
            except Exception:
                log.exception("Ошибка проверки здоровья туннеля")
            finally:
                try:
                    self.op_lock.release()
                except RuntimeError:
                    pass
            if trigger and not self.stop_event.is_set():
                self.emit("auto_reconnect", reason=trigger)
        threading.Thread(target=worker, name="HealthCheckNow", daemon=True).start()

    def _health_check_locked(self) -> str | None:
        ip = get_public_ip(timeout=3.5)
        trigger: str | None = None
        if ip is None:
            self._health_fail += 1
            self._log("warn", f"Проверка VPN компьютера не удалась ({self._health_fail}/2)…")
            if self._health_fail >= 2:
                trigger = "нет ответа при проверке публичного IP"
        elif ip in self.no_tunnel_ips:
            trigger = f"IP вернулся к {ip}"
            self._health_fail = 0
        elif ip != self.current_exit_ip:
            self._health_fail = 0
            self.current_exit_ip = ip
            if self.current_node is not None:
                self.current_node = (self.current_node[0], self.current_node[1], ip)
            self._log("info", f"Выходной IP сервера изменился: {ip} (балансировка у провайдера).")
            self._emit_state(exit_ip=ip, public_ip=ip, geo=None, geo_loading=True)
            self._schedule_geo(ip)
        else:
            self._health_fail = 0
        if trigger:
            self._health_fail = 0
            self._log("warn", f"Соединение VPN компьютера нарушено ({trigger}). Переподключаюсь…")
        return trigger

    # ---- завершение ----
    def shutdown(self) -> None:
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        try:
            subcore.kill_active_probes()
        except Exception:
            pass
        got = False
        try:
            got = self.op_lock.acquire(timeout=5.0)
        except Exception:
            got = False
        try:
            try:
                self.core.stop()
            except Exception:
                pass
            ron = self._snapshot().get("router_on")
            auto = self.router_auto_on or bool(self._runtime.get("router_auto_on"))
            if auto:
                # Уточняем состояние: выключаем роутер только если он включён.
                turn_off = bool(ron)
                if not turn_off:
                    try:
                        turn_off = bool(router_status(self.cfg)["on"])
                    except Exception:
                        turn_off = False
                if turn_off:
                    log.info("Выход: выключаю VPN роутера, включённый автоматически как транспорт…")
                    ok, _st, err = apply_router_power(self.cfg, False)
                    if ok:
                        self.router_auto_on = False
                        self._save_runtime(router_auto_on=False)
                        log.info("VPN роутера выключен.")
                    else:
                        log.warning("Не удалось выключить VPN роутера при выходе: %s", err)
        finally:
            if got:
                try:
                    self.op_lock.release()
                except RuntimeError:
                    pass
