@echo off
chcp 936 >nul
title 部署合约到本地链
cd /d "%~dp0"
set PATH=D://foundry//bin;%PATH%

echo ============================================================
echo   把 多签 / 资质 / 争议 / 工厂 四个合约部署到本地 anvil
echo ============================================================
echo.
echo   前提：2-启动本地链.bat 那个窗口还开着。
echo   部署一次就够，链状态随 state.json 保存，下次开机不用再部署。
echo   重新部署会换新地址，之前创建的项目就查不到了。
echo ------------------------------------------------------------
echo.

forge script script/Deploy.s.sol --rpc-url http://127.0.0.1:8545 --broadcast
if errorlevel 1 (
  echo.
  echo [失败] 常见原因：
  echo   1^) 本地链没开，先双击 2-启动本地链.bat
  echo   2^) 找不到 forge，Foundry 没装或没加进 PATH
  echo.
  pause
  exit /b 1
)

echo.
echo ------------------------------------------------------------
echo   部署完成。地址已写进：
echo     broadcast\Deploy.s.sol\31337\run-latest.json
echo   索引器和接口会自动从这里读地址，不用手改配置。
echo.
echo   部署顺序：先造 Multisig(3 委员 / 2 票通过)，
  再把多签地址填进 registry.admin、dispute.arbiter、factory.regulator。
  所以“批准资质”“裁决争议”“批准撤销”都不是一个人能拍的。

  下一步：双击 4-启动索引器.bat
echo ------------------------------------------------------------
pause
