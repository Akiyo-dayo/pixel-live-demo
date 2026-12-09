@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [Android 虚拟摄像头 · 本地透明拖动取景小窗]
python -c "import PIL, websocket" 2>nul
if errorlevel 1 (
    echo 首次运行，正在安装轻量依赖 pillow / websocket-client / mss ...
    pip install -r requirements-bridge.txt
)
python screen_cam_bridge.py %*
