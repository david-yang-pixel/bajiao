# CI/CD：构建、部署与旧镜像清理

## 触发与目标

- 源码仓库：`david-yang-pixel/bajiao`，同名 GHCR 镜像公开可拉取。镜像只包含应用代码与依赖，不包含服务器环境配置、数据库或部署私钥。
- 向发布分支（`main` / `feat/swing-analysis`）推送自动测试、构建并部署；Pull Request 仅构建与测试。
- 生产运行单容器 `binance-bstocks-analysis-bot`，端口 8000，项目目录 `/opt/bstocks-bot`。若此前服务器上遗留了旧版 `bajiao-agent` 容器，新版本健康切流后会自动安全下线并清理其旧镜像。

## 流程

1. 按固定提交 SHA 检出源码与第三方 Action。
2. 检查前端语法 `node --check backend/app/static/app.js`。
3. 构建 Linux amd64 镜像并在无外网环境下运行 `pytest backend/tests`。
4. 仅发布分支将镜像推送至 GHCR 并按 `@sha256:...` 摘要通过受限 SSH 入口部署。
5. 切换前备份 SQLite（权限 0600）与运行时环境；切流后校验健康状态、revision、数据库关键状态与 `.env`；失败自动回滚旧容器。
6. 成功后删除旧回滚容器，并清理本项目未被引用的旧镜像。

## 更新服务器接收端

本版本移除 `bajiao-agent` 后，部署请求精简为 5 个字段（移除 `agent_image`）。**首次部署本版本前**，请在本机运行一次：

```bash
python3 scripts/setup_cicd.py --ssh-host <host>
```

以更新远端 `/opt/bstocks-bot/ci/deploy_image.py`。后续普通应用更新无需重复运行。
