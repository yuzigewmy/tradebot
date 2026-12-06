"""Shared perpetual market constants, candle window helpers, and contract specs."""

from dataclasses import dataclass
from decimal import Decimal
import time

from .contracts import TIMEFRAMES

BARS = {"1m": "1m", "15m": "15m", "1h": "1H", "30m": "30m", "4h": "4H", "1d": "1Dutc"}
CHANNELS = {f"candle{bar}": timeframe for timeframe, bar in BARS.items()}
WINDOW = 160
HISTORY_LIMIT = 240
FUNDING_INTERVAL = 8 * TIMEFRAMES["1h"]


class MarketError(RuntimeError):
    pass


@dataclass(frozen=True)
class InstrumentRules:
    tick: Decimal
    contract_value: Decimal
    lot: Decimal
    min_size: Decimal
    max_tier_size: Decimal
    maintenance_rate: Decimal
    max_leverage: Decimal


def now_ms():
    return time.time_ns() // 1_000_000


def closed_windows(bars, end):
    windows = {}
    for timeframe, history in bars.items():
        duration = TIMEFRAMES[timeframe]
        cutoff = end // duration * duration
        rows = [row for row in history if row[0] < cutoff][-WINDOW:]
        if len(rows) != WINDOW or any(row[0] != cutoff - (WINDOW - i) * duration for i, row in enumerate(rows)):
            return None
        windows[timeframe] = rows
    return windows


def settled_quote(now, funding):
    ts = now // FUNDING_INTERVAL * FUNDING_INTERVAL
    # Allow the settlement time to pass before treating its rate as known.
    previous = ts - FUNDING_INTERVAL if now < ts + TIMEFRAMES["1m"] else ts
    if previous not in funding:
        raise MarketError("上一期资金费结算尚未取得")
    return {"funding_rate": funding[previous], "funding_at": ts + FUNDING_INTERVAL}
