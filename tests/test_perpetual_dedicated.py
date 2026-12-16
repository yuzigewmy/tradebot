import asyncio
from decimal import Decimal

import pytest

from spot_agent.binance_market import BinanceMarket, BinanceRules
from spot_agent.binance_monitor import ALLOWED_STRATEGIES, STRATEGIES, BinanceMonitor
from spot_agent.binance_sdk import BinanceSettings
from spot_agent.contracts import TIMEFRAMES
from spot_agent.perpetual_dedicated import (
    ADA_DAILY_SWEEP, BTC_DAILY_DON20, BTC_SQUEEZE_DON14, DEDICATED_PROFILES, DOGE_DON10_RSI, ETH_WIDE_ST_DON14, SOL_DAILY_ST30,
    XRP_DAILY_BB, dedicated_setup, dedicated_signal_candidate,
)
from spot_agent.perpetual_monitor import SignalJournal


def _bars(timeframe, count, end, *, start_price=100.0, step=0.4, spread=0.6):
    dur = TIMEFRAMES[timeframe]
    rows = []
    for i in range(count):
        ts = end - (count - i) * dur
        p = start_price + i * step
        rows.append([ts, p - 0.1, p + spread, p - spread, p, 100.0])
    return rows


@pytest.mark.parametrize("case", ["late", "reconnect", "interrupted", "near_expiry", "expired", "startup", "switch"])
def test_dedicated_close_recovery_keeps_original_window_and_publishes_once(tmp_path, monkeypatch, case):
    end = 20000 * TIMEFRAMES["1d"]
    minute = TIMEFRAMES["1m"]
    market = BinanceMarket(None, "demo")
    published = []
    journal = SignalJournal(tmp_path / "signals.jsonl", published.append)
    rules = BinanceRules(*map(Decimal, ("0.1", "0.001", "0.001", "100", "5")))
    monitor = BinanceMonitor("ETH-USDT-SWAP", market, None, journal, BinanceSettings("demo"), rules)
    bars = {tf: _bars(tf, 165, end) for tf in monitor.channels.values()}
    bars["4h"] = _bars("4h", 165, end, start_price=180, step=-0.2, spread=0.4)
    base = bars["4h"][-2][4]
    bars["4h"][-1][1:5] = [base, base + 15, base - 0.2, base + 14]
    bars["1m"] += _bars("1m", 2, end + 2 * minute, start_price=999)
    now = end - 5000

    async def candles(instrument, tf, as_of, *, limit):
        if case == "late" and tf == "4h" and now < end + minute:
            as_of = end - 1
        return [row for row in bars[tf] if row[0] + TIMEFRAMES[tf] <= as_of][-limit:], None

    async def quote(instrument):
        return {"bid": 160, "ask": 160.1, "mark": 160, "last": 160, "ticker_at": now}

    async def sync_clock(*, signing):
        pass

    async def disconnect(delay):
        raise TimeoutError

    monkeypatch.setattr(market, "now", lambda: now)
    monkeypatch.setattr(market, "candles", candles)
    monkeypatch.setattr(market, "quote", quote)
    monkeypatch.setattr(market, "sync_clock", sync_clock)
    monkeypatch.setattr(asyncio, "sleep", disconnect)

    async def scenario():
        nonlocal now
        monitor.task = asyncio.current_task()
        if case == "startup":
            now = end + 65000
        monitor.start("observe" if case == "switch" else "signals")
        with pytest.raises(TimeoutError):
            await monitor.stream()
        if case in ("late", "interrupted"):
            now = end + 3000
            await monitor.refresh(now, limit=3)
            monitor.evaluate()
            assert monitor.review_requested.is_set() == (case == "interrupted")
        now = end + {"near_expiry": 169000, "expired": 180000}.get(case, 65000)
        if case == "late":
            await monitor.refresh(now, limit=3)
            monitor.evaluate()
        else:
            monitor.status = "reconnecting"
            monitor.invalidate_review("行情已断开")
            if case == "switch":
                monitor.start("signals")
            with pytest.raises(TimeoutError):
                await monitor.stream()
        if case in ("expired", "startup", "switch"):
            assert not monitor.review_requested.is_set()
            return
        assert monitor.review_requested.is_set()
        job = monitor.latest_job
        assert job["closed_at"] == job["context"]["1m"]["closed_at"] == end
        assert job["trigger_candle"] == bars["4h"][-1]
        await monitor.review(job)
        signal, = published
        assert (signal["entry_at"], signal["expires_at"], signal["published_at"]) == (end + minute, end + 3 * minute, now)
        monitor.invalidate_review("行情已断开")
        monitor.status = "reconnecting"
        with pytest.raises(TimeoutError):
            await monitor.stream()
        assert not monitor.review_requested.is_set()

    asyncio.run(scenario())


def test_default_live_strategies_match_d3_and_d6_is_selectable_for_btc():
    assert STRATEGIES == {
        "BTC-USDT-SWAP": BTC_SQUEEZE_DON14,
        "ETH-USDT-SWAP": ETH_WIDE_ST_DON14,
        "SOL-USDT-SWAP": SOL_DAILY_ST30,
        "DOGE-USDT-SWAP": DOGE_DON10_RSI,
        "ADA-USDT-SWAP": ADA_DAILY_SWEEP,
        "XRP-USDT-SWAP": XRP_DAILY_BB,
    }
    assert BTC_SQUEEZE_DON14 in ALLOWED_STRATEGIES["BTC-USDT-SWAP"]
    assert BTC_DAILY_DON20 in ALLOWED_STRATEGIES["BTC-USDT-SWAP"]
    assert ETH_WIDE_ST_DON14 in ALLOWED_STRATEGIES["ETH-USDT-SWAP"]
    assert SOL_DAILY_ST30 in ALLOWED_STRATEGIES["SOL-USDT-SWAP"]
    assert ALLOWED_STRATEGIES["DOGE-USDT-SWAP"] == (DOGE_DON10_RSI,)
    assert ALLOWED_STRATEGIES["ADA-USDT-SWAP"] == (ADA_DAILY_SWEEP,)
    assert ALLOWED_STRATEGIES["XRP-USDT-SWAP"] == (XRP_DAILY_BB,)


def test_btc_d3_squeeze_release_and_btc_d6_donchian20():
    end = 1795500000000 // TIMEFRAMES["1d"] * TIMEFRAMES["1d"]
    # Build tight compression on 4H (BB inside KC) then sharp upside breakout release
    d1 = _bars("1d", 160, end, start_price=100.0, step=0.4, spread=0.5)
    h4 = _bars("4h", 160, end, start_price=100.0, step=0.2, spread=2.0)
    flat = h4[-22][4]
    for i in range(-21, -1):
        h4[i][1:5] = [flat, flat + 0.15, flat - 0.15, flat]
    h4[-1][1:5] = [flat, flat + 6.0, flat - 0.1, flat + 5.5]

    setup_d3 = dedicated_setup({"4h": h4, "1d": d1}, BTC_SQUEEZE_DON14)
    assert setup_d3["strategy"] == BTC_SQUEEZE_DON14
    assert setup_d3["engine"] == "m7_4h_squeeze"
    assert setup_d3["side"] == "long"

    rules = BinanceRules(Decimal("0.1"), Decimal("0.001"), Decimal("0.001"), Decimal("10"), Decimal("50"))
    now = end + TIMEFRAMES["1m"] + 1000
    px = setup_d3["close"]
    quote = {"bid": px - 0.1, "ask": px + 0.1, "last": px, "mark": px,
             "bid_size": 10.0, "ask_size": 10.0, "ticker_at": now, "funding_at": now + 60_000}
    cand3, issue3 = dedicated_signal_candidate("BTC-USDT-SWAP", BTC_SQUEEZE_DON14, setup_d3, quote, rules, now, binance=True)
    assert issue3 is None
    assert cand3["leverage"] == 15 and cand3["risk_percent"] == 9.0
    assert abs(cand3["entry"] - cand3["stop_loss"]) / cand3["entry"] <= 0.0505

    # Build 20-day Donchian breakout for D6 BTC
    d1_d6 = _bars("1d", 160, end, start_price=100.0, step=0.4, spread=0.5)
    plateau = d1_d6[-22][4]
    for i in range(-21, -1):
        d1_d6[i][1:5] = [plateau, plateau + 0.5, plateau - 0.5, plateau]
    d1_d6[-1][1:5] = [plateau, plateau + 4.5, plateau - 0.2, plateau + 4.0]
    setup_d6 = dedicated_setup({"4h": h4, "1d": d1_d6}, BTC_DAILY_DON20)
    assert setup_d6["strategy"] == BTC_DAILY_DON20
    assert setup_d6["engine"] == "m2_1d_donchian20"
    assert setup_d6["side"] == "long"
    cand6, issue6 = dedicated_signal_candidate(
        "BTC-USDT-SWAP", BTC_DAILY_DON20, setup_d6,
        quote | {"bid": setup_d6["close"] - 0.1, "ask": setup_d6["close"] + 0.1, "last": setup_d6["close"], "mark": setup_d6["close"]},
        rules, now, binance=True,
    )
    assert issue6 is None
    assert cand6["leverage"] == 12 and cand6["risk_percent"] == 9.0


def test_eth_wide_supertrend_and_sol_daily_supertrend():
    end = 1795500000000 // TIMEFRAMES["1d"] * TIMEFRAMES["1d"]
    # ETH: 1D bullish, 4H Supertrend(14,3.8) flips from bearish to bullish
    d1_eth = _bars("1d", 160, end, start_price=100.0, step=0.5, spread=0.5)
    h4_eth = _bars("4h", 160, end, start_price=180.0, step=-0.2, spread=0.4)
    base = h4_eth[-2][4]
    h4_eth[-1][1:5] = [base, base + 15.0, base - 0.2, base + 14.0]
    setup_eth = dedicated_setup({"4h": h4_eth, "1d": d1_eth}, ETH_WIDE_ST_DON14)
    assert setup_eth["strategy"] == ETH_WIDE_ST_DON14
    assert setup_eth["engine"] == "m7_4h_st14_38"
    assert setup_eth["side"] == "long"

    # SOL: 1D Supertrend(10,3.0) flips from bearish to bullish on daily close
    d1_sol = _bars("1d", 160, end, start_price=200.0, step=-0.4, spread=0.6)
    sbase = d1_sol[-2][4]
    d1_sol[-1][1:5] = [sbase, sbase + 18.0, sbase - 0.2, sbase + 16.0]
    h4_sol = _bars("4h", 160, end, start_price=120.0, step=0.1, spread=0.4)
    setup_sol = dedicated_setup({"4h": h4_sol, "1d": d1_sol}, SOL_DAILY_ST30)
    assert setup_sol["strategy"] == SOL_DAILY_ST30
    assert setup_sol["engine"] == "m4_1d_st30"
    assert setup_sol["side"] == "long"
    assert DEDICATED_PROFILES[SOL_DAILY_ST30].leverage == Decimal("10")
    assert DEDICATED_PROFILES[SOL_DAILY_ST30].max_stop_pct == 0.085


def _sol_reversal(end, sign, jump):
    daily = _bars("1d", 160, end, start_price=120, step=-sign * 0.1, spread=2.5)
    for row in daily[-30:]:
        row[2:4] = [row[4] + 0.6, row[4] - 0.6]
    daily[-1][1:5] = [price + sign * jump for price in daily[-1][1:5]]
    return {"1d": daily, "4h": _bars("4h", 160, end)}


def test_sol_rsi_recovery_requires_a_quiet_daily_close_and_limits_exposure():
    from spot_agent.perpetual_market import InstrumentRules
    from spot_agent.perpetual_regime_terms import CAPITAL

    end = 20000 * TIMEFRAMES["1d"]
    rules = BinanceRules(*map(Decimal, ("0.01", "0.01", "0.01", "80000", "5")))
    paper_rules = InstrumentRules(*map(Decimal, ("0.01", "1", "1", "1", "10000", "0.004", "50")))
    for sign, side in ((1, "long"), (-1, "short")):
        windows = _sol_reversal(end, sign, 1.5)
        daily = windows["1d"]
        setup = dedicated_setup(windows, SOL_DAILY_ST30)
        assert setup["engine"] == "sol_1d_rsi_recovery" and setup["side"] == side
        assert setup["stop_atr"] == 1.0 and setup["closed_at"] == end
        assert setup["trailing_atr"] == 2.0 and setup["breakeven_r"] == 1.0
        assert setup["hold_minutes"] == 35 * 24 * 60 and setup["cooldown_minutes"] == 24 * 60
        assert setup["stop_anchor"] == daily[-1][3 if sign == 1 else 2]
        now = end + TIMEFRAMES["1m"]
        px = setup["close"]
        quote = {"bid": px, "ask": px, "last": px, "mark": px, "bid_size": 5000, "ask_size": 5000,
                 "ticker_at": now, "funding_at": now + 60_000}
        plan, issue = dedicated_signal_candidate("SOL-USDT-SWAP", SOL_DAILY_ST30, setup, quote, rules, now, binance=True)
        assert issue is None and plan["max_notional_multiple"] == 1 and plan["leverage"] == 10
        assert sign * (plan["entry"] - plan["stop_loss"]) > 0
        assert sign * (plan["take_profit"] - plan["entry"]) > 0
        paper, issue = dedicated_signal_candidate("SOL-USDT-SWAP", SOL_DAILY_ST30, setup, quote, paper_rules, now)
        assert issue is None and 0 < paper["contracts"] * paper["entry"] <= float(CAPITAL)

        later = windows | {"4h": _bars("4h", 160, end + TIMEFRAMES["4h"])}
        assert dedicated_setup(later, SOL_DAILY_ST30)["strategy"] is None
        daily[-1][2:4] = [px + 30, px - 30]
        assert dedicated_setup(windows, SOL_DAILY_ST30)["strategy"] is None


def test_sol_daily_flip_takes_priority_over_simultaneous_rsi_recovery():
    end = 20000 * TIMEFRAMES["1d"]
    setup = dedicated_setup(_sol_reversal(end, 1, 6), SOL_DAILY_ST30)
    trend, recovery, *_ = setup["engines"]
    assert recovery["quiet"] and recovery["side"] == "long"
    assert trend["active"] and not recovery["active"]
    assert setup["engine"] == "m4_1d_st30" and setup["stop_atr"] == 1.0
    assert setup["hold_minutes"] == 35 * 24 * 60 and setup["trailing_atr"] == 2.8


def test_sol_four_hour_rsi_requires_daily_trend_and_uses_four_hour_risk_terms():
    daily_end = 20000 * TIMEFRAMES["1d"]
    end = daily_end + TIMEFRAMES["4h"]
    for sign, side in ((1, "long"), (-1, "short")):
        h4 = _bars("4h", 160, end, start_price=120, step=-sign * 0.1)
        daily = _bars("1d", 160, daily_end, step=sign * 0.15)
        windows = {"1d": daily, "4h": h4}
        assert dedicated_setup(windows, SOL_DAILY_ST30)["strategy"] is None
        h4[-1][1:5] = [price + sign * 0.9 for price in h4[-1][1:5]]
        setup = dedicated_setup(windows, SOL_DAILY_ST30)
        assert setup["engine"] == "sol_4h_rsi_recovery" and setup["side"] == side
        assert setup["timeframe"] == "4h" and setup["closed_at"] == end and setup["close"] == h4[-1][4]
        assert setup["stop_atr"] == 1.5 and setup["target_r"] == 8
        assert setup["trailing_atr"] == 2.5 and setup["breakeven_r"] == 1.5
        assert setup["hold_minutes"] == 5 * 24 * 60 and setup["cooldown_minutes"] == 12 * 60
        windows["1d"] = _bars("1d", 160, daily_end, step=-sign * 0.15)
        assert dedicated_setup(windows, SOL_DAILY_ST30)["strategy"] is None


def test_sol_low_volume_rsi_needs_a_fresh_cross_and_aligned_daily_trend():
    daily_end = 20000 * TIMEFRAMES["1d"]
    end = daily_end + TIMEFRAMES["4h"]
    for sign, side in ((1, "long"), (-1, "short")):
        h4 = _bars("4h", 160, end, start_price=120, step=-sign * 0.1)
        daily = _bars("1d", 160, daily_end, step=sign * 0.15)
        windows = {"1d": daily, "4h": h4}
        original = h4[-2].copy()
        for row, jump in ((h4[-2], 0.9), (h4[-1], 1.5)):
            row[1:5] = [price + sign * jump for price in row[1:5]]
        assert dedicated_setup(windows, SOL_DAILY_ST30)["strategy"] is None
        h4[-1][5] = 80
        setup = dedicated_setup(windows, SOL_DAILY_ST30)
        assert setup["engine"] == "sol_4h_low_volume_rsi" and setup["side"] == side
        assert setup["closed_at"] == end and setup["timeframe"] == "4h"
        assert setup["stop_atr"] == 1.5 and setup["target_r"] == 8
        assert setup["hold_minutes"] == 5 * 24 * 60 and setup["cooldown_minutes"] == 12 * 60
        assert setup["stop_anchor"] == h4[-1][3 if sign == 1 else 2]
        opposite = _bars("1d", 160, daily_end, step=-sign * 0.15)
        assert dedicated_setup(windows | {"1d": opposite}, SOL_DAILY_ST30)["strategy"] is None
        next_bar = h4[-1].copy()
        next_bar[0] += TIMEFRAMES["4h"]
        assert dedicated_setup(windows | {"4h": h4[1:] + [next_bar]}, SOL_DAILY_ST30)["strategy"] is None
        # Both RSI periods cross on the same bar. Only the original signal may fire.
        h4[-2] = original
        setup = dedicated_setup(windows, SOL_DAILY_ST30)
        assert setup["engine"] == "sol_4h_rsi_recovery"
        assert [e["engine"] for e in setup["engines"] if e["active"]] == [setup["engine"]]


def test_sol_changes_leave_btc_and_eth_policy_ids_unchanged(monkeypatch):
    from spot_agent import perpetual_dedicated as dedicated

    for field, value in (("SOL_ST_BRACKETS", dedicated.ST1D30_BRACKETS), ("SOL_H4_LOW_VOLUME_PERIOD", 20)):
        with monkeypatch.context() as patch:
            patch.setattr(dedicated, field, value)
            for key, profile in DEDICATED_PROFILES.items():
                changed = dedicated._policy_id(profile) != dedicated.DEDICATED_POLICIES[key].policy_id
                assert changed == (key == SOL_DAILY_ST30)


def test_sol_daily_rsi_wins_when_four_hour_recovery_also_qualifies():
    end = 20000 * TIMEFRAMES["1d"]
    windows = _sol_reversal(end, 1, 1.5)
    h4 = _bars("4h", 160, end, step=0.1)
    h4[-1][1:5] = [price - 0.9 for price in h4[-1][1:5]]
    setup = dedicated_setup(windows | {"4h": h4}, SOL_DAILY_ST30)
    _, daily, hourly, _ = setup["engines"]
    assert hourly["trend_pass"] and not hourly["active"]
    assert daily["active"] and setup["side"] == "long" and setup["timeframe"] == "1d"


def test_dedicated_setups_include_finite_stop_anchor_compatible_with_trade_agent():
    import json
    import math
    from spot_agent.perpetual_trade import TradeAgent

    end = 1795500000000 // TIMEFRAMES["1d"] * TIMEFRAMES["1d"]
    d1 = _bars("1d", 160, end, start_price=100.0, step=0.4, spread=0.5)
    h4 = _bars("4h", 160, end, start_price=100.0, step=0.2, spread=0.6)
    for strategy in (BTC_SQUEEZE_DON14, BTC_DAILY_DON20, ETH_WIDE_ST_DON14, SOL_DAILY_ST30):
        setup = dedicated_setup({"4h": h4, "1d": d1}, strategy)
        assert isinstance(setup["stop_anchor"], float)
        assert math.isfinite(setup["stop_anchor"]) and setup["stop_anchor"] > 0
        json.dumps(setup, allow_nan=False)
        signal = {
            "id": f"sig:{strategy}", "instrument": DEDICATED_PROFILES[strategy].instrument,
            "side": "long", "published_at": end + 1000, "entry": 100.0, "stop_loss": 95.0,
            "take_profit": 120.0, "event": {"setup": setup},
        }
        agent = TradeAgent(signal, None, None, None, None)
        assert agent.anchor > 0


def test_sol_short_caps_take_profit_positive_enforces_max_notional_and_allows_minor_skew():
    from spot_agent.perpetual_market import InstrumentRules
    from spot_agent.perpetual_paper import d

    end = 1795500000000 // TIMEFRAMES["1d"] * TIMEFRAMES["1d"]
    now = end + TIMEFRAMES["1m"] + 1000
    # High ATR hits SOL_DAILY_ST30 max_stop_pct (8.5%); 8.5% * 12R = 102% > 100% without short cap
    setup_short = {
        "strategy": SOL_DAILY_ST30, "engine": "m4_1d_st30", "side": "short",
        "closed_at": end, "close": 100.0, "atr": 10.0, "stop_anchor": 105.0,
        "breakeven_r": 1.5, "trailing_atr": 2.8, "target_r": 12.0, "stop_atr": 2.5,
        "hold_minutes": 960 * 60, "cooldown_minutes": 24 * 60,
    }
    b_rules = BinanceRules(Decimal("0.01"), Decimal("0.001"), Decimal("0.001"), Decimal("10"), Decimal("20"))
    quote = {"bid": 100.0, "ask": 100.05, "last": 100.0, "mark": 100.0,
             "bid_size": 5000.0, "ask_size": 5000.0, "ticker_at": now + 2000, "funding_at": now + 60_000}
    cand, issue = dedicated_signal_candidate("SOL-USDT-SWAP", SOL_DAILY_ST30, setup_short, quote, b_rules, now, binance=True)
    assert issue is None
    assert cand["max_notional_multiple"] == 1
    assert cand["stop_loss"] > cand["entry"] > cand["take_profit"] > 0
    assert cand["take_profit"] >= cand["entry"] * 0.29

    # Excessive future ticker timestamp rejected
    bad, bad_issue = dedicated_signal_candidate(
        "SOL-USDT-SWAP", SOL_DAILY_ST30, setup_short, quote | {"ticker_at": now + 6000}, b_rules, now, binance=True,
    )
    assert bad is None and bad_issue == "未取得入场时间窗内的新盘口"

    # Zero reward rejected explicitly
    inv, inv_issue = dedicated_signal_candidate(
        "SOL-USDT-SWAP", SOL_DAILY_ST30, setup_short | {"target_r": 0.0}, quote, b_rules, now, binance=True,
    )
    assert inv is None and inv_issue == "计算得到的止盈止损价位无效"

    # OKX PaperAccount sizing enforces max_notional_multiple (10x on BTC_SQUEEZE_DON14 even though 15x leverage & 0.5% stop want ~15x)
    okx_rules = InstrumentRules(*map(d, ("0.01", "1", "1", "1", "10000", "0.004", "50")))
    setup_tight = {
        "strategy": BTC_SQUEEZE_DON14, "engine": "m7_4h_squeeze", "side": "long",
        "closed_at": end, "close": 100.0, "atr": 0.1, "stop_anchor": 99.5,
        "breakeven_r": 1.5, "trailing_atr": 2.8, "target_r": 8.0, "stop_atr": 2.2,
        "hold_minutes": 168 * 60, "cooldown_minutes": 12 * 60,
    }
    okx_cand, okx_issue = dedicated_signal_candidate(
        "BTC-USDT-SWAP", BTC_SQUEEZE_DON14, setup_tight, quote, okx_rules, now, binance=False,
    )
    assert okx_issue is None
    assert okx_cand["contracts"] * okx_cand["entry"] <= 1000.0 * float(DEDICATED_PROFILES[BTC_SQUEEZE_DON14].max_notional_multiple) + 1e-6


def test_doge_donchian_needs_a_fresh_daily_breakout_and_low_adx():
    end = 20000 * TIMEFRAMES["1d"]
    for sign, side in ((1, "long"), (-1, "short")):
        daily = _bars("1d", 160, end, step=0)
        for j, row in enumerate(daily):
            row[1:5] = [price + (j % 2) for price in row[1:5]]
        h4 = _bars("4h", 160, end)
        windows = {"1d": daily, "4h": h4}
        assert dedicated_setup(windows, DOGE_DON10_RSI)["strategy"] is None
        daily[-1][1:5] = [price + sign * 3 for price in daily[-1][1:5]]
        setup = dedicated_setup(windows, DOGE_DON10_RSI)
        assert (setup["engine"], setup["side"], setup["closed_at"]) == ("doge_1d_don10", side, end)
        assert setup["stop_atr"] == 1.5 and setup["hold_minutes"] == 21 * 1440
        later = _bars("4h", 160, end + TIMEFRAMES["4h"])
        assert dedicated_setup(windows | {"4h": later}, DOGE_DON10_RSI)["strategy"] is None
        daily[-2][1:5] = [price + sign * 2 for price in daily[-2][1:5]]
        assert dedicated_setup(windows, DOGE_DON10_RSI)["engine"] != "doge_1d_don10"
        trend = _bars("1d", 160, end, step=sign * 0.1)
        trend[-1][1:5] = [price + sign * 3 for price in trend[-1][1:5]]
        assert dedicated_setup(windows | {"1d": trend}, DOGE_DON10_RSI)["strategy"] is None


def test_doge_daily_recovery_takes_priority_and_limits_market_exposure():
    from spot_agent.wechat_research import signal_message

    end = 20000 * TIMEFRAMES["1d"]
    rules = BinanceRules(*map(Decimal, ("0.00001", "1", "1", "30000000", "5")))
    for sign, side in ((1, "long"), (-1, "short")):
        windows = _sol_reversal(end, sign, 1.5)
        h4 = _bars("4h", 160, end, step=-sign * 0.1)
        h4[-1][1:5] = [price + sign * 2 for price in h4[-1][1:5]]
        windows["4h"] = h4
        setup = dedicated_setup(windows, DOGE_DON10_RSI)
        assert (setup["engine"], setup["side"]) == ("doge_1d_rsi_recovery", side)
        assert setup["trailing_atr"] == 2.8 and setup["hold_minutes"] == 35 * 1440
        assert setup["engines"][2]["side"] == side
        assert sum(e["active"] for e in setup["engines"]) == 1
        now = end + 60000
        quote = {"bid": 0.12344, "ask": 0.12346, "last": 0.12345, "ticker_at": now}
        plan, issue = dedicated_signal_candidate("DOGE-USDT-SWAP", DOGE_DON10_RSI, setup, quote, rules, now, binance=True)
        assert issue is None and plan["leverage"] == 15
        assert plan["risk_percent"] == 3 and plan["max_notional_multiple"] == 1
        assert 0 < sign * (plan["entry"] - plan["stop_loss"]) <= plan["entry"] * 0.05 + 0.00001
        assert sign * (plan["take_profit"] - plan["entry"]) > 0
        assert plan["take_profit"] > 0
        message = signal_message(plan | {"instrument": "DOGE-USDT-SWAP", "execution_mode": "demo"})
        assert "DOGE 日线区间突破" in message and "1D 低波动 RSI 回穿" in message
        assert "单笔风险上限 3% × 15 倍" in message and "钱包余额的 1 倍" in message


def test_altcoin_h4_entries_require_a_fresh_cross_and_the_daily_filter():
    from spot_agent.wechat_research import ENGINES

    daily_end = 20000 * TIMEFRAMES["1d"]
    end = daily_end + TIMEFRAMES["4h"]
    quiet = _sol_reversal(daily_end, 1, 0)["1d"]
    flat = _bars("1d", 160, daily_end, step=0)
    strong = _bars("1d", 160, daily_end, step=-0.1)
    for strategy, engine, daily, jump, trail, target, days in (
        (DOGE_DON10_RSI, "doge_4h_rsi_momentum", quiet, 2, 2.5, 8, 5),
        (ADA_DAILY_SWEEP, "ada_4h_rsi_recovery", strong, 0.9, 3.5, 10, 10),
        (XRP_DAILY_BB, "xrp_4h_rsi_recovery", quiet, 1.3, 3.5, 10, 10),
    ):
        for sign, side in ((1, "long"), (-1, "short")):
            h4 = _bars("4h", 160, end, step=-sign * 0.1)
            windows = {"1d": daily, "4h": h4}
            assert dedicated_setup(windows, strategy)["strategy"] is None
            h4[-1][1:5] = [price + sign * jump for price in h4[-1][1:5]]
            setup = dedicated_setup(windows, strategy)
            assert (setup["engine"], setup["side"]) == (engine, side)
            assert setup["engines"][-1]["label"] == ENGINES[engine]
            assert setup["closed_at"] == end and setup["timeframe"] == "4h"
            assert setup["stop_atr"] == 1.5 and setup["trailing_atr"] == trail
            assert setup["target_r"] == target and setup["hold_minutes"] == days * 1440
            assert setup["cooldown_minutes"] == 720 and setup["breakeven_r"] == 1.5
            assert dedicated_setup(windows | {"1d": flat}, strategy)["strategy"] is None


def test_ada_needs_a_sweep_and_reversal_candle_on_the_daily_close():
    end = 20000 * TIMEFRAMES["1d"]
    for sign, side in ((1, "long"), (-1, "short")):
        daily = _bars("1d", 160, end, step=0)
        windows = {"1d": daily, "4h": _bars("4h", 160, end)}
        daily[-1][1] = 100 - sign * 0.3
        assert dedicated_setup(windows, ADA_DAILY_SWEEP)["strategy"] is None
        daily[-1][3 if sign == 1 else 2] = 100 - sign
        setup = dedicated_setup(windows, ADA_DAILY_SWEEP)
        assert (setup["engine"], setup["side"], setup["closed_at"]) == ("ada_1d_sweep", side, end)
        assert setup["stop_atr"] == 0.75 and setup["trailing_atr"] == 2.8
        later = _bars("4h", 160, end + TIMEFRAMES["4h"])
        assert dedicated_setup(windows | {"4h": later}, ADA_DAILY_SWEEP)["strategy"] is None
        daily[-1][1] = 100 + sign * 0.3
        assert dedicated_setup(windows, ADA_DAILY_SWEEP)["strategy"] is None
        daily[-1][1] = 100 - sign * 0.9
        daily[-1][4] = 100 - sign * 0.7
        assert dedicated_setup(windows, ADA_DAILY_SWEEP)["strategy"] is None


def test_xrp_needs_a_fresh_close_back_inside_the_bands():
    end = 20000 * TIMEFRAMES["1d"]
    for sign, side in ((1, "long"), (-1, "short")):
        daily = _bars("1d", 160, end, step=0)
        windows = {"1d": daily, "4h": _bars("4h", 160, end)}
        assert dedicated_setup(windows, XRP_DAILY_BB)["strategy"] is None
        daily[-2][1:5] = [price - sign * 3 for price in daily[-2][1:5]]
        setup = dedicated_setup(windows, XRP_DAILY_BB)
        assert (setup["engine"], setup["side"], setup["closed_at"]) == ("xrp_1d_bb_reentry", side, end)
        assert setup["stop_atr"] == 1 and setup["trailing_atr"] == 2
        later = _bars("4h", 160, end + TIMEFRAMES["4h"])
        assert dedicated_setup(windows | {"4h": later}, XRP_DAILY_BB)["strategy"] is None
        daily[-1][1:5] = daily[-2][1:5]
        assert dedicated_setup(windows, XRP_DAILY_BB)["strategy"] is None
        daily[-1][1:5] = [price + sign * 6 for price in daily[-1][1:5]]
        assert dedicated_setup(windows, XRP_DAILY_BB)["strategy"] is None


def test_xrp_daily_reentry_precedes_an_opposing_four_hour_recovery():
    end = 20000 * TIMEFRAMES["1d"]
    daily = _bars("1d", 160, end, step=0, spread=2.5)
    for row in daily[-30:]:
        row[2:4] = [100.6, 99.4]
    daily[-2][1:5] = [price - 3 for price in daily[-2][1:5]]
    h4 = _bars("4h", 160, end, step=0.1)
    h4[-1][1:5] = [price - 1.3 for price in h4[-1][1:5]]
    setup = dedicated_setup({"1d": daily, "4h": h4}, XRP_DAILY_BB)
    assert setup["engines"][1]["ready"] and setup["engines"][1]["side"] == "short"
    assert [item["active"] for item in setup["engines"]] == [True, False]
    assert (setup["engine"], setup["side"], setup["timeframe"]) == ("xrp_1d_bb_reentry", "long", "1d")


def test_daily_reversals_skip_strong_trends_and_cap_order_size():
    from spot_agent.wechat_research import signal_message

    end = 20000 * TIMEFRAMES["1d"]
    h4 = _bars("4h", 160, end)
    for strategy, asset, step in ((ADA_DAILY_SWEEP, "ADA", "1"), (XRP_DAILY_BB, "XRP", "0.1")):
        for slope in (0.1, 0):
            daily = _bars("1d", 160, end, step=slope)
            if strategy == ADA_DAILY_SWEEP:
                daily[-1][3] = daily[-11][3] - 1
            else:
                daily[-2][1:5] = [price - 3 for price in daily[-2][1:5]]
                daily[-1][1:5] = daily[-10][1:5]
            setup = dedicated_setup({"1d": daily, "4h": h4}, strategy)
            assert setup["side"] == "long"
            assert setup["strategy"] == (None if slope else strategy)
        instrument = f"{asset}-USDT-SWAP"
        rules = BinanceRules(*map(Decimal, ("0.0001", step, step, "2000000", "5")))
        now = end + 60000
        quote = {"bid": 0.4999, "ask": 0.5001, "last": 0.5, "ticker_at": now}
        plan, issue = dedicated_signal_candidate(instrument, strategy, setup, quote, rules, now, binance=True)
        assert issue is None and plan["leverage"] == 15
        assert plan["risk_percent"] == 3 and plan["max_notional_multiple"] == 1
        assert plan["entry_at"] == now and plan["exit_at"] == now + 35 * TIMEFRAMES["1d"]
        assert plan["stop_loss"] < plan["entry"] < plan["take_profit"]
        assert plan["cooldown_minutes"] == 1440 and plan["breakeven_r"] == 1.5
        message = signal_message(plan | {"instrument": instrument, "execution_mode": "demo"})
        assert setup["engines"][0]["label"] in message and "钱包余额的 1 倍" in message
