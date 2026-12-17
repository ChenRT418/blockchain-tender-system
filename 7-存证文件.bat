@echo off
chcp 936 >nul
title 文件存证
cd /d "%~dp0"

set "PY=C:\Users\33749\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

if "%~1"=="" (
  echo ============================================================
  echo   文件存证
  echo   用法：把要存证的文件直接拖到这个 bat 图标上
  echo   会算 SHA-256、复制到 storage\files、登记到数据库
  echo ============================================================
  echo.
  echo 想同时回写链上（交付物），用命令行：
  echo   python -m indexer.anchor --file 文件 --kind deliverable --tender 0x项目 --milestone 0 --key 0x私钥
  echo.
  pause
  exit /b
)

"%PY%" -m indexer.anchor --file "%~1" --kind deliverable
echo.
pause
