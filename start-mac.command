#!/bin/bash
# TrollDeploy Mac 版双击启动脚本
# macOS 自带 usbmuxd，无需安装 iTunes；依赖缺失时自动执行 pip install
cd "$(dirname "$0")" || exit 1

echo "============================================================"
echo "  TrollDeploy for macOS"
echo "  目录: $(pwd)"
echo "============================================================"

if ! python3 -c "import PySide6, pymobiledevice3, requests, qrcode" 2>/dev/null; then
    echo "[1/2] 缺少 Python 依赖，正在安装 ..."
    python3 -m pip install -r requirements.txt
    if [ $? -ne 0 ]; then
        echo "[ERROR] 依赖安装失败，请检查网络后重试"
        read -r -p "按回车退出..."
        exit 1
    fi
fi

echo "[2/2] 启动界面 ..."
echo "提示：关闭此终端窗口即退出工具；手机需与 Mac 连同一 Wi-Fi 才能访问分发页"
echo ""
exec python3 -u troll_deploy.py
