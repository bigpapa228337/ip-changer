# -*- coding: utf-8 -*-
"""Установщик IP Changer для Windows (один файл IPChanger-Setup-<версия>.exe).

Что делает:
  * копирует IPChanger.exe, uninstall.exe и иконку в %LOCALAPPDATA%\\Programs\\IPChanger
    (права администратора не нужны; config.json рядом не кладётся — программа создаст
    его сама при первом запуске);
  * создаёт ярлыки «IP Changer» на рабочем столе и в меню «Пуск» (папка «IP Changer»,
    там же «Удалить IP Changer»);
  * прописывает удаление в «Параметры → Приложения → IP Changer» (HKCU, без администратора);
  * по желанию запускает программу (Windows запросит права администратора для TUN).

Тихий режим: IPChanger-Setup.exe --silent [--dir ПАПКА] [--no-desktop] [--no-start-menu]
                                   [--no-registry] [--no-launch]
"""
from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import threading
import time

APP_ID = "IPChanger"
APP_TITLE = "IP Changer"
APP_EXE = "IPChanger.exe"
UNINSTALL_EXE = "uninstall.exe"
ICON_FILE = "app.ico"
UNINSTALL_REG = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\IPChanger"
APP_REG = r"Software\IPChanger"
HOMEPAGE = "https://github.com/bigpapa228337/ip-changer"

try:
    from _version import VERSION  # генерируется build_installer.py
except Exception:  # pragma: no cover
    VERSION = "dev"


class InstallError(Exception):
    pass


def _short(exc: object, limit: int = 200) -> str:
    return str(exc).replace("\r", " ").replace("\n", " ").strip()[:limit]


def _frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def payload_dir() -> str:
    if _frozen():
        return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)), "payload")
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(here), "dist", "installer_payload")


def default_install_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(base, "Programs", APP_ID)


def _norm(path: str) -> str:
    return os.path.normpath(os.path.abspath(os.path.expandvars(os.path.expanduser(path.strip().strip('"')))))


def validate_target(target: str) -> str:
    if not str(target or "").strip():
        raise InstallError("Укажите папку установки, например %LOCALAPPDATA%\\Programs\\IPChanger.")
    path = _norm(target)
    drive, rest = os.path.splitdrive(path)
    parts = [p for p in rest.replace("/", "\\").split("\\") if p]
    if not rest or len(parts) < 2:
        raise InstallError("Укажите папку установки полностью, например %LOCALAPPDATA%\\Programs\\IPChanger.")
    low = path.lower().rstrip("\\")
    windir = os.path.normpath(os.environ.get("WINDIR", r"C:\Windows")).lower()
    if low == windir or low.startswith(windir + "\\"):
        raise InstallError("В папку Windows устанавливать нельзя. Выберите другую папку.")
    home = os.path.normpath(os.path.expanduser("~")).lower()
    for bad in (home + "\\desktop", home + "\\downloads"):
        if low == bad or low.startswith(bad + "\\"):
            raise InstallError("Эту папку нельзя использовать для установки. Выберите другую.")
    return path


def _run(cmd: list[str], timeout: float = 60.0, env: dict | None = None) -> tuple[int, str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                             creationflags=flags, env=env)
        out = (res.stdout or b"").decode("utf-8", "replace") + (res.stderr or b"").decode("utf-8", "replace")
        return res.returncode, out
    except Exception as exc:
        return 1, _short(exc)


def _powershell(script: str, env: dict | None = None, timeout: float = 60.0) -> tuple[int, str]:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return _run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-EncodedCommand", encoded], timeout=timeout, env=env)


def is_app_running() -> bool:
    rc, out = _run(["tasklist", "/FI", "IMAGENAME eq " + APP_EXE, "/FO", "CSV", "/NH"], timeout=15)
    return APP_EXE.lower() in out.lower()


def create_shortcuts(target_dir: str, desktop: bool = True, start_menu: bool = True) -> None:
    """Создаёт ярлыки через WScript.Shell (кириллица в путях обрабатывается корректно)."""
    exe = os.path.join(target_dir, APP_EXE)
    icon = os.path.join(target_dir, ICON_FILE)
    env = dict(os.environ)
    env.update({"IPCH_EXE": exe, "IPCH_DIR": target_dir, "IPCH_ICON": icon,
                "IPCH_DESKTOP": "1" if desktop else "0", "IPCH_STARTMENU": "1" if start_menu else "0"})
    script = r"""
$ErrorActionPreference = 'Stop'
$exe = $env:IPCH_EXE
$dir = $env:IPCH_DIR
$icon = $env:IPCH_ICON
$iconLoc = $icon + ',0'
$sh = New-Object -ComObject WScript.Shell
function New-Link([string]$path, [string]$target, [string]$desc) {
    $s = $sh.CreateShortcut($path)
    $s.TargetPath = $target
    $s.WorkingDirectory = $dir
    $s.Description = $desc
    $s.IconLocation = $iconLoc
    $s.Save()
}
if ($env:IPCH_DESKTOP -eq '1') {
    $desktop = [Environment]::GetFolderPath('Desktop')
    New-Link (Join-Path $desktop 'IP Changer.lnk') $exe 'IP Changer — смена публичного IP'
}
if ($env:IPCH_STARTMENU -eq '1') {
    $programs = [Environment]::GetFolderPath('Programs')
    $menu = Join-Path $programs 'IP Changer'
    New-Item -ItemType Directory -Force -Path $menu | Out-Null
    New-Link (Join-Path $menu 'IP Changer.lnk') $exe 'IP Changer — смена публичного IP'
    New-Link (Join-Path $menu 'Удалить IP Changer.lnk') (Join-Path $dir 'uninstall.exe') 'Удалить IP Changer'
}
"""
    rc, out = _powershell(script, env=env)
    if rc != 0:
        raise InstallError("Не удалось создать ярлыки: " + _short(out))


def write_registry(target_dir: str, key: str = UNINSTALL_REG, app_key: str = APP_REG) -> None:
    """Запись «Удалить программу» в HKCU (без прав администратора)."""
    import winreg
    exe = os.path.join(target_dir, APP_EXE)
    uninst = os.path.join(target_dir, UNINSTALL_EXE)
    icon = os.path.join(target_dir, ICON_FILE)
    size_kb = 0
    for name in (APP_EXE, UNINSTALL_EXE, ICON_FILE):
        try:
            size_kb += os.path.getsize(os.path.join(target_dir, name)) // 1024
        except OSError:
            pass
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
        def put(name: str, value, kind=winreg.REG_SZ) -> None:
            winreg.SetValueEx(k, name, 0, kind, value)
        put("DisplayName", APP_TITLE)
        put("DisplayVersion", VERSION)
        put("Publisher", "IP Changer")
        put("InstallLocation", target_dir)
        put("DisplayIcon", icon + ",0")
        put("UninstallString", '"%s"' % uninst)
        put("QuietUninstallString", '"%s" --silent' % uninst)
        put("InstallDate", time.strftime("%Y%m%d"))
        put("URLInfoAbout", HOMEPAGE)
        put("NoModify", 1, winreg.REG_DWORD)
        put("NoRepair", 1, winreg.REG_DWORD)
        put("EstimatedSize", max(1, size_kb), winreg.REG_DWORD)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, app_key) as k:
        winreg.SetValueEx(k, "InstallDir", 0, winreg.REG_SZ, target_dir)
        winreg.SetValueEx(k, "Version", 0, winreg.REG_SZ, VERSION)
        winreg.SetValueEx(k, "Exe", 0, winreg.REG_SZ, exe)


def install(target_dir: str, payload: str | None = None, desktop: bool = True, start_menu: bool = True,
            registry: bool = True, progress=None, shortcut_fn=create_shortcuts, registry_fn=write_registry) -> str:
    """Копирует файлы и создаёт ярлыки/запись удаления. Возвращает папку установки."""
    def step(percent: int, text: str) -> None:
        if progress:
            try:
                progress(percent, text)
            except Exception:
                pass

    target = validate_target(target_dir)
    src_dir = payload or payload_dir()
    files = [(APP_EXE, APP_EXE), (UNINSTALL_EXE, UNINSTALL_EXE), (ICON_FILE, ICON_FILE)]
    for name, _ in files:
        if not os.path.isfile(os.path.join(src_dir, name)):
            raise InstallError("В установщике нет файла %s. Пересоберите установщик." % name)
    if is_app_running():
        raise InstallError("IP Changer сейчас запущен. Закройте его (правый клик по значку в трее → "
                           "«Выход») и нажмите «Установить» ещё раз.")
    step(5, "Создаю папку установки…")
    try:
        os.makedirs(target, exist_ok=True)
    except Exception as exc:
        raise InstallError("Не удалось создать папку %s: %s" % (target, _short(exc)))
    total = len(files)
    for i, (src_name, dst_name) in enumerate(files):
        step(10 + int(50 * i / total), "Копирую %s…" % dst_name)
        src = os.path.join(src_dir, src_name)
        dst = os.path.join(target, dst_name)
        tmp = dst + ".new"
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
        except Exception as exc:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise InstallError("Не удалось скопировать %s: %s" % (dst_name, _short(exc)))
    if desktop or start_menu:
        step(68, "Создаю ярлыки…")
        try:
            shortcut_fn(target, desktop, start_menu)
        except Exception as exc:
            raise InstallError("Файлы скопированы, но ярлыки создать не удалось: " + _short(exc))
    if registry:
        step(84, "Добавляю в список установленных программ…")
        try:
            registry_fn(target)
        except Exception as exc:
            raise InstallError("Файлы скопированы, но запись для удаления не создана: " + _short(exc))
    step(100, "Готово")
    return target


def launch_app(target_dir: str) -> None:
    exe = os.path.join(target_dir, APP_EXE)
    try:
        os.startfile(exe)  # type: ignore[attr-defined]
    except Exception:
        subprocess.Popen([exe], cwd=target_dir, close_fds=True)


# ---------------------------------------------------------------------------
# Тихий режим (без окна)
# ---------------------------------------------------------------------------
def _arg_value(args: list[str], name: str) -> str:
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return ""


def console_install(args: list[str]) -> int:
    target = _arg_value(args, "--dir") or default_install_dir()
    desktop = "--no-desktop" not in args
    start_menu = "--no-start-menu" not in args
    registry = "--no-registry" not in args
    launch = "--no-launch" not in args
    try:
        target = install(target, desktop=desktop, start_menu=start_menu, registry=registry)
    except Exception as exc:
        print("ОШИБКА: " + _short(exc), file=sys.stderr)
        return 1
    if launch:
        launch_app(target)
    return 0


# ---------------------------------------------------------------------------
# Окно установщика
# ---------------------------------------------------------------------------
BG = "#0B1020"
CARD = "#131A33"
CARD_BORDER = "#24305E"
ACCENT = "#5B7CFA"
ACCENT_HOVER = "#6E8CFF"
TEXT = "#EAF0FF"
MUTED = "#8EA0C8"
GREEN = "#34D399"
RED = "#F87171"
FONT = "Segoe UI"


class InstallerWindow:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.tk = tk
        self.ttk = ttk
        self.root = root
        self.installing = False
        self.done = False
        self.target_dir = default_install_dir()
        root.title("Установка %s %s" % (APP_TITLE, VERSION))
        root.configure(bg=BG)
        root.resizable(False, False)
        try:
            root.attributes("-topmost", True)
            root.after(800, lambda: root.attributes("-topmost", False))
        except Exception:
            pass
        w, h = 600, 430
        try:
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            root.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - h) // 2)))
        except Exception:
            root.geometry("%dx%d" % (w, h))

        tk.Label(root, text="IP Changer", bg=BG, fg=TEXT, font=(FONT, 20, "bold")).pack(anchor="w", padx=24, pady=(20, 0))
        tk.Label(root, text="Версия %s · Windows 10/11 x64" % VERSION, bg=BG, fg=MUTED,
                 font=(FONT, 10)).pack(anchor="w", padx=24, pady=(0, 12))

        card = tk.Frame(root, bg=CARD, highlightbackground=CARD_BORDER, highlightthickness=1, padx=16, pady=12)
        card.pack(fill="x", padx=24)
        tk.Label(card, text="Программа установится в папку пользователя — права администратора для установки не нужны. "
                            "Ярлыки появятся на рабочем столе и в меню «Пуск», удалить программу можно через "
                            "«Параметры → Приложения».",
                 bg=CARD, fg=TEXT, font=(FONT, 9), justify="left", wraplength=520, anchor="w").pack(fill="x")
        tk.Label(card, text="Папка установки", bg=CARD, fg=MUTED, font=(FONT, 9, "bold"),
                 anchor="w").pack(fill="x", pady=(10, 2))
        row = tk.Frame(card, bg=CARD)
        row.pack(fill="x")
        self.path_var = tk.StringVar(value=self.target_dir)
        self.entry = tk.Entry(row, textvariable=self.path_var, bg="#0E1530", fg=TEXT, insertbackground=TEXT,
                              relief="flat", bd=0, font=(FONT, 10), highlightbackground=CARD_BORDER,
                              highlightcolor=ACCENT, highlightthickness=1)
        self.entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 8))
        self.browse_btn = tk.Button(row, text="Обзор…", command=self._browse, bg="#1B2548", fg=TEXT,
                                    activebackground="#243066", activeforeground=TEXT, relief="flat", bd=0,
                                    font=(FONT, 9, "bold"), padx=12, pady=5, cursor="hand2", highlightthickness=0)
        self.browse_btn.pack(side="left")

        opts = tk.Frame(root, bg=BG)
        opts.pack(fill="x", padx=24, pady=(10, 0))
        self.launch_var = tk.BooleanVar(value=True)
        self.desktop_var = tk.BooleanVar(value=True)
        for text, var in (("Запустить IP Changer после установки", self.launch_var),
                          ("Создать ярлык на рабочем столе", self.desktop_var)):
            tk.Checkbutton(opts, text=text, variable=var, bg=BG, fg=TEXT, selectcolor="#0E1530",
                           activebackground=BG, activeforeground=TEXT, font=(FONT, 10), highlightthickness=0,
                           bd=0, anchor="w").pack(anchor="w")

        self.progress = ttk.Progressbar(root, mode="determinate", maximum=100)
        self.progress.pack(fill="x", padx=24, pady=(14, 4))
        self.status_lbl = tk.Label(root, text="Нажмите «Установить». Конфиги и настройки рядом не нужны — "
                                              "программа создаст их сама.", bg=BG, fg=MUTED, font=(FONT, 9),
                                   anchor="w", justify="left", wraplength=550)
        self.status_lbl.pack(fill="x", padx=24)

        btns = tk.Frame(root, bg=BG)
        btns.pack(fill="x", padx=24, pady=(14, 16), side="bottom")
        self.close_btn = tk.Button(btns, text="Закрыть", command=self._close, bg="#1B2548", fg=TEXT,
                                   activebackground="#243066", activeforeground=TEXT, relief="flat", bd=0,
                                   font=(FONT, 10, "bold"), padx=18, pady=7, cursor="hand2", highlightthickness=0)
        self.close_btn.pack(side="right", padx=(8, 0))
        self.install_btn = tk.Button(btns, text="Установить", command=self._install, bg=ACCENT, fg="#FFFFFF",
                                     activebackground=ACCENT_HOVER, activeforeground="#FFFFFF", relief="flat",
                                     bd=0, font=(FONT, 10, "bold"), padx=22, pady=7, cursor="hand2",
                                     highlightthickness=0)
        self.install_btn.pack(side="right")
        root.protocol("WM_DELETE_WINDOW", self._close)

    def _browse(self):
        from tkinter import filedialog
        cur = self.path_var.get().strip() or self.target_dir
        chosen = filedialog.askdirectory(parent=self.root, initialdir=cur if os.path.isdir(cur) else None,
                                         title="Куда установить IP Changer")
        if chosen:
            self.path_var.set(os.path.normpath(chosen))

    def _set_status(self, text: str, color: str | None = None) -> None:
        try:
            self.status_lbl.configure(text=text, fg=color or MUTED)
        except Exception:
            pass

    def _progress(self, percent: int, text: str) -> None:
        def apply():
            try:
                self.progress["value"] = max(0, min(100, int(percent)))
                self._set_status(text)
            except Exception:
                pass
        try:
            self.root.after(0, apply)
        except Exception:
            pass

    def _install(self) -> None:
        if self.installing:
            return
        if self.done:
            self._close()
            return
        target = self.path_var.get().strip()
        try:
            target = validate_target(target)
        except InstallError as exc:
            self._set_status(str(exc), RED)
            return
        self.installing = True
        self.install_btn.configure(state="disabled", text="Установка…")
        self.browse_btn.configure(state="disabled")
        self.entry.configure(state="disabled")
        self.progress["value"] = 0
        self._set_status("Устанавливаю…")
        desktop = bool(self.desktop_var.get())
        self.root.update_idletasks()

        def worker():
            error = None
            try:
                install(target, desktop=desktop, start_menu=True, registry=True, progress=self._progress)
            except Exception as exc:
                error = _short(exc)
            self.root.after(0, lambda: self._finish(error, target))

        threading.Thread(target=worker, name="Install", daemon=True).start()

    def _finish(self, error: str | None, target: str) -> None:
        self.installing = False
        self.target_dir = target
        if error:
            self.install_btn.configure(state="normal", text="Повторить")
            self.browse_btn.configure(state="normal")
            self.entry.configure(state="normal")
            self._set_status("Ошибка: " + error, RED)
            return
        self.done = True
        self.progress["value"] = 100
        self._set_status("IP Changer %s установлен в %s. Ярлыки — на рабочем столе и в меню «Пуск»." % (VERSION, target), GREEN)
        self.install_btn.configure(state="normal", text="Установлено")
        self.close_btn.configure(text="Закрыть")
        if bool(self.launch_var.get()):
            try:
                launch_app(target)
            except Exception as exc:
                self._set_status("Установлено, но запустить не удалось: " + _short(exc), RED)

    def _close(self) -> None:
        if self.installing:
            return
        try:
            self.root.destroy()
        except Exception:
            pass


def run_gui() -> int:
    import tkinter as tk
    root = tk.Tk()
    try:
        InstallerWindow(root)
    except Exception:
        root.destroy()
        raise
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--version" in args:
        print(VERSION)
        return 0
    if "--silent" in args:
        return console_install(args)
    return run_gui()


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
            messagebox.showerror("Установка " + APP_TITLE, "Не удалось запустить установщик:\n" + _short(exc))
            r.destroy()
        except Exception:
            pass
        sys.exit(1)
