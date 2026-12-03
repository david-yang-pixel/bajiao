# 八角 · 币安持仓监控与提醒工作台

专注于币安美股代币与原生股票持仓的只读监控与价格风控提醒，不包含 AI 分析与自动下单功能。

## 核心功能

- **持仓监控**：自动同步币安现货、资金与股票钱包余额，展示真实买入成本、最新报价、分币种市值与未实现盈亏、行内风控价位区间标尺，支持分类筛选、关键词搜索与排序。
- **价格提醒**：后台每 30 秒扫描一次持仓，支持止盈价、止损价、正向阶梯涨幅（%）与定时巡检汇报；失败投递不误记为已送达并允许重试。
- **提醒记录**：按投递状态（已送达 / 失败）与提醒类型筛选审计日志。
- **多渠道通知**：支持飞书 Webhook、企业微信 Webhook，以及可选的飞书双向应用机器人快捷指令（`持仓` / `开启保本` / `止损 245` / `止盈 260`）。
- **轻量单容器部署**：前端为独立原生 HTML / CSS / JS，无外部 CDN 与前端构建步骤；后端为 FastAPI + SQLite 单容器服务。

## 快速启动

需要 Python 3.11+。

```bash
cp .env.example .env
# 按需填写 ADMIN_PASSWORD、币安只读 API Key/Secret 与通知 Webhook
```

### Docker Compose

```bash
docker compose up -d --build
```

访问 `http://localhost:8000`，健康检查 `/api/health`，接口文档 `/docs`。

### 本地运行

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.txt
.venv/bin/python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

> 仅支持单实例、单 worker（`--workers 1`），确保后台监控锁与定时汇报状态一致。

## 验证与测试

```bash
.venv/bin/python -m pytest backend/tests -q -p no:cacheprovider
node --check backend/app/static/app.js
git diff --check
```

## CI/CD 说明

详见 [docs/cicd.md](docs/cicd.md)。升级至此单容器版本前，如生产服务器仍运行旧版接收端，请先运行一次 `python3 scripts/setup_cicd.py --ssh-host <host>` 更新接收端。

> 本工具仅用于持仓监控与行情提醒，不涉及自动交易，不构成投资建议。
