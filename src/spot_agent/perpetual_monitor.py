"""Live perpetual monitor base class and per-instrument signal review worker."""

import asyncio
from collections import deque
import hashlib
import json
import logging
import time

import aiohttp
import httpx
from pydantic import ValidationError

from .agent import AgentError, model_configured
from .contracts import TIMEFRAMES
from .perpetual_btc import BTC_INSTRUMENT, BTC_POLICY, BTC_STRATEGY, live_btc_setup
from .perpetual_compression import COMPRESSION_POLICY, COMPRESSION_STRATEGY, compression_setup
from .perpetual_dedicated import (DEDICATED_POLICIES, DEDICATED_STRATEGIES,
                                  dedicated_setup, dedicated_signal_candidate)
from .perpetual_dual import (DUAL_COOLDOWN_MINUTES, DUAL_POLICY, DUAL_STRATEGY,
                             dual_engine_setup, dual_signal_candidate)
from .perpetual_macro import (MACRO_POLICIES, MACRO_STRATEGIES, macro_a1_setup, macro_a1_signal_candidate)
from .perpetual_router import (AUTO_REGIME_POLICY, AUTO_REGIME_STRATEGY,
                               auto_regime_setup, auto_regime_signal_candidate)
from .perpetual_market import CHANNELS, HISTORY_LIMIT, MarketError, closed_windows, now_ms
from .perpetual_outcomes import entry_second
from .perpetual_regime_terms import CLOCK_SKEW_MS, FIXED_COOLDOWN_MINUTES, FIXED_ENTRY_WINDOW, fixed_signal_candidate
from .perpetual_review import refresh_candidate, review_event, review_setup, review_timeout
from .perpetual_strategy import PROFILES, detect_setup, detect_trend_setup, exits_touched, priced_candidate, signal_cooldown

MINUTE = TIMEFRAMES["1m"]
FIXED_STRATEGIES = {BTC_STRATEGY: BTC_POLICY, COMPRESSION_STRATEGY: COMPRESSION_POLICY, DUAL_STRATEGY: DUAL_POLICY, AUTO_REGIME_STRATEGY: AUTO_REGIME_POLICY, **MACRO_POLICIES, **DEDICATED_POLICIES}
logger = logging.getLogger(__name__)


class SignalJournal:
    def __init__(self, path, on_signal=None, *, follow_trades=False, track_unsettled=True):
        self.path = path
        self.on_signal = on_signal
        self.follow_trades = follow_trades
        self.track_unsettled = track_unsettled
        self._seq = 0
        self._recent = {}
        self._unsettled = {}
        self.outcome_path = path.with_name(f"{path.stem}-outcomes.jsonl")
        self.outcomes = {}
        if self.outcome_path.exists():
            with self.outcome_path.open(encoding="utf-8") as entries:
                self.outcomes.update(map(json.loads, entries))

        if path.exists():
            with path.open(encoding="utf-8") as entries:
                for record in map(json.loads, entries):
                    self._remember(record)

    def _is_unsettled(self, signal_id):
        outcome = self.outcomes.get(signal_id)
        return outcome is None or outcome.get("status") == "unverified"

    def _remember(self, record):
        bucket = self._recent.setdefault(record["instrument"], deque(maxlen=120))
        record_id = record["id"]
        self._unsettled.pop(record_id, None)
        if any(existing["id"] == record_id for _, existing in bucket):
            filtered = deque((item for item in bucket if item[1]["id"] != record_id), maxlen=bucket.maxlen)
            self._recent[record["instrument"]] = bucket = filtered
        if len(bucket) == bucket.maxlen:
            evicted_seq, evicted = bucket[0]
            if self.track_unsettled and self._is_unsettled(evicted["id"]):
                self._unsettled[evicted["id"]] = (evicted_seq, evicted)
        bucket.append((self._seq, record))
        self._seq += 1

    @property
    def records(self):
        items = list(self._unsettled.values())
        for bucket in self._recent.values():
            items.extend(bucket)
        items.sort(key=lambda item: item[0])
        return [record for _, record in items]

    def save_outcome(self, signal_id, outcome):
        self.outcome_path.parent.mkdir(parents=True, exist_ok=True)
        with self.outcome_path.open("a", encoding="utf-8") as target:
            target.write(json.dumps([signal_id, outcome], allow_nan=False) + "\n")
        self.outcomes[signal_id] = outcome
        if outcome.get("status") != "unverified":
            self._unsettled.pop(signal_id, None)

    def append(self, record):
        if self.follow_trades and entry_second(record) < record["expires_at"]:
            identifier = hashlib.sha256(record["id"].encode()).hexdigest()[:20]
            record = record | {"trade_agent_id": f"trade-{identifier}"}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as target:
            target.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        self._remember(record)
        if self.on_signal is not None:
            self.on_signal(record)

    def for_instrument(self, instrument):
        items = [item for item in self._unsettled.values() if item[1]["instrument"] == instrument]
        items.extend(self._recent.get(instrument, ()))
        items.sort(key=lambda item: item[0], reverse=True)
        return [record for _, record in items]


class PerpetualMonitor:
    exchange = "Binance"

    def __init__(self, instrument, market_client, model_client, journal, paper=None, *, profile="v2"):
        self.instrument = instrument
        self.channels = dict(CHANNELS)
        self.market_client = market_client
        self.model_client = model_client
        self.journal = journal
        self.paper = paper
        self.profile = profile
        self.mode = "observe"
        self.selected_strategy = "all"
        self.task = None
        self.status = "stopped"
        self.market_note = "监控未启动"
        self.bars = {}
        self.forming = {}
        self.evaluation = None
        self.last_quote = None
        self.latest_job = None
        self.review_state = None
        self.last_evaluated = 0
        self.skip_through = 0
        self.review_requested = asyncio.Event()

    @property
    def running(self):
        return self.task is not None and not self.task.done()

    @property
    def fixed_policy(self):
        return FIXED_STRATEGIES.get(self.selected_strategy)

    def start(self, mode, strategy="all"):
        policy = FIXED_STRATEGIES.get(strategy)
        if policy is not None and policy.instrument != "ALL" and self.instrument != policy.instrument:
            raise ValueError(f"此策略仅适用于 {policy.instrument.split('-')[0]} 永续")
        strategy_changed = strategy != self.selected_strategy
        if strategy_changed:
            self.evaluation = None
            self.last_quote = None
        if not self.running or (mode, strategy) != (self.mode, self.selected_strategy):
            self.skip_through = self.now()
            self.invalidate_review("监控方式已切换")
            self.review_state = None
        self.mode, self.selected_strategy = mode, strategy
        if not self.running:
            self.status, self.market_note = "connecting", f"连接 {self.exchange} 并加载 K 线"
            self.task = asyncio.create_task(self.run())
            self.task.add_done_callback(self.on_exit)
        elif strategy_changed and self.status == "online":
            self.last_evaluated = 0
            self.evaluate()

    def on_exit(self, task):
        if not task.cancelled() and task.exception() is not None:
            logger.error("永续监控 %s 意外停止", self.instrument, exc_info=task.exception())
            self.status, self.market_note = "error", "监控异常停止；请查看本地服务日志"

    async def stop(self):
        if self.running:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        self.status, self.market_note = "stopped", "监控已停止"
        self.invalidate_review("监控已停止")

    def invalidate_review(self, note):
        self.latest_job = None
        self.review_requested.clear()
        if self.review_state and self.review_state["status"] in ("queued", "reviewing"):
            self.review_state.update(status="discarded", note=note)

    async def run(self):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.collect())
            tasks.create_task(self.review_loop())

    async def collect(self):
        while True:
            try:
                await self.stream()
            except (aiohttp.ClientError, MarketError, TimeoutError) as error:
                self.status = "reconnecting"
                self.market_note = f"行情中断，正在重连（{type(error).__name__}）"
                logger.warning("%s %s，上次计算收盘时间 %s", self.instrument, self.market_note, self.last_evaluated)
                self.invalidate_review("行情已断开，候选作废")
                await asyncio.sleep(3)

    async def stream(self):
        raise NotImplementedError("仅支持币安永续行情")

    def ingest(self, timeframe, row, confirmed):
        bars, current = self.bars[timeframe], self.forming[timeframe]
        if row[0] <= bars[-1][0]:
            return False
        if not confirmed:
            if current is None or row[0] >= current[0]:
                self.forming[timeframe] = row
            return False
        if row[0] != bars[-1][0] + TIMEFRAMES[timeframe]:
            raise MarketError(f"{timeframe} 收盘 K 线有缺口，需要重同步")
        if current is not None and current[0] <= row[0]:
            self.forming[timeframe] = None
        bars.append(row)
        del bars[:-HISTORY_LIMIT]
        return True

    def evaluate(self):
        end = self.bars["1m"][-1][0] + MINUTE
        if end <= self.last_evaluated:
            return
        dedicated = self.selected_strategy in DEDICATED_STRATEGIES
        if dedicated and self.mode == "signals":
            # Daily closes also fall on a 4h boundary. Replay the missed close with its original candles.
            boundary = end // TIMEFRAMES["4h"] * TIMEFRAMES["4h"]
            if max(self.last_evaluated, self.skip_through) < boundary and end < boundary + MINUTE + FIXED_ENTRY_WINDOW:
                end = boundary
        timeframes = {"1m", "15m", "1h"}
        if self.fixed_policy:
            timeframes.add("30m")
        if self.selected_strategy in (BTC_STRATEGY, DUAL_STRATEGY, AUTO_REGIME_STRATEGY, *MACRO_STRATEGIES, *DEDICATED_STRATEGIES):
            timeframes.add("4h")
        if self.selected_strategy in (AUTO_REGIME_STRATEGY, *MACRO_STRATEGIES, *DEDICATED_STRATEGIES):
            timeframes.add("1d")
        windows = closed_windows({tf: rows for tf, rows in self.bars.items() if tf in timeframes}, end)
        if windows is None:
            self.market_note = "等待各周期收盘确认与连续 K 线"
            return
        initial = self.last_evaluated == 0
        self.last_evaluated = end
        analysis = (detect_trend_setup if self.profile == "v2" else detect_setup)(windows)
        if self.selected_strategy == BTC_STRATEGY:
            analysis["setup"] = live_btc_setup(windows)
        elif self.selected_strategy == COMPRESSION_STRATEGY:
            analysis["setup"] = compression_setup(windows["30m"])
        elif self.selected_strategy == DUAL_STRATEGY:
            analysis["setup"] = dual_engine_setup(windows)
        elif self.selected_strategy in MACRO_STRATEGIES:
            analysis["setup"] = macro_a1_setup(windows, self.selected_strategy)
        elif self.selected_strategy == AUTO_REGIME_STRATEGY:
            analysis["setup"] = auto_regime_setup(windows)
        elif dedicated:
            analysis["setup"] = dedicated_setup(windows, self.selected_strategy)
        setup = analysis["setup"]
        self.evaluation = {"closed_at": end, **analysis}
        self.market_note = "策略已计算最新收盘 K 线"
        if self.mode == "observe":
            return
        if not setup["strategy"] or end <= self.skip_through:
            return
        if self.selected_strategy not in ("all", setup["strategy"]):
            return
        if self.fixed_policy and end != setup["closed_at"]:
            return
        if dedicated:
            if self.review_state and self.review_state["closed_at"] == end and self.review_state["status"] != "discarded":
                return
            delay = self.now() - end
            if not -CLOCK_SKEW_MS <= delay < MINUTE + FIXED_ENTRY_WINDOW:
                logger.warning("%s 收盘 %s 超出信号窗口，延迟 %s ms", self.instrument, end, delay)
                return
            if initial or delay >= MINUTE:
                logger.warning("%s 补检收盘信号 %s，延迟 %s ms", self.instrument, end, delay)
        elif initial or not -CLOCK_SKEW_MS <= self.now() - end < MINUTE:
            return
        if self.fixed_policy:
            trigger = setup["timeframe"] if self.selected_strategy in (BTC_STRATEGY, DUAL_STRATEGY, AUTO_REGIME_STRATEGY, *MACRO_STRATEGIES, *DEDICATED_STRATEGIES) else "30m"
            self.queue_review(end, windows[trigger][-1], analysis, "等待收盘后一分钟的入场盘口")
            return
        _, policy_id, _ = PROFILES[self.profile]
        last = next((row["closed_at"] for row in self.journal.for_instrument(self.instrument) if row["policy_id"] == policy_id), None)
        if signal_cooldown(last, end, profile=self.profile):
            self.review_state = {"closed_at": end, "status": "wait", "note": "上一条信号仍在冷却期", "candidate": None, "result": None}
            return
        trigger = "15m" if self.profile == "v2" else "1m"
        self.queue_review(end, windows[trigger][-1], analysis, "策略候选等待报价")

    def queue_review(self, end, trigger, analysis, note):
        self.latest_job = {"instrument": self.instrument, "closed_at": end, "trigger_candle": trigger, **analysis}
        self.review_state = {"closed_at": end, "status": "queued", "note": note, "candidate": None, "result": None}
        self.review_requested.set()

    async def review_loop(self):
        while True:
            await self.review_requested.wait()
            self.review_requested.clear()
            job = self.latest_job
            if job is None:
                continue
            try:
                await self.review(job)
                if self.latest_job is job and self.selected_strategy in DEDICATED_STRATEGIES and self.review_state["status"] == "wait":
                    logger.warning("%s 收盘 %s 未发布信号（%s）", self.instrument, job["closed_at"], self.review_state["note"])
            except (aiohttp.ClientError, httpx.HTTPError, AgentError, MarketError, TimeoutError, ValidationError) as error:
                if self.latest_job is job:
                    reason = str(error) if isinstance(error, (AgentError, MarketError)) else type(error).__name__
                    self.review_state.update(status="error", note=f"本次研判未完成（{reason}）")
                    logger.warning("%s 收盘 %s 复核失败（%s）", self.instrument, job["closed_at"], reason)

    def now(self):
        return now_ms()

    async def get_quote(self, **options):
        raise NotImplementedError("仅支持币安永续行情")

    async def history(self, timeframe):
        raise NotImplementedError("仅支持币安永续行情")

    def previous_outcome(self, previous):
        return self.journal.outcomes.get(previous["id"])

    def has_open_trade(self):
        return False

    def open_trade_expiring(self, at):
        return False

    def fixed_candidate(self, policy, setup, market_quote, published_at):
        if policy.strategy == DUAL_STRATEGY:
            return dual_signal_candidate(self.instrument, setup, market_quote, self.rules, published_at)
        if policy.strategy in MACRO_STRATEGIES:
            return macro_a1_signal_candidate(self.instrument, policy.strategy, setup, market_quote, self.rules, published_at)
        if policy.strategy == AUTO_REGIME_STRATEGY:
            return auto_regime_signal_candidate(self.instrument, setup, market_quote, self.rules, published_at)
        if policy.strategy in DEDICATED_STRATEGIES:
            return dedicated_signal_candidate(self.instrument, policy.strategy, setup, market_quote, self.rules, published_at)
        return fixed_signal_candidate(policy, setup, market_quote, self.rules, published_at)

    async def review(self, job):
        policy = FIXED_STRATEGIES.get(job["setup"]["strategy"])
        if policy:
            return await self.review_fixed_signal(job, policy)
        self.review_state.update(status="reviewing", note="读取盘口、标记价与资金费率")
        end, setup = job["closed_at"], job["setup"]
        market_quote = (await self.get_quote(settled=self.profile == "v2") if self.paper is None else
                        await self.paper.market_quote(self.instrument, end))
        if self.latest_job is not job:
            return
        self.last_quote = market_quote
        candidate, reason = priced_candidate(setup, market_quote, self.tick, end, self.now(), profile=self.profile)
        self.review_state["candidate"] = candidate
        if candidate is None:
            self.review_state.update(status="wait", note=reason)
            return
        if not model_configured():
            self.review_state.update(status="unconfigured", note="模型未配置，规则已计算，不发开仓信号")
            return
        timeout = review_timeout(candidate, self.now())
        if timeout <= 0:
            self.review_state.update(status="discarded", note="开仓窗口已过期")
            return
        event = review_event(job, candidate, market_quote, reason)
        self.review_state["note"] = "模型正按策略 skill 核对证据"
        result = await review_setup(self.model_client, event, timeout, profile=self.profile)
        if self.latest_job is not job:
            return
        self.review_state["result"] = result
        if result["decision"] != "confirm":
            self.review_state.update(status="wait", note=reason or "模型复核：等待")
            return
        refreshed = (await self.get_quote(settled=self.profile == "v2") if self.paper is None else
                     await self.paper.market_quote(self.instrument))
        if self.latest_job is not job:
            return
        self.last_quote = refreshed
        published_at = max(end, self.now())
        candidate, issue = refresh_candidate(candidate, setup, refreshed, self.tick, self.forming["1m"], published_at, profile=self.profile)
        if issue:
            self.review_state.update(status="discarded", note=issue)
            return
        signal = {
            **candidate, "instrument": self.instrument, "published_at": published_at,
            "id": f"{self.instrument}:{end}:{candidate['policy_id']}", "event": event, "trigger_candle": job["trigger_candle"], "verified_quote": refreshed,
            "model_review": result,
        }
        self.publish_signal(signal, candidate, "候选通过模型与报价复核")

    async def review_fixed_signal(self, job, policy):
        end, setup = job["closed_at"], job["setup"]
        entry_at = end + MINUTE
        deadline = entry_at + FIXED_ENTRY_WINDOW
        for _ in range(5):
            wait_ms = entry_at - self.now()
            if wait_ms <= 0:
                break
            await asyncio.sleep(wait_ms / 1000)
            if self.latest_job is not job:
                return
        if self.has_open_trade() and self.open_trade_expiring(entry_at):
            wait_until = time.monotonic() + 12.0
            while self.has_open_trade() and time.monotonic() < wait_until and self.now() + 2_000 < deadline:
                await asyncio.sleep(0.5)
                if self.latest_job is not job:
                    return
        if self.has_open_trade():
            self.review_state.update(status="wait", note="该合约已有受管持仓，暂不发布新信号")
            return
        previous = next((s for s in self.journal.for_instrument(self.instrument) if s["strategy"] == policy.strategy), None)
        if previous is not None:
            outcome = self.previous_outcome(previous)
            if outcome is None or outcome["status"] == "unverified":
                self.review_state.update(status="wait", note="这套策略有一笔信号仍在追踪")
                return
            cooldown = (previous.get("cooldown_minutes", setup["cooldown_minutes"])
                        if policy.strategy in (AUTO_REGIME_STRATEGY, *MACRO_STRATEGIES, *DEDICATED_STRATEGIES)
                        else DUAL_COOLDOWN_MINUTES if policy.strategy == DUAL_STRATEGY else FIXED_COOLDOWN_MINUTES)
            if end - previous["closed_at"] < cooldown * MINUTE:
                self.review_state.update(status="wait", note="上一条信号仍在冷却期")
                return
        self.review_state.update(status="reviewing", note="核对入场时间与一档盘口深度")
        while True:
            try:
                market_quote = await self.get_quote()
            except (aiohttp.ClientError, MarketError, TimeoutError):
                if self.latest_job is not job:
                    return
                if self.now() + 500 >= deadline:
                    raise
                await asyncio.sleep(0.5)
                if self.latest_job is not job:
                    return
                continue
            if self.latest_job is not job:
                return
            self.last_quote = market_quote
            published_at = self.now()
            candidate, reason = self.fixed_candidate(policy, setup, market_quote, published_at)
            if candidate is not None:
                break
            if ((published_at >= entry_at and entry_at <= market_quote["ticker_at"] <= published_at + CLOCK_SKEW_MS)
                    or market_quote["ticker_at"] >= deadline
                    or published_at + 500 >= deadline):
                self.review_state.update(status="wait", note=reason)
                return
            await asyncio.sleep(0.5)
            if self.latest_job is not job:
                return
        signal = {**candidate, "instrument": self.instrument, "published_at": published_at,
                  "id": f"{self.instrument}:{end}:{policy.policy_id}", "event": job, "trigger_candle": job["trigger_candle"],
                  "verified_quote": market_quote, "model_review": None}
        self.publish_signal(signal, candidate, "策略条件与盘口深度均通过，已发布策略信号")

    def publish_signal(self, signal, candidate, note):
        self.review_state["candidate"] = candidate
        self.journal.append(signal)
        if self.paper is not None:
            self.paper.enqueue(signal)
        self.review_state.update(status="signal", note=note)

    def signal_is_active(self, signal, now):
        active = (self.mode == "signals" and self.status == "online" and self.skip_through < signal["closed_at"]
                  and now < signal["expires_at"])
        if not active:
            return False
        if self.fixed_policy:
            outcome = self.journal.outcomes.get(signal["id"])
            return signal["policy_id"] == self.fixed_policy.policy_id and outcome is None
        return (signal["policy_id"] == PROFILES[self.profile][1]
                and self.selected_strategy in ("all", signal["strategy"])
                and not exits_touched(signal, self.forming["1m"]))

    def view(self):
        signals = self.journal.for_instrument(self.instrument)[:20]
        now, active_id = self.now(), None
        if signals and self.signal_is_active(signals[0], now):
            active_id = signals[0]["id"]
        policy, policy_id, _ = PROFILES[self.profile]
        version = policy["version"]
        if self.fixed_policy:
            version, policy_id = self.fixed_policy.version, self.fixed_policy.policy_id
        return {
            "instrument": self.instrument, "exchange": self.exchange, "mode": self.mode,
            "selected_strategy": self.selected_strategy, "running": self.running,
            "status": self.status, "market_note": self.market_note, "server_time": now,
            "model_configured": model_configured(), "policy_id": policy_id, "policy_version": version,
            "charts": {tf: {"closed": bars[-100:], "current": self.forming[tf]} for tf, bars in self.bars.items()},
            "evaluation": self.evaluation, "quote": self.last_quote, "review": self.review_state,
            "signals": [{**row, "outcome": self.journal.outcomes.get(row["id"], {"status": "pending"})} for row in signals],
            "active_signal_id": active_id,
        }
