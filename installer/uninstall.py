# -*- coding: utf-8 -*-
"""Удаление IP Changer (Windows).

Запускается из «Параметры → Приложения → IP Changer → Удалить» (uninstall.exe
в папке установки) или вручную. Спрашивает, удалять ли настройки и журналы
(%LOCALAPPDATA%\\IPChanger). Удаляет ярлыки рабочего стола и меню «Пуск»,
запись в списке установленных программ, папку установки и сам себя.

Служебные ключи:
    --silent          без вопросов (настройки и журналы сохраняются)
    --purge-data      вместе с настройками и журналами
    --from-temp       внутренний режим: процесс уже запущен из копии во временной папке
"""
from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import tempfile
import time

APP_ID = "IPChanger"
APP_TITLE = "IP Changer"
UNINSTALL_REG = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\IPChanger"
APP_REG = r"Software\IPChanger"


def _short(exc: object, limit: int = 160) -> str:
    return str(exc).replace("\r", " ").replace("\n", " ").strip()[:limit]


def data_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, APP_ID)


def _frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def install_dir() -> str:
    """Папка установки: каталог, где лежит uninstall.exe."""
    if _frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(cmd: list[str], timeout: float = 30.0) -> tuple[int, str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                             creationflags=flags)
        out = (res.stdout or b"").decode("utf-8", "replace") + (res.stderr or b"").decode("utf-8", "replace")
        return res.returncode, out
    except Exception as exc:
        return 1, _short(exc)


def _powershell(script: str, timeout: float = 60.0) -> tuple[int, str]:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return _run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-EncodedCommand", encoded], timeout=timeout)


def remove_shortcuts() -> None:
    """Удаляет ярлыки рабочего стола и меню «Пуск» (папка «IP Changer»)."""
    script = r"""
$ErrorActionPreference = 'SilentlyContinue'
$desktop = [Environment]::GetFolderPath('Desktop')
$programs = [Environment]::GetFolderPath('Programs')
$lnk = Join-Path $desktop 'IP Changer.lnk'
if (Test-Path -LiteralPath $lnk) { Remove-Item -LiteralPath $lnk -Force }
$menu = Join-Path $programs 'IP Changer'
if (Test-Path -LiteralPath $menu) { Remove-Item -LiteralPath $menu -Recurse -Force }
$legacy = Join-Path $programs 'IP Changer.lnk'
if (Test-Path -LiteralPath $legacy) { Remove-Item -LiteralPath $legacy -Force }
"""
    _powershell(script)


def remove_registry() -> None:
    try:
        import winreg
    except Exception:
        return
    for sub in (UNINSTALL_REG, APP_REG):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
        except OSError:
            pass


def kill_running_app() -> bool:
    """Пытается закрыть запущенный IPChanger.exe.

    Возвращает True, если программа всё ещё работает (закрыть не удалось —
    например, она запущена с правами администратора, а удаление — без прав).
    """
    rc, out = _run(["tasklist", "/FI", "IMAGENAME eq IPChanger.exe", "/FO", "CSV", "/NH"], timeout=15)
    if "IPChanger.exe" not in out:
        return False
    _run(["taskkill", "/IM", "IPChanger.exe", "/F", "/T"], timeout=15)
    time.sleep(0.9)
    rc, out = _run(["tasklist", "/FI", "IMAGENAME eq IPChanger.exe", "/FO", "CSV", "/NH"], timeout=15)
    return "IPChanger.exe" in out


def _notify(silent: bool, text: str, error: bool = False) -> None:
    if silent:
        return
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        (messagebox.showerror if error else messagebox.showinfo)("Удаление " + APP_TITLE, text, parent=root)
        root.destroy()
    except Exception:
        pass


def remove_install_dir(path: str, attempts: int = 40) -> bool:
    """Удаляет папку установки, повторяя попытки (файл uninstall.exe освобождается не сразу)."""
    path = os.path.normpath(path)
    for _ in range(attempts):
        if not os.path.isdir(path):
            return True
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.isdir(path):
            return True
        time.sleep(0.35)
    return not os.path.isdir(path)


def _schedule_self_delete() -> None:
    """Удаляет временную копию uninstall.exe после выхода процесса."""
    if not _frozen():
        return
    me = os.path.abspath(sys.executable)
    try:
        subprocess.Popen(
            ["cmd", "/c", "ping -n 3 127.0.0.1 >nul & del /f /q \"%s\"" % me],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def _relaunch_from_temp(purge: bool, silent: bool) -> bool:
    """Копирует uninstall.exe во временную папку и запускает копию.

    Так папка установки (и сам uninstall.exe в ней) освобождается и удаляется целиком.
    """
    if not _frozen():
        return False
    src = os.path.abspath(sys.executable)
    dst = os.path.join(tempfile.gettempdir(), "IPChanger-uninstall-%d.exe" % os.getpid())
    shutil.copy2(src, dst)
    cmd = [dst, "--from-temp", "--purge-data" if purge else "--keep-data"]
    if silent:
        cmd.append("--silent")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if silent else 0
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    return True


def run_uninstall(target: str, purge_data: bool = False, from_temp: bool = False,
                  silent: bool = False) -> int:
    """Само удаление. Возвращает 0 при успехе."""
    target = os.path.normpath(os.path.abspath(target))
    if kill_running_app():
        msg = ("IP Changer сейчас запущен, закрыть его автоматически не удалось.\n\n"
               "Выйдите из программы: правый клик по значку в трее → «Выход» (или закройте окно "
               "и завершите процесс IPChanger.exe), затем запустите удаление ещё раз.")
        _notify(silent, msg, error=True)
        if silent:
            print("ОШИБКА: " + msg.replace("\n", " "), file=sys.stderr)
        return 2
    try:
        remove_shortcuts()
    except Exception:
        pass
    try:
        remove_registry()
    except Exception:
        pass
    ok = remove_install_dir(target)
    if purge_data:
        try:
            shutil.rmtree(data_dir(), ignore_errors=True)
        except Exception:
            pass
    if from_temp:
        _schedule_self_delete()
    if ok:
        _notify(silent, "IP Changer удалён." + ("" if purge_data else "\nНастройки и журналы сохранены в %LOCALAPPDATA%\\IPChanger."))
    else:
        _notify(silent, "Не удалось полностью удалить папку установки:\n" + target, error=True)
    return 0 if ok else 1


def _ask_purge() -> bool | None:
    """Диалог: Да — удалить всё, Нет — сохранить настройки, Отмена — выйти."""
    try:
        import tkinter as tk
        from tkinter import messagebox
    except Exception:
        return False
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    try:
        answer = messagebox.askyesnocancel(
            "Удаление " + APP_TITLE,
            "Удалить IP Changer с компьютера?\n\n"
            "Да — удалить программу, ярлыки и настройки (config.json, журналы, подписки).\n"
            "Нет — удалить только программу, настройки и журналы сохранить.\n"
            "Отмена — не удалять.",
            parent=root)
    finally:
        try:
            root.destroy()
        except Exception:
            pass
    return answer


def _arg_value(args: list[str], name: str) -> str:
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return ""


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    silent = "--silent" in args
    from_temp = "--from-temp" in args
    purge = "--purge-data" in args
    if from_temp:
        return run_uninstall(install_dir(), purge_data=purge, from_temp=True, silent=silent)
    if not _frozen():
        # Запуск из исходников: удаляем только явно указанную папку (для тестов).
        target = _arg_value(args, "--dir")
        if not target:
            print("Запуск из исходников: укажите --dir <папка установки>", file=sys.stderr)
            return 2
    else:
        target = install_dir()
    if not silent:
        answer = _ask_purge()
        if answer is None:
            return 0
        purge = bool(answer)
    if _relaunch_from_temp(purge, silent):
        return 0
    return run_uninstall(target, purge_data=purge, from_temp=False, silent=silent)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror("Удаление " + APP_TITLE, "Не удалось удалить программу:\n" + _short(exc))
            r.destroy()
        except Exception:
            pass
        sys.exit(1)
