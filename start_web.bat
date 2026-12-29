@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ========================================
echo   SoundStream 一键启动
echo ========================================

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 正在创建独立运行环境...
    python -m venv .venv
    if errorlevel 1 (
        echo [错误] 未检测到 Python，请先安装 Python 3.9+ 并勾选 "Add Python to PATH"。
        pause
        exit /b 1
    )
)

call ".venv\Scripts\activate.bat"

python -c "import flask, flask_socketio, flask_cors, pyaudio, numpy" >nul 2>&1
if errorlevel 1 (
    echo [2/3] 首次运行，正在自动安装依赖（需要联网）...
    python -m pip install --upgrade pip
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络连接后重试。
        pause
        exit /b 1
    )
) else (
    echo [2/3] 运行环境已就绪。
)

echo [3/3] 正在启动控制界面，浏览器将自动打开 http://localhost:6001
python web_sender.py
pause
