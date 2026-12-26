@echo off
cd /d "%~dp0"
python run.py
if errorlevel 1 (
    echo.
    echo 启动失败，请确认已安装依赖：pip install -r requirements.txt
    pause
)
