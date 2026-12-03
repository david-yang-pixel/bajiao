"""Delivery regressions: real SQLite state, mocked exchange and notification."""
import asyncio
import time
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from backend.app.services.position_monitor import PositionMonitor
from backend.app.database import init_db


async def make_monitor(tmp_path, **overrides):
    path = str(tmp_path / "delivery.db")
    async with aiosqlite.connect(path) as db:
        await db.executescript(
            """
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY, symbol TEXT, buy_price REAL,
                quantity REAL, take_profit_price REAL, stop_loss_price REAL,
                check_interval_hours REAL, ladder_alerts TEXT,
                include_ai_analysis INTEGER, is_active INTEGER
            );
            CREATE TABLE alert_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER,
                symbol TEXT, message TEXT, alert_type TEXT,
                status TEXT NOT NULL DEFAULT 'success',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO positions VALUES
                (1, 'NVDABUSDT', 100, 2, 110, NULL, 0, '[]', 0, 1);
            """
        )
        await db.commit()
    await init_db(path)
    client = AsyncMock()
    client.get_ticker_price.return_value = 115.0
    notify = AsyncMock()
    notify.send_position_alert.return_value = True
    notify.send_text.return_value = True
    monitor = PositionMonitor(binance_client=client, notification_service=notify, db_path=path)
    pos = dict(
        id=1,
        symbol="NVDABUSDT",
        buy_price=100,
        quantity=2,
        take_profit_price=110,
        check_interval_hours=0,
        ladder_alerts=[],
        is_active=1,
    )
    pos.update(overrides)
    return monitor, pos, notify


async def statuses(monitor):
    async with aiosqlite.connect(monitor.db_path) as db:
        rows = await (await db.execute("SELECT status FROM alert_logs ORDER BY id")).fetchall()
    return [row[0] for row in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("alert_type", ["take_profit", "stop_loss", "ladder", "periodic"])
@pytest.mark.parametrize("raises", [False, True])
async def test_failed_delivery_retries_without_advancing_state(tmp_path, caplog, alert_type, raises):
    monitor, pos, notify = await make_monitor(tmp_path, take_profit_price=None)
    if alert_type == "take_profit":
        pos["take_profit_price"] = 110
    elif alert_type == "stop_loss":
        pos["stop_loss_price"] = 120
    elif alert_type == "ladder":
        pos["ladder_alerts"] = [10]
    else:
        pos["check_interval_hours"] = 1
        monitor._last_periodic_times[1] = time.time() - 7200
    old_periodic = monitor._last_periodic_times.get(1)
    notify.send_position_alert.side_effect = [RuntimeError("secret-remote-url") if raises else False, True]
    assert await monitor.check_single_position(pos) == []
    assert monitor._last_periodic_times.get(1) == old_periodic
    assert not monitor._achieved_milestones
    assert await statuses(monitor) == ["failed"]
    assert "secret-remote-url" not in caplog.text
    expected = "ladder_10.0" if alert_type == "ladder" else alert_type
    assert await monitor.check_single_position(pos) == [expected]
    assert await statuses(monitor) == ["failed", "success"]


@pytest.mark.asyncio
@pytest.mark.parametrize("force_periodic", [False, True])
async def test_concurrent_checks_deduplicate_delivery(tmp_path, force_periodic):
    monitor, pos, notify = await make_monitor(tmp_path)
    if force_periodic:
        pos["take_profit_price"] = None

    async def slow_send(*args, **kwargs):
        await asyncio.sleep(0.02)
        return True

    notify.send_position_alert.side_effect = slow_send
    results = await asyncio.gather(
        *(monitor.check_single_position(pos, force_periodic=force_periodic) for _ in range(5))
    )
    assert sum(len(result) for result in results) == 1
    assert notify.send_position_alert.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("alert_type", ["take_profit", "stop_loss", "ladder", "periodic"])
async def test_failed_history_does_not_suppress_restart_alert(tmp_path, alert_type):
    monitor, pos, notify = await make_monitor(tmp_path, take_profit_price=None)
    if alert_type == "take_profit":
        pos["take_profit_price"] = 110
    elif alert_type == "stop_loss":
        pos["stop_loss_price"] = 120
    elif alert_type == "ladder":
        pos["ladder_alerts"] = [10]
    else:
        pos["check_interval_hours"] = 1
    async with aiosqlite.connect(monitor.db_path) as db:
        if alert_type == "periodic":
            await db.execute(
                "INSERT INTO alert_logs(position_id,symbol,message,alert_type,status,created_at) VALUES(1,?,'old','periodic','success','2000-01-01 00:00:00')",
                (pos["symbol"],),
            )
        await db.execute(
            "INSERT INTO alert_logs(position_id,symbol,message,alert_type,status) VALUES(1,?,?,?,'failed')",
            (pos["symbol"], "收益率达成阶梯目标 +10.0%", alert_type),
        )
        await db.commit()
    expected = "ladder_10.0" if alert_type == "ladder" else alert_type
    assert await monitor.check_single_position(pos) == [expected]
    notify.send_position_alert.assert_awaited_once()


@pytest.mark.asyncio
async def test_scan_continues_after_notification_exception(tmp_path):
    monitor, pos, notify = await make_monitor(tmp_path)
    other = dict(pos, id=2, symbol="AMZNBUSDT")
    monitor.get_active_positions = AsyncMock(return_value=[pos, other])
    notify.send_position_alert.side_effect = [RuntimeError("secret-remote-url"), True]
    await monitor.scan_all_positions()
    assert notify.send_position_alert.await_count == 2
    assert await statuses(monitor) == ["failed", "success"]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["buy_price", "current_price"])
@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), "invalid", None])
async def test_invalid_prices_skip_safely(tmp_path, field, bad):
    monitor, pos, notify = await make_monitor(tmp_path)
    if field == "buy_price":
        pos[field] = bad
    else:
        monitor.binance_client.get_ticker_price.return_value = bad
    assert await monitor.check_single_position(pos, force_periodic=True) == []
    notify.send_position_alert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("alert_type", ["take_profit", "stop_loss", "ladder", "periodic"])
async def test_successful_history_survives_restart(tmp_path, alert_type):
    monitor, pos, notify = await make_monitor(tmp_path, take_profit_price=None)
    if alert_type == "take_profit":
        pos["take_profit_price"] = 110
    elif alert_type == "stop_loss":
        pos["stop_loss_price"] = 120
    elif alert_type == "ladder":
        pos["ladder_alerts"] = [2.0, 20.0]
    else:
        pos["check_interval_hours"] = 1
    first = await monitor.check_single_position(pos, force_periodic=alert_type == "periodic")
    assert first == ["ladder_2.0" if alert_type == "ladder" else alert_type]
    restarted = PositionMonitor(
        binance_client=monitor.binance_client,
        notification_service=notify,
        db_path=monitor.db_path,
    )
    assert await restarted.check_single_position(pos) == []
    notify.send_position_alert.assert_awaited_once()
    assert await statuses(monitor) == ["success"]
