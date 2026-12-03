import json
import pytest
from httpx import ASGITransport, AsyncClient
from unittest.mock import AsyncMock, patch

from backend.app.main import app
from backend.app import main
from backend.app.database import init_db
from backend.app.services.symbol_universe import MarketDataUnavailable


@pytest.mark.asyncio
async def test_health_check(monkeypatch):
    monkeypatch.setenv("APP_REVISION", "fixture-revision")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.get("/api/health")
        assert res.status_code == 200
        assert res.json() == {"status": "ok", "service": "binance-bstocks-bot", "revision": "fixture-revision"}


@pytest.mark.asyncio
async def test_symbols_endpoint_falls_back_to_builtin_list(monkeypatch):
    async def unavailable(force=False):
        raise MarketDataUnavailable("币安标的池读取失败，且无可用缓存")

    monkeypatch.setattr(main.symbol_universe, "get", unavailable)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.get("/api/bstocks/symbols")
        assert res.status_code == 200
        data = res.json()
        assert data["fallback"] is True
        assert {"symbol": "NVDABUSDT", "underlying_symbol": "NVDA"} in data["symbols"]


@pytest.mark.asyncio
async def test_index_html_cache_busts_static_assets():
    import re
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.get("/")
        assert res.status_code == 200
        assert "no-store" in res.headers.get("cache-control", "")
        css_match = re.search(r'href="\.(/styles\.css\?v=[0-9a-f]{10})"', res.text)
        js_match = re.search(r'src="\.(/app\.js\?v=[0-9a-f]{10})"', res.text)
        assert css_match and js_match
        css_res = await ac.get(css_match.group(1))
        js_res = await ac.get(js_match.group(1))
        assert css_res.status_code == 200 and "immutable" in css_res.headers.get("cache-control", "")
        assert js_res.status_code == 200 and "immutable" in js_res.headers.get("cache-control", "")


@pytest.mark.asyncio
async def test_ai_analysis_endpoints_removed():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        for method, path in [
            ("GET", "/api/analysis/picks"),
            ("GET", "/api/analysis/status"),
            ("POST", "/api/analysis/run"),
            ("GET", "/api/agent/status"),
            ("POST", "/api/positions/1/analyze"),
        ]:
            res = await ac.request(method, path)
            assert res.status_code in (404, 405)


@pytest.mark.asyncio
async def test_positions_crud(tmp_path, monkeypatch):
    db_file = str(tmp_path / "test_api.db")
    monkeypatch.setattr("backend.app.config.settings.DB_PATH", db_file)
    await init_db(db_file)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "symbol": "AAPLB",
            "buy_price": 180.0,
            "quantity": 10.0,
            "take_profit_price": 200.0,
            "stop_loss_price": 170.0,
            "check_interval_hours": 2,
            "ladder_alerts": [5.0, 10.0],
        }
        res = await ac.post("/api/positions", json=payload)
        assert res.status_code == 200
        pos_id = res.json()["id"]

        with patch("backend.app.main.binance_client.get_ticker_price", new_callable=AsyncMock) as mock_price:
            mock_price.return_value = 198.0
            list_res = await ac.get("/api/positions")
            assert list_res.status_code == 200
            positions = list_res.json()
            assert len(positions) == 1
            assert positions[0]["symbol"] == "AAPLB"
            assert positions[0]["current_price"] == 198.0
            assert positions[0]["pnl_pct"] == 10.0

        del_res = await ac.delete(f"/api/positions/{pos_id}")
        assert del_res.status_code == 200

        list_res2 = await ac.get("/api/positions")
        assert len(list_res2.json()) == 0


@pytest.mark.asyncio
async def test_system_config_endpoints(tmp_path, monkeypatch):
    db_file = str(tmp_path / "test_cfg.db")
    monkeypatch.setattr("backend.app.config.settings.DB_PATH", db_file)
    await init_db(db_file)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.get("/api/config")
        assert res.status_code == 200
        data = res.json()
        assert "binance_mcp_url" in data
        assert "openai_api_key" not in data
        assert "alpaca_api_key" not in data

        payload = {
            "feishu_webhook_url": "https://open.feishu.cn/test",
            "wecom_webhook_url": "https://qyapi.weixin.qq.com/test",
            "default_check_interval_hours": 6,
        }
        post_res = await ac.post("/api/config", json=payload)
        assert post_res.status_code == 200

        with patch("backend.app.services.binance_client.BinanceClient.get_account_balances", new_callable=AsyncMock) as balances:
            balances.return_value = []
            credentials = await ac.post(
                "/api/config/binance-credentials",
                json={"api_key": "A" * 64, "api_secret": "B" * 64},
            )
            assert credentials.status_code == 200

        res2 = await ac.get("/api/config")
        assert res2.status_code == 200
        data2 = res2.json()
        assert data2["has_binance_key"] is True
        assert data2["has_binance_secret"] is True
        assert "******" in data2["binance_api_key"]
        assert data2["binance_api_secret"] == ""
        assert data2["default_check_interval_hours"] == 6.0


@pytest.mark.asyncio
async def test_position_update_and_sync(tmp_path, monkeypatch):
    db_file = str(tmp_path / "test_update_sync.db")
    monkeypatch.setattr("backend.app.config.settings.DB_PATH", db_file)
    await init_db(db_file)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.post(
            "/api/positions",
            json={
                "symbol": "AMZNBUSDT",
                "buy_price": 240.0,
                "quantity": 0.5,
                "take_profit_price": 270.0,
                "stop_loss_price": 220.0,
            },
        )
        assert res.status_code == 200
        pos_id = res.json()["id"]

        up_res = await ac.put(
            f"/api/positions/{pos_id}",
            json={
                "buy_price": 248.33,
                "quantity": 0.65787882,
                "take_profit_price": 280.0,
            },
        )
        assert up_res.status_code == 200

        with patch("backend.app.main.binance_client.get_ticker_price", new_callable=AsyncMock) as mock_p:
            mock_p.return_value = 249.47
            get_res = await ac.get("/api/positions")
            assert get_res.status_code == 200
            data = get_res.json()
            assert len(data) == 1
            assert data[0]["buy_price"] == 248.33
            assert data[0]["quantity"] == 0.65787882
            assert data[0]["take_profit_price"] == 280.0

        with patch("backend.app.main.binance_client.api_key", "test-key"), \
             patch("backend.app.main.binance_client.api_secret", "test-secret"), \
             patch("backend.app.main.binance_client.get_account_balances", new_callable=AsyncMock) as mock_b, \
             patch("backend.app.main.binance_client.get_ticker_price", new_callable=AsyncMock) as mock_tp, \
             patch("backend.app.main.binance_client.get_average_buy_price", new_callable=AsyncMock) as mock_avg:
            mock_b.return_value = [
                {"asset": "AMZNB", "free": 0.65787882, "locked": 0.0, "total": 0.65787882, "wallet": "资金账户"},
                {"asset": "MRVLB", "free": 0.000293, "locked": 0.0, "total": 0.000293, "wallet": "现货账户"},
            ]
            mock_tp.return_value = 249.47
            mock_avg.return_value = None

            sync_res = await ac.post("/api/positions/sync-binance")
            assert sync_res.status_code == 200
            sync_data = sync_res.json()
            assert sync_data["success"] is True
            assert sync_data["count"] == 1
            assert sync_data["synced"][0]["symbol"] == "AMZNBUSDT"
            assert sync_data["synced"][0]["buy_price"] == 248.33
            assert sync_data["synced"][0]["wallet"] == "资金账户"


@pytest.mark.asyncio
async def test_position_test_alert(tmp_path, monkeypatch):
    db_file = str(tmp_path / "test_alert_endpoint.db")
    monkeypatch.setattr("backend.app.config.settings.DB_PATH", db_file)
    await init_db(db_file)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        create_res = await ac.post(
            "/api/positions",
            json={
                "symbol": "AMZNBUSDT",
                "buy_price": 248.33,
                "quantity": 0.6578,
                "check_interval_hours": 0.5,
            },
        )
        pos_id = create_res.json()["id"]

        monkeypatch.setattr(main.notification_service, "_feishu_webhook", "https://open.feishu.cn/hook/test")
        with patch("backend.app.main.binance_client.get_ticker_price", new_callable=AsyncMock) as mock_p, \
             patch("backend.app.main.notification_service.send_position_alert", new_callable=AsyncMock) as mock_alert:
            mock_p.return_value = 249.50
            mock_alert.return_value = True

            test_res = await ac.post(f"/api/positions/{pos_id}/test-alert")
            assert test_res.status_code == 200
            assert test_res.json()["success"] is True
            assert "periodic" in test_res.json()["triggered"]
            mock_alert.assert_called_once()


@pytest.mark.asyncio
async def test_feishu_events_endpoint(tmp_path, monkeypatch):
    db_file = str(tmp_path / "test_feishu_events.db")
    monkeypatch.setattr("backend.app.config.settings.DB_PATH", db_file)
    await init_db(db_file)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        challenge_res = await ac.post(
            "/api/feishu/events",
            json={
                "type": "url_verification",
                "token": "test_token",
                "challenge": "challenge_12345",
            },
        )
        assert challenge_res.status_code == 200
        assert challenge_res.json() == {"challenge": "challenge_12345"}

        with patch("backend.app.main.feishu_bot_service.handle_incoming_text", new_callable=AsyncMock) as mock_handle:
            event_payload = {
                "schema": "2.0",
                "header": {"event_id": "ev_123456", "event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_id": {"open_id": "ou_user1"}},
                    "message": {
                        "message_id": "om_msg123",
                        "chat_id": "oc_chat123",
                        "content": json.dumps({"text": "持仓"}),
                    },
                },
            }
            msg_res = await ac.post("/api/feishu/events", json=event_payload)
            assert msg_res.status_code == 200
            assert msg_res.json() == {"code": 0}
            mock_handle.assert_called_once_with("持仓", "om_msg123", "oc_chat123", "ou_user1")
