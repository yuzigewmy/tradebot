import asyncio
from decimal import Decimal
import json
import math

import httpx
import pytest

from spot_agent.contracts import TIMEFRAMES
from spot_agent.perpetual_market import closed_windows, parse_candle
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


def test_confirmation_and_aligned_windows_exclude_unclosed_and_later_context():
    end = 1794960000000
    bars = {tf: rows(tf, end) for tf in ("1m", "15m", "1h")}
    live = [str(v) for v in [end, 100, 110, 99, 108, 10, 20, 30, 0]]
    row, closed = parse_candle(live)
    assert not closed and row == [end, 100, 110, 99, 108, 20]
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
    monkeypatch.setattr("spot_agent.perpetual_monitor.quote", market_quote)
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


def test_signal_journal_isolates_instruments_and_review_loop_survives_cancel_and_bad_json(tmp_path):
    from spot_agent.perpetual_dedicated import BTC_SQUEEZE_DON14, DEDICATED_POLICIES

    journal = SignalJournal(tmp_path / "signals.jsonl")
    sol_sig = {"id": "SOL:1", "instrument": "SOL-USDT-SWAP", "strategy": "sol_daily_st30", "closed_at": 1000,
               "published_at": 1000, "expires_at": 2000, "cooldown_minutes": 1440}
    journal.append(sol_sig)
    for i in range(130):
        journal.append({"id": f"BTC:{i}", "instrument": "BTC-USDT-SWAP", "strategy": BTC_SQUEEZE_DON14,
                        "closed_at": 2000 + i, "published_at": 2000 + i, "expires_at": 3000 + i, "cooldown_minutes": 48 * 60})
    assert journal.for_instrument("SOL-USDT-SWAP") == [sol_sig]

    # Cooldown must honor previous signal's 48h cooldown even if new signal is 4h (12h cooldown)
    async def scenario():
        prev_closed = 1_795_500_000_000
        prev = {"id": "BTC:prev", "instrument": "BTC-USDT-SWAP", "strategy": BTC_SQUEEZE_DON14,
                "closed_at": prev_closed, "published_at": prev_closed + 60_000, "expires_at": prev_closed + 120_000,
                "cooldown_minutes": 48 * 60}
        j2 = SignalJournal(tmp_path / "cool.jsonl")
        j2.append(prev)
        j2.save_outcome(prev["id"], {"status": "take_profit", "at": prev_closed + 180_000, "price": 105.0})
        mon = PerpetualMonitor("BTC-USDT-SWAP", None, None, j2)
        mon.now = lambda: prev_closed + 24 * 60 * TIMEFRAMES["1m"] + 2 * TIMEFRAMES["1m"]
        job = {"closed_at": prev_closed + 24 * 60 * TIMEFRAMES["1m"],
               "setup": {"strategy": BTC_SQUEEZE_DON14, "cooldown_minutes": 12 * 60}, "trigger_candle": []}
        mon.latest_job = job
        mon.review_state = {"closed_at": job["closed_at"], "status": "queued", "note": "", "candidate": None, "result": None}
        await mon.review_fixed_signal(job, DEDICATED_POLICIES[BTC_SQUEEZE_DON14])
        assert mon.review_state["note"] == "上一条信号仍在冷却期"

        # review_loop survives None job and JSONDecodeError without crashing
        async def bad_review(j):
            raise json.JSONDecodeError("bad", "{", 1)

        mon.review = bad_review
        task = asyncio.create_task(mon.review_loop())
        try:
            mon.latest_job = None
            mon.review_requested.set()
            await asyncio.sleep(0.02)
            assert not task.done()
            mon.latest_job = job
            mon.review_requested.set()
            await asyncio.sleep(0.02)
            assert not task.done()
            assert mon.review_state["status"] == "error"
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
