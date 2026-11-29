@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ==================================================
echo   TG Video Finder - Telegram 公开视频一键模糊搜索
echo ==================================================

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 正在创建 Python 虚拟环境...
    python -m venv .venv
    if errorlevel 1 (
        echo 创建虚拟环境失败，请确认已安装 Python 3.10+。
        pause
        exit /b 1
    )
)

echo [2/3] 正在检查并安装依赖...
".venv\Scripts\pip.exe" install -q -r requirements.txt
if errorlevel 1 (
    echo 依赖安装失败，请检查网络或代理设置。
    pause
    exit /b 1
)

echo [3/3] 正在启动服务（手机 / iPad 扫描下方二维码即可访问）...
".venv\Scripts\python.exe" run.py
pause
