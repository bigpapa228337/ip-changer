# -*- mode: python ; coding: utf-8 -*-
# Сборка Linux-версии (запускается в GitHub Actions на ubuntu):
#   pyinstaller --noconfirm --clean IPChanger-linux.spec
# Ядро sing-box (bin/sing-box) в один файл НЕ упаковывается:
# оно кладётся рядом установщиком install.sh и получает CAP_NET_ADMIN (setcap),
# чтобы права сохранялись между автообновлениями.
import os

_here = os.path.abspath(os.path.dirname(SPEC))

datas = [('assets/app.ico', 'assets')]
if os.path.isfile(os.path.join(_here, 'assets', 'app.png')):
    datas.append(('assets/app.png', 'assets'))

hiddenimports = [
    'updater',
    'router_setup',
    'limit_autopilot',
    'paramiko',
    'bcrypt',
    'nacl',
    'cryptography',
    'PIL._tkinter_finder',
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
    excludes=['numpy', 'pandas', 'matplotlib', 'scipy', 'pytest', 'setuptools', 'pip', 'pystray'],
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
)
