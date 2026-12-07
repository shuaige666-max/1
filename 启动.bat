@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul || (echo 请先安装 Python 3.10 以上：https://www.python.org/downloads/ ，安装时勾选 "Add python.exe to PATH" & pause & exit /b)
if not exist .venv\ok (
  echo 首次运行，正在安装依赖，约需几分钟...
  python -m venv .venv || (pause & exit /b)
  .venv\Scripts\python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt || (pause & exit /b)
  echo ok> .venv\ok
)
start "" .venv\Scripts\pythonw app.py
