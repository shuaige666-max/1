"""在桌面创建「小红书情绪雷达」快捷方式（由 一键安装并启动.bat 调用）。"""
import os
import subprocess

here = os.path.dirname(os.path.abspath(__file__))
env = dict(os.environ,
           LNK_NAME="小红书情绪雷达.lnk",
           TGT=os.path.join(here, ".venv", "Scripts", "pythonw.exe"),
           ARGS='"' + os.path.join(here, "app.py") + '"',
           WD=here)
ps = ("$d=[Environment]::GetFolderPath('Desktop');"
      "$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d $env:LNK_NAME));"
      "$s.TargetPath=$env:TGT;$s.Arguments=$env:ARGS;$s.WorkingDirectory=$env:WD;$s.Save()")
r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps], env=env)
print("桌面快捷方式已创建" if r.returncode == 0 else "创建桌面快捷方式失败（不影响使用，以后双击 一键安装并启动.bat 即可）")
