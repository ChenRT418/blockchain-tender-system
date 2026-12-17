@echo off
chcp 936 >nul
title 阶段2验收
cd /d "%~dp0"

set "PY=C:\Users\33749\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo ============================================================
echo   阶段 2 验收：索引器 + SQLite + 文件存证
echo ============================================================
echo.
echo 这个脚本会自动做四件事：
echo   1. 在链上发一串交易，走完一个完整项目（立项到放款）
echo   2. 启动索引器，测它多久能把事件写进数据库（要求 30 秒内）
echo   3. 杀掉索引器再启动，验证不重复插入、不漏块
echo   4. 逐条比对业务表与链上数据是否一致
echo.
echo 验收用的是一条临时库 data\_verify\stage2-<时间>.db，
echo 不会动你的生产库 data\tender.db，跑多少次都不影响历史数据。
echo.
echo 前提：2-启动本地链.bat 的窗口开着，且合约已部署。
echo.
pause
echo.

"%PY%" -m indexer.verify_stage2

echo.
echo ============================================================
echo 跑完了。想看数据就双击 5-启动查询接口.bat
echo ============================================================
pause
