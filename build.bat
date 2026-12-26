@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo   TrollDeploy.exe 一键构建脚本 (Windows 10/11)
echo ============================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] 未找到 python，请先安装 Python 3.11+ 并勾选 Add to PATH
    echo         https://www.python.org/downloads/
    pause
    exit /b 1
)

python --version
echo.

echo [1/3] 安装依赖 ...
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] 依赖安装失败，请检查网络或代理后重试
    pause
    exit /b 1
)

echo.
echo [2/3] PyInstaller 打包 TrollDeploy.exe ...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

python -m PyInstaller --noconfirm --clean --onefile --console ^
    --name TrollDeploy ^
    --paths backend ^
    --add-data "backend;backend" ^
    --hidden-import=PySide6.QtCore ^
    --hidden-import=PySide6.QtGui ^
    --hidden-import=PySide6.QtWidgets ^
    --hidden-import=sparserestore ^
    --hidden-import=sparserestore.backup ^
    --hidden-import=sparserestore.mbdb ^
    --hidden-import=trollstore_bulk ^
    --hidden-import=pymobiledevice3.lockdown ^
    --hidden-import=pymobiledevice3.usbmux ^
    --hidden-import=pymobiledevice3.services.mobilebackup2 ^
    --hidden-import=pymobiledevice3.services.installation_proxy ^
    --hidden-import=pymobiledevice3.services.diagnostics ^
    --hidden-import=qrcode ^
    --hidden-import=qrcode.image.pil ^
    --hidden-import=PIL.Image ^
    --hidden-import=PIL.ImageDraw ^
    troll_deploy.py
if errorlevel 1 (
    echo [ERROR] 打包失败，请查看上方 PyInstaller 日志
    pause
    exit /b 1
)

echo.
echo [3/3] 整理产物 ...
copy /y "dist\TrollDeploy.exe" "TrollDeploy.exe" >nul
if not exist PersistenceHelper_Embedded (
    echo [WARN] 缺少 PersistenceHelper_Embedded，首次运行时会自动从 GitHub 下载
)
if not exist packages mkdir packages
if not exist devices.csv (
    echo udid,label,host_app,stage,error,updated_at > devices.csv
)

echo.
echo ============================================================
echo   构建完成：%~dp0TrollDeploy.exe
echo ============================================================
echo.
echo 使用前确认：
echo   1. 已安装 iTunes（Windows 端 usbmuxd 驱动）
echo   2. 手机关闭「查找我的 iPhone」并点「信任此电脑」
echo   3. 把 TouchDemo.ipa / libTTKAll.dylib 放进 packages 目录
echo      （TrollFools.tipa 可在工具里点「下载 TrollFools.tipa」获取）
echo.
pause
