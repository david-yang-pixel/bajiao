import asyncio
import base64
import binascii
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import time
from typing import Any, Dict, List
import aiosqlite
import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.app.config import DEFAULT_CHECK_INTERVAL_HOURS, settings
from backend.app.database import init_db
from backend.app.models.schemas import (
    BinanceCredentialsUpdate,
    PositionCreate,
    PositionUpdate,
    SystemConfigSchema,
    TestConnectionRequest,
)
from backend.app.services.binance_client import (
    BinanceAccountError,
    BinanceClient,
    SUPPORTED_BSTOCKS,
    is_equity_asset,
    position_market,
)
from backend.app.services.feishu_bot_service import FeishuBotService
from backend.app.services.notification import NotificationService
from backend.app.services.position_monitor import PositionMonitor
from backend.app.services.symbol_universe import MarketDataUnavailable, UniverseCache

logging.basicConfig(level=logging.INFO)
# HTTPX logs signed request URLs at INFO, including short-lived signatures.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("bstocks_app")

# Singletons
binance_client = BinanceClient()
symbol_universe = UniverseCache(binance_client)
notification_service = NotificationService()
position_monitor = PositionMonitor(
    binance_client=binance_client,
    notification_service=notification_service,
)
feishu_bot_service = FeishuBotService(
    binance_client=binance_client,
    position_monitor=position_monitor,
)

_runtime_config_lock = asyncio.Lock()


async def apply_runtime_config():
    # Concurrent saves must not reload an older snapshot after a newer save.
    async with _runtime_config_lock:
        await _load_runtime_config()


async def _load_runtime_config():
    """Load config from system_configs table and re-initialize service singletons."""
    try:
        async with aiosqlite.connect(settings.DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT key, value FROM system_configs")
            rows = await cursor.fetchall()
            cfg = {r["key"]: r["value"] for r in rows}

        b_key = cfg.get("binance_api_key") or settings.BINANCE_API_KEY
        b_secret = cfg.get("binance_api_secret") or settings.BINANCE_API_SECRET
        b_mcp = cfg.get("binance_mcp_url") or settings.BINANCE_MCP_URL or "https://agent.binance.com/mcp/agentic"
        feishu_url = cfg.get("feishu_webhook_url") or settings.FEISHU_WEBHOOK_URL
        feishu_app_id = cfg.get("feishu_app_id") or settings.FEISHU_APP_ID
        feishu_app_secret = cfg.get("feishu_app_secret") or settings.FEISHU_APP_SECRET
        wecom_url = cfg.get("wecom_webhook_url") or settings.WECOM_WEBHOOK_URL

        binance_client.api_key = b_key
        binance_client.api_secret = b_secret
        binance_client.mcp_url = b_mcp

        notification_service.feishu_webhook = feishu_url or ""
        notification_service.feishu_webhook_url = feishu_url or ""
        notification_service.wecom_webhook = wecom_url or ""
        notification_service.wecom_webhook_url = wecom_url or ""

        feishu_bot_service.set_credentials(feishu_app_id or "", feishu_app_secret or "")
        if feishu_app_id and feishu_app_secret:
            if not feishu_bot_service.is_connected:
                feishu_bot_service.start()
        else:
            feishu_bot_service.stop()

        logger.info("Runtime configuration successfully reloaded.")
    except Exception as e:
        logger.error("Error applying runtime config: %s", e)


# Independent workers: account sync never blocks risk scans.
_monitor_task = None
_background_tasks = []


async def background_monitoring_loop():
    while True:
        try:
            await position_monitor.scan_all_positions(force_periodic=False)
        except Exception:
            logger.warning("Position scan failed; retrying next tick")
        await asyncio.sleep(30)


async def background_sync_loop():
    while True:
        await asyncio.sleep(600)
        if binance_client.api_key and binance_client.api_secret:
            try:
                await perform_binance_sync(min_notional=1.0)
            except Exception:
                logger.warning("Account sync unavailable; existing holdings preserved")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _monitor_task, _background_tasks
    await init_db()
    await apply_runtime_config()
    _background_tasks = [
        asyncio.create_task(worker())
        for worker in (background_monitoring_loop, background_sync_loop)
    ]
    _monitor_task = _background_tasks[0]
    if not settings.ADMIN_PASSWORD:
        logger.warning("Console access password is not configured; restrict access to trusted networks")
    try:
        yield
    finally:
        for task in _background_tasks:
            task.cancel()
        await asyncio.gather(*_background_tasks, return_exceptions=True)
        await position_monitor.close()
        feishu_bot_service.stop()


app = FastAPI(
    title="八角 · 币安持仓监控 API",
    version="2.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def console_access(request: Request, call_next):
    if settings.ADMIN_PASSWORD and request.url.path != "/api/health":
        authorized = False
        try:
            scheme, credentials = request.headers.get("authorization", "").split(" ", 1)
            user, password = base64.b64decode(credentials, validate=True).decode("utf-8").split(":", 1)
            authorized = (
                scheme.lower() == "basic"
                and user == "admin"
                and hmac.compare_digest(password.encode("utf-8"), settings.ADMIN_PASSWORD.encode("utf-8"))
            )
        except (ValueError, UnicodeError, binascii.Error):
            pass
        if not authorized:
            return JSONResponse(
                status_code=401,
                content={"detail": "需要控制台访问认证"},
                headers={"WWW-Authenticate": 'Basic realm="bStocks", charset="UTF-8"'},
            )
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif request.url.path in ("/styles.css", "/app.js"):
        if request.query_params.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


@app.exception_handler(MarketDataUnavailable)
async def market_unavailable(request, exc):
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(RequestValidationError)
async def safe_config_validation_error(request: Request, exc: RequestValidationError):
    errors = [{k: e[k] for k in ("loc", "msg", "type") if k in e} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.get("/api/health")
async def health_check():
    return {
        "status": "ok",
        "service": "binance-bstocks-bot",
        "revision": os.environ.get("APP_REVISION", "unknown"),
    }


def _universe_rows(pairs) -> list[dict]:
    return [{"symbol": p.symbol, "underlying_symbol": p.underlying} for p in pairs]


@app.get("/api/bstocks/symbols")
async def get_symbols():
    try:
        return {"symbols": _universe_rows(await symbol_universe.get())}
    except MarketDataUnavailable:
        # Built-in list keeps the position form usable while Binance is unreachable.
        fallback = [{"symbol": s, "underlying_symbol": s.removesuffix("BUSDT")} for s in SUPPORTED_BSTOCKS]
        return {"symbols": fallback, "fallback": True}


@app.get("/api/bstocks/ticker")
async def get_ticker(symbol: str = Query(..., description="e.g. NVDABUSDT")):
    try:
        price = await binance_client.get_ticker_price(symbol)
        return {"symbol": symbol.upper(), "price": price}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/bstocks/klines")
async def get_klines(symbol: str = Query(...), interval: str = "1d", limit: int = 50):
    try:
        data = await binance_client.get_klines(symbol, interval=interval, limit=limit)
        return {"symbol": symbol.upper(), "klines": data}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/positions", response_model=List[Dict[str, Any]])
async def list_positions():
    positions = await position_monitor.get_active_positions()
    limit = asyncio.Semaphore(3)

    async def enrich(pos):
        result = dict(pos)
        market = position_market(pos["symbol"])
        currency = pos.get("cost_currency") or market["quote_currency"]
        comparable = currency == market["quote_currency"]
        try:
            async with limit:
                price = float(await binance_client.get_ticker_price(pos["symbol"]))
            cost, quantity = float(pos["buy_price"] or 0), float(pos["quantity"])
            if not all(math.isfinite(v) and v > 0 for v in (price, quantity)):
                raise ValueError("invalid quote")
            known = math.isfinite(cost) and cost > 0
            result.update(
                current_price=price,
                pnl_pct=round((price / cost - 1) * 100, 2) if known and comparable else None,
                pnl_usd=round((price - cost) * quantity, 4) if known and comparable else None,
                price_status="live",
            )
        except Exception:
            result.update(current_price=None, pnl_pct=None, pnl_usd=None, price_status="unavailable")
        known = math.isfinite(float(pos["buy_price"] or 0)) and float(pos["buy_price"] or 0) > 0
        status = "cost_unknown" if not known else "currency_mismatch" if not comparable else "ready"
        result.update(
            **market,
            cost_status="known" if known else "unknown",
            cost_currency=currency,
            pnl_status=status if status != "ready" else result["price_status"],
            monitor_status=status,
        )
        if not known:
            result["buy_price"] = None
        return result

    return await asyncio.gather(*(enrich(pos) for pos in positions))


async def get_default_check_interval_hours(db: aiosqlite.Connection) -> float:
    cursor = await db.execute("SELECT value FROM system_configs WHERE key = 'default_check_interval_hours'")
    row = await cursor.fetchone()
    return float(row[0]) if row else DEFAULT_CHECK_INTERVAL_HOURS


PREFERENCE_FIELDS = {"check_interval_hours", "ladder_alerts"}


@app.post("/api/positions")
async def create_position(pos: PositionCreate):
    cost_currency = pos.cost_currency or position_market(pos.symbol)["quote_currency"]
    if not is_equity_asset(pos.symbol) and cost_currency != "USDT":
        raise HTTPException(status_code=422, detail="现货持仓成本币种必须为 USDT")
    async with aiosqlite.connect(settings.DB_PATH) as db:
        ladder_json = json.dumps(pos.ladder_alerts)
        interval_hours = pos.check_interval_hours
        if interval_hours is None:
            interval_hours = await get_default_check_interval_hours(db)
        customized = bool(pos.model_fields_set & PREFERENCE_FIELDS)
        cursor = await db.execute(
            """
            INSERT INTO positions (symbol, buy_price, quantity, take_profit_price, stop_loss_price, check_interval_hours, ladder_alerts, include_ai_analysis, preferences_customized, is_active, cost_currency)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 1, ?)
            """,
            (
                pos.symbol.upper(),
                pos.buy_price,
                pos.quantity,
                pos.take_profit_price,
                pos.stop_loss_price,
                interval_hours,
                ladder_json,
                1 if customized else 0,
                cost_currency,
            ),
        )
        await db.commit()
        new_id = cursor.lastrowid
        position_monitor._last_periodic_times[new_id] = time.time()
        return {"id": new_id, "message": "Position created successfully"}


@app.put("/api/positions/{position_id}")
async def update_position(position_id: int, pos: PositionUpdate):
    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM positions WHERE id = ?", (position_id,))
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Position not found")
        old_currency = row["cost_currency"] or position_market(row["symbol"])["quote_currency"]
        if pos.cost_currency is not None:
            if not is_equity_asset(row["symbol"]) and pos.cost_currency != "USDT":
                raise HTTPException(status_code=422, detail="现货持仓成本币种必须为 USDT")
            if pos.cost_currency != old_currency and pos.buy_price is None:
                raise HTTPException(status_code=422, detail="变更成本币种时请填写对应币种的真实成本，不会自动兑换")

        threshold_changed = any(
            k in pos.model_fields_set and getattr(pos, k) != row[k]
            for k in ("take_profit_price", "stop_loss_price")
        )
        threshold_changed = threshold_changed or (pos.buy_price is not None and pos.buy_price != row["buy_price"])
        threshold_changed = threshold_changed or (pos.cost_currency is not None and pos.cost_currency != old_currency)
        if pos.ladder_alerts is not None:
            try:
                previous_ladder = json.loads(row["ladder_alerts"] or "[]")
            except (ValueError, TypeError):
                previous_ladder = []
            threshold_changed = threshold_changed or pos.ladder_alerts != previous_ladder
        updates = []
        params = []
        if pos.buy_price is not None:
            updates.append("buy_price = ?")
            params.append(pos.buy_price)
            updates.append("cost_source = 'manual'")
        if pos.cost_currency is not None:
            updates.append("cost_currency = ?")
            params.append(pos.cost_currency)
        if pos.quantity is not None:
            updates.append("quantity = ?")
            params.append(pos.quantity)
        if "take_profit_price" in pos.model_fields_set:
            updates.append("take_profit_price = ?")
            params.append(pos.take_profit_price)
        if "stop_loss_price" in pos.model_fields_set:
            updates.append("stop_loss_price = ?")
            params.append(pos.stop_loss_price)
        if pos.check_interval_hours is not None:
            updates.append("check_interval_hours = ?")
            params.append(pos.check_interval_hours)
        if pos.ladder_alerts is not None:
            updates.append("ladder_alerts = ?")
            params.append(json.dumps(pos.ladder_alerts))
        if pos.model_fields_set & PREFERENCE_FIELDS:
            updates.append("preferences_customized = 1")

        if updates:
            params.append(position_id)
            await db.execute(f"UPDATE positions SET {', '.join(updates)} WHERE id = ?", params)
            if threshold_changed:
                await db.execute(
                    """UPDATE positions SET alert_reset_after_id=(
                    SELECT COALESCE(MAX(id),0) FROM alert_logs WHERE position_id=?) WHERE id=?""",
                    (position_id, position_id),
                )
            await db.commit()

        if threshold_changed:
            position_monitor.clear_position_milestones(position_id)

    return {"message": "Position updated successfully"}


@app.delete("/api/positions/{position_id}")
async def remove_position(position_id: int):
    async with aiosqlite.connect(settings.DB_PATH) as db:
        await db.execute("UPDATE positions SET is_active = 0 WHERE id = ?", (position_id,))
        await db.commit()
    position_monitor._last_periodic_times.pop(position_id, None)
    position_monitor.clear_position_milestones(position_id)
    return {"message": "Position closed/deactivated"}


@app.post("/api/positions/{position_id}/test-alert")
async def test_position_alert(position_id: int):
    if not notification_service.feishu_webhook and not notification_service.wecom_webhook:
        raise HTTPException(
            status_code=400,
            detail="尚未配置飞书或企业微信 Webhook 地址，请先在设置中配置并保存。",
        )

    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM positions WHERE id = ?", (position_id,))
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="持仓标的不存在")
        pos = dict(row)

    buy_price = float(pos.get("buy_price") or 0.0)
    if not math.isfinite(buy_price) or buy_price <= 0:
        raise HTTPException(status_code=409, detail="请先补填真实持仓成本，再测试盈亏提醒")
    quote_currency = position_market(pos["symbol"])["quote_currency"]
    if (pos.get("cost_currency") or quote_currency) != quote_currency:
        raise HTTPException(status_code=409, detail="成本与行情币种不同，未做汇率换算，暂不发送盈亏提醒")
    try:
        curr_price = await binance_client.get_ticker_price(pos["symbol"])
    except Exception:
        raise HTTPException(status_code=503, detail="币安行情暂不可用，请稍后重试") from None

    pnl_pct = ((curr_price - buy_price) / buy_price) * 100.0 if buy_price > 0 else 0.0
    qty = float(pos.get("quantity") or 0.0)
    pnl_usd = (curr_price - buy_price) * qty if math.isfinite(qty) and qty > 0 else None

    interval_hours = float(
        pos.get("check_interval_hours")
        if pos.get("check_interval_hours") is not None
        else DEFAULT_CHECK_INTERVAL_HOURS
    )
    if interval_hours <= 0:
        interval_str = "已关闭定时播报"
    elif interval_hours < 1:
        interval_str = f"每 {int(round(interval_hours * 60))} 分钟"
    elif interval_hours == int(interval_hours):
        interval_str = f"每 {int(interval_hours)} 小时"
    else:
        interval_str = f"每 {interval_hours:.1f} 小时"

    note = f"手动点击测试（当前设定周期: {interval_str}）"

    sent = await notification_service.send_position_alert(
        symbol=pos["symbol"],
        buy_price=buy_price,
        curr_price=curr_price,
        pnl_pct=pnl_pct,
        alert_type="periodic",
        extra_note=note,
        pnl_usd=pnl_usd,
    )

    if not sent:
        await position_monitor.log_alert(pos["id"], pos["symbol"], note, "periodic", status="failed")
        raise HTTPException(
            status_code=502,
            detail="飞书/企微机器人发送失败，请检查 Webhook 地址是否有效或机器人是否仍在群内。",
        )

    await position_monitor.log_alert(pos["id"], pos["symbol"], note, "periodic")
    position_monitor._last_periodic_times[pos["id"]] = time.time()

    return {
        "success": True,
        "message": f"已推送 {pos['symbol']} 测试提醒",
        "triggered": ["periodic"],
        "curr_price": round(curr_price, 2),
        "pnl_pct": round(pnl_pct, 2),
    }


_account_sync_lock = asyncio.Lock()


async def perform_binance_sync(min_notional: float = 1.0) -> Dict[str, Any]:
    # Scheduled and manual requests must not insert duplicate active holdings.
    async with _account_sync_lock:
        return await _perform_binance_sync(min_notional)


async def _perform_binance_sync(min_notional: float) -> Dict[str, Any]:
    """Sync native equity and spot balances without crossing price/cost units."""
    if not binance_client.api_key or not binance_client.api_secret:
        return {
            "success": False,
            "count": 0,
            "synced": [],
            "deactivated": [],
            "skipped": [],
            "warnings": [],
            "message": "未配置币安 API Key 或 API Secret",
        }
    balances = await binance_client.get_account_balances()
    synced, skipped, warnings, valid_symbols = [], [], [], set()
    reset_ids = []
    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        default_interval = await get_default_check_interval_hours(db)
        active = {
            r["symbol"]
            for r in await (await db.execute("SELECT symbol FROM positions WHERE is_active=1")).fetchall()
        }
        for balance in balances:
            asset, qty = balance["asset"].upper(), float(balance["total"])
            if not math.isfinite(qty) or qty < 0:
                raise RuntimeError("币安资产数量异常，本次同步已取消，现有持仓保持不变")
            if asset in {"USDT", "BUSD", "FDUSD", "USDC", "BNB", "LDUSDT", "DAI"} or qty == 0:
                continue
            equity = is_equity_asset(asset)
            if not equity and qty <= 1e-6:
                skipped.append({"asset": asset, "reason": "数量低于粉尘阈值"})
                continue
            candidates = [asset] if equity or asset.endswith("USDT") else [asset + "USDT"]
            symbol = asset if equity else None
            current = None
            for candidate in candidates:
                try:
                    price = float(await binance_client.get_ticker_price(candidate))
                    if math.isfinite(price) and price > 0:
                        symbol, current = candidate, price
                        break
                except Exception:
                    pass
            if symbol is None:
                if active.intersection(candidates):
                    raise RuntimeError("币安行情读取失败，本次同步已取消，现有持仓保持不变")
                skipped.append({"asset": asset, "reason": "未找到有效 USDT 现货报价"})
                continue
            market = position_market(symbol)
            notional = qty * current if current is not None else None
            if not equity and notional < min_notional:
                skipped.append({"asset": asset, "reason": f"市值低于 {min_notional:g} USDT 粉尘阈值"})
                continue
            valid_symbols.add(symbol)
            if current is None:
                warnings.append({"asset": asset, "reason": "股票报价暂不可用，持仓已保留，暂不计算盈亏"})

            cursor = await db.execute(
                "SELECT * FROM positions WHERE symbol=? AND is_active=1 ORDER BY id DESC LIMIT 1", (symbol,)
            )
            existing = await cursor.fetchone()
            if equity and existing is None:
                existing = await (
                    await db.execute("SELECT * FROM positions WHERE symbol=? ORDER BY id DESC LIMIT 1", (symbol,))
                ).fetchone()
            old_cost = float(existing["buy_price"] or 0) if existing else 0
            old_source = existing["cost_source"] if existing else "unknown"
            old_currency = (
                (existing["cost_currency"] or market["quote_currency"]) if existing else market["quote_currency"]
            )
            cost_currency = market["quote_currency"]
            recovered = None
            if equity:
                average = (
                    None
                    if old_cost > 0 and old_source == "manual"
                    else await binance_client.get_equity_average_buy_price(symbol, qty)
                )
                if average is None and not (old_cost > 0 and old_source == "manual"):
                    recovered = await binance_client.get_equity_conversion_cost(
                        symbol,
                        qty,
                        asset_balances={r["asset"].upper(): float(r["total"]) for r in balances},
                    )
            else:
                average = await binance_client.get_average_buy_price(symbol)
            if average is not None and (not math.isfinite(average) or average <= 0):
                average = None
            if equity and old_cost > 0 and old_source == "manual":
                cost, source, cost_currency = old_cost, "manual", old_currency
            elif average is not None:
                cost, source = average, "trade_history_ex_fees"
            elif recovered is not None:
                cost, source, cost_currency = recovered["price"], "token_conversion_history", recovered["currency"]
            elif old_cost > 0 and (old_source == "manual" or not equity):
                cost, source, cost_currency = old_cost, old_source, old_currency
            else:
                cost, source = 0.0, "unknown"

            if existing:
                if equity:
                    await db.execute(
                        """UPDATE positions SET quantity=?,
                        buy_price=CASE WHEN cost_source='manual' AND buy_price>0 THEN buy_price ELSE ? END,
                        cost_source=CASE WHEN cost_source='manual' AND buy_price>0 THEN cost_source ELSE ? END,
                        cost_currency=CASE WHEN cost_source='manual' AND buy_price>0 THEN cost_currency ELSE ? END,
                        is_active=1 WHERE id=?""",
                        (qty, cost, source, cost_currency, existing["id"]),
                    )
                    live = await (
                        await db.execute(
                            "SELECT buy_price,cost_source,cost_currency FROM positions WHERE id=?", (existing["id"],)
                        )
                    ).fetchone()
                    cost, source, cost_currency = (
                        live["buy_price"],
                        live["cost_source"],
                        live["cost_currency"] or market["quote_currency"],
                    )
                else:
                    await db.execute(
                        "UPDATE positions SET quantity=?,buy_price=?,cost_source=?,cost_currency=?,is_active=1 WHERE id=?",
                        (qty, cost, source, cost_currency, existing["id"]),
                    )
                if not existing["is_active"]:
                    await db.execute(
                        """UPDATE positions SET alert_reset_after_id=(
                        SELECT COALESCE(MAX(id),0) FROM alert_logs WHERE position_id=?) WHERE id=?""",
                        (existing["id"], existing["id"]),
                    )
                    reset_ids.append(existing["id"])
                action = "updated" if existing["is_active"] else "reactivated"
            else:
                previous = await (
                    await db.execute(
                        """SELECT check_interval_hours,ladder_alerts
                    FROM positions WHERE symbol=? AND is_active=0 AND preferences_customized=1 ORDER BY id DESC LIMIT 1""",
                        (symbol,),
                    )
                ).fetchone()
                interval, ladder = default_interval, json.dumps([] if equity or cost <= 0 else [2.0, 3.0, 5.0, 8.0])
                if previous:
                    interval = previous["check_interval_hours"] if previous["check_interval_hours"] is not None else interval
                    ladder = previous["ladder_alerts"] if previous["ladder_alerts"] is not None else ladder
                tp = round(cost * 1.05, 4) if cost > 0 and not equity else None
                sl = round(cost * 0.97, 4) if cost > 0 and not equity else None
                await db.execute(
                    """INSERT INTO positions(symbol,buy_price,quantity,take_profit_price,stop_loss_price,
                    check_interval_hours,ladder_alerts,include_ai_analysis,preferences_customized,is_active,cost_source,cost_currency)
                    VALUES(?,?,?,?,?,?,?,0,?,1,?,?)""",
                    (symbol, cost, qty, tp, sl, interval, ladder, int(previous is not None), source, cost_currency),
                )
                action = "added"
            if cost <= 0:
                warnings.append({"asset": asset, "reason": "成交历史不足以核对成本，请手动补填真实成本"})
            elif cost_currency != market["quote_currency"]:
                warnings.append(
                    {
                        "asset": asset,
                        "reason": f"原始成本为 {cost_currency}，行情报价为 {market['quote_currency']}，未做汇率换算",
                    }
                )
            synced.append(
                {
                    "symbol": symbol,
                    "action": action,
                    "quantity": qty,
                    "buy_price": cost if cost > 0 else None,
                    "cost_status": "known" if cost > 0 else "unknown",
                    "cost_source": source,
                    "cost_currency": cost_currency,
                    "current_price": current,
                    "notional": round(notional, 2) if notional is not None else None,
                    "wallet": balance.get("wallet", "币安账户"),
                    **market,
                }
            )
        deactivated = []
        for row in await (await db.execute("SELECT id,symbol FROM positions WHERE is_active=1")).fetchall():
            if row["symbol"] not in valid_symbols:
                await db.execute("UPDATE positions SET is_active=0 WHERE id=?", (row["id"],))
                deactivated.append(row["symbol"])
        await db.commit()
    for position_id in reset_ids:
        position_monitor.clear_position_milestones(position_id)
        position_monitor._last_periodic_times.pop(position_id, None)
        position_monitor._periodic_started_times.pop(position_id, None)
    message = f"成功同步 {len(synced)} 个币安持仓；跳过 {len(skipped)} 个资产，{len(warnings)} 项提示"
    if deactivated:
        message += f"；停止监控 {len(deactivated)} 个已卖出或粉尘标的"
    return {
        "success": True,
        "count": len(synced),
        "synced": synced,
        "deactivated": deactivated,
        "skipped": skipped,
        "warnings": warnings,
        "message": message,
    }


@app.post("/api/positions/sync-binance")
async def sync_binance_positions():
    """Sync user's real Binance Spot/Funding/Equity holdings into active positions monitor."""
    if not binance_client.api_key or not binance_client.api_secret:
        raise HTTPException(
            status_code=400,
            detail="请先在系统设置中配置完整的币安 API Key 和 API Secret",
        )

    try:
        return await perform_binance_sync(min_notional=1.0)
    except Exception as e:
        logger.error("Failed to fetch Binance account balances: %s", e)
        raise HTTPException(status_code=500, detail=f"同步币安持仓失败: {str(e)}")


@app.get("/api/alerts/logs")
async def get_alert_logs():
    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM alert_logs ORDER BY id DESC LIMIT 100")
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


@app.get("/api/config")
async def get_system_config():
    """Retrieve system settings from DB with fallback to environment variables."""
    cfg = {}
    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT key, value FROM system_configs")
        rows = await cursor.fetchall()
        for r in rows:
            cfg[r["key"]] = r["value"]

    def mask(val: str) -> str:
        if not val or len(val) <= 8:
            return "******" if val else ""
        return val[:4] + "******" + val[-4:]

    raw_binance_key = cfg.get("binance_api_key") or settings.BINANCE_API_KEY
    raw_binance_secret = cfg.get("binance_api_secret") or settings.BINANCE_API_SECRET
    raw_feishu_secret = cfg.get("feishu_app_secret") or settings.FEISHU_APP_SECRET

    return {
        "binance_api_key": mask(raw_binance_key),
        "binance_api_secret": "",
        "binance_mcp_url": cfg.get("binance_mcp_url") or settings.BINANCE_MCP_URL or "https://agent.binance.com/mcp/agentic",
        "has_binance_key": bool(raw_binance_key),
        "has_binance_secret": bool(raw_binance_secret),
        "feishu_webhook_url": cfg.get("feishu_webhook_url") or settings.FEISHU_WEBHOOK_URL or "",
        "feishu_app_id": cfg.get("feishu_app_id") or settings.FEISHU_APP_ID or "",
        "feishu_app_secret": mask(raw_feishu_secret),
        "has_feishu_app_secret": bool(raw_feishu_secret),
        "feishu_bot_connected": feishu_bot_service.is_connected,
        "wecom_webhook_url": cfg.get("wecom_webhook_url") or settings.WECOM_WEBHOOK_URL or "",
        "default_check_interval_hours": float(cfg.get("default_check_interval_hours", DEFAULT_CHECK_INTERVAL_HOURS)),
    }


@app.post("/api/config")
async def save_system_config(payload: SystemConfigSchema):
    """Save updated system settings and reload runtime services."""
    dumped = payload.model_dump(exclude_unset=True)
    fields_to_update = {}

    for key in ("binance_api_key", "binance_api_secret"):
        value = str(dumped.get(key) or "").strip()
        if value and "******" not in value:
            raise HTTPException(
                status_code=400,
                detail="普通设置保存不会修改币安凭据，请使用“验证并更新币安凭据”操作",
            )

    for k in (
        "binance_mcp_url",
        "feishu_webhook_url",
        "wecom_webhook_url",
        "feishu_app_id",
        "default_check_interval_hours",
    ):
        if k in dumped and dumped[k] is not None:
            val = str(dumped[k]).strip()
            if k in ("feishu_webhook_url", "wecom_webhook_url", "feishu_app_id"):
                fields_to_update[k] = val
            elif val:
                fields_to_update[k] = val

    if "feishu_app_secret" in dumped and dumped["feishu_app_secret"] and "******" not in str(dumped["feishu_app_secret"]):
        fields_to_update["feishu_app_secret"] = str(dumped["feishu_app_secret"]).strip()

    async with aiosqlite.connect(settings.DB_PATH) as db:
        for k, v in fields_to_update.items():
            if v is not None:
                await db.execute(
                    "INSERT INTO system_configs (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
                    (k, str(v)),
                )
        await db.commit()

    await apply_runtime_config()
    return {"message": "配置已保存并生效"}


@app.post("/api/config/binance-credentials")
async def update_binance_credentials(payload: BinanceCredentialsUpdate, request: Request):
    """Replace a complete pair only after both signed account reads succeed."""
    api_key = payload.api_key.get_secret_value()
    api_secret = payload.api_secret.get_secret_value()
    async with aiosqlite.connect(settings.DB_PATH) as db:
        stored_pair = dict(
            await (
                await db.execute(
                    "SELECT key,value FROM system_configs WHERE key IN ('binance_api_key','binance_api_secret')"
                )
            ).fetchall()
        )
    current_secret = stored_pair.get("binance_api_secret") or settings.BINANCE_API_SECRET
    proof = payload.current_api_secret.get_secret_value() if payload.current_api_secret else ""
    local_setup = request.client and request.client.host in ("127.0.0.1", "::1") and not any(
        header in request.headers for header in ("forwarded", "x-forwarded-for", "x-real-ip")
    )
    if not local_setup and (
        not current_secret or not hmac.compare_digest(proof.encode("utf-8"), current_secret.encode("utf-8"))
    ):
        raise HTTPException(status_code=403, detail="更换币安凭据需验证当前 API Secret，原有凭据保持不变")
    candidate = BinanceClient(api_key=api_key, api_secret=api_secret, mcp_url="")
    try:
        await candidate.get_account_balances()
    except BinanceAccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"币安账户验证未通过（{type(exc).__name__}），原有凭据保持不变") from None

    async with aiosqlite.connect(settings.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        latest_pair = dict(
            await (
                await db.execute(
                    "SELECT key,value FROM system_configs WHERE key IN ('binance_api_key','binance_api_secret')"
                )
            ).fetchall()
        )
        if latest_pair != stored_pair:
            raise HTTPException(status_code=409, detail="币安凭据在验证期间发生变化，请刷新后重试")
        await db.executemany(
            "INSERT INTO system_configs (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
            [("binance_api_key", api_key), ("binance_api_secret", api_secret)],
        )
        await db.commit()
    await apply_runtime_config()
    return {"success": True, "message": "币安账户验证成功，凭据已更新"}


@app.post("/api/config/test")
async def test_connection(req: TestConnectionRequest):
    """Test connectivity for Binance, Feishu, WeCom, or Feishu App Bot."""
    svc = req.service.lower()
    if svc == "binance":
        api_key = req.api_key
        if not api_key or "******" in api_key:
            api_key = binance_client.api_key
        api_secret = req.api_secret.get_secret_value() if req.api_secret else ""
        if not api_secret or "******" in api_secret:
            api_secret = binance_client.api_secret
        if not api_key or not api_secret:
            return {"success": False, "message": "请先配置完整的币安 API Key 和 API Secret"}
        candidate = BinanceClient(api_key=api_key, api_secret=api_secret, mcp_url="")
        try:
            await candidate.get_account_balances()
            return {"success": True, "message": "币安账户鉴权成功，持仓读取正常"}
        except BinanceAccountError as exc:
            return {"success": False, "message": str(exc)}
        except Exception as exc:
            return {"success": False, "message": f"币安账户读取未通过（{type(exc).__name__}）"}

    async with httpx.AsyncClient(timeout=10.0) as client:
        if svc == "feishu":
            url = req.webhook_url or notification_service.feishu_webhook_url
            if not url:
                return {"success": False, "message": "未配置飞书 Webhook 地址"}
            try:
                res = await client.post(
                    url,
                    json={
                        "msg_type": "text",
                        "content": {"text": "【八角持仓监控】飞书 Webhook 连通性测试成功"},
                    },
                )
                data = res.json()
                if res.status_code == 200 and (data.get("code") == 0 or data.get("StatusCode") == 0):
                    return {"success": True, "message": "飞书测试消息已发送"}
                return {"success": False, "message": "飞书返回非成功状态，请检查 Webhook"}
            except Exception:
                return {"success": False, "message": "飞书连接异常，请检查 Webhook"}

        if svc == "wecom":
            url = req.webhook_url or notification_service.wecom_webhook_url
            if not url:
                return {"success": False, "message": "未配置企业微信 Webhook 地址"}
            try:
                res = await client.post(
                    url,
                    json={
                        "msg_type": "markdown",
                        "markdown": {"content": "### 八角持仓监控\n> 企业微信连通性测试成功"},
                    },
                )
                data = res.json()
                if data.get("errcode") == 0:
                    return {"success": True, "message": "企业微信测试消息已发送"}
                return {"success": False, "message": "企业微信返回非成功状态，请检查 Webhook"}
            except Exception:
                return {"success": False, "message": "企业微信连接异常，请检查 Webhook"}

        if svc in ("feishu_bot", "feishu_app"):
            async with aiosqlite.connect(settings.DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                cursor = await db.execute(
                    "SELECT key, value FROM system_configs WHERE key IN ('feishu_app_id', 'feishu_app_secret')"
                )
                rows = await cursor.fetchall()
                cfg_dict = {r["key"]: r["value"] for r in rows}

            app_id = req.app_id or cfg_dict.get("feishu_app_id") or settings.FEISHU_APP_ID
            app_secret = req.app_secret or cfg_dict.get("feishu_app_secret") or settings.FEISHU_APP_SECRET
            if not app_id or not app_secret or "******" in app_secret:
                app_secret = cfg_dict.get("feishu_app_secret") or settings.FEISHU_APP_SECRET

            if not app_id or not app_secret:
                return {"success": False, "message": "未配置飞书 App ID 或 App Secret"}

            try:
                res = await client.post(
                    "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                    json={"app_id": app_id, "app_secret": app_secret},
                )
                data = res.json()
                if data.get("code") == 0:
                    status_text = "长连接运行中" if feishu_bot_service.is_connected else "鉴权通过"
                    return {"success": True, "message": f"飞书应用机器人鉴权成功（{status_text}）"}
                return {"success": False, "message": "飞书应用鉴权失败，请检查 App ID / Secret"}
            except Exception:
                return {"success": False, "message": "飞书应用连接异常"}

    raise HTTPException(status_code=400, detail="不支持的服务测试类型")


@app.post("/api/feishu/events")
async def feishu_events_callback(request: Request, background_tasks: BackgroundTasks):
    """HTTP Callback for Feishu Event Subscriptions."""
    try:
        data = await request.json()
    except Exception:
        return {"code": 0}

    if data.get("type") == "url_verification":
        return {"challenge": data.get("challenge")}

    header = data.get("header", {})
    if header.get("event_type") == "im.message.receive_v1":
        event = data.get("event", {})
        msg = event.get("message", {})
        content_str = msg.get("content", "{}")
        try:
            text = json.loads(content_str).get("text", "")
        except Exception:
            text = ""
        msg_id = msg.get("message_id")
        chat_id = msg.get("chat_id")
        sender_id = event.get("sender", {}).get("sender_id", {}).get("open_id", "")

        if text and msg_id:
            background_tasks.add_task(feishu_bot_service.handle_incoming_text, text, msg_id, chat_id, sender_id)

    return {"code": 0}


# Static Files mount for Web Dashboard
static_dir = os.path.join(os.path.dirname(__file__), "static")


def _asset_version(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:10]


def _render_dashboard_index() -> HTMLResponse:
    root = Path(static_dir)
    html = (root / "index.html").read_text(encoding="utf-8")
    css_path = root / "styles.css"
    js_path = root / "app.js"
    if css_path.is_file():
        html = html.replace('href="./styles.css"', f'href="./styles.css?v={_asset_version(css_path)}"', 1)
    if js_path.is_file():
        html = html.replace('src="./app.js"', f'src="./app.js?v={_asset_version(js_path)}"', 1)
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


if os.path.exists(static_dir):
    @app.get("/", include_in_schema=False)
    @app.get("/index.html", include_in_schema=False)
    async def dashboard_index():
        return _render_dashboard_index()

    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
