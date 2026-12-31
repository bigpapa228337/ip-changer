# -*- coding: utf-8 -*-
"""
Автообновление IP Changer через GitHub Releases.

Как устроено:
  * В репозитории GitHub лежит релиз с файлами latest.json, SHA256SUMS.txt и
    сборками под Windows / Linux / Android. Адрес репозитория (owner/repo)
    задаётся в config.json («update_repo») или приходит из build_info.py —
    его подставляет CI при сборке релиза.
  * Проверка: latest.json из последнего релиза (без лимитов GitHub API), а если
    его нет — GitHub API /releases/latest.
  * Windows: интерфейс показывает окно «Обновить / Позже». После «Обновить»
    новый exe скачивается, проверяется SHA-256, и update.cmd ждёт выхода
    программы, заменяет exe и запускает его заново.
  * Linux: обновление ставится само, без вопросов: tar.gz скачивается,
    проверяется SHA-256, файлы аккуратно заменяются в папке установки
    (config.json пользователя не трогается, ядро sing-box с правами
    CAP_NET_ADMIN не перезаписывается, если оно не изменилось), после чего
    программа перезапускается.

Модуль ничего не знает про Tk: им пользуются ui.py и ip_changer.py.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

import common

USER_AGENT = f"IPChanger/{common.APP_VERSION} (+updater)"
PLATFORM_KEY = "windows" if common.IS_WINDOWS else ("linux" if common.IS_LINUX else "macos")
SINGBOX_PIN = "1.14.12"


class UpdateError(Exception):
    pass


# ---------------------------------------------------------------------------
# Версии и состояние (какую версию пользователь отложил)
# ---------------------------------------------------------------------------
def parse_version(text: object) -> tuple[int, ...]:
    nums = [int(n) for n in re.findall(r"\d+", str(text or ""))[:4]]
    if not nums:
        return (0,)
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    return tuple(nums)


def is_newer(remote: object, current: object = None) -> bool:
    cur = parse_version(common.APP_VERSION if current is None else current)
    rem = parse_version(remote)
    if not rem:
        return False
    # выравниваем длину: 3.0 == 3.0.0
    n = max(len(cur), len(rem))
    cur += (0,) * (n - len(cur))
    rem += (0,) * (n - len(rem))
    return rem > cur


def state_path() -> str:
    return os.path.join(common.ensure_data_dir(), "update_state.json")


def load_update_state() -> dict:
    try:
        with open(state_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_update_state(data: dict) -> None:
    try:
        path = state_path()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        common.log.debug("Не удалось сохранить update_state.json", exc_info=True)


def skipped_version() -> str:
    return str(load_update_state().get("skipped_version") or "").strip()


def set_skipped_version(version: str) -> None:
    data = load_update_state()
    data["skipped_version"] = str(version or "")
    data["skipped_at"] = time.time()
    save_update_state(data)


def last_check_at() -> float:
    try:
        return float(load_update_state().get("last_check_at") or 0.0)
    except Exception:
        return 0.0


def mark_checked() -> None:
    data = load_update_state()
    data["last_check_at"] = time.time()
    save_update_state(data)


# ---------------------------------------------------------------------------
# Сеть
# ---------------------------------------------------------------------------
def _http_get(url: str, timeout: float = 8.0, max_bytes: int = 2 * 1024 * 1024) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Cache-Control": "no-cache",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise UpdateError("ответ сервера слишком большой")
    return data


def _http_json(url: str, timeout: float = 8.0) -> dict:
    raw = _http_get(url, timeout=timeout)
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception as exc:
        raise UpdateError(f"сервер вернул не JSON ({url})") from exc
    if not isinstance(data, dict):
        raise UpdateError("неожиданный формат ответа сервера обновлений")
    return data


def _assets_base(repo: str, tag: str) -> str:
    return f"https://github.com/{repo}/releases/download/{tag}"


def _normalize_asset(asset: dict, repo: str, tag: str) -> dict | None:
    if not isinstance(asset, dict):
        return None
    url = str(asset.get("url") or "").strip()
    name = str(asset.get("name") or "").strip()
    if not url and name:
        # в latest.json можно указать только имя файла — ссылка собирается от тега релиза
        url = name
    if url and not re.match(r"^https?://", url, re.I):
        url = f"{_assets_base(repo, tag)}/{url.lstrip('/')}"
    if not url:
        return None
    if not name:
        name = url.rsplit("/", 1)[-1]
    try:
        size = int(asset.get("size") or 0)
    except Exception:
        size = 0
    return {"name": name, "url": url, "sha256": str(asset.get("sha256") or "").strip().lower(), "size": size}


def _update_from_latest(info: dict, repo: str) -> dict | None:
    version = str(info.get("version") or info.get("tag") or "").strip().lstrip("vV")
    tag = str(info.get("tag") or "").strip() or f"v{version}"
    if not version:
        return None
    assets = info.get("assets") if isinstance(info.get("assets"), dict) else {}
    asset = _normalize_asset(assets.get(PLATFORM_KEY) or {}, repo, tag)
    if not asset:
        return None
    return {
        "version": version,
        "tag": tag,
        "notes": str(info.get("notes") or "").strip(),
        "published_at": str(info.get("published_at") or ""),
        "html_url": str(info.get("html_url") or f"https://github.com/{repo}/releases/tag/{tag}"),
        "asset": asset,
        "repo": repo,
    }


def _pick_platform_asset(assets: list) -> dict | None:
    """Ищет в списке ассетов GitHub Releases файл для текущей платформы."""
    best = None
    for a in assets or []:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name") or "").lower()
        url = str(a.get("browser_download_url") or a.get("url") or "")
        if not url:
            continue
        if PLATFORM_KEY == "windows" and "windows" in name and name.endswith(".exe"):
            best = a
            break
        if PLATFORM_KEY == "linux" and "linux" in name and (name.endswith(".tar.gz") or name.endswith(".tgz")):
            best = a
            break
    return best


def _update_from_github_api(rel: dict, repo: str) -> dict | None:
    tag = str(rel.get("tag_name") or "").strip()
    version = str(rel.get("name") or "").strip() or tag.lstrip("vV")
    version = tag.lstrip("vV") or version
    if not version:
        return None
    assets = rel.get("assets") if isinstance(rel.get("assets"), list) else []
    picked = _pick_platform_asset(assets)
    if not picked:
        return None
    # SHA-256 берём из SHA256SUMS.txt, если он приложен к релизу
    sums: dict[str, str] = {}
    for a in assets:
        if str(a.get("name") or "").lower() == "sha256sums.txt" and a.get("browser_download_url"):
            try:
                text = _http_get(str(a["browser_download_url"]), timeout=8.0).decode("utf-8", "replace")
                for line in text.splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                        sums[os.path.basename(parts[1].lstrip("*"))] = parts[0].lower()
            except Exception:
                pass
            break
    name = str(picked.get("name") or "")
    asset = {
        "name": name,
        "url": str(picked.get("browser_download_url") or picked.get("url") or ""),
        "sha256": sums.get(name, ""),
        "size": int(picked.get("size") or 0),
    }
    if not asset["url"]:
        return None
    return {
        "version": version,
        "tag": tag or f"v{version}",
        "notes": str(rel.get("body") or "").strip(),
        "published_at": str(rel.get("published_at") or ""),
        "html_url": str(rel.get("html_url") or f"https://github.com/{repo}/releases/tag/{tag}"),
        "asset": asset,
        "repo": repo,
    }


def check_for_update(cfg: dict | None = None, timeout: float = 8.0, current: str | None = None) -> dict | None:
    """Возвращает описание доступного обновления или None.

    Бросает UpdateError только если репозиторий задан, но сервер недоступен.
    Если репозиторий не настроен — возвращает None (обновления отключены).
    """
    repo = common.update_repo(cfg)
    if not repo:
        return None
    errors: list[str] = []
    try:
        info = _http_json(f"https://github.com/{repo}/releases/latest/download/latest.json", timeout=timeout)
        upd = _update_from_latest(info, repo)
        if upd and is_newer(upd["version"], current):
            return upd
        if upd:
            return None
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            errors.append("latest.json не найден (404)")
        else:
            errors.append(f"HTTP {exc.code}")
    except Exception as exc:
        errors.append(str(exc)[:160])
    # Запасной путь — GitHub API
    try:
        rel = _http_json(f"https://api.github.com/repos/{repo}/releases/latest", timeout=timeout)
        if str(rel.get("draft")).lower() == "true" or str(rel.get("prerelease")).lower() == "true":
            return None
        upd = _update_from_github_api(rel, repo)
        if upd and is_newer(upd["version"], current):
            return upd
        return None
    except Exception as exc:
        errors.append(str(exc)[:160])
    raise UpdateError("; ".join(errors[-2:]) or "сервер обновлений недоступен")


# ---------------------------------------------------------------------------
# Загрузка
# ---------------------------------------------------------------------------
def _updates_dir() -> str:
    d = os.path.join(common.ensure_data_dir(), "updates")
    os.makedirs(d, exist_ok=True)
    return d


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_file(url: str, dest: str, sha256: str = "", size: int = 0,
                  progress=None, timeout: float = 20.0) -> str:
    """Скачивает файл во временный .part, проверяет SHA-256 и переименовывает в dest."""
    part = dest + ".part"
    try:
        os.remove(part)
    except OSError:
        pass
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream"})
    h = hashlib.sha256()
    done = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(part, "wb") as out:
            try:
                total = int(resp.headers.get("Content-Length") or 0)
            except Exception:
                total = 0
            if not total:
                total = int(size or 0)
            while True:
                chunk = resp.read(128 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if progress is not None:
                    try:
                        progress(done, total)
                    except Exception:
                        pass
        digest = h.hexdigest()
        if sha256 and digest.lower() != sha256.lower():
            raise UpdateError(f"скачанный файл повреждён (SHA-256 не совпадает: {digest[:12]}…)")
        os.replace(part, dest)
        return digest
    except Exception:
        try:
            os.remove(part)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Windows: скачать новый exe и запустить update.cmd
# ---------------------------------------------------------------------------
def stage_windows_update(info: dict, progress=None) -> str:
    """Скачивает новый exe в папку updates и возвращает путь к нему."""
    asset = info.get("asset") or {}
    url = str(asset.get("url") or "")
    if not url:
        raise UpdateError("в описании обновления нет ссылки на файл")
    name = os.path.basename(str(asset.get("name") or f"IPChanger-{info.get('version')}-windows-x64.exe"))
    if not name.lower().endswith(".exe"):
        name += ".exe"
    dest_dir = _updates_dir()
    dest = os.path.join(dest_dir, name)
    if os.path.isfile(dest) and asset.get("sha256") and _sha256_file(dest) == str(asset["sha256"]).lower():
        if progress is not None:
            try:
                progress(1, 1)
            except Exception:
                pass
        return dest
    download_file(url, dest, sha256=str(asset.get("sha256") or ""), size=int(asset.get("size") or 0),
                  progress=progress)
    common.log.info("Обновление %s скачано: %s", info.get("version"), dest)
    return dest


def launch_windows_update(new_exe: str) -> None:
    """Создаёт update.cmd и запускает его отдельно от программы.

    Скрипт ждёт выхода текущего процесса (по PID), заменяет старый exe новым
    и запускает его заново. Работает и с путями, где есть пробелы/кириллица.
    """
    if not common.IS_WINDOWS:
        raise UpdateError("замена exe доступна только на Windows")
    if not getattr(sys, "frozen", False):
        raise UpdateError("автообновление работает только у собранного exe")
    cur = os.path.abspath(sys.executable)
    new = os.path.abspath(new_exe)
    if not os.path.isfile(new):
        raise UpdateError("скачанный файл обновления не найден")
    if os.path.normcase(new) == os.path.normcase(cur):
        raise UpdateError("файл обновления совпадает с текущей программой")
    cmd_path = os.path.join(os.path.dirname(new), "update.cmd")
    script = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "setlocal\r\n"
        f'set "PID={os.getpid()}"\r\n'
        f'set "NEW={new}"\r\n'
        f'set "CUR={cur}"\r\n'
        ":wait\r\n"
        'tasklist /FI "PID eq %PID%" /NH 2>nul | find "%PID%" >nul\r\n'
        "if not errorlevel 1 (\r\n"
        "  ping -n 1 -w 400 127.0.0.1 >nul\r\n"
        "  goto wait\r\n"
        ")\r\n"
        "for /L %%i in (1,1,30) do (\r\n"
        '  move /Y "%NEW%" "%CUR%" >nul 2>&1 && goto done\r\n'
        "  ping -n 1 -w 500 127.0.0.1 >nul\r\n"
        ")\r\n"
        ":done\r\n"
        'start "" "%CUR%"\r\n'
        'del "%~f0" >nul 2>&1\r\n'
    )
    with open(cmd_path, "w", encoding="utf-8", newline="") as fh:
        fh.write(script)
    flags = 0
    if common.IS_WINDOWS:
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    subprocess.Popen(["cmd.exe", "/c", cmd_path], cwd=os.path.dirname(new), creationflags=flags,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True)
    common.log.info("Запущен скрипт замены exe: %s", cmd_path)


# ---------------------------------------------------------------------------
# Linux: тихая установка tar.gz поверх текущей версии + перезапуск
# ---------------------------------------------------------------------------
def _safe_extract_tar(archive: str, dest: str) -> None:
    with tarfile.open(archive, "r:gz") as tf:
        dest_abs = os.path.abspath(dest)
        for member in tf.getmembers():
            name = member.name.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise UpdateError("архив обновления содержит недопустимые пути")
            target = os.path.abspath(os.path.join(dest_abs, name))
            if not (target == dest_abs or target.startswith(dest_abs + os.sep)):
                raise UpdateError("архив обновления содержит недопустимые пути")
            if member.issym() or member.islnk() or member.isdev():
                continue
            if not (member.isfile() or member.isdir()):
                continue
        try:
            tf.extractall(dest_abs, filter="data")  # Python 3.12+
        except TypeError:
            tf.extractall(dest_abs)


def stage_linux_update(info: dict, progress=None) -> dict:
    """Скачивает и распаковывает tar.gz обновления. Возвращает {'root': ...}."""
    asset = info.get("asset") or {}
    url = str(asset.get("url") or "")
    if not url:
        raise UpdateError("в описании обновления нет ссылки на файл")
    version = str(info.get("version") or "new")
    base = _updates_dir()
    # чистим старые загрузки
    try:
        for name in os.listdir(base):
            p = os.path.join(base, name)
            if name.startswith("linux-") or name.startswith("extract-"):
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    try:
                        os.remove(p)
                    except OSError:
                        pass
    except OSError:
        pass
    archive = os.path.join(base, f"linux-{version}.tar.gz")
    download_file(url, archive, sha256=str(asset.get("sha256") or ""), size=int(asset.get("size") or 0),
                  progress=progress)
    extract_dir = os.path.join(base, f"extract-{version}")
    shutil.rmtree(extract_dir, ignore_errors=True)
    os.makedirs(extract_dir, exist_ok=True)
    _safe_extract_tar(archive, extract_dir)
    root = extract_dir
    entries = os.listdir(extract_dir)
    if len(entries) == 1 and os.path.isdir(os.path.join(extract_dir, entries[0])):
        root = os.path.join(extract_dir, entries[0])
    if not any(os.path.isfile(os.path.join(root, n)) for n in ("IPChanger", os.path.join("bin", "sing-box"))):
        # возможно, файлы лежат глубже (напр. вложенная папка)
        for dp, _dn, fn in os.walk(extract_dir):
            if "IPChanger" in fn:
                root = dp
                break
    if not os.path.isfile(os.path.join(root, "IPChanger")):
        raise UpdateError("в архиве обновления нет программы IPChanger")
    common.log.info("Обновление %s скачано и распаковано: %s", version, root)
    return {"version": version, "archive": archive, "root": root}


def _copy_file_atomic(src: str, dst: str, preserve_caps: bool = False) -> bool:
    """Копирует файл с заменой через временный файл. True — если файл заменён."""
    if preserve_caps and os.path.isfile(dst):
        # Не перезаписываем неизменившееся ядро: на нём стоят права CAP_NET_ADMIN
        try:
            if _sha256_file(src) == _sha256_file(dst):
                return False
        except Exception:
            pass
    tmp = dst + ".new"
    shutil.copy2(src, tmp)
    try:
        os.chmod(tmp, os.stat(tmp).st_mode | 0o111)
    except OSError:
        pass
    os.replace(tmp, dst)
    return True


def apply_linux_update(staged: dict) -> list[str]:
    """Заменяет файлы в папке установки файлами из распакованного обновления.

    config.json пользователя и install.sh не трогаются. Ядро bin/sing-box
    перезаписывается только если изменилось; после замены ему заново выдаётся
    CAP_NET_ADMIN (если доступна команда setcap).
    """
    if not common.IS_LINUX:
        raise UpdateError("установка обновления доступна только на Linux")
    if not getattr(sys, "frozen", False):
        raise UpdateError("автообновление работает только у установленной программы")
    root = str(staged.get("root") or "")
    if not os.path.isdir(root):
        raise UpdateError("распакованное обновление не найдено")
    target = os.path.abspath(common.app_dir())
    if target == "/" or not os.path.isdir(target):
        raise UpdateError("не удалось определить папку установки")
    skip_top = {"config.json", "config.example.json", "install.sh", "IPChanger.desktop"}
    copied: list[str] = []
    core_replaced = False
    for name in sorted(os.listdir(root)):
        if name in skip_top:
            continue
        src = os.path.join(root, name)
        dst = os.path.join(target, name)
        if os.path.isdir(src):
            os.makedirs(dst, exist_ok=True)
            for dp, _dn, files in os.walk(src):
                rel = os.path.relpath(dp, src)
                out_dir = dst if rel == "." else os.path.join(dst, rel)
                os.makedirs(out_dir, exist_ok=True)
                for fname in files:
                    is_core = (rel == "bin" and fname == "sing-box")
                    try:
                        replaced = _copy_file_atomic(os.path.join(dp, fname), os.path.join(out_dir, fname),
                                                     preserve_caps=is_core)
                        if is_core and replaced:
                            core_replaced = True
                            _setcap_core(os.path.join(out_dir, fname))
                    except OSError as exc:
                        raise UpdateError(f"не удалось заменить {os.path.join(rel, fname)}: {exc}") from exc
            copied.append(name + "/")
        elif os.path.isfile(src):
            try:
                _copy_file_atomic(src, dst)
            except OSError as exc:
                raise UpdateError(f"не удалось заменить {name}: {exc}") from exc
            copied.append(name)
    common.log.info("Файлы обновления установлены в %s: %s", target, ", ".join(copied))
    if core_replaced:
        common.log.info("Ядро sing-box обновлено (права CAP_NET_ADMIN выданы заново, если доступен setcap).")
    return copied


def _setcap_core(path: str) -> None:
    try:
        setcap = shutil.which("setcap")
        if not setcap:
            common.log.warning("setcap не найден: если VPN не запускается, выполните install.sh заново или "
                               "sudo setcap cap_net_admin+ep %s", path)
            return
        r = subprocess.run([setcap, "cap_net_admin+ep", path], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            common.log.warning("Не удалось выдать CAP_NET_ADMIN ядру (%s). Выполните: sudo setcap "
                               "cap_net_admin+ep %s", (r.stderr or "").strip()[:120], path)
    except Exception:
        common.log.debug("setcap failed", exc_info=True)


def restart_self() -> None:
    """Перезапускает текущий процесс (Linux/macOS). Не возвращает управление."""
    if getattr(sys, "frozen", False):
        exe = os.path.abspath(sys.executable)
        os.execv(exe, [exe] + sys.argv[1:])
    else:
        os.execv(sys.executable, [sys.executable] + sys.argv)
