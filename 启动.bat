@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
cd /d "%~dp0"
rem 读取硬盘和 U 盘需要管理员权限，默认请求；拒绝则按普通权限打开
rem 可以把镜像文件拖到本文件图标上直接打开
if not exist "%~dp0.venv\Scripts\pythonw.exe" goto novenv
set "PYW=%~dp0.venv\Scripts\pythonw.exe"
set "RUNPY=%~dp0run.py"
set "IMG=%~1"
net session >nul 2>&1
if not errorlevel 1 goto plain
powershell -NoProfile -Command "$q=[char]34; $a=$q+$env:RUNPY+$q; if($env:IMG){$a+=' '+$q+$env:IMG+$q}; Start-Process -FilePath $env:PYW -ArgumentList $a -Verb RunAs" >nul 2>&1
if not errorlevel 1 exit /b 0
:plain
if "%IMG%"=="" goto noimage
start "" "%PYW%" "%RUNPY%" "%IMG%"
exit /b 0
:noimage
start "" "%PYW%" "%RUNPY%"
exit /b 0
:novenv
echo 还没有安装。请先双击“安装并启动.bat”。
pause
exit /b 1
