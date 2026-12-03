import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Dict, List, Optional

from backend.app.services.binance_client import BinanceClient

logger = logging.getLogger(__name__)
_UNDERLYING_RE = re.compile(r"^[A-Z.\-]{1,12}$")


class MarketDataUnavailable(RuntimeError):
    """Market data could not be fetched; callers must not fabricate a substitute."""


@dataclass(frozen=True)
class TokenPair:
    symbol: str
    asset: str
    underlying: str
    multiplier: float


async def load_universe(client: BinanceClient) -> List[TokenPair]:
    assets = await client.get_tokenized_assets()
    spot = await client.get_spot_symbols()
    pairs: Dict[str, TokenPair] = {}
    for item in assets:
        code = str(item.get("assetCode") or "")
        underlying = str(item.get("underlyingEquitySymbol") or "")
        if not code or not _UNDERLYING_RE.fullmatch(underlying):
            continue
        symbol = f"{code}USDT"
        if spot.get(symbol) != "TRADING":
            continue
        try:
            mult = float(item.get("multiplier"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(mult) or mult <= 0:
            continue
        pairs[symbol] = TokenPair(symbol, code, underlying, mult)
    return [pairs[k] for k in sorted(pairs)]


class UniverseCache:
    def __init__(self, client: BinanceClient, ttl_seconds: float = 86400):
        self.client = client
        self.ttl = ttl_seconds
        self._pairs: Optional[List[TokenPair]] = None
        self._at = 0.0

    async def get(self, force: bool = False) -> List[TokenPair]:
        if not force and self._pairs is not None and time.monotonic() - self._at < self.ttl:
            return self._pairs
        try:
            self._pairs = await load_universe(self.client)
            self._at = time.monotonic()
        except Exception as exc:
            if self._pairs is None:
                raise MarketDataUnavailable("币安标的池读取失败，且无可用缓存") from exc
            logger.warning("币安标的池刷新失败，使用旧缓存: %s", type(exc).__name__)
        return self._pairs
