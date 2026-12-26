@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
cd /d "%~dp0"
if not exist "%~dp0requirements.txt" goto badfolder

set "VPY=%~dp0.venv\Scripts\python.exe"
set "CHECK=import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)"
if not exist "%VPY%" goto findpython
"%VPY%" -c "%CHECK%" >nul 2>&1
if errorlevel 1 goto badvenv
goto install

:findpython
set "PY=py -3"
%PY% -c "%CHECK%" >nul 2>&1
if not errorlevel 1 goto makevenv
set "PY=python"
%PY% -c "%CHECK%" >nul 2>&1
if errorlevel 1 goto nopython

:makevenv
echo 正在创建运行环境 .venv ...
%PY% -m venv "%~dp0.venv"
if errorlevel 1 goto venvfail

:install
echo 正在安装依赖（首次需要联网下载，可能要几分钟）...
"%VPY%" -m pip install --disable-pip-version-check -r "%~dp0requirements.txt"
if errorlevel 1 goto pipfail

echo.
echo 安装完成。以后直接双击“启动.bat”即可。
echo 读取物理硬盘或 U 盘需要管理员权限；只处理镜像文件则不需要。
choice /c YN /n /m "是否现在以管理员身份启动？按 Y 表示是，按 N 表示否 [Y/N] "
set "ADMIN=%errorlevel%"
set "PYW=%~dp0.venv\Scripts\pythonw.exe"
set "RUNPY=%~dp0run.py"
if "%ADMIN%"=="1" goto elevate

:normal
start "" "%PYW%" "%RUNPY%"
exit /b 0

:elevate
powershell -NoProfile -Command "$q=[char]34; Start-Process -FilePath $env:PYW -ArgumentList ($q+$env:RUNPY+$q) -Verb RunAs"
if not errorlevel 1 exit /b 0
echo 未获得管理员权限，改为普通方式启动。
goto normal

:badfolder
echo 找不到 requirements.txt。请先把整个压缩包解压，再运行本文件。
goto fail
:nopython
echo 没有找到 Python 3.12 或更高版本。
echo 请到 https://www.python.org/downloads/ 下载安装，安装时勾选“Add python.exe to PATH”，然后重新运行本文件。
goto fail
:badvenv
echo 现有的 .venv 无法使用（版本过低，或项目被移动过）。
echo 请删除本文件夹里的 .venv 文件夹，然后重新运行本文件。
goto fail
:venvfail
echo 创建 .venv 失败。请确认本文件夹可写，且 Python 安装完整。
goto fail
:pipfail
echo 依赖安装失败。请检查网络后重试；上面的英文信息是具体原因。
echo 如果提示找不到匹配的版本，当前 Python 可能过新，请改装 Python 3.12。
:fail
pause
exit /b 1
