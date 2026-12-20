# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path
import sys

sys.path.insert(0, str(Path(SPECPATH).resolve()))
from app.version import APP_VERSION

EXE_NAME = f"RipToolkits-v{APP_VERSION}-win-x64"


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[('resources/ffmpeg/ffmpeg.exe', 'resources/ffmpeg'), ('resources/ffmpeg/ffprobe.exe', 'resources/ffmpeg'), ('resources/mkvtoolnix/mkvmerge.exe', 'resources/mkvtoolnix'), ('resources/encoder/x264.exe', 'resources/encoder'), ('resources/encoder/x265.exe', 'resources/encoder'), ('resources/encoder/libx265_main12.dll', 'resources/encoder')],
    datas=[('app', 'app'), ('resources/app_icon.ico', 'resources'), ('resources/check_mark.png', 'resources'), ('resources/combo_arrow_light.png', 'resources'), ('resources/combo_arrow_dark.png', 'resources'), ('resources/cacert.pem', 'resources')],
    hiddenimports=['app.core.demux', 'app.core.demux_runner', 'app.pages.demux_page', 'app.core.remux', 'app.core.remux_runner', 'app.pages.remux_page', 'app.core.base_runner', 'app.core.probe_worker', 'app.core.ptgen', 'app.pages.ptgen_page', 'psutil', 'ssl', 'urllib.request', 'json'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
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
    name=EXE_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['resources/app_icon.ico'],
)
