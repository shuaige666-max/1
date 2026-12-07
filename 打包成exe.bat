@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在打包，第一次需要下载依赖，约 5-10 分钟...
if not exist .build python -m venv .build || (echo 没找到 Python & pause & exit /b)
.build\Scripts\python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt pyinstaller || (pause & exit /b)
.build\Scripts\pyinstaller --noconfirm --clean --windowed --name XHSRadar --add-data "topics.json;." --add-data "targets.json;." --add-data "baidu.json;." app.py || (pause & exit /b)
copy /y 使用说明.txt dist\XHSRadar\ >nul
echo.
echo 完成！程序在 dist\XHSRadar\XHSRadar.exe
echo 整个 XHSRadar 文件夹可以拷到其他 Windows 电脑直接用（需要有 Edge 或 Chrome，Win10/11 自带 Edge）
explorer dist\XHSRadar
pause
