# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec - XVidGrab Desktop (PySide6 / Qt)
# Build:  python -m PyInstaller xvidgrab_desktop.spec --noconfirm --clean

a = Analysis(
    ['xvidgrab_desktop.py'],
    pathex=[],
    binaries=[],
    datas=[('icons', 'icons'), ('splash.png', '.')],
    # QtWebEngine = the embedded browser for search pages / in-app X login
    hiddenimports=[
        'PySide6.QtWebEngineWidgets',
        'PySide6.QtWebEngineCore',
        'PySide6.QtWebChannel',
        'PySide6.QtPrintSupport',
        'PySide6.QtNetwork',
        'boot_splash',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'pytest'],
    noarchive=False,
)
pyz = PYZ(a.pure)

# Static image while the onefile EXE unpacks; boot_splash.py takes over
# with the live loading bar as soon as Python is running.
splash = Splash(
    'splash.png',
    binaries=a.binaries,
    datas=a.datas,
    minify_script=True,
    always_on_top=True,
)

exe = EXE(
    pyz,
    a.scripts,
    splash,
    splash.binaries,
    a.binaries,
    a.datas,
    [],
    name='XVidGrab-Desktop',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon='icons/icon.ico',
)
