# -*- coding: utf-8 -*-
"""Автосброс лимита бесплатной модели OpenCode (DeepSeek V4.1 Flash 1214 Free).

Идея: бесплатный лимит OpenCode считается по IP-адресу. Модуль следит за логом
OpenCode, ловит ошибку «Free usage limit reached», меняет исходящий IP (сначала
пытается переподключить интернет на роутере, затем переключает локальный прокси
на другой бесплатный узел/публичный прокси), перезапускает службу OpenCode с
новым прокси и повторно отправляет последний запрос пользователя в ту же сессию.

Важно:
  * пароли, ссылки подписок, UUID и тексты запросов НИКОГДА не пишутся в лог;
  * в лог попадают только время, идентификатор сессии, host:port и IP выхода;
  * прокси применяется только на время работы автопилота (пока лимит не сброшен
    и запрос не отправлен); отключить можно командой `--unset-proxy`.

Запуск вручную:
    python limit_autopilot.py --watch [--dry-run]
    python limit_autopilot.py --status
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

APP_NAME = "IPChanger"
LIMIT_MARKERS = ("free usage limit reached", "quotaexceeded")
SESSION_RE = re.compile(r"session(?:[._]?id)?=(ses_[A-Za-z0-9]+)", re.I)
SESSION_ANY_RE = re.compile(r"\b(ses_[A-Za-z0-9]{8,})\b")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) IPChanger-Autopilot"}

DEFAULT_CONFIG = {
    "enabled": True,
    # сколько секунд не реагировать на повторные строки лимита той же сессии
    "duplicate_cooldown_seconds": 15,
    # пауза перед повтором после неудачной попытки
    "retry_cooldown_seconds": 90,
    # если IP уже меняли меньше этого времени назад — сначала просто повторяем запрос
    "recent_reset_seconds": 120,
    "max_attempts": 4,
    "verify_seconds": 15,
    "poll_seconds": 1.0,
    # локальный mixed-прокси sing-box (без TUN и прав администратора)
    "proxy_port": 18080,
    "proxy_sources": ["public", "nodes"],
    "max_reset_tries": 8,
    "router_first": True,
    "router_timeout": 240,
    "service_restart_wait": 50,
    "nodes_file": "",
    "public_proxies_file": "",
    # «роутер» можно отключить, если на этом ПК он недоступен
    "dry_run": False,
}


# ---------------------------------------------------------------------------
# Пути
# ---------------------------------------------------------------------------
def _home() -> str:
    return os.path.expanduser("~")


def default_data_dir() -> str:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(_home(), "AppData", "Local")
        return os.path.join(base, APP_NAME)
    if sys.platform == "darwin":
        return os.path.join(_home(), "Library", "Application Support", APP_NAME)
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(_home(), ".local", "share")
    return os.path.join(base, APP_NAME)


def opencode_data_dir() -> str:
    if sys.platform == "win32":
        return os.path.join(_home(), ".local", "share", "opencode")
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(_home(), ".local", "share")
    return os.path.join(base, "opencode")


def opencode_state_dir() -> str:
    if sys.platform == "win32":
        return os.path.join(_home(), ".local", "state", "opencode")
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(_home(), ".local", "state")
    return os.path.join(base, "opencode")


def opencode_config_dir() -> str:
    if sys.platform == "win32":
        return os.path.join(_home(), ".config", "opencode")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(_home(), ".config")
    return os.path.join(base, "opencode")


def opencode_log_path() -> str:
    return os.path.join(opencode_data_dir(), "log", "opencode.log")


def opencode_db_path() -> str:
    return os.path.join(opencode_data_dir(), "opencode.db")


def service_state_paths() -> list[str]:
    return [
        os.path.join(opencode_state_dir(), "service.json"),
        os.path.join(opencode_data_dir(), "service.json"),
    ]


def service_config_path() -> str:
    return os.path.join(opencode_config_dir(), "service.json")


def autopilot_config_path(data_dir: str | None = None) -> str:
    return os.path.join(data_dir or default_data_dir(), "autopilot.json")


def opencode_exe() -> str | None:
    cand = os.environ.get("OPENCODE_BIN") or ""
    if cand and os.path.isfile(cand):
        return cand
    found = shutil.which("opencode")
    if found:
        return found
    candidates = []
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(_home(), "AppData", "Local")
        candidates += [os.path.join(base, "opencode", "opencode.exe"),
                       os.path.join(_home(), ".opencode", "bin", "opencode.exe")]
    candidates += [os.path.join(_home(), ".opencode", "bin", "opencode"),
                   os.path.join(_home(), ".local", "bin", "opencode")]
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


def load_autopilot_config(data_dir: str | None = None, cfg: dict | None = None) -> dict:
    dd = data_dir or default_data_dir()
    out = dict(DEFAULT_CONFIG)
    path = autopilot_config_path(dd)
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                for key, value in data.items():
                    if key in DEFAULT_CONFIG and value is not None:
                        out[key] = value
        except Exception:
            pass
    if cfg:
        for key, value in cfg.items():
            if key in DEFAULT_CONFIG and value is not None:
                out[key] = value
    if not out.get("nodes_file"):
        out["nodes_file"] = os.path.join(dd, "working.json")
    if not out.get("public_proxies_file"):
        out["public_proxies_file"] = os.path.join(dd, "autopilot_proxies.json")
    return out


# ---------------------------------------------------------------------------
# Журнал (без секретов)
# ---------------------------------------------------------------------------
class AutopilotLog:
    def __init__(self, path: str | None = None, echo: bool = True):
        self.path = path
        self.echo = echo
        self._lock = threading.Lock()
        if path:
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
            except Exception:
                pass

    def __call__(self, message: str) -> None:
        text = str(message).replace("\r", " ").replace("\n", " ").strip()
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + text
        with self._lock:
            if self.path:
                try:
                    with open(self.path, "a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                except Exception:
                    pass
            if self.echo:
                try:
                    print(line, flush=True)
                except Exception:
                    pass


def _short(exc: object, limit: int = 160) -> str:
    text = str(exc).replace("\r", " ").replace("\n", " ").strip()
    return text[:limit]


# ---------------------------------------------------------------------------
# Распознавание лимита в логе OpenCode
# ---------------------------------------------------------------------------
def is_limit_line(line: str) -> bool:
    low = (line or "").lower()
    return any(marker in low for marker in LIMIT_MARKERS)


def parse_session_id(line: str) -> str | None:
    m = SESSION_RE.search(line or "") or SESSION_ANY_RE.search(line or "")
    return m.group(1) if m else None


class LogTail:
    """Читает только новые завершённые строки файла (переживает усечение/ротацию)."""

    def __init__(self, path: str):
        self.path = path
        self.pos = 0

    def start_at_end(self) -> int:
        try:
            self.pos = os.path.getsize(self.path)
        except OSError:
            self.pos = 0
        return self.pos

    @property
    def offset(self) -> int:
        return self.pos

    def read_lines(self) -> list[str]:
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size < self.pos:
            self.pos = 0  # файл пересоздан
        if size == self.pos:
            return []
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.pos)
                data = fh.read()
        except OSError:
            return []
        cut = data.rfind(b"\n")
        if cut < 0:
            return []  # строка ещё не дописана
        self.pos += cut + 1
        return data[:cut].decode("utf-8", "replace").splitlines()


# ---------------------------------------------------------------------------
# Проверка IP / доступности
# ---------------------------------------------------------------------------
def _opener(proxy: str | None):
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_exit_ip(proxy: str | None = None, timeout: float = 8.0) -> str | None:
    """Возвращает публичный IP (через прокси или напрямую) либо None."""
    urls = ("https://api.ipify.org?format=json", "https://ifconfig.me/ip", "https://icanhazip.com/")
    for url in urls:
        try:
            req = urllib.request.Request(url, headers=UA)
            with _opener(proxy).open(req, timeout=timeout) as resp:
                body = resp.read(200).decode("utf-8", "replace").strip()
        except Exception:
            continue
        m = re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", body)
        if m:
            return m.group(0)
        if body and len(body) <= 45:
            return body.strip('"{} ')
    return None


def opencode_reachable(proxy: str | None, timeout: float = 10.0) -> bool:
    """True, если через этот маршрут отвечает https://opencode.ai/ (не 5xx)."""
    req = urllib.request.Request("https://opencode.ai/", headers=UA)
    try:
        with _opener(proxy).open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except Exception:
        return False


def _norm_proxy(value: str | None) -> str:
    return (value or "").strip().rstrip("/").lower()


# ---------------------------------------------------------------------------
# HTTP-клиент службы OpenCode
# ---------------------------------------------------------------------------
class OpenCodeClient:
    def __init__(self, base_url: str, password: str, timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        self.password = password
        self.timeout = timeout

    def _headers(self, json_body: bool = False) -> dict:
        token = base64.b64encode(("opencode:" + self.password).encode("utf-8")).decode("ascii")
        headers = {"Authorization": "Basic " + token, "Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def ping(self) -> int | None:
        """HTTP-код ответа службы (None — не отвечает)."""
        req = urllib.request.Request(self.base_url + "/api/session/active", headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read(100)
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except Exception:
            return None

    def is_up(self) -> bool:
        code = self.ping()
        return code is not None and code < 500

    def last_user_text(self, sid: str, db_path: str | None = None) -> str | None:
        """Последний текст пользователя из сессии: сначала SQLite, затем API."""
        text = _last_user_text_db(sid, db_path)
        if text:
            return text
        try:
            url = f"{self.base_url}/api/session/{urllib.parse.quote(sid)}/message?type=user&limit=5&order=desc"
            req = urllib.request.Request(url, headers=self._headers())
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            items = data.get("data") if isinstance(data, dict) else data
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("type") in (None, "user"):
                        t = item.get("text")
                        if isinstance(t, str) and t.strip():
                            return t
        except Exception:
            pass
        return None

    def send_prompt(self, sid: str, text: str) -> bool:
        url = f"{self.base_url}/api/session/{urllib.parse.quote(sid)}/prompt"
        body = json.dumps({"text": text, "resume": True}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=self._headers(json_body=True), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read(300)
                return 200 <= resp.status < 300
        except Exception:
            return False


def _last_user_text_db(sid: str, db_path: str | None = None) -> str | None:
    path = db_path or opencode_db_path()
    if not os.path.isfile(path):
        return None
    try:
        uri = "file:" + urllib.parse.quote(path.replace("\\", "/"), safe="/:") + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=3.0)
        try:
            row = con.execute(
                "select data from session_message where session_id=? and type='user' "
                "order by time_created desc, seq desc limit 1", (sid,)).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    if not row or not row[0]:
        return None
    raw = row[0]
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    text = data.get("text")
    if isinstance(text, str):
        return text if text.strip() else None
    if isinstance(text, list):
        parts = [p.get("text", "") for p in text if isinstance(p, dict)]
        joined = "\n".join(x for x in parts if isinstance(x, str) and x.strip())
        return joined or None
    return None


# ---------------------------------------------------------------------------
# Служба OpenCode: состояние, env, перезапуск
# ---------------------------------------------------------------------------
class OpenCodeService:
    def __init__(self, exe: str | None, log: AutopilotLog, state_paths: list[str] | None = None,
                 config_path: str | None = None, restart_wait: float = 50.0):
        self.exe = exe or opencode_exe()
        self.log = log
        self.state_paths = state_paths or service_state_paths()
        self.config_path = config_path or service_config_path()
        self.restart_wait = float(restart_wait)

    def state(self) -> dict | None:
        for path in self.state_paths:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict) and data.get("url") and data.get("password"):
                    return data
            except Exception:
                continue
        return None

    def client(self) -> OpenCodeClient | None:
        st = self.state()
        if not st:
            return None
        return OpenCodeClient(st["url"], st["password"])

    def env(self) -> dict:
        try:
            with open(self.config_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            env = data.get("env") if isinstance(data, dict) else None
            return dict(env) if isinstance(env, dict) else {}
        except Exception:
            return {}

    def _cli(self, args: list[str], timeout: float = 60.0) -> tuple[int, str]:
        if not self.exe:
            return 127, "opencode не найден"
        try:
            res = subprocess.run([self.exe] + args, capture_output=True, timeout=timeout,
                                 stdin=subprocess.DEVNULL)
            out = (res.stdout or b"").decode("utf-8", "replace") + (res.stderr or b"").decode("utf-8", "replace")
            return res.returncode, out
        except Exception as exc:
            return 1, _short(exc)

    def set_proxy(self, proxy_url: str | None) -> bool:
        """Прописывает (или убирает) HTTP_PROXY/HTTPS_PROXY в env службы. True — env изменился."""
        env = self.env()
        want = (proxy_url or "").strip().rstrip("/")
        cur = (env.get("HTTPS_PROXY") or env.get("HTTP_PROXY") or "").strip().rstrip("/")
        no_proxy = env.get("NO_PROXY") or ""
        changed = False
        if want:
            if _norm_proxy(cur) != _norm_proxy(want):
                for name in ("HTTP_PROXY", "HTTPS_PROXY"):
                    self._cli(["service", "set", "env", name, want], timeout=30)
                changed = True
            if "127.0.0.1" not in no_proxy or "localhost" not in no_proxy:
                self._cli(["service", "set", "env", "NO_PROXY", "127.0.0.1,localhost,::1"], timeout=30)
                changed = True
        else:
            for name in ("HTTP_PROXY", "HTTPS_PROXY"):
                if name in env:
                    self._cli(["service", "unset", "env", name], timeout=30)
                    changed = True
        return changed

    def restart(self) -> bool:
        rc, out = self._cli(["service", "restart"], timeout=90)
        if rc != 0:
            self.log(f"служба OpenCode: restart rc={rc} {_short(out)}")
        return rc == 0

    def wait_up(self, timeout: float | None = None) -> bool:
        end = time.time() + float(timeout if timeout is not None else self.restart_wait)
        while time.time() < end:
            client = self.client()
            if client is not None and client.is_up():
                return True
            time.sleep(0.7)
        return False

    def ensure_proxy(self, proxy_url: str | None) -> tuple[bool, OpenCodeClient | None, str]:
        """Применяет прокси к службе; при необходимости перезапускает её."""
        changed = self.set_proxy(proxy_url)
        client = self.client()
        up = bool(client is not None and client.is_up())
        if changed or not up:
            reason = "смена прокси" if changed else "служба не отвечает"
            self.log(f"перезапускаю службу OpenCode ({reason})")
            if not self.restart():
                return False, None, "не удалось перезапустить службу OpenCode"
            if not self.wait_up():
                return False, None, "служба OpenCode не поднялась после перезапуска"
            client = self.client()
        if client is None:
            return False, None, "нет данных службы OpenCode"
        return True, client, ""


# ---------------------------------------------------------------------------
# Локальный sing-box mixed-прокси (без TUN)
# ---------------------------------------------------------------------------
class SingBoxProxy:
    def __init__(self, port: int, workdir: str, singbox_exe: str | None, log: AutopilotLog):
        self.port = int(port)
        self.workdir = workdir
        self.exe = singbox_exe
        self.log = log
        self.proc: subprocess.Popen | None = None
        self.info_path = os.path.join(workdir, "proxy_info.json")
        self.config_path = os.path.join(workdir, "client.json")
        self.log_path = os.path.join(workdir, "sing-box.log")

    def _kill_pid(self, pid: int | None) -> None:
        if not pid or pid == os.getpid():
            return
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"], capture_output=True,
                               timeout=10, stdin=subprocess.DEVNULL)
            else:
                os.kill(pid, 15)
        except Exception:
            pass

    def stop(self) -> None:
        if self.proc is not None:
            try:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=3)
                    except Exception:
                        self.proc.kill()
            except Exception:
                pass
            self.proc = None
        try:
            with open(self.info_path, "r", encoding="utf-8") as fh:
                old = json.load(fh)
            self._kill_pid(int(old.get("pid") or 0))
        except Exception:
            pass
        try:
            os.remove(self.info_path)
        except OSError:
            pass

    def start(self, outbound: dict, subcore_module) -> tuple[bool, str]:
        if not self.exe or not os.path.isfile(self.exe):
            return False, "sing-box не найден"
        os.makedirs(self.workdir, exist_ok=True)
        self.stop()
        time.sleep(0.4)
        try:
            cfg = subcore_module.make_client_config(outbound, self.port)
            cfg["log"] = {"level": "warn"}
            with open(self.config_path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, ensure_ascii=False)
        except Exception as exc:
            return False, "конфиг прокси: " + _short(exc)
        log_fh = open(self.log_path, "w", encoding="utf-8", errors="replace")
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            self.proc = subprocess.Popen(
                [self.exe, "run", "-c", self.config_path], cwd=os.path.dirname(self.exe),
                stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT, creationflags=creation)
        except Exception as exc:
            log_fh.close()
            return False, "запуск sing-box: " + _short(exc)
        ok = False
        try:
            ok = bool(subcore_module._wait_port(self.port, self.proc, timeout=6.0))
        except Exception:
            ok = False
        if not ok or self.proc.poll() is not None:
            self.stop()
            return False, "прокси-порт не открылся"
        return True, ""


# ---------------------------------------------------------------------------
# Смена IP: роутер (если доступен) -> публичные прокси -> локальные узлы sing-box
# ---------------------------------------------------------------------------
@dataclass
class ResetResult:
    ok: bool
    proxy: str | None
    exit_ip: str | None
    label: str
    message: str = ""


class ResetManager:
    def __init__(self, cfg: dict, data_dir: str, log: AutopilotLog, singbox_exe: str | None = None,
                 subcore_module=None, router_reset_fn=None, service: OpenCodeService | None = None,
                 probe_fn=probe_exit_ip, reachable_fn=opencode_reachable):
        self.cfg = cfg
        self.data_dir = data_dir
        self.log = log
        self.service = service
        self.probe_fn = probe_fn
        self.reachable_fn = reachable_fn
        self.singbox_exe = singbox_exe or _default_singbox_exe()
        self.subcore = subcore_module
        if self.subcore is None and self.singbox_exe:
            try:
                import subcore as _subcore  # type: ignore
                self.subcore = _subcore
            except Exception:
                self.subcore = None
        workdir = os.path.join(data_dir, "autopilot_proxy")
        self.local_proxy = SingBoxProxy(int(cfg.get("proxy_port", 18080)), workdir, self.singbox_exe, log)
        self.router_reset_fn = router_reset_fn
        self.used_exits: set[str] = set()
        self.cursor = 0
        self.active_proxy: str | None = self._service_proxy()

    def _service_proxy(self) -> str | None:
        if self.service is None:
            return None
        env = self.service.env()
        val = (env.get("HTTPS_PROXY") or env.get("HTTP_PROXY") or "").strip()
        if not val or _norm_proxy(val) == _norm_proxy("http://127.0.0.1:%d" % int(self.cfg.get("proxy_port", 18080))):
            return val or None
        return val

    # ----- список кандидатов -----
    def _public_candidates(self) -> list[dict]:
        path = self.cfg.get("public_proxies_file") or ""
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return []
        items = data.get("found") or data.get("proxies") or (data if isinstance(data, list) else [])
        out, seen = [], set()
        for it in items or []:
            if isinstance(it, str):
                proxy, exit_ip = it.strip(), None
            elif isinstance(it, dict):
                proxy = str(it.get("proxy") or it.get("url") or "").strip()
                exit_ip = it.get("exit_ip")
            else:
                continue
            if not proxy:
                continue
            if "://" not in proxy:
                proxy = "http://" + proxy
            key = _norm_proxy(proxy)
            if key in seen:
                continue
            seen.add(key)
            out.append({"kind": "public", "proxy": proxy, "exit_ip": exit_ip})
        return out

    def _node_candidates(self) -> list[dict]:
        path = self.cfg.get("nodes_file") or ""
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return []
        items = data.get("nodes") or data.get("items") or (data if isinstance(data, list) else [])
        out = []
        for it in items or []:
            if not isinstance(it, dict):
                continue
            ob = it.get("outbound")
            if not isinstance(ob, dict):
                continue
            meta = it.get("meta") or {}
            host = meta.get("server") or ob.get("server") or "?"
            port = meta.get("port") or ob.get("server_port") or "?"
            out.append({"kind": "node", "outbound": ob, "exit_ip": it.get("exit_ip"),
                        "label": f"{host}:{port}"})
        return out

    def candidates(self) -> list[dict]:
        order = self.cfg.get("proxy_sources") or ["public", "nodes"]
        out: list[dict] = []
        for src in order:
            if src == "public":
                out.extend(self._public_candidates())
            elif src == "nodes":
                out.extend(self._node_candidates())
        return out

    # ----- роутер -----
    def _router_reset(self, before_ip: str | None) -> ResetResult | None:
        if not self.router_reset_fn:
            return None
        try:
            changed, message = self.router_reset_fn()
        except Exception as exc:
            return ResetResult(False, None, None, "роутер", "ошибка роутера: " + _short(exc))
        if changed:
            ip = self.probe_fn(None, timeout=8.0) or before_ip
            return ResetResult(True, None, ip, "роутер", message or "")
        return ResetResult(False, None, None, "роутер", message or "IP не изменился")

    # ----- основная точка входа -----
    def reset(self, before_ip: str | None) -> ResetResult:
        if self.cfg.get("router_first", True):
            rr = self._router_reset(before_ip)
            if rr is not None:
                if rr.ok and rr.exit_ip and rr.exit_ip != before_ip:
                    self.log(f"роутер: IP изменился {before_ip or '?'} -> {rr.exit_ip}")
                    return rr
                self.log(f"роутер: сброс не удался ({rr.message or 'IP не изменился'}), перехожу на прокси")
        if before_ip:
            self.used_exits.add(before_ip)
        cands = self.candidates()
        if not cands:
            return ResetResult(False, None, None, "", "нет доступных прокси-кандидатов")
        attempts = max(1, int(self.cfg.get("max_reset_tries", 8)))
        n = len(cands)
        idx = self.cursor % n
        tried = 0
        scanned = 0
        while tried < attempts and scanned < n:
            cand = cands[idx % n]
            idx += 1
            scanned += 1
            meta_ip = cand.get("exit_ip")
            if meta_ip and (meta_ip == before_ip or meta_ip in self.used_exits):
                continue
            tried += 1
            if cand["kind"] == "public":
                res = self._try_public(cand, before_ip)
            else:
                res = self._try_node(cand, before_ip)
            if res.ok:
                self.cursor = idx
                if res.exit_ip:
                    self.used_exits.add(res.exit_ip)
                return res
        return ResetResult(False, None, None, "", "не найден рабочий прокси (проверено %d)" % tried)

    def _try_public(self, cand: dict, before_ip: str | None) -> ResetResult:
        proxy = cand["proxy"]
        label = proxy.split("://", 1)[-1]
        self.log(f"проверяю публичный прокси {label}")
        ip = self.probe_fn(proxy, timeout=8.0)
        if not ip:
            self.log(f"прокси {label}: не отвечает")
            return ResetResult(False, None, None, label, "не отвечает")
        if ip == before_ip or ip in self.used_exits:
            self.log(f"прокси {label}: IP выхода {ip} совпадает или уже использован")
            return ResetResult(False, None, None, label, "IP не подходит")
        if not self.reachable_fn(proxy):
            self.log(f"прокси {label}: opencode.ai недоступен (выход {ip})")
            return ResetResult(False, None, None, label, "opencode.ai недоступен")
        self.log(f"прокси {label}: рабочий, IP выхода {ip}")
        return ResetResult(True, proxy, ip, f"прокси {label}")

    def _try_node(self, cand: dict, before_ip: str | None) -> ResetResult:
        label = cand.get("label") or "узел"
        if self.subcore is None:
            return ResetResult(False, None, None, label, "subcore недоступен")
        self.log(f"запускаю локальный прокси через узел {label}")
        ok, err = self.local_proxy.start(cand["outbound"], self.subcore)
        if not ok:
            self.log(f"узел {label}: {err}")
            return ResetResult(False, None, None, label, err)
        proxy = "http://127.0.0.1:%d" % self.local_proxy.port
        ip = self.probe_fn(proxy, timeout=10.0)
        if not ip:
            self.log(f"узел {label}: прокси не пропускает трафик")
            self.local_proxy.stop()
            return ResetResult(False, None, None, label, "нет трафика")
        if ip == before_ip or ip in self.used_exits:
            self.log(f"узел {label}: IP выхода {ip} совпадает или уже использован")
            self.local_proxy.stop()
            return ResetResult(False, None, None, label, "IP не подходит")
        if not self.reachable_fn(proxy):
            self.log(f"узел {label}: opencode.ai недоступен (выход {ip})")
            self.local_proxy.stop()
            return ResetResult(False, None, None, label, "opencode.ai недоступен")
        self.log(f"узел {label}: рабочий, IP выхода {ip}")
        return ResetResult(True, proxy, ip, f"узел {label}")

    def stop(self) -> None:
        try:
            self.local_proxy.stop()
        except Exception:
            pass


def _default_singbox_exe() -> str | None:
    here = os.path.dirname(os.path.abspath(__file__))
    names = ["sing-box.exe", "sing-box"] if os.name == "nt" else ["sing-box", "sing-box.exe"]
    candidates = []
    try:
        import common  # type: ignore
        for name in names:
            candidates.append(common.resource_path(os.path.join("bin", name)))
    except Exception:
        pass
    for name in names:
        candidates.append(os.path.join(here, "bin", name))
        candidates.append(os.path.join(getattr(sys, "_MEIPASS", here), "bin", name))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


# ---------------------------------------------------------------------------
# Оркестратор
# ---------------------------------------------------------------------------
class LimitAutopilot:
    def __init__(self, cfg: dict, log: AutopilotLog, service: OpenCodeService, resetter: ResetManager,
                 tail: LogTail, api: OpenCodeClient | None = None, clock=time.time, sleep=time.sleep,
                 exit_ip_fn=probe_exit_ip, db_path: str | None = None):
        self.cfg = cfg
        self.log = log
        self.service = service
        self.resetter = resetter
        self.tail = tail
        self.api = api
        self.clock = clock
        self.sleep = sleep
        self.exit_ip_fn = exit_ip_fn
        self.db_path = db_path
        self._handled_until: dict[str, float] = {}
        self._last_reset_at = 0.0
        self._reminded = False

    # ----- вспомогательное -----
    def _client(self) -> OpenCodeClient | None:
        if self.api is not None:
            return self.api
        return self.service.client()

    def _current_exit_ip(self) -> str | None:
        proxy = getattr(self.resetter, "active_proxy", None)
        try:
            return self.exit_ip_fn(proxy, timeout=6.0)
        except Exception:
            return None

    def _last_user_text(self, sid: str) -> str | None:
        client = self._client()
        if client is None:
            return None
        try:
            return client.last_user_text(sid, self.db_path)
        except TypeError:
            return client.last_user_text(sid)
        except Exception:
            return None

    def _drain(self) -> list[str]:
        try:
            return self.tail.read_lines()
        except Exception:
            return []

    # ----- обработка одной строки лога -----
    def handle_line(self, line: str) -> bool:
        if not is_limit_line(line):
            return False
        sid = parse_session_id(line)
        if not sid:
            self.log("лимит без идентификатора сессии — пропускаю")
            return False
        now = self.clock()
        until = self._handled_until.get(sid, 0.0)
        if now < until:
            self.log(f"сессия {sid}: повторное событие лимита, пропускаю (защита от дубля)")
            return False
        self.log(f"сессия {sid}: обнаружен лимит бесплатной модели")
        if self.cfg.get("dry_run"):
            self.log("сухой режим: реальные действия не выполняются")
            return False
        # пессимистичная блокировка на время обработки
        self._handled_until[sid] = now + float(self.cfg.get("retry_cooldown_seconds", 90))
        if not self._reminded:
            self._reminded = True
            self.log("напоминание: бесплатные серверы чужие — не входите в банки, почту и личные аккаунты; "
                     "только сброс лимита DeepSeek V4.1 Flash 1214 Free")
        ok = False
        try:
            ok = self._handle(sid)
        except Exception as exc:
            self.log(f"сессия {sid}: ошибка автопилота: {type(exc).__name__}: {_short(exc)}")
            ok = False
        cooldown = (float(self.cfg.get("duplicate_cooldown_seconds", 15)) if ok
                    else float(self.cfg.get("retry_cooldown_seconds", 90)))
        self._handled_until[sid] = self.clock() + cooldown
        self.log(f"сессия {sid}: " + ("лимит сброшен, запрос продолжен" if ok
                                      else f"сбросить лимит не удалось, следующая попытка по этой сессии через {int(cooldown)} с"))
        return ok

    def _handle(self, sid: str) -> bool:
        text = self._last_user_text(sid)
        if not text or not text.strip():
            self.log(f"сессия {sid}: не найден текст последнего запроса — пропускаю")
            return False
        self.log(f"сессия {sid}: последний запрос найден (символов: {len(text)})")
        prev_proxy = getattr(self.resetter, "active_proxy", None)
        before = self._current_exit_ip()
        # если IP меняли совсем недавно (например, лимит всплыл в другой сессии) —
        # сначала просто повторяем запрос по уже новому маршруту
        recent = float(self.cfg.get("recent_reset_seconds", 120))
        if self._last_reset_at and (self.clock() - self._last_reset_at) <= recent:
            self.log("IP уже менялся недавно — пробую повторную отправку по текущему маршруту")
            if self._resend_and_wait(sid, text, getattr(self.resetter, "active_proxy", None)):
                return True
            before = self._current_exit_ip() or before
        attempts = max(1, int(self.cfg.get("max_attempts", 4)))
        for attempt in range(1, attempts + 1):
            self.log(f"попытка {attempt}/{attempts}: меняю IP (текущий выход {before or '?'})")
            try:
                res = self.resetter.reset(before)
            except Exception as exc:
                self.log(f"смена IP: ошибка {type(exc).__name__}: {_short(exc)}")
                continue
            if not res.ok:
                self.log(f"смена IP не удалась: {res.message or 'нет рабочего маршрута'}")
                if attempt < attempts:
                    self.sleep(1.0)
                continue
            if res.exit_ip and res.exit_ip == before:
                self.log(f"новый маршрут {res.label}: IP выхода не изменился ({res.exit_ip}) — пропускаю")
                before = res.exit_ip
                continue
            self.log(f"новый маршрут: {res.label}, IP выхода {res.exit_ip or '?'} (было {before or '?'})")
            if self._resend_and_wait(sid, text, res.proxy):
                self._last_reset_at = self.clock()
                return True
            before = res.exit_ip or before
        # Ни один маршрут не сбросил лимит: возвращаем службе прежний маршрут,
        # чтобы не оставить OpenCode за чужим/временным прокси.
        cur_proxy = getattr(self.resetter, "active_proxy", None)
        if _norm_proxy(cur_proxy) != _norm_proxy(prev_proxy):
            self.log("все попытки не удались — возвращаю прежний маршрут службы OpenCode")
            try:
                restored, _client, restore_err = self.service.ensure_proxy(prev_proxy)
                if restored:
                    self.resetter.active_proxy = prev_proxy
                else:
                    self.log(f"не удалось вернуть прежний маршрут: {restore_err or 'служба недоступна'}")
            except Exception as exc:
                self.log(f"не удалось вернуть прежний маршрут: {type(exc).__name__}: {_short(exc)}")
        return False

    def _resend_and_wait(self, sid: str, text: str, proxy_url: str | None) -> bool:
        try:
            ok, client, err = self.service.ensure_proxy(proxy_url)
        except Exception as exc:
            self.log(f"применение прокси: ошибка {type(exc).__name__}: {_short(exc)}")
            return False
        if not ok or client is None:
            self.log(f"не удалось применить прокси: {err or 'служба недоступна'}")
            return False
        try:
            self.resetter.active_proxy = proxy_url
        except Exception:
            pass
        try:
            sent = bool(client.send_prompt(sid, text))
        except Exception as exc:
            self.log(f"отправка запроса: ошибка {type(exc).__name__}: {_short(exc)}")
            sent = False
        if not sent:
            self.log("не удалось отправить запрос в сессию")
            return False
        where = proxy_url or "напрямую"
        verify = float(self.cfg.get("verify_seconds", 15))
        self.log(f"запрос отправлен повторно ({where}); жду результат до {int(verify)} с")
        end = self.clock() + verify
        poll = max(0.05, float(self.cfg.get("poll_seconds", 1.0)) / 2.0)
        while self.clock() < end:
            self.sleep(poll)
            for line in self._drain():
                if is_limit_line(line):
                    new_sid = parse_session_id(line)
                    if new_sid in (sid, None):
                        self.log("после повторной отправки лимит повторился — нужен другой IP")
                        return False
        self.log("новых ошибок лимита нет — запрос выполняется")
        return True

    # ----- основной цикл -----
    def run_forever(self, stop_event: threading.Event) -> None:
        try:
            self.tail.start_at_end()
        except Exception:
            pass
        limit_path = getattr(self.tail, "path", "?")
        self.log(f"автопилот запущен: слежу за {limit_path}")
        poll = max(0.2, float(self.cfg.get("poll_seconds", 1.0)))
        while not stop_event.is_set():
            for line in self._drain():
                if is_limit_line(line):
                    try:
                        self.handle_line(line)
                    except Exception as exc:
                        self.log(f"ошибка обработки строки лога: {type(exc).__name__}: {_short(exc)}")
            stop_event.wait(poll)

    def stop(self) -> None:
        try:
            self.resetter.stop()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сборка и управление из приложения
# ---------------------------------------------------------------------------
def build_autopilot(cfg: dict | None = None, data_dir: str | None = None, echo: bool = True,
                    log_path: str | None = None, dry_run: bool | None = None,
                    router_reset_fn=None) -> LimitAutopilot:
    dd = data_dir or default_data_dir()
    conf = load_autopilot_config(dd, cfg)
    if dry_run is not None:
        conf["dry_run"] = bool(dry_run)
    log_file = log_path or os.path.join(dd, "logs", "autopilot.log")
    log = AutopilotLog(log_file, echo=echo)
    service = OpenCodeService(opencode_exe(), log, restart_wait=float(conf.get("service_restart_wait", 50)))
    resetter = ResetManager(conf, dd, log, service=service, router_reset_fn=router_reset_fn)
    tail = LogTail(opencode_log_path())
    return LimitAutopilot(conf, log, service, resetter, tail)


def router_reset_via_app(timeout: float = 240.0, runner=None) -> tuple[bool, str]:
    """Сброс IP через установленную программу: `IPChanger --change-ip` (режим из настроек)."""
    before = probe_exit_ip(None, timeout=6.0)
    exe = None
    if getattr(sys, "frozen", False):
        exe = [sys.executable]
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        cli = os.path.join(here, "ip_changer.py")
        if os.path.isfile(cli):
            exe = [sys.executable, cli]
    if not exe:
        return False, "не найден исполняемый файл IP Changer"
    try:
        run = runner or (lambda args, **kw: subprocess.run(args, **kw))
        run(exe + ["--change-ip"], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except Exception as exc:
        return False, "запуск смены IP: " + _short(exc)
    after = probe_exit_ip(None, timeout=6.0)
    if after and before and after != before:
        return True, f"IP изменился: {before} -> {after}"
    return False, "IP не изменился"


class AutopilotController:
    """Фоновый автопилот для GUI: start/stop/restart по настройке в конфиге."""

    def __init__(self, data_dir: str | None = None, echo: bool = False):
        self.data_dir = data_dir
        self.echo = echo
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ap: LimitAutopilot | None = None
        self._lock = threading.Lock()
        self.status = "выключен"

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self, cfg: dict | None = None, router_reset_fn=None) -> bool:
        with self._lock:
            conf = load_autopilot_config(self.data_dir, cfg)
            if not conf.get("enabled", True):
                self.status = "выключен"
                return False
            if self.is_running():
                return True
            # Один автопилот на компьютер: CLI-наблюдатель и окно программы не должны
            # работать одновременно (иначе два сброса IP/перезапуска службы сразу).
            dd = self.data_dir or default_data_dir()
            owner = _autopilot_lock_owner(dd)
            if owner:
                self.status = f"уже запущен другой автопилот (pid {owner})"
                return False
            self._stop = threading.Event()
            try:
                self._ap = build_autopilot(conf, self.data_dir, echo=self.echo, router_reset_fn=router_reset_fn)
            except Exception:
                self.status = "ошибка запуска"
                return False
            ap, stop = self._ap, self._stop
            self._thread = threading.Thread(target=ap.run_forever, args=(stop,), name="LimitAutopilot", daemon=True)
            self._thread.start()
            _write_autopilot_lock(dd, os.getpid())
            self.status = "работает"
            return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        was_running = self._thread is not None
        self._thread = None
        if self._ap is not None:
            self._ap.stop()
        self._ap = None
        if was_running:
            _clear_autopilot_lock(self.data_dir or default_data_dir(), os.getpid())
        self.status = "выключен"

    def apply_config(self, cfg: dict | None = None, router_reset_fn=None) -> bool:
        """Перезапускает автопилот с новыми настройками (или выключает его)."""
        with self._lock:
            conf = load_autopilot_config(self.data_dir, cfg)
            if not conf.get("enabled", True):
                self._stop.set()
                return False
            if self.is_running():
                self._stop.set()
                return True  # фактический перезапуск выполнит _supervise
            return self.start(cfg, router_reset_fn)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
                                 capture_output=True, timeout=10).stdout.decode("cp866", "replace")
            return str(pid) in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _autopilot_lock_path(dd: str) -> str:
    return os.path.join(dd, "autopilot.pid")


def _autopilot_lock_owner(dd: str) -> int:
    """PID живого процесса-автопилота из autopilot.pid или 0."""
    try:
        with open(_autopilot_lock_path(dd), "r", encoding="utf-8") as fh:
            pid = int((fh.read() or "0").strip() or 0)
    except Exception:
        return 0
    return pid if _pid_alive(pid) else 0


def _write_autopilot_lock(dd: str, pid: int) -> None:
    try:
        os.makedirs(dd, exist_ok=True)
        with open(_autopilot_lock_path(dd), "w", encoding="utf-8") as fh:
            fh.write(str(int(pid)))
    except Exception:
        pass


def _clear_autopilot_lock(dd: str, pid: int) -> None:
    try:
        path = _autopilot_lock_path(dd)
        if os.path.isfile(path) and open(path, encoding="utf-8").read().strip() == str(int(pid)):
            os.remove(path)
    except Exception:
        pass


def _print_status(conf: dict, dd: str) -> None:
    print("Автопилот лимитов OpenCode")
    print("  включён:", bool(conf.get("enabled", True)))
    print("  лог OpenCode:", opencode_log_path(), "(есть)" if os.path.isfile(opencode_log_path()) else "(нет)")
    print("  база OpenCode:", opencode_db_path(), "(есть)" if os.path.isfile(opencode_db_path()) else "(нет)")
    print("  opencode:", opencode_exe() or "не найден")
    service = OpenCodeService(None, AutopilotLog(None, echo=False))
    st = service.state()
    print("  служба:", st.get("url") if st else "не запущена")
    env = service.env()
    proxy = env.get("HTTPS_PROXY") or env.get("HTTP_PROXY") or "нет (напрямую)"
    print("  прокси службы:", proxy)
    for name, key in (("публичные прокси", "public_proxies_file"), ("локальные узлы", "nodes_file")):
        path = conf.get(key) or ""
        count = 0
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            items = data.get("found") or data.get("proxies") or data.get("nodes") or data.get("items") or []
            count = len(items if isinstance(items, list) else [])
        except Exception:
            count = 0
        print(f"  {name}: {count} ({path})")
    print("  журнал автопилота:", os.path.join(dd, "logs", "autopilot.log"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Автосброс лимита бесплатной модели OpenCode")
    ap.add_argument("--watch", action="store_true", help="следить за логом OpenCode и сбрасывать лимит")
    ap.add_argument("--status", action="store_true", help="показать состояние автопилота")
    ap.add_argument("--dry-run", action="store_true", help="только писать в лог, ничего не менять")
    ap.add_argument("--data-dir", default="", help="каталог данных IP Changer")
    ap.add_argument("--no-router", action="store_true", help="не пытаться менять IP через роутер")
    ap.add_argument("--unset-proxy", action="store_true", help="убрать прокси из env службы OpenCode")
    args = ap.parse_args(argv)
    dd = args.data_dir or default_data_dir()
    conf = load_autopilot_config(dd)
    if args.no_router:
        conf["router_first"] = False
    if args.status:
        _print_status(conf, dd)
        return 0
    if args.unset_proxy:
        log = AutopilotLog(os.path.join(dd, "logs", "autopilot.log"), echo=True)
        service = OpenCodeService(opencode_exe(), log)
        service.set_proxy(None)
        log("прокси убран из настроек службы OpenCode (перезапуск: opencode service restart)")
        return 0
    if not args.watch:
        ap.print_help()
        return 0
    owner = _autopilot_lock_owner(dd)
    if owner and owner != os.getpid():
        print(f"автопилот уже запущен (pid {owner})")
        return 0
    _write_autopilot_lock(dd, os.getpid())
    router_fn = None
    if conf.get("router_first", True):
        timeout = float(conf.get("router_timeout", 240))
        router_fn = lambda: router_reset_via_app(timeout=timeout)  # noqa: E731
    autopilot = build_autopilot(conf, dd, echo=True, dry_run=args.dry_run or None, router_reset_fn=router_fn)
    stop = threading.Event()
    try:
        autopilot.run_forever(stop)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        autopilot.stop()
        _clear_autopilot_lock(dd, os.getpid())
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
