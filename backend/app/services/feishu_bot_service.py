import asyncio
import json
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional
import aiosqlite
import httpx
import lark_oapi as lark
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

from backend.app.config import settings
from backend.app.services.binance_client import BinanceClient, position_market
from backend.app.services.position_monitor import PositionMonitor

logger = logging.getLogger(__name__)


class FeishuBotService:
    """
    Feishu Two-Way Bot Service using official WebSocket Long Connection:
    - Real-time command handling: '持仓', '保本', '止损 245', '止盈 260', '帮助'
    - Interactive rich cards and instant confirmation
    """

    def __init__(
        self,
        app_id: str = "",
        app_secret: str = "",
        binance_client: Optional[BinanceClient] = None,
        position_monitor: Optional[PositionMonitor] = None,
        db_path: Optional[str] = None,
    ):
        self.app_id = app_id or settings.FEISHU_APP_ID
        self.app_secret = app_secret or settings.FEISHU_APP_SECRET
        self.binance_client = binance_client or BinanceClient()
        self.position_monitor = position_monitor
        self.db_path = db_path or settings.DB_PATH

        self._token_cache: str = ""
        self._token_expire: float = 0
        self._ws_client: Optional[lark.ws.Client] = None
        self._ws_thread: Optional[threading.Thread] = None
        self.is_connected: bool = False
        self._processed_msg_ids: set = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def set_credentials(self, app_id: str, app_secret: str):
        need_restart = app_id != self.app_id or app_secret != self.app_secret
        self.app_id = app_id
        self.app_secret = app_secret
        if need_restart and self.is_connected:
            self.stop()
            self.start()

    async def get_tenant_access_token(self) -> Optional[str]:
        if not self.app_id or not self.app_secret:
            return None
        now = time.time()
        if self._token_cache and now < self._token_expire:
            return self._token_cache

        url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(
                    url,
                    json={"app_id": self.app_id, "app_secret": self.app_secret},
                )
                data = res.json()
                if data.get("code") == 0:
                    self._token_cache = data["tenant_access_token"]
                    self._token_expire = now + float(data.get("expire", 7200)) - 180
                    return self._token_cache
                logger.error("Failed to get Feishu tenant_access_token: %s", data)
                return None
        except Exception as e:
            logger.error("Exception getting Feishu tenant_access_token: %s", e)
            return None

    def start(self):
        if not self.app_id or not self.app_secret:
            logger.info("Feishu App credentials not configured; skipping WebSocket startup.")
            return

        try:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = asyncio.get_event_loop()

            def on_msg_received(data: P2ImMessageReceiveV1):
                try:
                    msg = data.event.message
                    msg_id = msg.message_id
                    if msg_id in self._processed_msg_ids:
                        return
                    self._processed_msg_ids.add(msg_id)
                    if len(self._processed_msg_ids) > 1000:
                        self._processed_msg_ids.clear()

                    chat_id = msg.chat_id
                    sender_id = (
                        data.event.sender.sender_id.open_id
                        if data.event.sender and data.event.sender.sender_id
                        else ""
                    )
                    content_str = msg.content or "{}"
                    content_dict = json.loads(content_str)
                    raw_text = content_dict.get("text", "").strip()

                    if self._loop and self._loop.is_running():
                        asyncio.run_coroutine_threadsafe(
                            self.handle_incoming_text(raw_text, msg_id, chat_id, sender_id),
                            self._loop,
                        )
                    else:
                        asyncio.run(self.handle_incoming_text(raw_text, msg_id, chat_id, sender_id))
                except Exception as e:
                    logger.error("Error handling Feishu message event: %s", e, exc_info=True)

            event_builder = lark.EventDispatcherHandler.builder("", "")
            event_builder.register_p2_im_message_receive_v1(on_msg_received)
            handler = event_builder.build()

            self._ws_client = lark.ws.Client(
                app_id=self.app_id,
                app_secret=self.app_secret,
                event_handler=handler,
                log_level=lark.LogLevel.INFO,
            )

            self._ws_thread = threading.Thread(target=self._run_ws, daemon=True)
            self._ws_thread.start()
            self.is_connected = True
            logger.info("Feishu Bot WebSocket client thread launched.")
        except Exception as e:
            logger.error("Failed to start Feishu Bot WebSocket: %s", e, exc_info=True)
            self.is_connected = False

    def _run_ws(self):
        try:
            if self._ws_client:
                self._ws_client.start()
        except Exception as e:
            logger.error("Feishu Bot WebSocket stopped: %s", e)
            self.is_connected = False

    def stop(self):
        self.is_connected = False
        self._ws_client = None

    async def reply_message(self, message_id: str, content: Any, msg_type: str = "text") -> bool:
        token = await self.get_tenant_access_token()
        if not token:
            logger.warning("Cannot reply to Feishu message: missing access token.")
            return False

        url = f"https://open.feishu.cn/open-apis/im/v1/messages/{message_id}/reply"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }

        if msg_type == "interactive":
            body = {"msg_type": "interactive", "content": json.dumps(content)}
        else:
            body = {"msg_type": "text", "content": json.dumps({"text": str(content)})}

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(url, headers=headers, json=body)
                resp = res.json()
                if resp.get("code") == 0:
                    return True
                logger.error("Feishu reply error: %s", resp)
                return False
        except Exception as e:
            logger.error("Exception replying to Feishu message: %s", e)
            return False

    async def handle_incoming_text(self, raw_text: str, message_id: str, chat_id: str, sender_id: str):
        """Parse portfolio control commands."""
        clean_text = re.sub(r"@_user_\d+", "", raw_text).strip()
        if not clean_text:
            return

        cmd = clean_text.lower()

        if any(w in cmd for w in ["持仓", "仓位", "查仓", "查持仓", "我的持仓", "positions"]):
            await self._handle_positions_query(message_id)
            return

        if "保本" in cmd:
            await self._handle_set_breakeven(message_id, clean_text)
            return

        if any(w in cmd for w in ["止损", "改止损", "调止损", "设止损"]):
            await self._handle_set_stop_loss(message_id, clean_text)
            return

        if any(w in cmd for w in ["止盈", "改止盈", "调止盈", "设止盈"]):
            await self._handle_set_take_profit(message_id, clean_text)
            return

        if any(w in cmd for w in ["帮助", "指令", "菜单", "功能", "help"]):
            await self._handle_help(message_id)
            return

        await self.reply_message(
            message_id,
            "收到消息。支持快捷指令：「持仓」「开启保本」「止损 245」「止盈 260」「帮助」。",
        )

    async def _get_active_positions(self) -> List[Dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM positions WHERE is_active = 1")
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def _handle_positions_query(self, message_id: str):
        positions = await self._get_active_positions()
        if not positions:
            await self.reply_message(
                message_id,
                "当前没有正在监控中的持仓标的，请在 Web 控制台同步币安持仓或手动添加。",
            )
            return

        elements = []
        total_pnl_usd = 0.0
        has_comparable_pnl = False

        for pos in positions:
            sym = pos["symbol"]
            market = position_market(sym)
            unit = market["quote_currency"]
            cost_unit = pos.get("cost_currency") or unit
            buy = float(pos["buy_price"] or 0.0)
            qty = float(pos["quantity"] or 0.0)
            curr = None
            try:
                curr = float(await self.binance_client.get_ticker_price(sym))
            except Exception:
                pass

            comparable = buy > 0 and curr is not None and cost_unit == unit
            if comparable:
                pnl_pct = ((curr - buy) / buy) * 100.0
                pnl_usd = (curr - buy) * qty
                total_pnl_usd += pnl_usd
                has_comparable_pnl = True
                pnl_color = "🟢" if pnl_pct >= 0 else "🔴"
                pnl_text = f"{pnl_color} **{pnl_pct:+.2f}%** ({pnl_usd:+.2f} {unit})"
            else:
                pnl_text = "暂不可算"

            buy_str = f"{buy:.2f} {cost_unit}" if buy > 0 else "未知"
            curr_str = f"**{curr:.2f} {unit}**" if curr is not None else "暂缺"
            tp_str = f"{float(pos['take_profit_price']):.2f}" if pos.get("take_profit_price") else "未设"
            sl_str = f"{float(pos['stop_loss_price']):.2f}" if pos.get("stop_loss_price") else "未设"

            elements.append(
                {
                    "tag": "div",
                    "fields": [
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**标的:** {sym}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**盈亏:** {pnl_text}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**成本 / 现价:** {buy_str} / {curr_str}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**止盈 / 止损:** {tp_str} / {sl_str}"}},
                    ],
                }
            )
            elements.append({"tag": "hr"})

        summary_color = "green" if not has_comparable_pnl or total_pnl_usd >= 0 else "red"
        card = {
            "header": {
                "title": {"tag": "plain_text", "content": f"实时持仓 · 共 {len(positions)} 笔"},
                "template": summary_color,
            },
            "elements": elements
            + [
                {
                    "tag": "note",
                    "elements": [{"tag": "plain_text", "content": "快捷指令：开启保本 / 止损 245 / 止盈 260"}],
                }
            ],
        }
        await self.reply_message(message_id, card, msg_type="interactive")

    async def _handle_set_breakeven(self, message_id: str, text: str):
        positions = await self._get_active_positions()
        if not positions:
            await self.reply_message(message_id, "当前无活跃持仓。")
            return

        target_sym = None
        for p in positions:
            raw_sym = p["symbol"].replace("BUSDT", "").replace("USDT", "")
            if raw_sym.lower() in text.lower() or p["symbol"].lower() in text.lower():
                target_sym = p["symbol"]
                break

        async with aiosqlite.connect(self.db_path) as db:
            updated = []
            for p in positions:
                buy = float(p["buy_price"] or 0.0)
                if (target_sym is None or p["symbol"] == target_sym) and buy > 0:
                    await db.execute("UPDATE positions SET stop_loss_price = ? WHERE id = ?", (buy, p["id"]))
                    updated.append(f"- {p['symbol']}: 止损已设为成本价 {buy:.2f}")
            await db.commit()

        if not updated:
            await self.reply_message(message_id, "未找到已填写买入成本的匹配持仓，无法设置保本止损。")
            return
        await self.reply_message(message_id, "已更新保本止损：\n" + "\n".join(updated))

    async def _handle_set_stop_loss(self, message_id: str, text: str):
        positions = await self._get_active_positions()
        if not positions:
            await self.reply_message(message_id, "当前暂无持仓可修改止损。")
            return

        nums = re.findall(r"\d+(?:\.\d+)?", text)
        if not nums:
            await self.reply_message(message_id, "未识别到价格。示例：「AMZNB 止损 245」或「止损 245」")
            return
        target_price = float(nums[-1])

        target_pos = None
        for p in positions:
            raw_sym = p["symbol"].replace("BUSDT", "").replace("USDT", "")
            if raw_sym.lower() in text.lower() or p["symbol"].lower() in text.lower():
                target_pos = p
                break
        if not target_pos:
            target_pos = positions[0]

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE positions SET stop_loss_price = ? WHERE id = ?", (target_price, target_pos["id"]))
            await db.commit()

        buy = float(target_pos["buy_price"] or 0.0)
        dist_str = f" ({((target_price - buy) / buy) * 100.0:+.2f}%)" if buy > 0 else ""
        await self.reply_message(
            message_id,
            f"已更新 {target_pos['symbol']} 止损位为 {target_price:.2f}{dist_str}。",
        )

    async def _handle_set_take_profit(self, message_id: str, text: str):
        positions = await self._get_active_positions()
        if not positions:
            await self.reply_message(message_id, "当前暂无持仓可修改止盈。")
            return

        nums = re.findall(r"\d+(?:\.\d+)?", text)
        if not nums:
            await self.reply_message(message_id, "未识别到价格。示例：「AMZNB 止盈 260」或「止盈 260」")
            return
        target_price = float(nums[-1])

        target_pos = None
        for p in positions:
            raw_sym = p["symbol"].replace("BUSDT", "").replace("USDT", "")
            if raw_sym.lower() in text.lower() or p["symbol"].lower() in text.lower():
                target_pos = p
                break
        if not target_pos:
            target_pos = positions[0]

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE positions SET take_profit_price = ? WHERE id = ?", (target_price, target_pos["id"])
            )
            await db.commit()

        buy = float(target_pos["buy_price"] or 0.0)
        dist_str = f" ({((target_price - buy) / buy) * 100.0:+.2f}%)" if buy > 0 else ""
        await self.reply_message(
            message_id,
            f"已更新 {target_pos['symbol']} 止盈位为 {target_price:.2f}{dist_str}。",
        )

    async def _handle_help(self, message_id: str):
        help_text = (
            "八角持仓监控机器人 · 快捷指令\n"
            "• 持仓 / 仓位：查看实时报价、盈亏与风控线\n"
            "• 开启保本：将匹配持仓的止损拉升至买入成本\n"
            "• 止损 245 / AMZNB 止损 245：修改止损位\n"
            "• 止盈 260 / AMZNB 止盈 260：修改止盈位"
        )
        await self.reply_message(message_id, help_text)
