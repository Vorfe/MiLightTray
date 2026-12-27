# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = [
    ("assets/app.ico", "assets"),
]
datas += collect_data_files("certifi")
datas += collect_data_files("tzdata")
datas += collect_data_files("miio")

hiddenimports = [
    "miio",
    "miio.device",
    "miio.protocol",
    "miio.exceptions",
    "miio.miioprotocol",
    "miio.miot_device",
    "construct",
    "cryptography",
    "Crypto.Cipher.ARC4",
    "pystray._win32",
    "PIL._tkinter_finder",
    "qrcode",
    "qrcode.image.pil",
    "requests",
    "zeroconf",
    "ifaddr",
    "tzdata",
    "xiaomi_qr",
    "pairing_dialog",
]
hiddenimports += collect_submodules("pystray")

a = Analysis(
    ["tray_light.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "matplotlib",
        "numpy",
        "pandas",
        "PySide6",
        "PyQt5",
        "PyQt6",
        "scipy",
        "pytest",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MiLightTray",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="assets/app.ico",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MiLightTray",
)
