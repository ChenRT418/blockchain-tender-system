# Security and Content Notes

本仓库是公开作品集展示版，只用于本地 anvil 演示。

## 已移除

- `accounts.json` 中的演示私钥，改为 `accounts.example.json` 模板
- 本地链状态、broadcast 部署记录、cache 和 out 编译产物
- SQLite 索引数据库、上传文件和运行日志
- 脚本中写死的 anvil 私钥，改为环境变量读取

## 使用边界

- 只连接本地 anvil，不要连接主网。
- 不要把真实私钥填进 `accounts.json`，不要接收真实资产。
- `accounts.json`、`.env`、数据库和上传文件已加入 `.gitignore`。
- HMAC 密钥可通过 `TENDER_HMAC_SECRET` 设置；未设置时服务启动会生成临时密钥，重启后旧票据失效。
- 争议模块为演示级记录，不联动 Escrow 资金；资质注销后重申请的页面文案仍是已知待优化项。
