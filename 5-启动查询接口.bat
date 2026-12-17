@echo off
chcp 936 >nul
title 查询接口
cd /d "%~dp0"

set "PY=C:\Users\33749\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo ============================================================
echo   链上招投标 - 查询接口
echo   看板      http://127.0.0.1:8000
echo   接口文档  http://127.0.0.1:8000/docs
echo ============================================================
echo.
echo 正在新窗口启动服务，4 秒后自动打开浏览器...
echo 服务窗口关掉，接口就停了。
echo.

start "查询接口服务" "%PY%" -m api.server
timeout /t 4 >nul
start "" http://127.0.0.1:8000
exit
