@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 小红书情绪雷达
if exist ".venv\ok" goto run

echo ================================================
echo   第一次运行：自动安装，大约 5-10 分钟，请不要关闭本窗口
echo ================================================
set "PY="
for /f "delims=" %%i in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY for /f "delims=" %%i in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY (
  echo 没找到 Python，正在自动安装 Python 3.12 ...
  winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
)
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY (
  echo.
  echo 自动安装 Python 失败。请打开 https://www.python.org/downloads/ 下载安装，
  echo 安装第一页勾选 "Add python.exe to PATH"，装好后再双击本文件。
  pause
  exit /b
)
echo 使用 Python：%PY%

if not exist ".venv\Scripts\python.exe" "%PY%" -m venv .venv
if not exist ".venv\Scripts\python.exe" (echo 创建运行环境失败 & pause & exit /b)
echo 正在安装依赖...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
if errorlevel 1 (echo 安装依赖失败，请检查网络后重新双击本文件 & pause & exit /b)
".venv\Scripts\python.exe" make_shortcut.py
echo ok> ".venv\ok"
echo 安装完成！以后直接双击桌面上的「小红书情绪雷达」即可。

:run
start "" ".venv\Scripts\pythonw.exe" app.py
