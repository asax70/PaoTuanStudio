@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title 跑团Studio - 本地跑团实时记录

REM 已有虚拟环境时直接使用 .venv，不依赖系统 py 启动器是否可用
set "VENV_PY=.venv\Scripts\python.exe"
if exist "%VENV_PY%" goto check_deps

echo [1/3] 首次运行，正在创建虚拟环境 .venv ...
set "PY_CMD="
where py >nul 2>nul
if errorlevel 1 goto find_python
py -3.12 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY_CMD=py -3.12"
if defined PY_CMD goto make_venv
py -3 -c "import sys" >nul 2>nul
if errorlevel 1 goto find_python
set "PY_CMD=py -3"
goto make_venv

:find_python
where python >nul 2>nul
if errorlevel 1 goto no_python
set "PY_CMD=python"
goto make_venv

:no_python
echo [错误] 未找到 Python。请先安装 Python 3.12（https://www.python.org/downloads/，安装时勾选 Add to PATH）。
pause
exit /b 1

:make_venv
%PY_CMD% -m venv .venv
if errorlevel 1 goto venv_failed
goto check_deps

:venv_failed
echo [错误] 虚拟环境创建失败。
pause
exit /b 1

:check_deps
echo [2/3] 检查运行依赖...
"%VENV_PY%" -c "import sherpa_onnx, soundcard, fastapi, uvicorn, cryptography, numpy" >nul 2>nul
if not errorlevel 1 goto start_app

echo 正在安装依赖（优先使用清华镜像源）...
"%VENV_PY%" -m pip install --upgrade pip -i https://pypi.tuna.tsinghua.edu.cn/simple
"%VENV_PY%" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
if not errorlevel 1 goto start_app

echo 镜像源安装失败，改用官方 PyPI 重试...
"%VENV_PY%" -m pip install -r requirements.txt
if errorlevel 1 goto pip_failed
goto start_app

:pip_failed
echo [错误] 依赖安装失败，请检查网络后重试。
pause
exit /b 1

:start_app
echo [3/3] 启动跑团Studio...
"%VENV_PY%" run.py %*
set "RC=%errorlevel%"
if "%RC%"=="0" goto done
echo.
echo 程序异常退出（代码 %RC%）。如端口或依赖有问题，请查看上方提示。
pause

:done
endlocal
