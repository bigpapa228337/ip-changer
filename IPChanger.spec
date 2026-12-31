# -*- mode: python ; coding: utf-8 -*-
# Сборка Windows exe: pyinstaller --noconfirm --clean IPChanger.spec
import os

_here = os.path.abspath(os.path.dirname(SPEC))


def _opt(path, target):
    full = os.path.join(_here, path)
    return [(full, target)] if os.path.isfile(full) else []


datas = [('assets/app.ico', 'assets')]
datas += _opt('bin/sing-box.exe', 'bin')
datas += _opt('bin/wintun.dll', 'bin')
datas += _opt('bin/LICENSE-sing-box.txt', 'bin')

hiddenimports = [
    'pystray._win32',
    'updater',
    'router_setup',
    'limit_autopilot',
    'paramiko',
    'bcrypt',
    'nacl',
    'cryptography',
]

a = Analysis(
    ['ip_changer.py'],
    pathex=[_here],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'pandas', 'matplotlib', 'scipy', 'pytest', 'setuptools', 'pip'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='IPChanger',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='version_info.txt',
    icon=['assets/app.ico'],
    uac_admin=True,
)
