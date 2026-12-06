import asyncio
from decimal import Decimal
import json
import math

import httpx
import pytest

from spot_agent.contracts import TIMEFRAMES
from spot_agent.perpetual_market import closed_windows
from spot_agent.perpetual_monitor import PerpetualMonitor, SignalJournal
from spot_agent.perpetual_review import refresh_candidate
from spot_agent.perpetual_strategy import POLICY_ID, TREND_POLICY_ID, candidate_issue, detect_setup, detect_trend_setup, exits_touched, priced_candidate


def rows(timeframe, end):
    duration = TIMEFRAMES[timeframe]
    return [[end - (160 - i) * duration, 100, 101, 99, 100, 10] for i in range(160)]


def rising_context(end):
    windows = {tf: rows(tf, end) for tf in ("1m", "15m", "1h")}
    for tf in ("15m", "1h"):
        for i, bar in enumerate(windows[tf]):
            price = 85 + i * 0.095
            bar[1:5] = [price, price + 0.5, price - 0.5, price]
    return windows


def test_aligned_windows_exclude_unclosed_and_later_context():
    end = 1794960000000
    bars = {tf: rows(tf, end) for tf in ("1m", "15m", "1h")}
    bars["15m"].pop()
    assert closed_windows(bars, end) is None
    bars["15m"] = rows("15m", end) + [[end, 100, 150, 90, 140, 100]]
    assert closed_windows(bars, end)["15m"][-1][0] == end - TIMEFRAMES["15m"]
    bars["1m"].pop(-3)
    assert closed_windows(bars, end) is None


@pytest.mark.parametrize("direction", ["long", "short"])
def test_prices_geometrically_valid_and_meet_net_reward_after_costs(direction):
    t = 1794960000000
    setup = {"side": direction, "strategy": "pullback", "close": 100, "atr": 1, "stop_anchor": 99 if direction == "long" else 101}
    quote = {"bid": 99.99, "ask": 100.01, "mark": 100, "funding_rate": 0.0005 if direction == "long" else -0.0005, "funding_at": t + 1800000, "ticker_at": t, "mark_at": t}
    plan, reason = priced_candidate(setup, quote, Decimal("0.01"), t, t)
    assert reason is None and plan["funding_cost_rate"] > 0
    assert plan["net_reward_risk"] >= 2
    assert plan["stop_loss"] < plan["entry"] < plan["take_profit"] if direction == "long" else plan["take_profit"] < plan["entry"] < plan["stop_loss"]
    assert priced_candidate(setup, quote | {"ask": 100.2}, Decimal("0.01"), t, t)[0] is None


def test_breakout_uses_previous_range_and_volume_not_trigger():
    end = 1794960000000
    windows = rising_context(end)
    for i, bar in enumerate(windows["1m"][:-1]):
        price = 100 + (1 if i < 137 else 0.08) * math.sin(i)
        bar[1:5] = [price, price + 0.18, price - 0.18, price]
    windows["1m"][-1][1:] = [100, 100.64, 99.96, 100.60, 20]
    analysis = detect_setup(windows)
    assert analysis["setup"]["strategy"] == "breakout"
    assert analysis["setup"]["volume_ratio"] == 2
    assert analysis["setup"]["prior_high"] < 100.60


def test_candidate_revalidation_rejects_drift_and_touch():
    t = 1794960000000
    setup = {"side": "long", "strategy": "pullback", "close": 100, "atr": 1, "stop_anchor": 99}
    quote = {"bid": 99.99, "ask": 100.01, "mark": 100, "last": 100, "funding_rate": 0, "funding_at": t + 3600000, "ticker_at": t, "mark_at": t}
    plan, _ = priced_candidate(setup, quote, Decimal("0.01"), t, t)
    moved = quote | {"bid": 100.02, "ask": 100.04, "mark": 100.03, "last": 100.03}
    assert candidate_issue(plan, setup, moved, t) == "复核后盘口无法按候选价或更优价入场"
    assert exits_touched(plan, [t, 100, plan["take_profit"], 100, 100, 10])
    assert not exits_touched(plan, [t + 60000, 100, plan["take_profit"], 100, 100, 10])


@pytest.mark.parametrize("side,late", [("long", False), ("short", False), ("long", True)])
def test_review_publishes_exact_candidate_or_discards_on_expiry(tmp_path, monkeypatch, side, late):
    end = 1794960000000
    now = end + 1200
    windows = rising_context(end)
    windows["1m"][-2][4] = 99.8
    windows["1m"][-1][4:] = [100.2, 15]
    if side == "short":
        for bars in windows.values():
            for bar in bars:
                o, h, l, c = bar[1:5]
                bar[1:5] = [200 - o, 200 - l, 200 - h, 200 - c]
    market_price = windows["1m"][-1][4]
    model_candidates = []

    async def market_quote(*_, **__):
        return {"bid": market_price - 0.01, "ask": market_price + 0.01, "mark": market_price, "last": market_price, "ticker_at": now, "mark_at": now, "funding_rate": 0, "funding_at": end + 3600000}

    def model_reply(request):
        nonlocal now
        payload = json.loads(request.content)
        assert payload["stream"] is True
        event = json.loads(payload["input"][0]["content"])["event"]
        candidate = event["execution"]["candidate"]
        assert "pullback_adx_15m_pass" in payload["instructions"]
        assert candidate["side"] == side and candidate["strategy"] == "pullback"
        assert candidate["policy_id"] == POLICY_ID
        model_candidates.append(candidate)
        if late:
            now = candidate["expires_at"]
        answer = {"decision": "confirm", "analysis": "方向一致。", "counter_evidence": "注意盘口变化。", "evidence_ids": ["setup", "execution"]}
        stream_event = {"type": "response.completed", "response": {"status": "completed", "model": "test-model", "output": [{
            "type": "message", "content": [{"type": "output_text", "text": json.dumps(answer)}],
        }]}}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=f"event: response.completed\ndata: {json.dumps(stream_event)}\n\n")

    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-only")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")
    monkeypatch.setattr("spot_agent.perpetual_monitor.now_ms", lambda: now)
    monkeypatch.setattr(PerpetualMonitor, "get_quote", market_quote)
    published = []
    journal = SignalJournal(tmp_path / "signals.jsonl", published.append)

    async def evaluate_and_review():
        async with httpx.AsyncClient(transport=httpx.MockTransport(model_reply)) as client:
            monitor = PerpetualMonitor("BTC-USDT-SWAP", None, client, journal, profile="v1")
            monitor.mode = "signals"
            monitor.tick = Decimal("0.01")
            monitor.bars = windows
            monitor.forming = dict.fromkeys(windows)
            monitor.status = "online"
            monitor.skip_through = monitor.last_evaluated = end - TIMEFRAMES["1m"]
            monitor.evaluate()
            await monitor.review(monitor.latest_job)
            return monitor.view()

    state = asyncio.run(evaluate_and_review())
    if late:
        assert state["signals"] == []
        assert published == []
        assert state["review"]["status"] == "discarded"
    else:
        signal, = SignalJournal(journal.path).for_instrument("BTC-USDT-SWAP")
        assert published == [signal]
        assert {key: signal[key] for key in model_candidates[0]} == model_candidates[0]
        assert state["active_signal_id"] == signal["id"]


def test_trend_candidate_requires_fresh_fifteen_minute_close_and_cost_budget():
    end = 1794960000000
    windows = rising_context(end)
    windows["15m"][-1][2:6] = [101, 99, 101, 18]
    evaluation = detect_trend_setup(windows)
    assert evaluation["setup"]["strategy"] == "channel_breakout"
    windows["1m"][-1][0] += TIMEFRAMES["1m"]
    assert detect_trend_setup(windows)["setup"]["strategy"] is None

    tick = Decimal("0.01")
    prices = {"bid": 100.98, "ask": 101.01, "mark": 101, "last": 101, "ticker_at": end, "mark_at": end,
              "funding_rate": 0.0, "funding_at": end + 25_200_000}
    setup = evaluation["setup"]
    planned, reason = priced_candidate(setup, prices, tick, end, end, profile="v2")
    assert reason is None and planned["policy_id"] == TREND_POLICY_ID
    assert planned["net_reward_risk"] >= 2 and 0 < planned["cost_to_stop"] <= 0.25
    assert planned["exit_at"] == end + 6 * TIMEFRAMES["1h"]
    refreshed, issue = refresh_candidate(planned, setup, prices | {"ask": 101.02}, tick, None, end + 1000, profile="v2")
    assert issue is None and refreshed["entry"] == 101.02
    thin = dict(setup, atr=0.15, stop_anchor=101)
    assert priced_candidate(thin, prices, tick, end, end, profile="v2")[1] == "预估交易成本超过结构止损距离的四分之一"


@pytest.mark.parametrize("mode,strategy,queued", [("observe", "all", False), ("signals", "trend_pullback", False),
                                                  ("signals", "channel_breakout", True)])
def test_monitor_only_queues_the_selected_strategy(mode, strategy, queued, tmp_path, monkeypatch):
    end = 1794960000000
    bars = rising_context(end)
    bars["15m"][-1][2:6] = [101, 99, 101, 18]
    monkeypatch.setattr("spot_agent.perpetual_monitor.now_ms", lambda: end + 1000)
    monitor = PerpetualMonitor("BTC-USDT-SWAP", None, None, SignalJournal(tmp_path / "signals.jsonl"))
    monitor.mode, monitor.selected_strategy = mode, strategy
    monitor.last_evaluated = end - TIMEFRAMES["1m"]
    monitor.bars = bars
    monitor.evaluate()
    assert monitor.evaluation["setup"]["strategy"] == "channel_breakout"
    assert monitor.review_requested.is_set() == queued


def test_review_loop_ignores_interleaved_invalidation_and_continues(tmp_path):
    journal = SignalJournal(tmp_path / "signals.jsonl")
    seen = []

    class ProbeMonitor(PerpetualMonitor):
        async def review(self, job):
            seen.append(job["closed_at"])

    async def scenario():
        monitor = ProbeMonitor("BTC-USDT-SWAP", None, None, journal)
        task = asyncio.create_task(monitor.review_loop())
        try:
            await asyncio.sleep(0)
            monitor.queue_review(1, [0], {"setup": {"strategy": None}}, "queued")
            monitor.invalidate_review("discarded")
            await asyncio.sleep(0)
            assert not task.done()
            assert seen == []
            monitor.queue_review(2, [0], {"setup": {"strategy": None}}, "queued")
            await asyncio.sleep(0)
            assert seen == [2]
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_review_fixed_signal_uses_previous_signal_cooldown_minutes(tmp_path, monkeypatch):
    from spot_agent.perpetual_dedicated import BTC_SQUEEZE_DON14, DEDICATED_POLICIES
    from spot_agent.perpetual_market import InstrumentRules

    minute = TIMEFRAMES["1m"]
    end = 1_795_392_000_000
    clock = end + minute
    quote_calls = 0

    async def fake_quote(*_):
        nonlocal quote_calls
        quote_calls += 1
        return {"bid": 100.0, "ask": 100.1, "last": 100.05, "mark": 100.0, "bid_size": 10_000, "ask_size": 10_000,
                "funding_rate": 0.0, "funding_at": end + 10 * minute, "ticker_at": clock, "mark_at": clock}

    monkeypatch.setattr("spot_agent.perpetual_monitor.now_ms", lambda: clock)
    monkeypatch.setattr(PerpetualMonitor, "get_quote", fake_quote)

    async def run_case(prev_cooldown, new_cooldown, elapsed_minutes):
        nonlocal quote_calls
        quote_calls = 0
        journal = SignalJournal(tmp_path / f"signals-{prev_cooldown}-{new_cooldown}.jsonl")
        prev_id = f"BTC-USDT-SWAP:{end - elapsed_minutes * minute}:ded"
        journal.append({
            "id": prev_id, "instrument": "BTC-USDT-SWAP", "strategy": BTC_SQUEEZE_DON14,
            "closed_at": end - elapsed_minutes * minute, "published_at": end - elapsed_minutes * minute + minute,
            "expires_at": end - elapsed_minutes * minute + 3 * minute, "cooldown_minutes": prev_cooldown,
        })
        journal.save_outcome(prev_id, {"status": "take_profit", "at": end - minute, "price": 105.0})
        monitor = PerpetualMonitor("BTC-USDT-SWAP", None, None, journal)
        monitor.rules = InstrumentRules(*map(Decimal, (".1", ".01", ".01", ".01", "100000", ".004", "100")))
        setup = {
            "strategy": BTC_SQUEEZE_DON14, "engine": "donchian", "side": "long", "closed_at": end,
            "atr": 1.0, "stop_atr": 1.5, "target_r": 2.5, "breakeven_r": 0.0, "trailing_atr": 0.0,
            "hold_minutes": 120, "cooldown_minutes": new_cooldown,
        }
        job = {"instrument": "BTC-USDT-SWAP", "closed_at": end, "trigger_candle": [end - minute, 100, 101, 99, 100, 10], "setup": setup}
        monitor.latest_job = job
        monitor.review_state = {"closed_at": end, "status": "queued", "note": "", "candidate": None, "result": None}
        await monitor.review_fixed_signal(job, DEDICATED_POLICIES[BTC_SQUEEZE_DON14])
        return monitor.review_state, quote_calls

    state_blocked, calls_blocked = asyncio.run(run_case(prev_cooldown=240, new_cooldown=30, elapsed_minutes=60))
    assert state_blocked["status"] == "wait" and "冷却期" in state_blocked["note"] and calls_blocked == 0

    state_allowed, calls_allowed = asyncio.run(run_case(prev_cooldown=30, new_cooldown=240, elapsed_minutes=60))
    assert state_allowed["status"] == "signal" and calls_allowed == 1


def test_binance_monitor_blocks_cross_strategy_signal_when_instrument_has_open_trade(tmp_path, monkeypatch):
    import sqlite3

    from spot_agent.binance_execution import TradeLedger
    from spot_agent.binance_market import BinanceMarket, BinanceRules
    from spot_agent.binance_monitor import BinanceMonitor
    from spot_agent.binance_sdk import BinanceSettings
    from spot_agent.perpetual_btc import BTC_POLICY, BTC_STRATEGY
    from spot_agent.perpetual_dedicated import BTC_DAILY_DON20

    minute = TIMEFRAMES["1m"]
    end = 1_795_392_000_000
    clock = end + minute
    published = []
    quote_calls = 0

    class StubMarket(BinanceMarket):
        def now(self):
            return clock

        async def quote(self, instrument):
            nonlocal quote_calls
            quote_calls += 1
            return {"bid": 100.0, "ask": 100.1, "last": 100.05, "mark": 100.0, "bid_size": 10, "ask_size": 10,
                    "ticker_at": clock, "funding_at": end + 10 * minute}

    async def scenario():
        with sqlite3.connect(tmp_path / "trades.sqlite") as conn:
            ledger = TradeLedger(conn, "acct")
            ledger.add({"id": "BTC:open-other-strategy", "instrument": "BTC-USDT-SWAP", "strategy": BTC_DAILY_DON20})
            journal = SignalJournal(tmp_path / "signals.jsonl", published.append)
            rules = BinanceRules(Decimal(".1"), Decimal(".001"), Decimal(".001"), Decimal("10"), Decimal("100"))
            monitor = BinanceMonitor("BTC-USDT-SWAP", StubMarket(None, "demo"), None, journal, BinanceSettings("demo"), rules, ledger)
            other_monitor = BinanceMonitor("ETH-USDT-SWAP", StubMarket(None, "demo"), None, journal, BinanceSettings("demo"), rules, ledger)
            assert monitor.has_open_trade() is True
            assert other_monitor.has_open_trade() is False
            job = {"instrument": "BTC-USDT-SWAP", "closed_at": end, "trigger_candle": [end - minute, 100, 101, 99, 100, 10],
                   "setup": {"strategy": BTC_STRATEGY, "side": "long", "closed_at": end, "atr": 1.0}}
            monitor.latest_job = job
            monitor.review_state = {"closed_at": end, "status": "queued", "note": "", "candidate": None, "result": None}
            await monitor.review_fixed_signal(job, BTC_POLICY)
            assert monitor.review_state["status"] == "wait"
            assert monitor.review_state["note"] == "该合约已有受管持仓，暂不发布新信号"
            assert published == [] and quote_calls == 0

    asyncio.run(scenario())


def test_clock_skew_tolerance_in_evaluate_and_fixed_signal_candidate(tmp_path, monkeypatch):
    from spot_agent.perpetual_btc import BTC_POLICY
    from spot_agent.perpetual_market import InstrumentRules
    from spot_agent.perpetual_regime_terms import CLOCK_SKEW_MS, fixed_signal_candidate

    end = 1_794_960_000_000
    minute = TIMEFRAMES["1m"]
    bars = rising_context(end)
    bars["15m"][-1][2:6] = [101, 99, 101, 18]

    for skew, expected_queued in [(-2_000, True), (-CLOCK_SKEW_MS, True), (-(CLOCK_SKEW_MS + 1), False)]:
        monkeypatch.setattr("spot_agent.perpetual_monitor.now_ms", lambda s=skew: end + s)
        monitor = PerpetualMonitor("BTC-USDT-SWAP", None, None, SignalJournal(tmp_path / f"skew-{skew}.jsonl"))
        monitor.mode, monitor.selected_strategy = "signals", "channel_breakout"
        monitor.last_evaluated = end - minute
        monitor.bars = bars
        monitor.evaluate()
        assert monitor.review_requested.is_set() is expected_queued

    rules = InstrumentRules(*map(Decimal, (".1", ".01", ".01", ".01", "100000", ".004", "100")))
    setup = {"closed_at": end, "side": "long", "atr": 1.0}
    now = end + minute
    base_quote = {"bid": 100.0, "ask": 100.1, "last": 100.05, "mark": 100.0,
                  "bid_size": 10_000, "ask_size": 10_000, "funding_at": now + 10 * minute}
    candidate, issue = fixed_signal_candidate(BTC_POLICY, setup, base_quote | {"ticker_at": now + 2_000}, rules, now)
    assert issue is None and candidate is not None
    rejected, reason = fixed_signal_candidate(BTC_POLICY, setup, base_quote | {"ticker_at": now + CLOCK_SKEW_MS + 1}, rules, now)
    assert rejected is None and "盘口" in reason


def test_signal_journal_retains_per_instrument_history_and_unsettled_records(tmp_path):
    path = tmp_path / "signals.jsonl"
    journal = SignalJournal(path)
    btc_open = {"id": "BTC:0", "instrument": "BTC-USDT-SWAP", "closed_at": 0, "published_at": 1000, "expires_at": 60_000}
    journal.append(btc_open)

    # 130 ETH signals must not evict BTC's record.
    for i in range(1, 131):
        rec = {"id": f"ETH:{i}", "instrument": "ETH-USDT-SWAP", "closed_at": i, "published_at": i + 1000, "expires_at": i + 60_000}
        journal.append(rec)
        journal.save_outcome(rec["id"], {"status": "take_profit", "at": i + 2000, "price": 100.0})

    assert [r["id"] for r in journal.for_instrument("BTC-USDT-SWAP")] == ["BTC:0"]
    assert len(journal.for_instrument("ETH-USDT-SWAP")) == 120
    assert any(r["id"] == "BTC:0" for r in journal.records)

    # 130 settled BTC signals must still retain the earlier unsettled BTC:0 record (also across restart).
    for i in range(1, 131):
        rec = {"id": f"BTC:{i}", "instrument": "BTC-USDT-SWAP", "closed_at": i, "published_at": i + 1000, "expires_at": i + 60_000}
        journal.append(rec)
        journal.save_outcome(rec["id"], {"status": "stop_loss", "at": i + 2000, "price": 99.0})

    btc_ids = [r["id"] for r in journal.for_instrument("BTC-USDT-SWAP")]
    assert "BTC:0" in btc_ids and len(btc_ids) == 121
    assert btc_ids[0] == "BTC:130" and btc_ids[-1] == "BTC:0"

    restored = SignalJournal(path)
    restored_btc_ids = [r["id"] for r in restored.for_instrument("BTC-USDT-SWAP")]
    assert restored_btc_ids == btc_ids
    assert restored.records[0]["id"] == "BTC:0"

    # Once settled, the overflowed record is released from memory.
    restored.save_outcome("BTC:0", {"status": "take_profit", "at": 5000, "price": 105.0})
    assert "BTC:0" not in [r["id"] for r in restored.for_instrument("BTC-USDT-SWAP")]
    assert len(restored.for_instrument("BTC-USDT-SWAP")) == 120

    # Binance mode (track_unsettled=False) bounds memory at 120 per instrument and deduplicates IDs.
    bn_journal = SignalJournal(tmp_path / "binance-signals.jsonl", track_unsettled=False)
    for i in range(135):
        bn_journal.append({"id": f"SOL:{i}", "instrument": "SOL-USDT-SWAP", "closed_at": i, "published_at": i + 1000, "expires_at": i + 60_000})
    bn_journal.append({"id": "SOL:134", "instrument": "SOL-USDT-SWAP", "closed_at": 134, "published_at": 1134, "expires_at": 60_134})
    sol_ids = [r["id"] for r in bn_journal.for_instrument("SOL-USDT-SWAP")]
    assert len(sol_ids) == 120 and len(set(sol_ids)) == 120


def test_stop_anchor_polarity_clock_skew_expiry_and_zero_volume_guards(tmp_path):
    from spot_agent.perpetual_btc import live_btc_setup
    from spot_agent.perpetual_compression import COMPRESSION_POLICY, compression_setup
    from spot_agent.perpetual_dedicated import SOL_DAILY_ST30, dedicated_setup
    from spot_agent.perpetual_macro import bounded_stop_anchor
    from spot_agent.perpetual_market import InstrumentRules
    from spot_agent.perpetual_regime_terms import fixed_signal_candidate

    # R-4: Polarity-bounded anchor never sits above close on long or below close on short
    assert bounded_stop_anchor(160.0, 150.0, "long") == 150.0
    assert bounded_stop_anchor(140.0, 150.0, "long") == 140.0
    assert bounded_stop_anchor(140.0, 150.0, "short") == 150.0
    assert bounded_stop_anchor(160.0, 150.0, "short") == 160.0

    # R-4 real counterexample: SOL_DAILY_ST30 long flip where EMA20 > close still keeps stop_anchor <= close
    end = 1_795_392_000_000
    d1_rows = [[end - (160 - i) * TIMEFRAMES["1d"], 230.0, 231.0, 229.0, 230.0, 100.0] for i in range(160)]
    for i in range(135, 158):
        p = max(150.0, 230.0 - (i - 134) * 5.0)
        d1_rows[i][1:5] = [p, p + 0.5, p - 0.5, p]
    d1_rows[158][1:5] = [150.0, 150.4, 149.8, 150.0]
    d1_rows[159][1:5] = [150.0, 152.5, 149.9, 152.2]
    h4_rows = [[end - (160 - i) * TIMEFRAMES["4h"], 150.0, 151.0, 149.0, 150.0, 100.0] for i in range(160)]
    setup = dedicated_setup({"4h": h4_rows, "1d": d1_rows}, SOL_DAILY_ST30)
    if setup["side"] == "long":
        assert 0 < setup["stop_anchor"] <= setup["close"]
    elif setup["side"] == "short":
        assert setup["stop_anchor"] >= setup["close"] > 0

    # R-5: Reject quotes with ticker_at >= expires_at or now < entry_at, and cap short TP / validate positive targets
    minute = TIMEFRAMES["1m"]
    rules = InstrumentRules(*map(Decimal, (".1", ".01", ".01", ".01", "100000", ".004", "100")))
    entry_at = end + minute
    expires_at = entry_at + 2 * minute
    base_q = {"bid": 100.0, "ask": 100.1, "last": 100.05, "mark": 100.0, "bid_size": 10_000, "ask_size": 10_000,
              "funding_at": expires_at + 10 * minute}
    assert fixed_signal_candidate(COMPRESSION_POLICY, {"closed_at": end, "side": "short", "atr": 1.0},
                                  base_q | {"ticker_at": expires_at + 500}, rules, expires_at - 1500, binance=True)[0] is None
    assert fixed_signal_candidate(COMPRESSION_POLICY, {"closed_at": end, "side": "short", "atr": 1.0},
                                  base_q | {"ticker_at": entry_at}, rules, entry_at - 500, binance=True)[0] is None
    # Extreme short ATR must not produce take_profit <= 0
    tiny_q = base_q | {"bid": 0.15, "ask": 0.16, "last": 0.15, "mark": 0.15, "ticker_at": entry_at}
    cand, issue = fixed_signal_candidate(COMPRESSION_POLICY, {"closed_at": end, "side": "short", "atr": 0.5},
                                         tiny_q, rules, entry_at, binance=True)
    assert cand is None or (cand["take_profit"] > 0 and cand["stop_loss"] > 0)

    # Zero-volume prior window never produces non-finite inf/nan volume_ratio
    z_rows = [[end - (160 - i) * TIMEFRAMES["30m"], 100.0, 101.0, 99.0, 100.0, 0.0] for i in range(160)]
    z_rows[-1][5] = 5.0
    comp = compression_setup(z_rows)
    assert math.isfinite(comp["volume_ratio"]) and comp["volume_pass"] is False
    btc_win = {tf: [[end - (160 - i) * TIMEFRAMES[tf], 100.0, 101.0, 99.0, 100.0, 0.0] for i in range(160)]
               for tf in ("30m", "1h", "4h")}
    btc_win["1h"][-1][5] = 5.0
    btc = live_btc_setup(btc_win)
    assert math.isfinite(btc["volume_ratio"]) and btc["strategy"] is None


def test_review_fixed_signal_does_not_drop_signal_on_early_wake_jitter(tmp_path, monkeypatch):
    from spot_agent.perpetual_btc import BTC_POLICY, BTC_STRATEGY
    from spot_agent.perpetual_market import InstrumentRules

    minute = TIMEFRAMES["1m"]
    end = 1_795_392_000_000
    entry_at = end + minute
    ticks = iter([entry_at - 5, entry_at - 5, entry_at - 5, entry_at + 100, entry_at + 100, entry_at + 100])
    current = [entry_at - 5]

    def fake_now():
        current[0] = next(ticks, entry_at + 200)
        return current[0]

    async def fake_sleep(delay):
        return None

    async def fake_quote(self, **kw):
        return {"bid": 100.0, "ask": 100.1, "last": 100.05, "mark": 100.0, "bid_size": 10_000, "ask_size": 10_000,
                "funding_rate": 0.0, "funding_at": end + 10 * minute, "ticker_at": entry_at + 20, "mark_at": entry_at + 20}

    monkeypatch.setattr("spot_agent.perpetual_monitor.now_ms", fake_now)
    monkeypatch.setattr("spot_agent.perpetual_monitor.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(PerpetualMonitor, "get_quote", fake_quote)

    published = []
    journal = SignalJournal(tmp_path / "jitter.jsonl", published.append)
    monitor = PerpetualMonitor("BTC-USDT-SWAP", None, None, journal)
    monitor.rules = InstrumentRules(*map(Decimal, (".1", ".01", ".01", ".01", "100000", ".004", "100")))
    job = {"instrument": "BTC-USDT-SWAP", "closed_at": end, "trigger_candle": [end - minute, 100, 101, 99, 100, 10],
           "setup": {"strategy": BTC_STRATEGY, "side": "long", "closed_at": end, "atr": 1.0}}
    monitor.latest_job = job
    monitor.review_state = {"closed_at": end, "status": "queued", "note": "", "candidate": None, "result": None}
    asyncio.run(monitor.review_fixed_signal(job, BTC_POLICY))
    assert len(published) == 1 and monitor.review_state["status"] == "signal"
