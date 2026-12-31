# -*- coding: utf-8 -*-
"""Сборка установщика Windows: IPChanger-Setup-<версия>.exe (+ алиас IPChanger-Setup.exe).

Запускать после сборки dist/IPChanger.exe (PyInstaller по IPChanger.spec):
    python build_installer.py

Что делает:
  1. собирает uninstall.exe (PyInstaller, один файл, иконка приложения);
  2. готовит payload: IPChanger.exe, uninstall.exe, app.ico — без config.json;
  3. собирает IPChanger-Setup-<версия>.exe (tkinter-окно установки, ресурсы внутри);
  4. делает стабильный алиас dist/IPChanger-Setup.exe для ссылки «последняя версия».

Требования: PyInstaller, Pillow (для иконки), готовый dist/IPChanger.exe.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(ROOT, "dist")
BUILD = os.path.join(ROOT, "build")
PAYLOAD = os.path.join(BUILD, "installer_payload")
INSTALLER_DIR = os.path.join(ROOT, "installer")
ICON = os.path.join(ROOT, "assets", "app.ico")


def app_version() -> str:
    text = open(os.path.join(ROOT, "common.py"), encoding="utf-8").read()
    m = re.search(r"APP_VERSION\s*=\s*['\"]([^'\"]+)", text)
    if not m:
        raise SystemExit("Не найдена версия APP_VERSION в common.py")
    return m.group(1)


def make_version_info(dest: str, internal: str, original: str, description: str) -> str:
    src = open(os.path.join(ROOT, "version_info.txt"), encoding="utf-8").read()
    out = src.replace("'IPChanger.exe'", "'%s'" % original)
    out = re.sub(r"StringStruct\('InternalName', '[^']*'\)", "StringStruct('InternalName', '%s')" % internal, out)
    out = re.sub(r"StringStruct\('FileDescription', '[^']*'\)", "StringStruct('FileDescription', '%s')" % description, out)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "w", encoding="utf-8") as fh:
        fh.write(out)
    return dest


def run(cmd: list[str], cwd: str = ROOT) -> None:
    print("+", " ".join(cmd), flush=True)
    res = subprocess.run(cmd, cwd=cwd)
    if res.returncode != 0:
        raise SystemExit("Команда завершилась с кодом %d: %s" % (res.returncode, " ".join(cmd)))


def build() -> str:
    ver = app_version()
    src_exe = os.path.join(DIST, "IPChanger.exe")
    if not os.path.isfile(src_exe):
        raise SystemExit("Нет dist/IPChanger.exe — сначала соберите программу: python -m PyInstaller --noconfirm --clean IPChanger.spec")
    if not os.path.isfile(ICON):
        raise SystemExit("Нет assets/app.ico")
    os.makedirs(BUILD, exist_ok=True)
    # версия для installer.py (installer/_version.py не коммитится)
    with open(os.path.join(INSTALLER_DIR, "_version.py"), "w", encoding="utf-8") as fh:
        fh.write('VERSION = "%s"\n' % ver)

    # 1. uninstall.exe
    uninst_dist = os.path.join(BUILD, "installer_uninstall_dist")
    shutil.rmtree(uninst_dist, ignore_errors=True)
    vi_uninst = make_version_info(os.path.join(BUILD, "version_info_uninstall.txt"),
                                  "IPChangerUninstall", "uninstall.exe", "IP Changer Uninstaller")
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
         "--name", "uninstall", "--icon", ICON, "--version-file", vi_uninst,
         "--distpath", uninst_dist, "--workpath", os.path.join(BUILD, "installer_uninstall_work"),
         "--specpath", os.path.join(BUILD, "installer_uninstall_spec"),
         os.path.join(INSTALLER_DIR, "uninstall.py")])
    uninst_exe = os.path.join(uninst_dist, "uninstall.exe")
    if not os.path.isfile(uninst_exe):
        raise SystemExit("uninstall.exe не собран")

    # 2. payload
    shutil.rmtree(PAYLOAD, ignore_errors=True)
    os.makedirs(PAYLOAD, exist_ok=True)
    shutil.copy2(src_exe, os.path.join(PAYLOAD, "IPChanger.exe"))
    shutil.copy2(uninst_exe, os.path.join(PAYLOAD, "uninstall.exe"))
    shutil.copy2(ICON, os.path.join(PAYLOAD, "app.ico"))
    # на всякий случай: в payload не должно быть личных данных
    for forbidden in ("config.json", "build_info.py"):
        p = os.path.join(PAYLOAD, forbidden)
        if os.path.exists(p):
            os.remove(p)

    # 3. installer
    setup_name = "IPChanger-Setup-%s" % ver
    vi_setup = make_version_info(os.path.join(BUILD, "version_info_setup.txt"),
                                 "IPChangerSetup", "IPChanger-Setup.exe", "IP Changer Setup")
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
         "--name", setup_name, "--icon", ICON, "--version-file", vi_setup,
         "--add-data", "%s%s%s" % (PAYLOAD, os.pathsep, "payload"),
         "--distpath", DIST, "--workpath", os.path.join(BUILD, "installer_setup_work"),
         "--specpath", os.path.join(BUILD, "installer_setup_spec"),
         os.path.join(INSTALLER_DIR, "installer.py")])
    setup_exe = os.path.join(DIST, setup_name + ".exe")
    if not os.path.isfile(setup_exe):
        raise SystemExit("Установщик не собран: " + setup_exe)
    shutil.copy2(setup_exe, os.path.join(DIST, "IPChanger-Setup.exe"))
    print("ГОТОВО:", setup_exe, os.path.getsize(setup_exe), "байт")
    print("АЛИАС:", os.path.join(DIST, "IPChanger-Setup.exe"))
    return setup_exe


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    build()
