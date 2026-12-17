"""Run the selected perpetual strategies on Binance's public feed."""

import asyncio
import logging
import os
import sqlite3
import time
from contextlib import asynccontextmanager, closing, suppress
from statistics import median

import aiohttp
import httpx

from .binance_execution import BinanceExecutor, TradeLedger, account_lock
from .binance_market import BinanceMarket
from .binance_sdk import MARGIN_PERCENT, BinanceFutures
from .perpetual_btc import BTC_INSTRUMENT, BTC_STRATEGY
from .perpetual_compression import COMPRESSION_INSTRUMENT, COMPRESSION_STRATEGY
from .perpetual_dedicated import (ADA_DAILY_SWEEP, BTC_DAILY_DON20, BTC_SQUEEZE_DON14, DEDICATED_PROFILES,
                                  DEDICATED_STRATEGIES, DOGE_DON10_RSI, ETH_WIDE_ST_DON14, SOL_DAILY_ST30,
                                  XRP_DAILY_BB, dedicated_signal_candidate)
from .perpetual_dual import DUAL_STRATEGY, dual_signal_candidate
from .perpetual_macro import (MACRO_A1_AGGRESSIVE, MACRO_A1_STEADY, MACRO_PROFILES,
                              MACRO_STRATEGIES, macro_a1_signal_candidate)
from .perpetual_market import HISTORY_LIMIT, TIMEFRAMES, MarketError
from .perpetual_monitor import PerpetualMonitor, SignalJournal
from .perpetual_regime_terms import CLOCK_SKEW_MS, FIXED_ENTRY_WINDOW, LEVERAGE, fixed_signal_candidate
from .perpetual_router import (AUTO_REGIME_STRATEGY, ROUTER_S10_RISK_PERCENT,
                               auto_regime_signal_candidate)

log = logging.getLogger("uvicorn.error")
SOL_INSTRUMENT = "SOL-USDT-SWAP"
DOGE_INSTRUMENT = "DOGE-USDT-SWAP"
ADA_INSTRUMENT = "ADA-USDT-SWAP"
XRP_INSTRUMENT = "XRP-USDT-SWAP"
STRATEGIES = {
    BTC_INSTRUMENT: BTC_SQUEEZE_DON14,
    COMPRESSION_INSTRUMENT: ETH_WIDE_ST_DON14,
    SOL_INSTRUMENT: SOL_DAILY_ST30,
    DOGE_INSTRUMENT: DOGE_DON10_RSI,
    ADA_INSTRUMENT: ADA_DAILY_SWEEP,
    XRP_INSTRUMENT: XRP_DAILY_BB,
}
ALLOWED_STRATEGIES = {
    BTC_INSTRUMENT: (BTC_SQUEEZE_DON14, BTC_DAILY_DON20, AUTO_REGIME_STRATEGY, DUAL_STRATEGY, MACRO_A1_AGGRESSIVE, MACRO_A1_STEADY, BTC_STRATEGY),
    COMPRESSION_INSTRUMENT: (ETH_WIDE_ST_DON14, AUTO_REGIME_STRATEGY, DUAL_STRATEGY, MACRO_A1_AGGRESSIVE, MACRO_A1_STEADY, COMPRESSION_STRATEGY),
    SOL_INSTRUMENT: (SOL_DAILY_ST30, AUTO_REGIME_STRATEGY, DUAL_STRATEGY, MACRO_A1_AGGRESSIVE, MACRO_A1_STEADY),
    DOGE_INSTRUMENT: (DOGE_DON10_RSI,),
    ADA_INSTRUMENT: (ADA_DAILY_SWEEP,),
    XRP_INSTRUMENT: (XRP_DAILY_BB,),
}


class BinanceMonitor(PerpetualMonitor):
    exchange = "Binance"

    def __init__(self, instrument, market, model, journal, settings, rules, ledger=None):
        super().__init__(instrument, market.client, model, journal)
        self.market, self.settings, self.rules, self.ledger = market, settings, rules, ledger
        self.selected_strategy = STRATEGIES[instrument]

    def start(self, mode, strategy="all"):
        wanted = STRATEGIES[self.instrument] if strategy == "all" else strategy
        if wanted not in ALLOWED_STRATEGIES[self.instrument]:
            raise ValueError("币安监控不支持该合约所选策略")
        super().start(mode, wanted)

    async def stream(self):
        await self.market.sync_clock(signing=self.settings.trading)
        if self.rules is None:
            self.rules = (await self.market.rules())[self.instrument]
        self.tick = self.rules.tick
        clock = self.market.now()
        synced_at = clock
        self.last_evaluated = 0
        self.bars, self.forming = {}, {}
        await self.refresh(clock - 1200, limit=HISTORY_LIMIT)
        self.last_quote = await self.get_quote()
        self.status, self.market_note = "online", "币安永续行情已连接"
        self.evaluate()
        while True:
            await asyncio.sleep(2)
            clock = self.market.now()
            if clock - synced_at >= 600_000:
                await self.market.sync_clock(signing=self.settings.trading)
                clock = self.market.now()
                synced_at = clock
            await self.refresh(clock - 1200, limit=3)
            self.evaluate()
            self.last_quote = await self.get_quote()

    def now(self):
        return self.market.now()

    async def refresh(self, as_of, *, limit):
        timeframes = tuple(self.channels.values())
        values = await asyncio.gather(*(self.market.candles(self.instrument, tf, as_of, limit=limit) for tf in timeframes))
        for tf, (closed, forming) in zip(timeframes, values, strict=True):
            if not closed:
                raise MarketError(f"币安 {tf} 无已收盘 K 线")
            if tf not in self.bars:
                self.bars[tf] = closed
            else:
                for row in closed:
                    self.ingest(tf, row, True)
            self.forming[tf] = forming

    async def get_quote(self, *, settled=False):
        return await self.market.quote(self.instrument)

    async def history(self, timeframe):
        return await self.market.candles(self.instrument, timeframe, await self.market.clock() - 1200)

    def fixed_candidate(self, policy, setup, market_quote, published_at):
        if policy.strategy == DUAL_STRATEGY:
            return dual_signal_candidate(self.instrument, setup, market_quote, self.rules, published_at, binance=True)
        if policy.strategy in MACRO_STRATEGIES:
            return macro_a1_signal_candidate(self.instrument, policy.strategy, setup, market_quote, self.rules, published_at, binance=True)
        if policy.strategy == AUTO_REGIME_STRATEGY:
            return auto_regime_signal_candidate(self.instrument, setup, market_quote, self.rules, published_at, binance=True)
        if policy.strategy in DEDICATED_STRATEGIES:
            return dedicated_signal_candidate(self.instrument, policy.strategy, setup, market_quote, self.rules, published_at, binance=True)
        candidate, issue = fixed_signal_candidate(policy, setup, market_quote, self.rules, published_at, binance=True)
        if candidate is None:
            return None, issue
        return candidate | {"margin_percent": MARGIN_PERCENT, "leverage": int(LEVERAGE)}, None

    def previous_outcome(self, previous):
        if self.ledger is not None:
            return self.ledger.outcome(previous["id"])
        return {"status": "public_signal"}

    def has_open_trade(self):
        return self.ledger is not None and any(sig["instrument"] == self.instrument for sig, _ in self.ledger.pending())

    def open_trade_expiring(self, at):
        if self.ledger is None:
            return False
        trades = [(sig, state) for sig, state in self.ledger.pending() if sig["instrument"] == self.instrument]
        return bool(trades) and all(
            state.get("close_reason") or (sig.get("exit_at") is not None and sig["exit_at"] <= at)
            for sig, state in trades
        )

    def publish_signal(self, signal, candidate, note):
        tagged = signal | {"exchange": self.exchange, "execution_mode": self.settings.mode}
        super().publish_signal(tagged, candidate, "币安策略信号已发布")

    def signal_is_active(self, signal, now):
        return (super().signal_is_active(signal, now)
                and (self.ledger is None or self.ledger.outcome(signal["id"]) is None))

    def position_sizing(self):
        if self.selected_strategy == AUTO_REGIME_STRATEGY:
            regime = ((self.evaluation or {}).get("setup") or {}).get("regime")
            lev = regime["active_leverage"] if regime else int(MACRO_PROFILES[MACRO_A1_AGGRESSIVE].leverage)
            risk = regime["active_risk_percent"] if regime else float(ROUTER_S10_RISK_PERCENT)
            return {"risk_percent": risk, "leverage": lev, "margin_percent": None}
        elif self.selected_strategy in DEDICATED_PROFILES:
            profile = DEDICATED_PROFILES[self.selected_strategy]
            return {"risk_percent": float(profile.risk_percent), "leverage": int(profile.leverage), "margin_percent": None}
        elif self.selected_strategy in MACRO_PROFILES:
            profile = MACRO_PROFILES[self.selected_strategy]
            return {"risk_percent": float(profile.risk_percent), "leverage": int(profile.leverage), "margin_percent": None}
        return {"risk_percent": None, "leverage": int(LEVERAGE), "margin_percent": MARGIN_PERCENT}

    def view(self):
        result = super().view()
        result.update(execution_mode=self.settings.mode, **self.position_sizing())
        for signal in result["signals"]:
            signal["outcome"] = (self.ledger.status(signal["id"]) if self.ledger is not None else {"status": "public_signal"})
        return result


async def probe_public_proxy(mode, proxy, now):
    start = time.monotonic()
    async with aiohttp.ClientSession(proxy=proxy, timeout=aiohttp.ClientTimeout(total=2)) as client:
        probe = BinanceMarket(client, mode)
        closed, _ = await probe.candles(BTC_INSTRUMENT, "4h", now(), limit=3)
        quote = await probe.quote(BTC_INSTRUMENT)
        interval = TIMEFRAMES["4h"]
        checked_at = now()
        if (not closed or closed[-1][0] != (checked_at // interval - 1) * interval
                or abs(checked_at - quote["ticker_at"]) > CLOCK_SKEW_MS):
            raise MarketError("币安预检行情过期")
    return round((time.monotonic() - start) * 1000)


async def preflight_window(market, mode, proxies, boundary):
    samples = [[] for _ in proxies]
    for lead in (180_000, 90_000, 30_000):
        delay = boundary - lead - market.now()
        if delay < 0:
            continue
        await asyncio.sleep(delay / 1000)
        if market.now() >= boundary - 10_000:
            return
        results = await asyncio.gather(*(probe_public_proxy(mode, p, market.now) for p in proxies), return_exceptions=True)
        for i, result in enumerate(results):
            if isinstance(result, aiohttp.ClientResponseError) and result.status in (403, 418, 429):
                log.warning("币安预检 HTTP %s，本轮保留默认行情线路", result.status)
                return
            if isinstance(result, (aiohttp.ClientError, MarketError, TimeoutError)):
                log.warning("币安预检线路 %s 失败（%s）", i + 1, type(result).__name__)
                result = None
            elif isinstance(result, BaseException):
                raise result
            samples[i].append(result)
    eligible = {}
    for i, row in enumerate(samples):
        passed = [ms for ms in row if ms is not None]
        if len(passed) >= 2 and row[-1] is not None:
            eligible[i] = (-len(passed), median(passed))
    if eligible and market.now() < boundary:
        best = min(eligible, key=eligible.get)
        market.preferred_proxy = proxies[best]
        log.info("币安收盘前预检 %s ms，采用行情线路 %s", samples, best + 1)
    else:
        log.info("币安收盘前预检 %s ms，保留默认行情线路", samples)


async def preflight_loop(market, mode, proxies):
    interval = TIMEFRAMES["4h"]
    while True:
        boundary = (market.now() // interval + 1) * interval
        log.info("币安行情预检已排程，收盘时间 %s，候选线路 %s", boundary, len(proxies))
        await preflight_window(market, mode, proxies, boundary)
        await asyncio.sleep((boundary + TIMEFRAMES["1m"] + FIXED_ENTRY_WINDOW - market.now()) / 1000)
        market.preferred_proxy = None


@asynccontextmanager
async def public_market(mode):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5), trust_env=True,
                                     proxy=os.getenv("BINANCE_PUBLIC_PROXY") or None) as client:
        market = BinanceMarket(client, mode)
        proxies = os.getenv("BINANCE_PUBLIC_PROXY_CANDIDATES", "").split()
        if mode == "off" or not proxies:
            yield market
            return
        task = asyncio.create_task(preflight_loop(market, mode, proxies))
        try:
            yield market
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@asynccontextmanager
async def binance_monitors(directory, settings, on_signal, on_trade):
    async with public_market(settings.mode) as market, httpx.AsyncClient() as model:
        journal_path = directory / f"binance-{settings.mode}-signals.jsonl"
        if not settings.trading:
            rules = None
            if settings.mode != "off":
                await market.sync_clock(signing=False)
                rules = await market.rules()
            journal = SignalJournal(journal_path, on_signal, track_unsettled=False)
            monitors = {inst: BinanceMonitor(inst, market, model, journal, settings,
                                             None if rules is None else rules[inst]) for inst in STRATEGIES}
            try:
                yield monitors
            finally:
                await asyncio.gather(*(monitor.stop() for monitor in monitors.values()))
            return
        await market.sync_clock(signing=True)
        rules = await market.rules()
        directory.mkdir(parents=True, exist_ok=True)
        with (account_lock(directory / f"binance-{settings.mode}.lock.sqlite"),
              closing(sqlite3.connect(directory / f"binance-{settings.mode}.sqlite")) as database):
            probe = BinanceFutures(settings)
            try:
                account = await probe.call("account")
            finally:
                probe.close_session()
            ledger = TradeLedger(database, account)
            executor = BinanceExecutor(settings, market, rules, ledger, on_trade, model)

            def publish(signal):
                on_signal(signal)
                executor.enqueue(signal)

            journal = SignalJournal(journal_path, publish, follow_trades=True, track_unsettled=False)
            monitors = {inst: BinanceMonitor(inst, market, model, journal, settings, rules[inst], ledger) for inst in STRATEGIES}
            for signal, state in ledger.pending():
                executor.start(signal, state)
            try:
                yield monitors
            finally:
                await asyncio.gather(*(monitor.stop() for monitor in monitors.values()))
                await executor.close()
