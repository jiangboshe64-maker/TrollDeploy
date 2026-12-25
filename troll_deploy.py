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
import sys
import threading
import urllib.parse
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
from PySide6.QtCore import QObject, QThread, Qt, Signal  # noqa: E402
from PySide6.QtGui import QFont, QTextCursor  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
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
# 日志广播（HTTP 线程 / 工作线程 -> 主线程 UI）
# ---------------------------------------------------------------------------

class LogBus(QObject):
    message = Signal(str)


BUS = LogBus()


def log(msg: str) -> None:
    """线程安全地输出一行日志：控制台 + GUI 日志面板。"""
    line = f"[{backend.now_str()}] {msg}"
    print(line, flush=True)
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


def make_qr_data_uri(text: str) -> str:
    """生成二维码 data URI；没装 qrcode 时静默降级为纯链接。"""
    try:
        import base64
        import qrcode

        img = qrcode.make(text)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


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
        scheme_url = f"apple-magnifier://install?url={urllib.parse.quote(direct_url, safe=':/')}"
        if f.suffix.lower() in (".ipa", ".tipa"):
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
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#f5f6f8;color:#1f2329;margin:0;padding:20px}}
h1{{font-size:20px;margin:0 0 8px}} .sub{{color:#646a73;font-size:13px;margin-bottom:16px}}
.warn{{background:#fff7e6;border:1px solid #ffd591;padding:12px 14px;border-radius:8px;font-size:13px;line-height:1.7;margin-bottom:18px}}
.card{{background:#fff;border:1px solid #e5e6eb;border-radius:10px;padding:16px;margin-bottom:14px}}
.fname{{font-size:16px;font-weight:600}} .size{{color:#8f959e;font-size:12px;font-weight:400;margin-left:8px}}
.hint{{color:#646a73;font-size:13px;margin:6px 0 12px}}
.row{{display:flex;align-items:center;gap:14px;flex-wrap:wrap}}
.btn{{display:inline-block;background:#165dff;color:#fff;padding:10px 16px;border-radius:6px;text-decoration:none;font-size:14px;font-weight:500}}
.btn-sub{{background:#00b42a}} .qr{{width:96px;height:96px;border:1px solid #e5e6eb;border-radius:4px}}
.url{{color:#8f959e;font-size:11px;word-break:break-all;margin-top:10px}}
.empty{{background:#fff;border:1px dashed #c9cdd4;border-radius:10px;padding:28px;text-align:center;color:#8f959e}}
ul{{margin:6px 0 0;padding-left:20px;font-size:12px;color:#646a73}}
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
    """HTTP 服务包装：支持启动/停止，端口被占用时给出明确报错。"""

    def __init__(self, port: int = 8000) -> None:
        self.port = port
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None

    def start(self) -> str:
        if self.httpd:
            return self.url()
        self.httpd = ThreadingHTTPServer(("0.0.0.0", self.port), PackageHandler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name="pkg-http")
        self.thread.start()
        log(f"[HTTP] 分发服务已启动: {self.url()}（packages: {PACKAGES_DIR}）")
        return self.url()

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
            self.thread = None
            log("[HTTP] 分发服务已停止")

    def url(self) -> str:
        ips = get_lan_ips()
        host = ips[0] if ips else "127.0.0.1"
        return f"http://{host}:{self.port}/"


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
        self.resize(1120, 760)
        self.server = PackageServer(8000)
        self.worker: Optional[QThread] = None
        self.device_rows: dict[str, dict[str, str]] = {}
        self._build_ui()
        BUS.message.connect(self.append_log)
        self.refresh_devices()
        self.append_log(f"[{backend.now_str()}] 数据目录: {DATA_DIR}")
        self.append_log(f"[{backend.now_str()}] Windows 端需已安装 iTunes（提供 usbmuxd 驱动）")

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        v = QVBoxLayout(root)
        v.setContentsMargins(12, 10, 12, 10)

        # 顶部状态条
        top = QHBoxLayout()
        self.lbl_helper = QLabel()
        self.lbl_lan = QLabel(f"局域网 IP: {', '.join(get_lan_ips()) or '未检测到'}")
        self.lbl_guide = QLabel("每台必经：Tips→Install TrollStore → Settings→Persistence Helper(Tips) → URL Scheme Enabled→Rebuild Now")
        top.addWidget(self.lbl_helper)
        top.addWidget(self.lbl_lan)
        top.addStretch()
        v.addLayout(top)
        hint = QLabel(self.lbl_guide.text())
        hint.setStyleSheet("color:#646a73;font-size:12px;padding:2px 0 6px 0")
        v.addWidget(hint)
        self._update_helper_label()

        # 设备表
        tbl_box = QGroupBox("设备列表（USB 连接后点「刷新设备」）")
        tbl_v = QVBoxLayout(tbl_box)
        tb_bar = QHBoxLayout()
        self.btn_refresh = QPushButton("刷新设备")
        self.btn_select_all = QPushButton("全选 / 反选")
        self.btn_import = QPushButton("导入台账 CSV")
        self.btn_export = QPushButton("导出台账 CSV")
        self.btn_mark_done = QPushButton("标记选中为已完成")
        self.btn_clear_error = QPushButton("清除选中错误")
        for b in (self.btn_refresh, self.btn_select_all, self.btn_import,
                  self.btn_export, self.btn_mark_done, self.btn_clear_error):
            tb_bar.addWidget(b)
        tb_bar.addStretch()
        self.lbl_dev_count = QLabel("在线 0 台")
        tb_bar.addWidget(self.lbl_dev_count)
        tbl_v.addLayout(tb_bar)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(self.TABLE_HEADERS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for c in range(1, len(COLUMNS)):
            self.table.horizontalHeader().setSectionResizeMode(c, QHeaderView.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        tbl_v.addWidget(self.table)
        v.addWidget(tbl_box, stretch=3)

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
        self.btn_install_sel = QPushButton("安装 TrollStore（选中）")
        self.btn_install_sel.setStyleSheet("background:#165dff;color:white;padding:7px")
        self.btn_install_all = QPushButton("安装全部待处理/失败")
        btn_row.addWidget(self.btn_install_sel)
        btn_row.addWidget(self.btn_install_all)
        form.addRow(btn_row)
        ops.addWidget(box_install, stretch=1)

        box_dist = QGroupBox("② 分发 TrollFools / TouchDemo / dylib（手机点一下）")
        dist_v = QVBoxLayout(box_dist)
        port_row = QHBoxLayout()
        port_row.addWidget(QLabel("端口:"))
        self.ed_port = QSpinBox()
        self.ed_port.setRange(1024, 65535)
        self.ed_port.setValue(8000)
        port_row.addWidget(self.ed_port)
        port_row.addStretch()
        dist_v.addLayout(port_row)
        self.btn_server = QPushButton("启动分发服务")
        self.btn_server.setStyleSheet("background:#00b42a;color:white;padding:7px")
        self.btn_open_page = QPushButton("打开分发页")
        self.btn_fetch_tf = QPushButton("下载 TrollFools.tipa")
        self.btn_open_pkg = QPushButton("打开 packages 目录")
        for b in (self.btn_server, self.btn_open_page, self.btn_fetch_tf, self.btn_open_pkg):
            dist_v.addWidget(b)
        self.lbl_pkg = QLabel()
        self.lbl_pkg.setWordWrap(True)
        self.lbl_pkg.setStyleSheet("color:#646a73;font-size:12px")
        dist_v.addWidget(self.lbl_pkg)
        dist_v.addStretch()
        ops.addWidget(box_dist, stretch=1)
        v.addLayout(ops)

        # 日志
        log_box = QGroupBox("运行日志")
        log_v = QVBoxLayout(log_box)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setFont(QFont("Menlo", 10))
        log_v.addWidget(self.progress)
        log_v.addWidget(self.txt_log)
        v.addWidget(log_box, stretch=2)

        # 信号绑定
        self.btn_refresh.clicked.connect(self.refresh_devices)
        self.btn_select_all.clicked.connect(self.toggle_select_all)
        self.btn_import.clicked.connect(self.import_ledger)
        self.btn_export.clicked.connect(self.export_ledger)
        self.btn_mark_done.clicked.connect(lambda: self.mark_selected(backend.STAGE_DONE))
        self.btn_clear_error.clicked.connect(self.clear_selected_error)
        self.btn_install_sel.clicked.connect(lambda: self.start_install(False))
        self.btn_install_all.clicked.connect(lambda: self.start_install(True))
        self.btn_server.clicked.connect(self.toggle_server)
        self.btn_open_page.clicked.connect(self.open_server_page)
        self.btn_fetch_tf.clicked.connect(self.fetch_trollfools)
        self.btn_open_pkg.clicked.connect(self.open_packages_dir)
        self.update_pkg_label()

    # --- UI 辅助 ---

    def _update_helper_label(self) -> None:
        if backend.HELPER_FILE.exists():
            self.lbl_helper.setText(f"Helper 已缓存 ✓ ({backend.HELPER_FILE.stat().st_size} B)")
        else:
            self.lbl_helper.setText("Helper 未缓存（首次安装时自动下载）")

    def update_pkg_label(self) -> None:
        files = [p.name for p in PACKAGES_DIR.iterdir()
                 if p.is_file() and p.suffix.lower() in (".ipa", ".tipa", ".dylib")]
        self.lbl_pkg.setText("packages: " + (", ".join(files) if files else "空（点「下载 TrollFools.tipa」开始）"))

    def append_log(self, text: str) -> None:
        self.txt_log.append(text)
        self.txt_log.moveCursor(QTextCursor.End)

    def refresh_devices(self) -> None:
        self.btn_refresh.setEnabled(False)
        self.lbl_dev_count.setText("扫描中 ...")
        self.worker = RefreshWorker()
        self.worker.row.connect(self.upsert_row)
        self.worker.finished_scan.connect(self.on_scan_done)
        self.worker.start()

    def upsert_row(self, info: dict[str, str]) -> None:
        udid = info["udid"]
        self.device_rows[udid.lower()] = info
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
        rows = sorted(merged.values(), key=lambda r: (STAGE_ORDER.get(r.get("stage", ""), 9), r["udid"]))
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            vals = [r["udid"], r.get("label", ""), r.get("version", ""), r.get("supported", ""),
                    r.get("trusted", ""), r.get("stage", ""), r.get("error", "")]
            for c, val in enumerate(vals):
                item = QTableWidgetItem(val)
                if c == 0:
                    item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                    item.setCheckState(Qt.Checked if r.get("trusted") == "已信任" else Qt.Unchecked)
                if c == 5 and val == backend.STAGE_FAILED:
                    item.setForeground(Qt.red)
                elif c == 5 and val == backend.STAGE_DONE:
                    item.setForeground(Qt.darkGreen)
                self.table.setItem(i, c, item)

    def selected_udids(self) -> list[str]:
        out = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item and item.checkState() == Qt.Checked:
                out.append(item.text().strip())
        return out

    def toggle_select_all(self) -> None:
        items = [self.table.item(r, 0) for r in range(self.table.rowCount())]
        if not items:
            return
        target = Qt.Unchecked if all(i.checkState() == Qt.Checked for i in items) else Qt.Checked
        for i in items:
            i.setCheckState(target)

    def import_ledger(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入台账 CSV", str(DATA_DIR), "CSV (*.csv)")
        if not path:
            return
        import shutil
        shutil.copyfile(path, backend.LEDGER_FILE)
        self._render_table()
        log(f"[台账] 已导入 {path}")

    def export_ledger(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "导出台账 CSV", str(DATA_DIR / "devices.csv"), "CSV (*.csv)")
        if not path:
            return
        import shutil
        shutil.copyfile(backend.LEDGER_FILE, path)
        log(f"[台账] 已导出 {path}")

    def mark_selected(self, stage: str) -> None:
        udids = self.selected_udids()
        for udid in udids:
            if stage == backend.STAGE_DONE:
                backend.update_row(udid, stage=stage, error="")
            else:
                backend.update_row(udid, stage=stage)
        self._render_table()
        log(f"[台账] 已标记 {len(udids)} 台为 {stage}")

    def clear_selected_error(self) -> None:
        for udid in self.selected_udids():
            backend.update_row(udid, error="")
        self._render_table()
        log("[台账] 已清除选中设备错误备注")

    # --- 安装 ---

    def start_install(self, all_pending: bool) -> None:
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self, "提示", "已有任务正在运行")
            return
        if all_pending:
            udids = [
                r["udid"] for r in backend.read_ledger()
                if r.get("udid") and r.get("stage") in (backend.STAGE_PENDING, backend.STAGE_FAILED)
            ]
        else:
            udids = self.selected_udids()
        if not udids:
            QMessageBox.warning(self, "无目标设备", "请先刷新并勾选设备，或确保台账中有待处理设备")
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
        log(f"[安装] 目标 {len(udids)} 台 | 宿主 {self.ed_host.text()} | 并发 {self.ed_workers.value()}")
        w = InstallWorker(
            udids, helper, self.ed_host.text().strip(), self.ed_workers.value(),
            float(self.ed_pair_timeout.value()), self.chk_dry_run.isChecked(),
        )
        self.worker = w
        w.result.connect(self.on_install_result)
        w.finished_all.connect(self.on_install_done)
        # QThread.finished 必定投递，作为 UI 恢复的兜底，防止自定义信号在线程退出瞬间丢失
        w.finished.connect(self._reset_install_ui)
        w.start()

    def on_install_result(self, udid: str, ok: bool, stage: str, error: str) -> None:
        self._render_table()

    def _reset_install_ui(self) -> None:
        self.progress.hide()
        self.btn_install_sel.setEnabled(True)
        self.btn_install_all.setEnabled(True)
        self._render_table()

    def on_install_done(self, ok_cnt: int, fail_cnt: int) -> None:
        self._reset_install_ui()
        log(f"[安装] 结束：成功 {ok_cnt} 台，失败 {fail_cnt} 台")
        if fail_cnt:
            QMessageBox.warning(self, "安装结束", f"成功 {ok_cnt} 台，失败 {fail_cnt} 台；失败原因见台账备注")
        else:
            QMessageBox.information(self, "安装结束", f"全部 {ok_cnt} 台已替换并重启\n请依次在手机上点 Install TrollStore 与 Persistence Helper")

    # --- 分发服务 ---

    def toggle_server(self) -> None:
        if self.server.httpd:
            self.server.stop()
            self.btn_server.setText("启动分发服务")
            self.btn_server.setStyleSheet("background:#00b42a;color:white;padding:7px")
        else:
            try:
                self.server.port = self.ed_port.value()
                url = self.server.start()
                self.btn_server.setText("停止分发服务")
                self.btn_server.setStyleSheet("background:#f53f3f;color:white;padding:7px")
                QMessageBox.information(self, "分发服务已启动",
                                        f"手机连同一 Wi-Fi，Safari 打开：\n{url}\n\n"
                                        "首次使用需在 TrollStore 设置里开启 URL Scheme Enabled 并 Rebuild Now")
            except Exception as e:
                QMessageBox.critical(self, "启动失败", f"端口 {self.ed_port.value()} 可能被占用: {e}")

    def open_server_page(self) -> None:
        if not self.server.httpd:
            QMessageBox.information(self, "提示", "请先启动分发服务")
            return
        import webbrowser
        webbrowser.open(self.server.url())

    def fetch_trollfools(self) -> None:
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self, "提示", "已有任务正在运行")
            return
        w = FetchTrollFoolsWorker()
        self.worker = w
        w.done.connect(self.on_fetch_done)
        w.start()

    def on_fetch_done(self, ok: bool, msg: str) -> None:
        self.update_pkg_label()
        QMessageBox.information(self, "下载 TrollFools.tipa", msg)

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
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    try:
        win = MainWindow()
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
