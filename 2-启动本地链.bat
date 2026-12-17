@echo off
cd /d "%~dp0"
set PATH=D:\foundry\bin;%PATH%
echo ============================================================
echo   启动本地链 anvil (chainId 31337)
echo ============================================================
echo.
echo   这个窗口不要关。关掉窗口链就停了。
echo   数据会存到 state.json，下次启动接着用。
echo.
echo   10 个测试账户，每个 10000 ETH，私钥在启动输出里。
echo ------------------------------------------------------------
anvil --state .\state.json
pause
