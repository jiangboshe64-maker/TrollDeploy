#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TrollDeploy.exe — Windows 下批量安装 TrollStore + 分发 TrollFools / TouchDemo 的桌面工具

功能边界（先说清楚能做什么、不能做什么）：
  ✅ 全自动：检测 USB 设备、版本校验、替换 Tips.app 安装 TrollStore、重启、CSV 台账与失败重试
  ✅ 半自动：内置局域网 HTTP 服务托管 TrollFools.tipa / TouchDemo.ipa / libTTKAll.dylib，
             生成 apple-magnifier://install?url=... 一键安装链接和二维码，手机扫码点一下即装
  ❌ 做不到：PC 端静默把 TrollFools.tipa 装进手机（TrollStore 包必须由手机上的 TrollStore 注册），
             也做不到 PC 端直接注入 dylib（必须在手机的 TrollFools App 里点注入）

Windows 前置条件：
  1. Windows 10+ 且已安装 iTunes（提供 Apple Mobile Device Service / usbmuxd 驱动）
  2. 手机关闭「查找我的 iPhone」、解锁、点「信任此电脑」
  3. TrollStore 装好后，在 Settings 打开 URL Scheme Enabled 并点 Rebuild Now（否则扫码只打开放大器）

使用方式：
  双击 TrollDeploy.exe            -> GUI 模式
  TrollDeploy.exe --cli prepare   -> 命令行模式（与 trollstore_bulk.py 保持一致）
  TrollDeploy.exe --cli run --workers 4
  TrollDeploy.exe --cli serve --port 8000
"""

from __future__ import annotations

import argparse
import asyncio
import html
import io
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 数据目录与后端初始化（必须在 import backend 之前设置 TTK_DEPLOY_DIR）
# PyInstaller onefile 模式下 sys.executable 是 exe 本体，__file__ 在临时解压目录，
# 因此 Helper 缓存 / devices.csv / packages 都要落在 exe 所在目录。
# ---------------------------------------------------------------------------

def app_data_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


DATA_DIR = app_data_dir()
os.environ["TTK_DEPLOY_DIR"] = str(DATA_DIR)
# onefile 模式下后端模块被解压到 _MEIPASS/backend；源码模式则在 exe/py 同目录 backend/
if getattr(sys, "frozen", False):
    _meipass = Path(getattr(sys, "_MEIPASS", str(DATA_DIR)))
    sys.path.insert(0, str(_meipass / "backend"))
sys.path.insert(0, str(DATA_DIR / "backend"))

import requests  # noqa: E402
from PySide6.QtCore import QEvent, QObject, QThread, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QFont, QFontDatabase, QPixmap, QTextCursor  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import trollstore_bulk as backend  # noqa: E402

PACKAGES_DIR = DATA_DIR / "packages"
try:
    PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
except FileExistsError:
    pass
TROLLFOOLS_RELEASE_API = "https://api.github.com/repos/Lessica/TrollFools/releases/latest"

# ---------------------------------------------------------------------------
# 跨平台 UI 字体与配色（Windows 文字可见性加固）
#
# 这里刻意不依赖 Menlo / PingFang 等 macOS 专属字体：Windows 上缺失时 Qt 回退
# 到不含中文的默认等宽字体，会导致日志和标签显示为空白或方框。
# 全局 stylesheet 使用逗号分隔的字体栈，Qt 会依次挑选系统中已安装的字体。
# ---------------------------------------------------------------------------

UI_FONT_STACK = (
    '"Microsoft YaHei", "PingFang SC", "Hiragino Sans GB", '
    '"Noto Sans CJK SC", "SimHei", "Segoe UI", sans-serif'
)

APP_STYLESHEET = f"""
* {{
    font-family: {UI_FONT_STACK};
    font-size: 13px;
    color: #1f2329;
}}
QMainWindow, QDialog, QMenu {{
    background: #f5f6f8;
}}
QGroupBox {{
    background: #ffffff;
    border: 1px solid #e5e6eb;
    border-radius: 6px;
    margin-top: 14px;
    padding: 12px 10px 10px 10px;
    font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: #1f2329;
}}
QPushButton {{
    background: #f2f3f5;
    color: #1f2329;
    border: 1px solid #c9cdd4;
    border-radius: 4px;
    padding: 6px 12px;
    min-height: 22px;
}}
QPushButton:hover {{ background: #e5e6eb; }}
QPushButton:pressed {{ background: #d9dce1; }}
QPushButton:disabled {{
    background: #f2f3f5;
    color: #5f6773;
    border: 1px solid #e5e6eb;
}}
QPushButton#primary {{
    background: #165dff;
    color: #ffffff;
    border: 1px solid #165dff;
    font-weight: 600;
}}
QPushButton#primary:hover {{ background: #0e4ce0; }}
QPushButton#primary:disabled {{
    background: #c6d9ff;
    color: #1f2329;
    border: 1px solid #c6d9ff;
}}
QPushButton#success {{
    background: #187b2c;
    color: #ffffff;
    border: 1px solid #187b2c;
    font-weight: 600;
}}
QPushButton#success:hover {{ background: #0f6b24; }}
QPushButton#success:disabled {{
    background: #b7ebc6;
    color: #1f2329;
    border: 1px solid #b7ebc6;
}}
QPushButton#danger {{
    background: #d93636;
    color: #ffffff;
    border: 1px solid #d93636;
    font-weight: 600;
}}
QPushButton#danger:hover {{ background: #c9302c; }}
QPushButton#danger:disabled {{
    background: #fbd0cd;
    color: #1f2329;
    border: 1px solid #fbd0cd;
}}
QLineEdit, QSpinBox, QComboBox {{
    background: #ffffff;
    color: #1f2329;
    border: 1px solid #c9cdd4;
    border-radius: 4px;
    padding: 4px 6px;
    min-height: 22px;
    selection-background-color: #165dff;
    selection-color: #ffffff;
}}
QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{
    background: #f2f3f5;
    color: #4e5969;
}}
QTableWidget {{
    background: #ffffff;
    color: #1f2329;
    alternate-background-color: #fafbfc;
    gridline-color: #e5e6eb;
    border: 1px solid #e5e6eb;
}}
QHeaderView::section {{
    background: #f2f3f5;
    color: #1f2329;
    font-weight: 600;
    border: 0;
    border-bottom: 1px solid #c9cdd4;
    padding: 5px 6px;
}}
QTextEdit {{
    background: #ffffff;
    color: #1f2329;
    border: 1px solid #e5e6eb;
}}
QCheckBox {{ color: #1f2329; }}
QProgressBar {{
    background: #f2f3f5;
    color: #1f2329;
    border: 1px solid #e5e6eb;
    border-radius: 4px;
    text-align: center;
}}
QProgressBar::chunk {{ background: #165dff; }}
QMenu::item {{ padding: 6px 22px; color: #1f2329; }}
QMenu::item:selected {{ background: #165dff; color: #ffffff; }}
QToolTip {{ background: #1f2329; color: #ffffff; border: none; padding: 5px; }}
QFrame#qr_card {{
    background: #ffffff;
    border: 1px solid #c9cdd4;
    border-radius: 6px;
}}
QLabel#qr_caption {{ color: #1f2329; font-weight: 600; }}
QLabel#qr_placeholder {{
    background: #f2f3f5;
    color: #4e5969;
    border: 1px dashed #c9cdd4;
    border-radius: 4px;
}}
QLabel#qr_hint {{ color: #4e5969; font-size: 12px; }}
"""


def apply_ui_font(app: QApplication) -> str:
    """按平台挑选可用的中文字体并统一应用，保证 Windows 上标签/弹窗文字清晰可见。"""
    candidates = {
        "win32": ["Microsoft YaHei", "SimHei", "SimSun", "Segoe UI"],
        "darwin": ["PingFang SC", "Hiragino Sans GB", "Heiti SC", "Arial Unicode MS"],
    }.get(sys.platform, ["Noto Sans CJK SC", "WenQuanYi Micro Hei", "DejaVu Sans"])
    installed = set(QFontDatabase().families())
    chosen = next((f for f in candidates if f in installed), None)
    if chosen is None:
        chosen = QFont().family()
    font = QFont(chosen, 9)  # 9pt 在 Windows 125%/150% 缩放下仍清晰可读
    font.setStyleHint(QFont.SansSerif)
    app.setFont(font)
    # 把当前平台已安装的字体排到最前，避免 Qt 启动时扫描缺失字体别名
    stack = [f'"{chosen}"']
    stack += [f'"{f}"' for f in candidates if f in installed and f != chosen]
    stack.append("sans-serif")
    app.setStyleSheet(APP_STYLESHEET.replace(UI_FONT_STACK, ", ".join(stack)))
    return chosen


# ---------------------------------------------------------------------------
# 日志广播（HTTP 线程 / 工作线程 -> 主线程 UI）
# ---------------------------------------------------------------------------

class LogBus(QObject):
    message = Signal(str)


BUS = LogBus()


def log(msg: str) -> None:
    """线程安全地输出一行日志：控制台 + GUI 日志面板。"""
    line = f"[{backend.now_str()}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        # Windows GBK 控制台无法输出某些字符时降级为 ASCII，绝不影响 GUI 日志面板
        try:
            print(line.encode("ascii", errors="replace").decode("ascii"), flush=True)
        except Exception:
            pass
    BUS.message.emit(line)


# ---------------------------------------------------------------------------
# 局域网 HTTP 包分发服务
# ---------------------------------------------------------------------------

def get_lan_ips() -> list[str]:
    """
    获取本机局域网 IPv4，用于生成手机可访问的 IPA 直链。
    必须排除 127.x（回环）与 169.254.x（链路本地地址）：
    macOS/Windows 上默认出口有时落在 169.254，手机连同一 Wi-Fi 是访问不到的。
    """
    ips: set[str] = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # 不实际发包，只让系统选出默认出口网卡
        ip = s.getsockname()[0]
        if ip and not ip.startswith(("127.", "169.254.")):
            ips.add(ip)
        s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith(("127.", "169.254.")):
                ips.add(ip)
    except Exception:
        pass

    def priority(ip: str) -> tuple[int, str]:
        # 常见家用/办公网段排前面，其他私网其次
        if ip.startswith("192.168."):
            return (0, ip)
        if ip.startswith("10."):
            return (1, ip)
        if ip.startswith("172.") and 16 <= int(ip.split(".")[1]) <= 31:
            return (2, ip)
        return (3, ip)

    return sorted(ips, key=priority)


def qrcode_missing_hint() -> str:
    """缺少 qrcode 依赖时给用户的可执行提示（区分打包 exe 与源码运行）。"""
    if getattr(sys, "frozen", False):
        return '缺少 qrcode 依赖，请重新下载最新 TrollDeploy.exe'
    return f'缺少 qrcode 依赖，请执行: "{sys.executable}" -m pip install "qrcode[pil]"'


def ensure_qr_dependency() -> bool:
    """启动时预检二维码依赖；源码运行时缺失则用当前解释器尝试自动补装 qrcode[pil]。

    背景：macOS 上不同终端/启动方式命中的 python3 可能不同（如 /usr/bin/python3 与
    pyenv/conda 各有一套 site-packages），容易出现 PySide6 有而 qrcode 没有的情况；
    在真正需要生成二维码之前先补齐，避免点了「启动分发服务」才发现二维码出不来。
    """
    try:
        import qrcode  # noqa: F401
        return True
    except Exception as e:
        log(f"[启动] 当前解释器缺少 qrcode（{e}）: {sys.executable}")
    if getattr(sys, "frozen", False):
        log("[启动] 打包环境缺少 qrcode，请重新构建 exe（build.bat 已带 qrcode hidden-import）")
        return False
    log("[启动] 尝试自动安装 qrcode[pil] ...")
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pip", "install", "qrcode[pil]"],
            capture_output=True, text=True, timeout=120,
        )
    except Exception as e:
        log(f"[启动] qrcode 自动安装异常: {e}")
        return False
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
        log("[启动] qrcode 自动安装失败: " + " | ".join(tail))
        return False
    try:
        import qrcode  # noqa: F401
        log("[启动] qrcode 已安装，二维码功能可用")
        return True
    except Exception as e:
        log(f"[启动] qrcode 安装后仍无法导入: {e}")
        return False


def make_qr_png_bytes(text: str) -> bytes:
    """生成二维码 PNG 字节；桌面 UI 与手机分发页共用同一套生成逻辑。"""
    import qrcode

    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_qr_data_uri(text: str) -> str:
    """生成二维码 data URI；没装 qrcode 时静默降级为纯链接。"""
    try:
        import base64

        return "data:image/png;base64," + base64.b64encode(make_qr_png_bytes(text)).decode("ascii")
    except Exception:
        return ""


def make_qr_pixmap(text: str, size: int = 132) -> Optional[QPixmap]:
    """生成供 Qt 界面显示的二维码像素图；失败时返回 None 由界面降级为文字提示。"""
    try:
        pix = QPixmap()
        if not pix.loadFromData(make_qr_png_bytes(text), "PNG"):
            return None
        return pix.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    except Exception:
        return None


# Mach-O 文件头魔数：dylib 必须是这几种之一，防止把占位/误改的文本文件发到手机
_MACHO_MAGICS = {
    b"\xcf\xfa\xed\xfe",  # 64 位小端
    b"\xce\xfa\xed\xfe",  # 32 位小端
    b"\xfe\xed\xfa\xcf",  # 64 位大端
    b"\xfe\xed\xfa\xce",  # 32 位大端
    b"\xca\xfe\xba\xbe",  # 通用二进制（FAT）
    b"\xbe\xba\xfe\xca",  # 通用二进制（FAT，小端序）
}


def ipa_problem(path: Path) -> Optional[str]:
    """校验 IPA/tipa 是否具备 iOS 安装包结构（zip 根下必须有 Payload/<名称>.app/Info.plist）。

    TrollStore 解包后会到 Payload 下找 *.app，找不到就弹
    "Parse Error 301: Unable to locate app bundle inside the .IPA archive"。
    常见触发原因：文件只是 2 字节占位符（"PK"）、下载不完整，或打包时多套了一层目录。
    返回 None 表示结构正常；否则返回可直接展示给用户的原因文本。
    """
    try:
        size = path.stat().st_size
    except OSError as e:
        return f"无法读取文件：{e}"
    if size < 512:
        return f"文件只有 {size} 字节，是占位文件或下载不完整"
    if not zipfile.is_zipfile(path):
        return "不是有效的 IPA（不是 ZIP 压缩包）"
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    except (zipfile.BadZipFile, OSError) as e:
        return f"IPA 压缩包损坏：{e}"
    for name in names:
        parts = name.lstrip("./").split("/")
        # 只认最标准的 Payload/xxx.app/Info.plist，排除 __MACOSX 或多套一层的目录
        if (len(parts) == 3 and parts[0] == "Payload"
                and parts[1].lower().endswith(".app") and parts[2] == "Info.plist"):
            return None
    return "IPA 内缺少 Payload/xxx.app/Info.plist（打包目录层级不对）"


def dylib_problem(path: Path) -> Optional[str]:
    """校验 dylib 是否像真实的 Mach-O 动态库：防占位文件或误把 zip/文本改名后被下发。"""
    try:
        size = path.stat().st_size
    except OSError as e:
        return f"无法读取文件：{e}"
    if size < 1024:
        return f"文件只有 {size} 字节，是占位文件或下载不完整"
    try:
        with open(path, "rb") as fh:
            magic = fh.read(4)
    except OSError as e:
        return f"无法读取文件：{e}"
    if magic not in _MACHO_MAGICS:
        return "不是有效的 Mach-O 动态库（文件头不对）"
    return None


def render_index(port: int) -> str:
    """渲染手机端分发页：列出 packages 目录下的 IPA/tipa/dylib，附一键安装与二维码。"""
    ips = get_lan_ips()
    base_urls = [f"http://{ip}:{port}" for ip in ips] or [f"http://127.0.0.1:{port}"]
    primary = base_urls[0]

    cards = []
    files = sorted(
        (p for p in PACKAGES_DIR.iterdir() if p.is_file() and p.suffix.lower() in (".ipa", ".tipa", ".dylib")),
        key=lambda p: p.name.lower(),
    )
    if not files:
        cards.append(
            '<div class="empty">packages 目录还是空的。请点工具里的「下载 TrollFools.tipa」，'
            '并把 TouchDemo.ipa、libTTKAll.dylib 放进该目录。</div>'
        )

    for f in files:
        size_mb = f.stat().st_size / 1024 / 1024
        direct_url = f"{primary}/files/{urllib.parse.quote(f.name)}"
        suffix = f.suffix.lower()
        # 先校验包体结构：无效包（2 字节占位符、坏 zip、目录层级错）不再下发安装按钮，
        # 否则 TrollStore 会弹难懂的 Parse Error 301，用户根本不知道是文件本身有问题
        problem = ipa_problem(f) if suffix in (".ipa", ".tipa") else dylib_problem(f)
        if problem:
            cards.append(
                f'<div class="card card-bad"><div class="fname">{html.escape(f.name)}'
                f'<span class="size">{size_mb:.4f} MB / {f.stat().st_size} B</span></div>'
                f'<div class="badmsg">⚠ 这个包无法使用：{html.escape(problem)}<br/>'
                f'请用完整的原文件覆盖 packages 目录里的它：'
                f'{"IPA 内须为 Payload/xxx.app/Info.plist 结构" if suffix in (".ipa", ".tipa") else "须为 Mach-O arm64 dylib"}。</div>'
                f'<div class="url">{html.escape(direct_url)}</div></div>'
            )
            continue
        if suffix in (".ipa", ".tipa"):
            scheme_url = f"apple-magnifier://install?url={urllib.parse.quote(direct_url, safe=':/')}"
            qr = make_qr_data_uri(scheme_url)
            qr_html = f'<img class="qr" src="{qr}" alt="QR"/>' if qr else ""
            action = (
                f'<a class="btn" href="{html.escape(scheme_url)}">一键用 TrollStore 安装</a>'
                f'{qr_html}'
            )
            hint = "扫码或点按钮 -> 拉起 TrollStore 直接安装"
        else:
            qr = make_qr_data_uri(direct_url)
            qr_html = f'<img class="qr" src="{qr}" alt="QR"/>' if qr else ""
            action = f'<a class="btn btn-sub" href="{html.escape(direct_url)}">下载 dylib</a>{qr_html}'
            hint = "下载后在 TrollFools 的「从 URL 导入插件」中使用，或 AirDrop 到手机"
        cards.append(
            f'<div class="card"><div class="fname">{html.escape(f.name)}'
            f'<span class="size">{size_mb:.2f} MB</span></div>'
            f'<div class="hint">{hint}</div><div class="row">{action}</div>'
            f'<div class="url">{html.escape(direct_url)}</div></div>'
        )

    alt_ips = "".join(f"<li>{u}</li>" for u in base_urls)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>TrollDeploy 包分发</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Segoe UI",sans-serif;background:#f5f6f8;color:#1f2329;margin:0;padding:20px}}
h1{{font-size:20px;margin:0 0 8px}} .sub{{color:#4e5969;font-size:13px;margin-bottom:16px}}
.warn{{background:#fff7e6;border:1px solid #ffd591;padding:12px 14px;border-radius:8px;font-size:13px;line-height:1.7;margin-bottom:18px}}
.card{{background:#fff;border:1px solid #e5e6eb;border-radius:10px;padding:16px;margin-bottom:14px}}
.card-bad{{border-color:#f53f3f;background:#fff2f0}}
.badmsg{{color:#cb2634;font-size:13px;line-height:1.7;margin:8px 0 4px}}
.fname{{font-size:16px;font-weight:600}} .size{{color:#8f959e;font-size:12px;font-weight:400;margin-left:8px}}
.hint{{color:#4e5969;font-size:13px;margin:6px 0 12px}}
.row{{display:flex;align-items:center;gap:14px;flex-wrap:wrap}}
.btn{{display:inline-block;background:#165dff;color:#fff;padding:10px 16px;border-radius:6px;text-decoration:none;font-size:14px;font-weight:500}}
.btn-sub{{background:#187b2c}} .qr{{width:96px;height:96px;border:1px solid #e5e6eb;border-radius:4px}}
.url{{color:#8f959e;font-size:11px;word-break:break-all;margin-top:10px}}
.empty{{background:#fff;border:1px dashed #c9cdd4;border-radius:10px;padding:28px;text-align:center;color:#8f959e}}
ul{{margin:6px 0 0;padding-left:20px;font-size:12px;color:#4e5969}}
</style></head><body>
<h1>TrollDeploy 包分发</h1>
<div class="sub">手机需与电脑连同一个 Wi-Fi / 局域网</div>
<div class="warn"><b>首次使用请先设置：</b>TrollStore → Settings → 打开 <b>URL Scheme Enabled</b> → 弹窗点 <b>Rebuild Now</b>。
未开启时点一键安装只会打开系统「放大器」。<br/>
<b>安装 TrollStore 后必做：</b>点 <b>Install TrollStore</b>，再进 Settings → <b>Install Persistence Helper</b> → 选 Tips。<br/>
<b>注入 dylib：</b>装好 TrollFools 后，在 TrollFools 里选 TikTok → 注入 <code>libTTKAll.dylib</code> → 强杀重启 TikTok。
<ul>{alt_ips}</ul></div>
{''.join(cards)}
</body></html>"""


class PackageHandler(SimpleHTTPRequestHandler):
    """把 /files/<name> 映射到 packages 目录，/ 返回分发页。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(PACKAGES_DIR), **kwargs)

    def do_GET(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            body = render_index(self.server.server_port).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/files/"):
            # SimpleHTTPRequestHandler 会做路径穿越校验与 MIME/Range 处理
            self.path = "/" + path[len("/files/"):]
        super().do_GET()

    def log_message(self, fmt: str, *args: Any) -> None:
        log(f"[HTTP] {self.address_string()} - {fmt % args}")


class PackageServer:
    """HTTP 服务包装：绑定成功 + 线程存活 + 实测可连接，三者齐备才算启动成功。

    只有启动成功后才会写入 self._url；界面上的地址标签、二维码、复制链接
    全部读这一份快照，未启动（或启动失败）时一律为空，天然杜绝提前生成二维码。
    """

    def __init__(self, port: int = 8000) -> None:
        self.port = port
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self._url: str = ""

    @staticmethod
    def _format_url(port: int) -> str:
        ips = get_lan_ips()
        host = ips[0] if ips else "127.0.0.1"
        return f"http://{host}:{port}/"

    def start(self) -> str:
        if self.httpd:
            return self.url()
        httpd: Optional[ThreadingHTTPServer] = None
        thread: Optional[threading.Thread] = None
        try:
            httpd = ThreadingHTTPServer(("0.0.0.0", self.port), PackageHandler)
            bound_port = int(httpd.server_address[1])
            thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="pkg-http")
            thread.start()
            # 探活：线程还活着且本机能真实建立 TCP 连接，才认定启动成功
            self._wait_until_serving(thread, bound_port)
        except Exception:
            # 启动失败必须回收半成品：不能留下 httpd/线程，否则界面会误判为已启动而提前生成二维码
            if httpd is not None:
                if thread is not None and thread.is_alive():
                    try:
                        httpd.shutdown()
                    except Exception:
                        pass
                try:
                    httpd.server_close()
                except Exception:
                    pass
            raise
        # 全部成功后才对外暴露状态
        self.httpd = httpd
        self.thread = thread
        self.port = bound_port
        self._url = self._format_url(bound_port)
        log(f"[HTTP] 分发服务已启动: {self._url}（packages: {PACKAGES_DIR}）")
        return self._url

    @staticmethod
    def _wait_until_serving(thread: threading.Thread, port: int, timeout: float = 2.0) -> None:
        """轮询直到服务可连接；超时或线程提前退出抛异常，由 start() 回滚。"""
        deadline = time.monotonic() + timeout
        last_err: Optional[Exception] = None
        while time.monotonic() < deadline:
            if not thread.is_alive():
                raise RuntimeError("分发服务线程意外退出")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    return
            except OSError as e:
                last_err = e
                time.sleep(0.05)
        raise RuntimeError(f"端口 {port} 未就绪: {last_err}")

    def stop(self) -> None:
        httpd = self.httpd
        # 先清状态再关服务：关闭过程中界面刷新也不会再认为服务在运行
        self.httpd = None
        self.thread = None
        self._url = ""
        if httpd:
            try:
                httpd.shutdown()
            finally:
                httpd.server_close()
            log("[HTTP] 分发服务已停止")

    def url(self) -> str:
        """返回启动成功时快照的访问地址；未启动/启动失败返回空串（调用方据此不生成二维码）。"""
        return self._url


# ---------------------------------------------------------------------------
# 后台工作线程
# ---------------------------------------------------------------------------

class RefreshWorker(QThread):
    """并发探测 USB 设备：UDID、iOS 版本、是否支持、是否已信任电脑。"""

    row = Signal(dict)
    finished_scan = Signal(int)

    def run(self) -> None:
        devices = backend.list_usb_devices()
        ledger = {r.get("udid", "").lower(): r for r in backend.read_ledger()}

        async def probe(udid: str) -> tuple[str, str, str]:
            from pymobiledevice3.lockdown import create_using_usbmux

            lockdown = await backend.maybe_await(create_using_usbmux(serial=udid, pair_timeout=2))
            dc = await backend.maybe_await(lockdown.get_value(key="DeviceClass"))
            bv = await backend.maybe_await(lockdown.get_value(key="BuildVersion"))
            return str(dc), str(bv), str(lockdown.product_version)

        def check_one(dev: Any) -> dict[str, str]:
            udid = backend.udid_of(dev)
            rec = ledger.get(udid.lower(), {})
            info = {
                "udid": udid,
                "label": rec.get("label") or backend.field_of(dev, "DeviceName"),
                "host_app": rec.get("host_app") or backend.DEFAULT_HOST_APP,
                "stage": rec.get("stage") or backend.STAGE_PENDING,
                "error": rec.get("error") or "",
                "version": "",
                "supported": "未知",
                "trusted": "未信任",
            }
            try:
                dc, bv, ver = asyncio.run(probe(udid))
                ok, label = backend.is_supported_version(dc, bv, ver)
                info.update(version=label, supported="支持" if ok else "不支持", trusted="已信任")
            except Exception as e:
                msg = str(e)
                if "Trust dialog" in msg or "PairingDialogResponsePending" in type(e).__name__:
                    info["error"] = "请在手机点「信任此电脑」"
                elif info["error"]:
                    pass
                else:
                    info["error"] = msg[:120]
            return info

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(devices)))) as pool:
            for fut in as_completed([pool.submit(check_one, d) for d in devices]):
                self.row.emit(fut.result())
        self.finished_scan.emit(len(devices))


class InstallWorker(QThread):
    """批量执行 TrollStore 安装，每台结果实时回传主线程。"""

    result = Signal(str, bool, str, str)
    finished_all = Signal(int, int)

    def __init__(
        self,
        udids: list[str],
        helper: bytes,
        host_app: str,
        workers: int,
        pair_timeout: float,
        dry_run: bool = False,
    ) -> None:
        super().__init__()
        self.udids = udids
        self.helper = helper
        self.host_app = host_app
        self.workers = workers
        self.pair_timeout = pair_timeout
        self.dry_run = dry_run
        self._stop = threading.Event()

    def cancel(self) -> None:
        self._stop.set()

    def run(self) -> None:
        ok_cnt = fail_cnt = 0

        def one(udid: str) -> None:
            if self._stop.is_set():
                return
            short = udid[:8]
            log(f"[{short}] 开始安装 TrollStore（dry_run={self.dry_run}）")
            try:
                stage = backend.install_trollstore_on_device(
                    udid, self.helper, self.host_app,
                    dry_run=self.dry_run, pair_timeout=self.pair_timeout,
                )
                backend.update_row(udid, stage=stage, error="")
                log(f"[{short}] ✓ 替换完成并重启，等待人工点 Install TrollStore + Persistence Helper")
                self.result.emit(udid, True, stage, "")
            except Exception as e:
                reason = str(e).strip() or e.__class__.__name__
                backend.update_row(udid, stage=backend.STAGE_FAILED, error=reason[:500])
                log(f"[{short}] ✗ 失败: {reason}")
                self.result.emit(udid, False, backend.STAGE_FAILED, reason)

        with ThreadPoolExecutor(max_workers=max(1, self.workers)) as pool:
            futs = [pool.submit(one, u) for u in self.udids]
            for fut in as_completed(futs):
                try:
                    fut.result()
                except Exception as e:
                    log(f"[worker] 异常: {e}")
        # 统计最终台账
        rows = {r.get("udid", "").lower(): r for r in backend.read_ledger()}
        for u in self.udids:
            st = rows.get(u.lower(), {}).get("stage")
            if st == backend.STAGE_RESTORED:
                ok_cnt += 1
            elif st == backend.STAGE_FAILED:
                fail_cnt += 1
        self.finished_all.emit(ok_cnt, fail_cnt)


class FetchTrollFoolsWorker(QThread):
    """从 GitHub latest release 下载 TrollFools.tipa 到 packages 目录。"""

    done = Signal(bool, str)

    def run(self) -> None:
        try:
            log("[下载] 查询 TrollFools 最新 release ...")
            resp = requests.get(TROLLFOOLS_RELEASE_API, timeout=30)
            resp.raise_for_status()
            asset = next(
                (a for a in resp.json().get("assets", []) if a["name"].lower().endswith(".tipa")),
                None,
            )
            if not asset:
                raise RuntimeError("release 中未找到 .tipa 资产")
            url = asset["browser_download_url"]
            log(f"[下载] {url}")
            r = requests.get(url, timeout=180, stream=True)
            r.raise_for_status()
            target = PACKAGES_DIR / "TrollFools.tipa"
            tmp = target.with_suffix(".tipa.tmp")
            with tmp.open("wb") as f:
                for chunk in r.iter_content(1024 * 256):
                    if chunk:
                        f.write(chunk)
            os.replace(tmp, target)
            msg = f"已下载 {target.name} ({target.stat().st_size / 1024 / 1024:.2f} MB)"
            log(f"[下载] ✓ {msg}")
            self.done.emit(True, msg)
        except Exception as e:
            msg = f"下载失败: {e}"
            log(f"[下载] ✗ {msg}")
            self.done.emit(False, msg)


class FetchHelperWorker(QThread):
    """手动刷新 PersistenceHelper_Embedded 到本地缓存。"""

    done = Signal(bool, str)

    def run(self) -> None:
        try:
            log("[Helper] 从 GitHub 拉取 PersistenceHelper_Embedded ...")
            resp = requests.get(backend.HELPER_URL, timeout=60)
            resp.raise_for_status()
            data = resp.content
            if len(data) < 1024:
                raise RuntimeError(f"文件异常小（{len(data)} B）")
            tmp = backend.HELPER_FILE.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, backend.HELPER_FILE)
            msg = f"Helper 已更新（{len(data)} B）"
            log(f"[Helper] ✓ {msg}")
            self.done.emit(True, msg)
        except Exception as e:
            msg = f"Helper 下载失败: {e}"
            log(f"[Helper] ✗ {msg}")
            self.done.emit(False, msg)


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------

COLUMNS = ["UDID", "设备名", "iOS 版本", "支持", "信任", "阶段", "备注"]

STAGE_ORDER = {
    backend.STAGE_PENDING: 0,
    backend.STAGE_RESTORED: 1,
    backend.STAGE_DONE: 2,
    backend.STAGE_FAILED: 3,
}


class MainWindow(QMainWindow):
    TABLE_HEADERS = COLUMNS

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("TrollDeploy — 批量安装 TrollStore / 分发 TrollFools")
        # Windows 笔记本常见 1366x768 / 高 DPI 缩放，窗口按可用屏幕自适应，避免底部内容被裁切
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        w = min(1280, max(1180, (avail.width() - 40) if avail else 1280))
        h = min(860, max(740, (avail.height() - 60) if avail else 860))
        self.resize(w, h)
        self.setMinimumSize(1180, 740)
        self.server = PackageServer(8000)
        self.scan_worker: Optional[QThread] = None
        self.install_worker: Optional[InstallWorker] = None
        self.fetch_worker: Optional[QThread] = None
        self.device_rows: dict[str, dict[str, str]] = {}
        self.checked_udids: set[str] = set()
        self._qr_png = b""
        self._build_ui()
        BUS.message.connect(self.append_log)
        self.auto_timer = QTimer(self)
        self.auto_timer.setInterval(8000)
        self.auto_timer.timeout.connect(self.refresh_devices)
        self.refresh_devices()
        self.append_log(f"[{backend.now_str()}] 数据目录: {DATA_DIR}")
        self.append_log(f"[{backend.now_str()}] Windows 端需已安装 iTunes（提供 usbmuxd 驱动）")

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        v = QVBoxLayout(root)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(8)

        # 顶部状态条
        top = QHBoxLayout()
        self.lbl_helper = QLabel()
        self.btn_refresh_helper = QPushButton("更新 Helper")
        self.btn_refresh_helper.setToolTip("从 GitHub 重新下载 PersistenceHelper_Embedded")
        ips = get_lan_ips()
        self.lbl_lan = QLabel(f"局域网 IP: {ips[0] if ips else '未检测到'}")
        if len(ips) > 1:
            self.lbl_lan.setToolTip("全部网卡地址：\n" + "\n".join(ips))
        self.btn_guide = QPushButton("操作指引")
        top.addWidget(self.lbl_helper)
        top.addWidget(self.btn_refresh_helper)
        top.addWidget(QLabel("  |  "))
        top.addWidget(self.lbl_lan)
        top.addStretch()
        top.addWidget(self.btn_guide)
        v.addLayout(top)

        # 四步流程条：根据台账状态自动高亮
        step_row = QHBoxLayout()
        self.step_labels: list[QLabel] = []
        for text in ("① 连接 USB / 信任电脑", "② 批量替换 Tips 装 TrollStore",
                     "③ 手机点 Install TrollStore + Persistence Helper",
                     "④ 启动分发服务装包 / TrollFools 注入 dylib"):
            lbl = QLabel(text)
            lbl.setProperty("raw_text", text)
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setStyleSheet(
                "background:#f2f3f5;color:#4e5969;padding:5px 8px;"
                "border-radius:4px;font-size:13px"
            )
            step_row.addWidget(lbl, stretch=1)
            self.step_labels.append(lbl)
        v.addLayout(step_row)
        self.lbl_stats = QLabel("统计：加载中 ...")
        self.lbl_stats.setStyleSheet("color:#1f2329;font-size:13px;font-weight:600")
        v.addWidget(self.lbl_stats)

        # 设备表
        tbl_box = QGroupBox("设备列表（勾选要操作的设备；右键单行可单独操作）")
        tbl_v = QVBoxLayout(tbl_box)
        tb_bar = QHBoxLayout()
        self.btn_refresh = QPushButton("刷新设备")
        self.chk_auto = QCheckBox("自动刷新")
        self.chk_auto.setToolTip("每 8 秒自动扫描 USB 设备")
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("搜索 UDID / 设备名 / 备注 ...")
        self.ed_search.setFixedWidth(220)
        self.cb_stage_filter = QComboBox()
        self.cb_stage_filter.addItem("全部阶段", "")
        for text, val in (("待处理", backend.STAGE_PENDING), ("已替换", backend.STAGE_RESTORED),
                          ("已完成", backend.STAGE_DONE), ("失败", backend.STAGE_FAILED)):
            self.cb_stage_filter.addItem(text, val)
        for w in (self.btn_refresh, self.chk_auto, self.ed_search, self.cb_stage_filter):
            tb_bar.addWidget(w)
        tb_bar.addStretch()
        self.lbl_dev_count = QLabel("在线 0 台")
        tb_bar.addWidget(self.lbl_dev_count)
        tbl_v.addLayout(tb_bar)

        tb_bar2 = QHBoxLayout()
        self.btn_select_all = QPushButton("全选 / 反选")
        self.btn_import = QPushButton("导入台账 CSV")
        self.btn_export = QPushButton("导出台账 CSV")
        self.cb_stage = QComboBox()
        for text, val in (("待处理", backend.STAGE_PENDING), ("已替换", backend.STAGE_RESTORED),
                          ("已完成", backend.STAGE_DONE), ("失败", backend.STAGE_FAILED)):
            self.cb_stage.addItem(text, val)
        self.btn_mark_selected = QPushButton("标记选中阶段")
        self.btn_retry_failed = QPushButton("仅重试失败")
        self.btn_clear_error = QPushButton("清除选中错误")
        for w in (self.btn_select_all, self.btn_import, self.btn_export, self.cb_stage,
                  self.btn_mark_selected, self.btn_retry_failed, self.btn_clear_error):
            tb_bar2.addWidget(w)
        tb_bar2.addStretch()
        tbl_v.addLayout(tb_bar2)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(self.TABLE_HEADERS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for c in range(1, len(COLUMNS)):
            self.table.horizontalHeader().setSectionResizeMode(c, QHeaderView.ResizeToContents)
        self.table.setColumnWidth(0, 260)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(30)
        # 保证在 1366x768 笔记本上也能同时看到多行设备，不被日志区挤成一行
        self.table.setMinimumHeight(145)
        tbl_v.addWidget(self.table)
        v.addWidget(tbl_box, stretch=4)

        # 操作区：左右两栏
        ops = QHBoxLayout()
        box_install = QGroupBox("① 安装 TrollStore（PC 全自动）")
        form = QFormLayout(box_install)
        self.ed_host = QLineEdit(backend.DEFAULT_HOST_APP)
        self.ed_workers = QSpinBox()
        self.ed_workers.setRange(1, 16)
        self.ed_workers.setValue(4)
        self.ed_pair_timeout = QSpinBox()
        self.ed_pair_timeout.setRange(1, 60)
        self.ed_pair_timeout.setValue(8)
        self.chk_dry_run = QCheckBox("仅检查不写入（dry-run）")
        form.addRow("宿主系统 App:", self.ed_host)
        form.addRow("并发数:", self.ed_workers)
        form.addRow("信任等待(秒):", self.ed_pair_timeout)
        form.addRow("", self.chk_dry_run)
        btn_row = QHBoxLayout()
        self.btn_install_sel = QPushButton("安装选中")
        self.btn_install_sel.setObjectName("primary")
        self.btn_install_all = QPushButton("安装全部待处理")
        self.btn_stop_install = QPushButton("停止")
        self.btn_stop_install.setEnabled(False)
        for b in (self.btn_install_sel, self.btn_install_all, self.btn_stop_install):
            btn_row.addWidget(b)
        form.addRow(btn_row)
        ops.addWidget(box_install, stretch=1)

        box_dist = QGroupBox("② 分发 TrollFools / TouchDemo / dylib（手机点一下）")
        dist_outer = QHBoxLayout(box_dist)
        dist_outer.setContentsMargins(0, 0, 0, 0)
        dist_v = QVBoxLayout()
        dist_v.setContentsMargins(0, 0, 0, 0)
        dist_v.setSpacing(2)
        port_row = QHBoxLayout()
        port_row.addWidget(QLabel("端口:"))
        self.ed_port = QSpinBox()
        self.ed_port.setRange(1024, 65535)
        self.ed_port.setValue(8000)
        self.btn_server = QPushButton("启动分发服务")
        self.btn_server.setObjectName("success")
        port_row.addWidget(self.ed_port)
        port_row.addWidget(self.btn_server)
        port_row.addStretch()
        dist_v.addLayout(port_row)

        btn_row2 = QHBoxLayout()
        self.btn_fetch_tf = QPushButton("下载 TrollFools.tipa")
        self.btn_import_pkg = QPushButton("导入 IPA / dylib")
        self.btn_open_pkg = QPushButton("打开 packages")
        self.btn_copy_url = QPushButton("复制手机访问地址")
        for b in (self.btn_fetch_tf, self.btn_import_pkg, self.btn_open_pkg, self.btn_copy_url):
            btn_row2.addWidget(b)
        dist_v.addLayout(btn_row2)

        btn_row3 = QHBoxLayout()
        self.btn_open_page = QPushButton("在电脑打开分发页")
        self.btn_copy_scheme = QPushButton("复制一键安装链接")
        self.btn_save_qr = QPushButton("保存二维码")
        self.btn_save_qr.setEnabled(False)
        for b in (self.btn_open_page, self.btn_copy_scheme, self.btn_save_qr):
            btn_row3.addWidget(b)
        btn_row3.addStretch()
        dist_v.addLayout(btn_row3)

        self.lbl_server_url = QLabel("手机访问地址：未启动")
        self.lbl_server_url.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_server_url.setMaximumHeight(18)
        self.lbl_server_url.setStyleSheet("color:#0b4fd9;font-weight:600;font-size:13px")
        self.lbl_pkg_check = QLabel()
        self.lbl_pkg_check.setMaximumHeight(18)
        self.lbl_pkg = QLabel()
        self.lbl_pkg.setWordWrap(True)
        self.lbl_pkg.setMaximumHeight(18)
        self.lbl_pkg.setStyleSheet("color:#4e5969;font-size:13px")
        dist_v.addWidget(self.lbl_server_url)
        dist_v.addWidget(self.lbl_pkg_check)
        dist_v.addWidget(self.lbl_pkg)
        dist_v.addStretch()
        dist_outer.addLayout(dist_v, stretch=1)

        # 二维码卡片：服务启动后直接扫码进入分发页，无需手输 IP
        qr_card = QFrame()
        qr_card.setObjectName("qr_card")
        qr_card.setFixedWidth(156)
        qr_card.setMinimumHeight(168)
        qr_v = QVBoxLayout(qr_card)
        qr_v.setContentsMargins(6, 6, 6, 6)
        qr_v.setSpacing(3)
        self.lbl_qr_caption = QLabel("扫码进入分发页")
        self.lbl_qr_caption.setObjectName("qr_caption")
        self.lbl_qr_caption.setAlignment(Qt.AlignCenter)
        self.lbl_qr = QLabel()
        self.lbl_qr.setFixedSize(116, 116)
        self.lbl_qr.setAlignment(Qt.AlignCenter)
        self.lbl_qr.setObjectName("qr_placeholder")
        self.lbl_qr.setCursor(Qt.PointingHandCursor)
        self.lbl_qr.setToolTip("点击放大二维码（需先启动分发服务）")
        self.lbl_qr_hint = QLabel("启动分发服务后显示二维码")
        self.lbl_qr_hint.setObjectName("qr_hint")
        self.lbl_qr_hint.setAlignment(Qt.AlignCenter)
        qr_v.addWidget(self.lbl_qr_caption)
        qr_v.addWidget(self.lbl_qr, alignment=Qt.AlignCenter)
        qr_v.addWidget(self.lbl_qr_hint)
        qr_v.addStretch()
        dist_outer.addWidget(qr_card)
        ops.addWidget(box_dist, stretch=2)
        v.addLayout(ops)

        # 日志
        log_box = QGroupBox("运行日志")
        log_v = QVBoxLayout(log_box)
        log_bar = QHBoxLayout()
        self.btn_clear_log = QPushButton("清空日志")
        self.btn_save_log = QPushButton("保存日志")
        log_bar.addStretch()
        log_bar.addWidget(self.btn_clear_log)
        log_bar.addWidget(self.btn_save_log)
        log_v.addLayout(log_bar)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        # 不再指定 Menlo（macOS 专属，Windows 缺失时中文可能不显示），继承全局中文字体栈
        log_v.addWidget(self.progress)
        log_v.addWidget(self.txt_log)
        v.addWidget(log_box, stretch=1)

        # 信号绑定
        self.btn_refresh_helper.clicked.connect(self.refresh_helper)
        self.btn_guide.clicked.connect(self.show_guide)
        self.btn_refresh.clicked.connect(self.refresh_devices)
        self.chk_auto.toggled.connect(self.toggle_auto_refresh)
        self.ed_search.textChanged.connect(self._render_table)
        self.cb_stage_filter.currentIndexChanged.connect(self._render_table)
        self.table.itemChanged.connect(self.on_item_changed)
        self.table.customContextMenuRequested.connect(self.show_table_menu)
        self.btn_select_all.clicked.connect(self.toggle_select_all)
        self.btn_import.clicked.connect(self.import_ledger)
        self.btn_export.clicked.connect(self.export_ledger)
        self.btn_mark_selected.clicked.connect(self.mark_selected)
        self.btn_retry_failed.clicked.connect(self.retry_failed)
        self.btn_clear_error.clicked.connect(self.clear_selected_error)
        self.btn_install_sel.clicked.connect(lambda: self.start_install())
        self.btn_install_all.clicked.connect(lambda: self.start_install(all_pending=True))
        self.btn_stop_install.clicked.connect(self.stop_install)
        self.btn_server.clicked.connect(self.toggle_server)
        self.btn_open_page.clicked.connect(self.open_server_page)
        self.btn_fetch_tf.clicked.connect(self.fetch_trollfools)
        self.btn_import_pkg.clicked.connect(self.import_packages)
        self.btn_open_pkg.clicked.connect(self.open_packages_dir)
        self.btn_copy_url.clicked.connect(self.copy_server_url)
        self.btn_copy_scheme.clicked.connect(self.copy_install_scheme)
        self.lbl_qr.installEventFilter(self)
        self.btn_save_qr.clicked.connect(self.save_qr)
        self.btn_clear_log.clicked.connect(lambda: self.txt_log.clear())
        self.btn_save_log.clicked.connect(self.save_log)
        self._update_helper_label()
        self.update_pkg_label()

    # --- UI 辅助 ---

    def _update_helper_label(self) -> None:
        if backend.HELPER_FILE.exists():
            self.lbl_helper.setText(f"Helper 已缓存 ✓ ({backend.HELPER_FILE.stat().st_size} B)")
        else:
            self.lbl_helper.setText("Helper 未缓存（首次安装时自动下载）")

    def update_pkg_label(self) -> None:
        paths = {p.name.lower(): p for p in PACKAGES_DIR.iterdir()
                 if p.is_file() and p.suffix.lower() in (".ipa", ".tipa", ".dylib")}
        files = {k: v.name for k, v in paths.items()}
        self.lbl_pkg.setText("packages: " + (", ".join(files.values()) if files else "空（点「下载 TrollFools.tipa」或「导入 IPA / dylib」）"))
        checks = []
        for need in ("trollfools.tipa", "touchdemo.ipa", "libttkall.dylib"):
            p = paths.get(need)
            if p is None:
                checks.append(f"✗ {need}")
                continue
            # 存在≠可用：占位文件/损坏包要在界面上直接标出来，避免手机端报 Parse Error 才回头查
            problem = ipa_problem(p) if p.suffix.lower() in (".ipa", ".tipa") else dylib_problem(p)
            checks.append(f"⚠ {need}(无效)" if problem else f"✓ {need}")
        self.lbl_pkg_check.setText("必需包：" + "   ".join(checks))
        self.update_server_url_label()

    def update_server_url_label(self) -> None:
        # url() 仅在服务启动成功后才有值；未启动/启动失败返回空串
        url = self.server.url()
        self.lbl_server_url.setText(
            f"手机访问地址：{url}" if url else "手机访问地址：未启动（点「启动分发服务」）"
        )
        # 二维码与地址同源：只认启动成功后的地址，没有地址就清空二维码
        self.update_qr(url)

    def update_qr(self, url: str = "") -> None:
        """按当前分发地址刷新二维码；未启动或缺少 qrcode 时降级为文字提示。"""
        self._qr_png = b""
        self.lbl_qr.setPixmap(QPixmap())
        self.btn_save_qr.setEnabled(False)
        if url:
            try:
                png = make_qr_png_bytes(url)
                pix = QPixmap()
                if pix.loadFromData(png, "PNG"):
                    self._qr_png = png
                    self.lbl_qr.setPixmap(
                        pix.scaled(110, 110, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    )
                    self.lbl_qr.setObjectName("qr_display")
                    self.lbl_qr.setToolTip("点击放大二维码")
                    self.lbl_qr_hint.setText("手机扫码直达分发页")
                    self.btn_save_qr.setEnabled(True)
                else:
                    self.lbl_qr_hint.setText("二维码生成失败\n请手动输入上方地址")
            except ImportError as e:
                log(f"[分发] 二维码生成失败: {e}；{qrcode_missing_hint()}")
                self.lbl_qr.setObjectName("qr_placeholder")
                self.lbl_qr_hint.setText("缺少 qrcode 依赖\n请手动输入上方地址")
            except Exception as e:
                log(f"[分发] 二维码生成失败: {e}")
                self.lbl_qr_hint.setText("二维码生成失败\n请手动输入上方地址")
        else:
            self.lbl_qr.setObjectName("qr_placeholder")
            self.lbl_qr.setToolTip("启动分发服务后可点击放大二维码")
            self.lbl_qr_hint.setText("启动分发服务后显示二维码")
        self.lbl_qr.style().unpolish(self.lbl_qr)
        self.lbl_qr.style().polish(self.lbl_qr)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is self.lbl_qr and event.type() == QEvent.MouseButtonPress and self._qr_png:
            self.show_qr_large()
            return True
        return super().eventFilter(obj, event)

    def show_qr_large(self) -> None:
        """放大显示二维码，方便投屏或贴到工位给多台手机依次扫码。"""
        if not self._qr_png:
            return
        pix = QPixmap()
        if not pix.loadFromData(self._qr_png, "PNG"):
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("分发页二维码")
        d = QVBoxLayout(dlg)
        d.setContentsMargins(16, 14, 16, 14)
        title = QLabel("手机连同一 Wi-Fi，用相机或 Safari 扫码进入分发页")
        title.setAlignment(Qt.AlignCenter)
        qr_lbl = QLabel()
        qr_lbl.setPixmap(pix.scaled(300, 300, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        qr_lbl.setAlignment(Qt.AlignCenter)
        url_lbl = QLabel(self.server.url())
        url_lbl.setAlignment(Qt.AlignCenter)
        url_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        url_lbl.setStyleSheet("color:#0b4fd9;font-weight:600")
        btn = QPushButton("关闭")
        btn.clicked.connect(dlg.accept)
        for w in (title, qr_lbl, url_lbl, btn):
            d.addWidget(w, alignment=Qt.AlignCenter)
        dlg.exec()

    def save_qr(self) -> None:
        if not self._qr_png:
            QMessageBox.information(self, "提示", "请先启动分发服务，再保存二维码")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "保存分发页二维码", str(DATA_DIR / "TrollDeploy-QR.png"), "PNG 图片 (*.png)"
        )
        if not path:
            return
        Path(path).write_bytes(self._qr_png)
        log(f"[分发] 已保存二维码: {path}")

    def append_log(self, text: str) -> None:
        self.txt_log.append(text)
        self.txt_log.moveCursor(QTextCursor.End)

    def show_guide(self) -> None:
        """把命令行/手工步骤全部做成界面指引，新手照着点即可。"""
        QMessageBox.information(
            self,
            "操作指引（50 台批量流程）",
            "① 前置：Windows 装 iTunes；50 台统一关闭「查找我的 iPhone」、解锁亮屏、点「信任此电脑」、关自动更新。\n\n"
            "② 安装 TrollStore：点「刷新设备」→ 勾选设备（或「全选」）→ 点「安装选中」。\n"
            "   失败的机器可直接点「仅重试失败」，无需重跑全部。\n\n"
            "③ 每台手机必点的两步（PC 无法代点）：\n"
            "   Tips → Install TrollStore\n"
            "   TrollStore → Settings → Install Persistence Helper → 选 Tips\n"
            "   完成后在表格勾选这些机器，选「已完成」→「标记选中阶段」。\n\n"
            "④ 分发装包：点「下载 TrollFools.tipa」并用「导入 IPA / dylib」加入 TouchDemo.ipa、libTTKAll.dylib，"
            "再点「启动分发服务」。\n"
            "   首次每台手机先在 TrollStore → Settings 打开 URL Scheme Enabled → Rebuild Now。\n"
            "   手机连同一 Wi-Fi，直接扫右侧二维码即可进入分发页（也可点「保存二维码」打印贴工位）；\n"
            "   进入分发页后点对应包的一键安装，或扫包上的二维码。\n\n"
            "⑤ 注入 dylib：手机上打开 TrollFools → 选 TikTok → 注入 libTTKAll.dylib → 强杀重启 TikTok。\n\n"
            "提示：设备表格支持右键单台操作；「自动刷新」可监听 USB 热插拔；日志可导出存档。",
        )

    def refresh_devices(self) -> None:
        if self.scan_worker and self.scan_worker.isRunning():
            return
        self.btn_refresh.setEnabled(False)
        self.lbl_dev_count.setText("扫描中 ...")
        w = RefreshWorker()
        self.scan_worker = w
        w.row.connect(self.upsert_row)
        w.finished_scan.connect(self.on_scan_done)
        w.start()

    def toggle_auto_refresh(self, enabled: bool) -> None:
        if enabled:
            self.auto_timer.start()
            log("[USB] 自动刷新已开启（每 8 秒）")
        else:
            self.auto_timer.stop()
            log("[USB] 自动刷新已关闭")

    def upsert_row(self, info: dict[str, str]) -> None:
        udid = info["udid"]
        key = udid.lower()
        self.device_rows[key] = info
        # 同步写入台账（保留用户已有 label/host_app）
        backend.update_row(
            udid,
            label=info.get("label", ""),
            host_app=info.get("host_app", backend.DEFAULT_HOST_APP),
        )
        self._render_table()

    def on_scan_done(self, count: int) -> None:
        self.btn_refresh.setEnabled(True)
        self.lbl_dev_count.setText(f"在线 {count} 台")
        log(f"[USB] 扫描完成，当前在线 {count} 台")

    def _render_table(self) -> None:
        ledger = {r.get("udid", "").lower(): r for r in backend.read_ledger()}
        # 合并 USB 在线设备与台账中的离线设备
        merged: dict[str, dict[str, str]] = {}
        for udid, info in self.device_rows.items():
            rec = ledger.get(udid, {})
            merged[udid] = {**info, "stage": rec.get("stage", info.get("stage", "")),
                            "error": rec.get("error", info.get("error", "")),
                            "host_app": rec.get("host_app", info.get("host_app", ""))}
        for udid, rec in ledger.items():
            if udid and udid not in merged:
                merged[udid] = {
                    "udid": rec["udid"], "label": rec.get("label", ""), "version": "离线",
                    "supported": "-", "trusted": "-", "stage": rec.get("stage", ""),
                    "error": rec.get("error", ""), "host_app": rec.get("host_app", ""),
                }

        keyword = self.ed_search.text().strip().lower()
        stage_filter = self.cb_stage_filter.currentData()
        rows = sorted(merged.values(), key=lambda r: (STAGE_ORDER.get(r.get("stage", ""), 9), r["udid"]))
        visible = []
        for r in rows:
            if stage_filter and r.get("stage") != stage_filter:
                continue
            if keyword and not any(keyword in str(r.get(k, "")).lower() for k in ("udid", "label", "error")):
                continue
            visible.append(r)

        self.table.blockSignals(True)
        self.table.setRowCount(len(visible))
        for i, r in enumerate(visible):
            vals = [r["udid"], r.get("label", ""), r.get("version", ""), r.get("supported", ""),
                    r.get("trusted", ""), r.get("stage", ""), r.get("error", "")]
            for c, val in enumerate(vals):
                item = QTableWidgetItem(val)
                if c == 0:
                    item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                    item.setCheckState(Qt.Checked if r["udid"].lower() in self.checked_udids else Qt.Unchecked)
                if c == 5 and val == backend.STAGE_FAILED:
                    item.setForeground(Qt.red)
                elif c == 5 and val == backend.STAGE_DONE:
                    item.setForeground(Qt.darkGreen)
                self.table.setItem(i, c, item)
        self.table.blockSignals(False)
        self._update_stats_and_steps(list(ledger.values()))

    def _update_stats_and_steps(self, ledger: list[dict[str, str]]) -> None:
        online = sum(1 for r in self.device_rows.values() if r.get("trusted") == "已信任")
        cnt = {s: sum(1 for r in ledger if r.get("stage") == s) for s in
               (backend.STAGE_PENDING, backend.STAGE_RESTORED, backend.STAGE_DONE, backend.STAGE_FAILED)}
        self.lbl_stats.setText(
            f"统计：在线 {online} 台 | 待处理 {cnt[backend.STAGE_PENDING]} | "
            f"已替换 {cnt[backend.STAGE_RESTORED]} | 已完成 {cnt[backend.STAGE_DONE]} | "
            f"失败 {cnt[backend.STAGE_FAILED]} | 台账总计 {len(ledger)} 台"
        )
        active = [online > 0,
                  cnt[backend.STAGE_RESTORED] + cnt[backend.STAGE_DONE] > 0,
                  cnt[backend.STAGE_DONE] > 0,
                  self.server.httpd is not None]
        for lbl, on in zip(self.step_labels, active):
            raw = str(lbl.property("raw_text") or lbl.text().lstrip("✓ "))
            lbl.setText(("✓ " + raw) if on else raw)
            # 深绿字配浅绿底，Windows 上对比度足够，不会像亮绿字那样看起来像空白
            lbl.setStyleSheet(
                "background:#e8ffea;color:#0e7a2f;padding:5px 8px;border-radius:4px;"
                "font-size:13px;font-weight:600"
                if on else
                "background:#f2f3f5;color:#4e5969;padding:5px 8px;"
                "border-radius:4px;font-size:13px"
            )

    def on_item_changed(self, item: QTableWidgetItem) -> None:
        """用户勾选/取消时同步集合，保证筛选和刷新后勾选不丢。"""
        if item.column() != 0:
            return
        key = item.text().strip().lower()
        if not key:
            return
        if item.checkState() == Qt.Checked:
            self.checked_udids.add(key)
        else:
            self.checked_udids.discard(key)

    def selected_udids(self) -> list[str]:
        return sorted(self.checked_udids)

    def toggle_select_all(self) -> None:
        items = [self.table.item(r, 0) for r in range(self.table.rowCount())]
        if not items:
            return
        target = Qt.Unchecked if all(i.checkState() == Qt.Checked for i in items) else Qt.Checked
        self.table.blockSignals(True)
        for i in items:
            i.setCheckState(target)
            key = i.text().strip().lower()
            if target == Qt.Checked:
                self.checked_udids.add(key)
            else:
                self.checked_udids.discard(key)
        self.table.blockSignals(False)

    def show_table_menu(self, pos: Any) -> None:
        """单行右键菜单：单台安装/标记/复制 UDID，无需切到命令行。"""
        item = self.table.itemAt(pos)
        if not item:
            return
        row = item.row()
        udid = self.table.item(row, 0).text().strip()
        menu = QMenu(self)
        act_install = menu.addAction("仅安装此台 TrollStore")
        act_done = menu.addAction("标记此台为「已完成」")
        act_pending = menu.addAction("标记此台为「待处理」")
        act_clear = menu.addAction("清除此台错误备注")
        act_copy = menu.addAction("复制 UDID")
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen == act_install:
            self.start_install(udids=[udid])
        elif chosen == act_done:
            backend.update_row(udid, stage=backend.STAGE_DONE, error="")
            self._render_table()
            log(f"[台账] {udid[:8]} → 已完成")
        elif chosen == act_pending:
            backend.update_row(udid, stage=backend.STAGE_PENDING, error="")
            self._render_table()
            log(f"[台账] {udid[:8]} → 待处理")
        elif chosen == act_clear:
            backend.update_row(udid, error="")
            self._render_table()
        elif chosen == act_copy:
            QApplication.clipboard().setText(udid)
            log(f"[台账] 已复制 UDID: {udid}")

    def import_ledger(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入台账 CSV", str(DATA_DIR), "CSV (*.csv)")
        if not path:
            return
        import shutil
        shutil.copyfile(path, backend.LEDGER_FILE)
        self.checked_udids.clear()
        self._render_table()
        log(f"[台账] 已导入 {path}")

    def export_ledger(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "导出台账 CSV", str(DATA_DIR / "devices.csv"), "CSV (*.csv)")
        if not path:
            return
        import shutil
        shutil.copyfile(backend.LEDGER_FILE, path)
        log(f"[台账] 已导出 {path}")

    def mark_selected(self) -> None:
        udids = self.selected_udids()
        if not udids:
            QMessageBox.information(self, "提示", "请先勾选设备")
            return
        stage = str(self.cb_stage.currentData())
        for udid in udids:
            backend.update_row(udid, stage=stage, error="" if stage == backend.STAGE_DONE else None)
        self._render_table()
        log(f"[台账] 已标记 {len(udids)} 台为 {stage}")

    def clear_selected_error(self) -> None:
        for udid in self.selected_udids():
            backend.update_row(udid, error="")
        self._render_table()
        log("[台账] 已清除选中设备错误备注")

    # --- 安装 ---

    def start_install(
        self,
        udids: Optional[list[str]] = None,
        all_pending: bool = False,
        only_failed: bool = False,
    ) -> None:
        if self.install_worker and self.install_worker.isRunning():
            QMessageBox.information(self, "提示", "已有安装任务正在运行")
            return
        if udids is None:
            ledger = backend.read_ledger()
            if only_failed:
                udids = [r["udid"] for r in ledger if r.get("udid") and r.get("stage") == backend.STAGE_FAILED]
            elif all_pending:
                udids = [r["udid"] for r in ledger
                         if r.get("udid") and r.get("stage") in (backend.STAGE_PENDING, backend.STAGE_FAILED)]
            else:
                udids = self.selected_udids()
        if not udids:
            QMessageBox.warning(self, "无目标设备", "请先刷新并勾选设备，或确保台账中有待处理 / 失败设备")
            return

        try:
            helper = backend.ensure_helper()
        except Exception as e:
            QMessageBox.critical(self, "Helper 下载失败", str(e))
            return
        self._update_helper_label()

        self.progress.show()
        self.btn_install_sel.setEnabled(False)
        self.btn_install_all.setEnabled(False)
        self.btn_retry_failed.setEnabled(False)
        self.btn_stop_install.setEnabled(True)
        log(f"[安装] 目标 {len(udids)} 台 | 宿主 {self.ed_host.text()} | 并发 {self.ed_workers.value()}")
        w = InstallWorker(
            udids, helper, self.ed_host.text().strip(), self.ed_workers.value(),
            float(self.ed_pair_timeout.value()), self.chk_dry_run.isChecked(),
        )
        self.install_worker = w
        w.result.connect(self.on_install_result)
        w.finished_all.connect(self.on_install_done)
        # QThread.finished 必定投递，作为 UI 恢复的兜底，防止自定义信号在线程退出瞬间丢失
        w.finished.connect(self._reset_install_ui)
        w.start()

    def retry_failed(self) -> None:
        self.start_install(only_failed=True)

    def stop_install(self) -> None:
        if self.install_worker and self.install_worker.isRunning():
            self.install_worker.cancel()
            self.btn_stop_install.setEnabled(False)
            log("[安装] 已请求停止：当前正在执行的设备完成后不再继续下一台")

    def on_install_result(self, udid: str, ok: bool, stage: str, error: str) -> None:
        self._render_table()

    def _reset_install_ui(self) -> None:
        self.progress.hide()
        self.btn_install_sel.setEnabled(True)
        self.btn_install_all.setEnabled(True)
        self.btn_retry_failed.setEnabled(True)
        self.btn_stop_install.setEnabled(False)
        self._render_table()

    def on_install_done(self, ok_cnt: int, fail_cnt: int) -> None:
        self._reset_install_ui()
        log(f"[安装] 结束：成功 {ok_cnt} 台，失败 {fail_cnt} 台")
        if fail_cnt:
            QMessageBox.warning(self, "安装结束", f"成功 {ok_cnt} 台，失败 {fail_cnt} 台；失败原因见台账备注，可点「仅重试失败」")
        else:
            QMessageBox.information(self, "安装结束", f"全部 {ok_cnt} 台已替换并重启\n请依次在手机上点 Install TrollStore 与 Persistence Helper")

    # --- 分发服务与包管理 ---

    def toggle_server(self) -> None:
        err: Optional[Exception] = None
        started_url = ""
        if self.server.httpd:
            self.server.stop()
            self.btn_server.setText("启动分发服务")
            self.btn_server.setObjectName("success")
            self.ed_port.setEnabled(True)
        else:
            # 启动过程（含探活）期间禁用按钮并显示等待光标，避免重复点击/误操作
            self.btn_server.setEnabled(False)
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                self.server.port = self.ed_port.value()
                started_url = self.server.start()
            except Exception as e:
                err = e
            finally:
                QApplication.restoreOverrideCursor()
                self.btn_server.setEnabled(True)
            if err is None and started_url:
                self.btn_server.setText("停止分发服务")
                self.btn_server.setObjectName("danger")
                # 运行期间锁定端口：避免地址/二维码与实际监听端口对不上
                self.ed_port.setEnabled(False)
            else:
                self.btn_server.setObjectName("success")
                self.ed_port.setEnabled(True)
        # Qt 的 objectName 变更后需重新 polish 才会应用新的选择器样式
        self.btn_server.style().unpolish(self.btn_server)
        self.btn_server.style().polish(self.btn_server)
        # 先刷新地址与二维码（仅启动成功才有值），再弹提示框，弹框期间右侧二维码已是最终状态
        self.update_server_url_label()
        self._render_table()
        if started_url:
            QMessageBox.information(self, "分发服务已启动",
                                    f"手机连同一 Wi-Fi，直接扫右侧二维码进入分发页：\n{started_url}\n\n"
                                    "首次使用需在 TrollStore 设置里开启 URL Scheme Enabled 并 Rebuild Now")
        elif err is not None:
            QMessageBox.critical(self, "启动失败", f"端口 {self.ed_port.value()} 可能被占用: {err}")

    def open_server_page(self) -> None:
        if not self.server.httpd:
            QMessageBox.information(self, "提示", "请先启动分发服务")
            return
        import webbrowser
        webbrowser.open(self.server.url())

    def copy_server_url(self) -> None:
        if not self.server.httpd:
            QMessageBox.information(self, "提示", "请先启动分发服务，再复制地址")
            return
        url = self.server.url()
        QApplication.clipboard().setText(url)
        log(f"[分发] 已复制手机访问地址: {url}")

    def copy_install_scheme(self) -> None:
        if not self.server.httpd:
            QMessageBox.information(self, "提示", "请先启动分发服务")
            return
        pkgs = sorted(
            (p for p in PACKAGES_DIR.iterdir()
             if p.is_file() and p.suffix.lower() in (".ipa", ".tipa") and not ipa_problem(p)),
            key=lambda p: p.name.lower(),
        )
        if not pkgs:
            QMessageBox.information(self, "提示", "packages 里还没有可用的 IPA / tipa 包（占位或损坏的文件不会生成链接）")
            return
        direct = f"{self.server.url()}files/{urllib.parse.quote(pkgs[0].name)}"
        scheme = f"apple-magnifier://install?url={urllib.parse.quote(direct, safe=':/')}"
        QApplication.clipboard().setText(scheme)
        log(f"[分发] 已复制 {pkgs[0].name} 的一键安装链接")

    def fetch_trollfools(self) -> None:
        if self.fetch_worker and self.fetch_worker.isRunning():
            QMessageBox.information(self, "提示", "正在下载中，请稍候")
            return
        w = FetchTrollFoolsWorker()
        self.fetch_worker = w
        w.done.connect(self.on_fetch_done)
        w.start()

    def on_fetch_done(self, ok: bool, msg: str) -> None:
        self.update_pkg_label()
        QMessageBox.information(self, "下载 TrollFools.tipa", msg)

    def refresh_helper(self) -> None:
        if self.fetch_worker and self.fetch_worker.isRunning():
            QMessageBox.information(self, "提示", "已有下载任务正在运行")
            return
        w = FetchHelperWorker()
        self.fetch_worker = w
        w.done.connect(self.on_helper_done)
        w.start()

    def on_helper_done(self, ok: bool, msg: str) -> None:
        self._update_helper_label()
        QMessageBox.information(self, "更新 Helper", msg)

    def import_packages(self) -> None:
        """通过文件选择框把 IPA / tipa / dylib 加入 packages，替代手工拷贝。"""
        paths, _ = QFileDialog.getOpenFileNames(
            self, "导入分发包（可多选）", str(DATA_DIR), "安装包 (*.ipa *.tipa *.dylib)"
        )
        if not paths:
            return
        import shutil

        added, rejected = [], []
        for p in paths:
            src = Path(p)
            suffix = src.suffix.lower()
            if suffix in (".ipa", ".tipa"):
                problem = ipa_problem(src)
            elif suffix == ".dylib":
                problem = dylib_problem(src)
            else:
                problem = "不支持的文件类型"
            if problem:
                # 无效包直接拦下：不复制到 packages，避免之后扫码装出 Parse Error 301
                rejected.append(f"{src.name}：{problem}")
                continue
            shutil.copyfile(src, PACKAGES_DIR / src.name)
            added.append(src.name)
        self.update_pkg_label()
        if added:
            log(f"[分发] 已导入 {len(added)} 个包: {', '.join(added)}")
        if rejected:
            log("[分发] 拒绝导入无效包: " + " | ".join(rejected))
            QMessageBox.warning(self, "部分文件无效，未导入",
                                "以下文件校验未通过：\n\n" + "\n".join(rejected)
                                + ("\n\n已导入：" + "、".join(added) if added else ""))
        elif added:
            QMessageBox.information(self, "导入完成", "已加入 packages：\n" + "\n".join(added))

    def save_log(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "保存日志", str(DATA_DIR / "TrollDeploy.log"), "文本日志 (*.log *.txt)")
        if not path:
            return
        Path(path).write_text(self.txt_log.toPlainText(), encoding="utf-8")
        log(f"[日志] 已保存 {path}")

    def open_packages_dir(self) -> None:
        import subprocess
        path = str(PACKAGES_DIR)
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.run(["open", path], check=False)
        else:
            subprocess.run(["xdg-open", path], check=False)

    def closeEvent(self, event: Any) -> None:
        if self.server.httpd:
            self.server.stop()
        event.accept()


# ---------------------------------------------------------------------------
# 入口：GUI 优先，--cli 走命令行批量模式
# ---------------------------------------------------------------------------

def run_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="TrollDeploy 命令行模式")
    parser.add_argument("--cli", required=True,
                        choices=["prepare", "run", "status", "mark", "serve", "help"])
    parser.add_argument("--port", type=int, default=8000, help="serve 模式监听端口")
    args, rest = parser.parse_known_args(argv)

    if args.cli == "serve":
        ensure_qr_dependency()  # 分发页里的二维码同样依赖 qrcode
        srv = PackageServer(args.port)
        url = srv.start()
        print(f"分发页: {url}")
        print("手机连同一 Wi-Fi，Safari 打开上面的地址；按 Ctrl+C 停止")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            srv.stop()
        return 0

    if args.cli == "help":
        backend.build_parser().print_help()
        print("\nserve 用法: troll_deploy.exe --cli serve --port 8000")
        return 0

    sys.argv = [sys.argv[0], args.cli] + rest
    return backend.main()


def hide_console_on_windows() -> None:
    """
    GUI 模式下隐藏 --console 打包带出的黑色控制台窗口。
    保留 --console 编译参数是为了让 --cli 模式仍有标准输出；
    仅在进入 GUI 分支时把控制台隐藏，单文件 exe 即可两全。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass


def main() -> int:
    hide_console_on_windows()
    # Windows 控制台默认代码页可能是 GBK，强制 UTF-8 避免中文日志 print 抛异常中断线程
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    ensure_qr_dependency()
    font_family = apply_ui_font(app)
    try:
        win = MainWindow()
        win.append_log(f"[{backend.now_str()}] UI 字体: {font_family}（跨平台中文栈已启用）")
        win.show()
    except Exception as e:
        # 避免 GUI 初始化失败时用户只看到一个空 cmd 窗口、看不到原因
        import traceback

        detail = traceback.format_exc()
        log(f"[启动失败] {detail}")
        QMessageBox.critical(None, "TrollDeploy 启动失败", f"{e}\n\n{detail[-1500:]}")
        return 1
    return app.exec()


if __name__ == "__main__":
    if "--cli" in sys.argv:
        sys.exit(run_cli(sys.argv[1:]))
    sys.exit(main())
