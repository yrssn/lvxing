# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

desktop = Path(SPECPATH)
worker = desktop.parent / "browser-worker"

# Playwright's PyInstaller hook includes its matching Node driver. System
# Chrome/Edge is selected at runtime; no user browser profiles are bundled.
analysis = Analysis(
    [str(desktop / "main.py")],
    pathex=[str(worker), str(desktop)],
    hiddenimports=["local_client", "app", "playwright.async_api"],
    excludes=["tkinter", "PyQt5.QtWebEngineWidgets", "pytest"],
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz, analysis.scripts, analysis.binaries, analysis.datas, [],
    name="XiamenLocalCollector", console=False, upx=False,
)
