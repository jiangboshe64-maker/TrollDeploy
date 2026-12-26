# -*- mode: python ; coding: utf-8 -*-
"""
TrollDeploy.spec — TrollDeploy.exe 的 PyInstaller 打包配置（Windows CI 与本地 build.bat 共用）

为什么把参数从命令行搬进 spec：
  1. 启动崩溃根因：pyimg4/__init__.py 在 import 时执行
         __version__ = importlib.metadata.version("pyimg4")
     PyInstaller 默认只打包 .py/.pyc，不会收集依赖包的 .dist-info，
     于是冻结后的 exe 一 import pymobiledevice3.restore 就抛
     PackageNotFoundError: No package metadata was found for pyimg4。
     必须用 copy_metadata 把元数据一起打进去（本文件对所有已安装发行包统一复制）。
  2. 之前 build.bat 与 GitHub Actions 各自维护一长串命令行参数，改一处漏一处就会漂移；
     统一到本 spec 后两边只跑同一条命令。
  3. requirements 里 pymobiledevice3>=11.0 是浮动版本，新版本新增的模块不会出现在旧
     hidden-import 清单里，用 collect_submodules 自动收全 pymobiledevice3.services。
"""

import os
from importlib import metadata as importlib_metadata

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

ROOT = SPECPATH  # 本 spec 所在目录（即 troll-deploy-win/）

# ---------------------------------------------------------------------------
# 数据文件
# ---------------------------------------------------------------------------
# backend 源码作为兜底放进 _MEIPASS/backend（与 --add-data "backend;backend" 等价）
datas = [(os.path.join(ROOT, "backend"), "backend")]

# ---------------------------------------------------------------------------
# 关键修复：复制所有已安装发行包的 .dist-info 元数据
# ---------------------------------------------------------------------------
# 只复制 dist-info 目录（METADATA、entry_points 等文本），不复制包体，体积很小；
# 换来的是冻结环境里 importlib.metadata.version/distribution 对任意依赖都能查到，
# 以后 pymobiledevice3 或其依赖再引入「读取自身版本号」的代码也不会再崩。
# 必须在 Analysis 之前完成，datas 会被打进 onefile 的 _MEIPASS 根目录，
# 正好对应 sys.path 里的 _MEIPASS，importlib.metadata 才能按正常规则发现它。
_seen = set()
for _dist in importlib_metadata.distributions():
    _name = (_dist.metadata or {}).get("Name")
    if not _name or _name in _seen:
        continue
    _seen.add(_name)
    try:
        datas += copy_metadata(_name)
    except Exception:
        # 极少数只装了 egg-info 或元数据损坏的发行包，跳过即可，不影响打包
        pass

# ---------------------------------------------------------------------------
# 隐式导入
# ---------------------------------------------------------------------------
hiddenimports = [
    # Qt 绑定：PySide6 由 PyInstaller 自带 hook 处理，这里保留原有写法做兜底
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    # 自带的 sparserestore（通过 sys.path 注入 backend 目录后导入）
    "sparserestore",
    "sparserestore.backup",
    "sparserestore.mbdb",
    "trollstore_bulk",
    # 二维码：qrcode 内部按 backend 延迟 import qrcode.image.pil
    "qrcode",
    "qrcode.image.pil",
    "PIL.Image",
    "PIL.ImageDraw",
]

# pymobiledevice3 的 services 子包全量收集：它的版本未锁定（>=11.0），
# 不同版本内部导入链会变化（例如新版 mobilebackup2 会连带 import restore/pyimg4），
# 全量收进来避免升版后再出现 ModuleNotFoundError。
hiddenimports += collect_submodules("pymobiledevice3.services")
hiddenimports += collect_submodules("sparserestore")

# ---------------------------------------------------------------------------
# Analysis / PYZ / EXE（onefile + console，保持与之前 --onefile --console 一致）
# ---------------------------------------------------------------------------

a = Analysis(
    [os.path.join(ROOT, "troll_deploy.py")],
    pathex=[os.path.join(ROOT, "backend")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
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
    name="TrollDeploy",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
