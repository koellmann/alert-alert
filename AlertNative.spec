# -*- mode: python ; coding: utf-8 -*-
# Native (Qt Widgets) build of Alert! Alert! — no QtWebEngine/Chromium.
# Bundles only the Qt modules the native app needs (incl. Multimedia for the
# QMediaPlayer/QVideoWidget preview). The big WebEngine/QML/Quick stack is
# explicitly excluded, which is where the ~300 MB of Chromium lived.
import os
import glob
import re
import PySide6
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)


def _release_version():
    raw = os.environ.get('ALERT_ALERT_VERSION', '3.20.0')
    numbers = [int(part) for part in re.findall(r'\d+', raw)[:4]]
    numbers += [0] * (4 - len(numbers))
    numeric = tuple(numbers[:4])
    display = '.'.join(str(part) for part in numeric[:3])
    return numeric, display


_numeric_version, _display_version = _release_version()
_version_info = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=_numeric_version,
        prodvers=_numeric_version,
        mask=0x3F,
        flags=0x0,
        OS=0x40004,
        fileType=0x1,
        subtype=0x0,
        date=(0, 0),
    ),
    kids=[
        StringFileInfo([
            StringTable('040904B0', [
                StringStruct('CompanyName', 'deutschmark'),
                StringStruct('FileDescription', 'Alert! Alert! desktop video utility'),
                StringStruct('FileVersion', _display_version),
                StringStruct('InternalName', 'alert-alert'),
                StringStruct('LegalCopyright', 'Copyright deutschmark; Apache-2.0'),
                StringStruct('OriginalFilename', 'alert-alert.exe'),
                StringStruct('ProductName', 'Alert! Alert!'),
                StringStruct('ProductVersion', _display_version),
            ])
        ]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])]),
    ],
)

# Qt's ffmpeg media backend needs these codec DLLs alongside the app; the lean
# (no collect_all) build doesn't grab them automatically.
_pyside = os.path.dirname(PySide6.__file__)
_codec_dlls = [(p, '.') for pat in ('av*.dll', 'sw*.dll')
               for p in glob.glob(os.path.join(_pyside, pat))]

a = Analysis(
    ['native_app.py'],
    pathex=[],
    binaries=_codec_dlls,
    datas=[
        ('static/favicon.ico', 'static'),      # window/exe icon
        ('static/img/logo.png', 'static/img'),  # app icon on the welcome screen
        ('static/sample.mp4', 'static'),        # bundled sample clip (instant Try sample / tour)
    ],
    hiddenimports=[
        'PySide6.QtCore', 'PySide6.QtGui', 'PySide6.QtWidgets',
        'PySide6.QtMultimedia', 'PySide6.QtMultimediaWidgets', 'PySide6.QtNetwork',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets',
        'PySide6.QtWebEngineQuick', 'PySide6.QtWebChannel',
        'PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.QtQuick3D',
        'PySide6.QtPdf', 'PySide6.QtPdfWidgets', 'PySide6.QtDesigner',
        'PySide6.Qt3DCore', 'PySide6.QtCharts', 'PySide6.QtDataVisualization',
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    name='alert-alert',
    exclude_binaries=True,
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
    icon=['static\\favicon.ico'],
    version=_version_info,
)

bundle = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='alert-alert',
)
