from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest

from backend.app import main
from backend.app.database import init_db
from backend.app.services.binance_client import BinanceClient


async def prepare_db(tmp_path, monkeypatch):
    path = str(tmp_path / "preferences.db")
    monkeypatch.setattr(main.settings, "DB_PATH", path)
    await init_db(path)
    return path


def mock_holdings(monkeypatch):
    monkeypatch.setattr(main.binance_client, "api_key", "test-key")
    monkeypatch.setattr(main.binance_client, "api_secret", "test-secret")
    monkeypatch.setattr(
        main.binance_client,
        "get_account_balances",
        AsyncMock(return_value=[{"asset": "TSLAB", "total": 2.0, "wallet": "现货账户"}]),
    )
    monkeypatch.setattr(main.binance_client, "get_ticker_price", AsyncMock(return_value=100.0))
    monkeypatch.setattr(main.binance_client, "get_average_buy_price", AsyncMock(return_value=90.0))


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", [4.0, 0.0, 8.0])
async def test_new_positions_use_saved_default(tmp_path, monkeypatch, interval):
    path = await prepare_db(tmp_path, monkeypatch)
    mock_holdings(monkeypatch)
    monkeypatch.setattr(main, "apply_runtime_config", AsyncMock())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        if interval != 4:
            saved = await client.post("/api/config", json={"default_check_interval_hours": interval})
            assert saved.status_code == 200
        config = (await client.get("/api/config")).json()
        assert config["default_check_interval_hours"] == interval
        created = await client.post(
            "/api/positions",
            json={"symbol": "NVDABUSDT", "buy_price": 100.0, "quantity": 1.0},
        )
        assert created.status_code == 200
    await main.perform_binance_sync()
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute("SELECT check_interval_hours FROM positions ORDER BY id")
        assert [row[0] for row in await cursor.fetchall()] == [interval, interval]


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", [0.0, 4.0, 8.0])
async def test_sync_retains_settings_when_position_is_reimported(tmp_path, monkeypatch, interval):
    path = await prepare_db(tmp_path, monkeypatch)
    mock_holdings(monkeypatch)
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            INSERT INTO positions (symbol, buy_price, quantity, check_interval_hours,
                                   ladder_alerts, include_ai_analysis, preferences_customized, is_active)
            VALUES ('TSLABUSDT', 90, 1, ?, '[5.0, 10.0]', 0, 1, 0)
            """,
            (interval,),
        )
        await db.commit()
    result = await main.perform_binance_sync()
    assert result["count"] == 1
    await main.perform_binance_sync()
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            """
            SELECT check_interval_hours, ladder_alerts, quantity
            FROM positions WHERE is_active = 1
            """
        )
        assert await cursor.fetchall() == [(interval, "[5.0, 10.0]", 2.0)]


@pytest.mark.asyncio
async def test_reimport_ignores_legacy_uncustomized_settings(tmp_path, monkeypatch):
    path = await prepare_db(tmp_path, monkeypatch)
    mock_holdings(monkeypatch)
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            INSERT INTO positions (symbol, buy_price, quantity, check_interval_hours,
                                   ladder_alerts, include_ai_analysis, is_active)
            VALUES ('TSLABUSDT', 90, 1, 0.5, '[2.0, 3.0, 5.0, 8.0]', 0, 0)
            """
        )
        await db.commit()
    await main.perform_binance_sync()
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute("SELECT check_interval_hours FROM positions WHERE is_active = 1")
        assert await cursor.fetchall() == [(4.0,)]


@pytest.mark.asyncio
async def test_edited_settings_survive_close_and_reimport(tmp_path, monkeypatch):
    path = await prepare_db(tmp_path, monkeypatch)
    mock_holdings(monkeypatch)
    await main.perform_binance_sync()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        positions = (await client.get("/api/positions")).json()
        updated = await client.put(
            f"/api/positions/{positions[0]['id']}",
            json={"check_interval_hours": 8.0},
        )
        assert updated.status_code == 200
    holdings = main.binance_client.get_account_balances
    monkeypatch.setattr(main.binance_client, "get_account_balances", AsyncMock(return_value=[]))
    assert (await main.perform_binance_sync())["deactivated"] == ["TSLABUSDT"]
    monkeypatch.setattr(main.binance_client, "get_account_balances", holdings)
    await main.perform_binance_sync()
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute("SELECT check_interval_hours FROM positions WHERE is_active = 1")
        assert await cursor.fetchall() == [(8.0,)]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_wallet", ["spot", "funding"])
async def test_failed_account_read_does_not_deactivate_positions(tmp_path, monkeypatch, failing_wallet):
    path = await prepare_db(tmp_path, monkeypatch)
    mock_holdings(monkeypatch)
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            INSERT INTO positions (symbol, buy_price, quantity, check_interval_hours)
            VALUES ('TSLABUSDT', 90, 1, 4)
            """
        )
        await db.commit()

    client = BinanceClient(api_key="test-key", api_secret="test-secret")
    monkeypatch.setattr(main.binance_client, "get_account_balances", client.get_account_balances)
    status_spot = 401 if failing_wallet == "spot" else 200
    status_funding = 403 if failing_wallet == "funding" else 200
    monkeypatch.setattr(
        httpx.AsyncClient,
        "get",
        AsyncMock(return_value=httpx.Response(status_spot, json={"code": -2015} if status_spot != 200 else {"balances": []})),
    )
    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        AsyncMock(return_value=httpx.Response(status_funding, json={"code": -2015} if status_funding != 200 else [])),
    )
    with pytest.raises(RuntimeError):
        await main.perform_binance_sync()
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute("SELECT quantity, check_interval_hours, is_active FROM positions")
        assert await cursor.fetchall() == [(1.0, 4.0, 1)]


@pytest.mark.asyncio
async def test_failed_price_read_does_not_deactivate_position(tmp_path, monkeypatch):
    path = await prepare_db(tmp_path, monkeypatch)
    mock_holdings(monkeypatch)
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            INSERT INTO positions (symbol, buy_price, quantity, check_interval_hours)
            VALUES ('TSLABUSDT', 90, 1, 4)
            """
        )
        await db.commit()
    monkeypatch.setattr(main.binance_client, "get_ticker_price", AsyncMock(side_effect=RuntimeError("timeout")))
    with pytest.raises(RuntimeError):
        await main.perform_binance_sync()
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute("SELECT check_interval_hours, is_active FROM positions")
        assert await cursor.fetchall() == [(4.0, 1)]


@pytest.mark.asyncio
async def test_explicit_interval_overrides_default(tmp_path, monkeypatch):
    path = await prepare_db(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        response = await client.post(
            "/api/positions",
            json={"symbol": "TSLABUSDT", "buy_price": 90, "quantity": 1, "check_interval_hours": 0},
        )
        assert response.status_code == 200
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute("SELECT check_interval_hours FROM positions")
        assert await cursor.fetchone() == (0.0,)


@pytest.mark.asyncio
async def test_confirmed_empty_balance_still_closes_position(tmp_path, monkeypatch):
    path = await prepare_db(tmp_path, monkeypatch)
    mock_holdings(monkeypatch)
    async with aiosqlite.connect(path) as db:
        await db.execute("INSERT INTO positions (symbol, buy_price, quantity) VALUES ('TSLABUSDT', 90, 1)")
        await db.commit()
    monkeypatch.setattr(main.binance_client, "get_account_balances", AsyncMock(return_value=[]))
    assert (await main.perform_binance_sync())["deactivated"] == ["TSLABUSDT"]
