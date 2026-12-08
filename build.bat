@echo off
chcp 65001 >nul
cd /d %~dp0

echo [1/2] 安装依赖...
python -m pip install -r requirements.txt

echo [2/2] 打包单文件 exe...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name EyeRest25 --icon icon.ico ^
  --hidden-import=pystray._win32 main.py

echo.
echo 完成：dist\EyeRest25.exe
pause
