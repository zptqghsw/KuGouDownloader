@echo off
cd /d "%~dp0"
python build_exe.py
echo.
if errorlevel 1 (
    echo 打包失败，请查看上方错误信息。
) else (
    echo 打包成功，可在 dist 目录中找到单文件 EXE。
)
pause
