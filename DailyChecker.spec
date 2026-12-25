# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir（目录分发）打包配置 · 日常检查器。

v1.7.34 起由 onefile 改为 onedir：产出 dist\DailyChecker\DailyChecker.exe +
_internal\（DLL / PYD / assets）。启动时不再解压单文件；部署时 exe 与 _internal\
必须同级。关闭 UPX（避免加载 DLL 时二次解压）。
"""

a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=[],
    datas=[('assets', 'assets')],
    hiddenimports=[],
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
    [],
    exclude_binaries=True,
    name='DailyChecker',
    icon=['assets/icon.ico'],
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    contents_directory='_internal',
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='DailyChecker',
)
