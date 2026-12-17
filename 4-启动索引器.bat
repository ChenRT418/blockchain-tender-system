@echo off
chcp 936 >nul
title 事件索引器
cd /d "%~dp0"

set "PY=C:\Users\33749\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo ============================================================
echo   链上招投标 - 事件索引器
echo   把链上的事件一条条搬进 data\tender.db
echo   这个窗口要一直开着，关掉就停止同步
echo ============================================================
echo.

"%PY%" -m indexer

echo.
echo 索引器已退出。常见原因：
echo   1) 本地链没开 —— 先双击 2-启动本地链.bat
echo   2) 合约没部署 —— 先跑一次 Deploy 脚本
echo.
pause
