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
    # v1.10.53：程序必须管理员运行——exe 内嵌清单要求提权（启动即弹 UAC，
    # 结束进程 / 关闭 MuMu 设备 / 停止 ACE 服务与驱动等操作全部以管理员身份执行）
    uac_admin=True,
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
