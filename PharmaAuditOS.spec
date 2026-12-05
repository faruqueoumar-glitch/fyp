# -*- mode: python ; coding: utf-8 -*-
import os, sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

sys.path.insert(0, os.getcwd())
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "src.settings.dev")

def collect_clean_tree(folder):
    items = []
    base = Path(folder)
    if not base.exists():
        return items
    for p in base.rglob("*"):
        if not p.is_file():
            continue
        low = p.name.lower()
        if "__pycache__" in p.parts or low.endswith((".pyc", ".pyo", ".bak", ".bak_sync")) or "db.sqlite3" in low:
            continue
        items.append((str(p), str(p.parent)))
    return items

datas = (
    collect_clean_tree("app")
    + collect_clean_tree("src")
    + collect_clean_tree("notifications")
    + collect_clean_tree("build_assets")
)
binaries = []
hiddenimports = (
    [
        "waitress",
        "webview",
        "zeroconf",
        "whitenoise",
        "app.apps",
        "app.sync_engine",
        "app.sync_client",
        "app.sync_views",
        "src.settings.dev",
        "src.settings.base",
        "src.urls",
        "src.wsgi",
    ]
    + collect_submodules("django")
    + collect_submodules("whitenoise")
    + collect_submodules("zeroconf")
    + collect_submodules("app")
    + collect_submodules("notifications")
    + collect_submodules("src")
)

for pkg in ("webview", "waitress"):
    tmp_ret = collect_all(pkg)
    datas += tmp_ret[0]
    binaries += tmp_ret[1]
    hiddenimports += tmp_ret[2]

a = Analysis(
    ["desktop_app.py"],
    pathex=[".", "src"],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PharmaAuditOS",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon="build_assets/app_icon.ico",
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="PharmaAuditOS",
)
