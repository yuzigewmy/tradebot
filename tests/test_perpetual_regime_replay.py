import pytest

from spot_agent.perpetual_market import InstrumentRules, MarketError
from spot_agent.perpetual_paper import PaperAccount, d
from spot_agent.perpetual_regime_replay import Exit, exit_from_book


def test_short_cover_uses_ask_available_after_trigger_and_checks_full_size():
    rules = InstrumentRules(*map(d, ("0.01", "1", "1", "1", "500", "0.004", "100")))
    account = PaperAccount({"ETH": rules}, cash=d(1000), leverage=d(30), fixed_margin=d(250))
    quote = {"bid": 100, "bid_size": 100, "mark": 100}
    signal = {"side": "short", "strategy": "compression", "closed_at": 0, "stop_loss": 102, "take_profit": 96}
    assert account.enter("ETH", signal, quote, 1) == "entered"
    position = account.positions["ETH"]
    trigger = Exit("ETH", 1000, "take_profit", 96.0, "ordered_trades")
    books = {("ETH", 1000): [95.99, 96.00, 100, 100, 1000], ("ETH", 2000): [96.05, 96.06, 100, 100, 1999]}
    exit_order = exit_from_book(trigger, position, books, 1000)
    assert (exit_order.trigger_at, exit_order.at, exit_order.price) == (1000, 2000, 96.06)
    books["ETH", 2000][3] = 74
    with pytest.raises(MarketError, match="无法覆盖出场数量"):
        exit_from_book(trigger, position, books, 1000)
    books["ETH", 2000].extend(([], [(96.06, 74), (96.21, 3)]))
    exit_order = exit_from_book(trigger, position, books, 1000)
    assert exit_order.price == pytest.approx((74 * 96.06 + 96.21) / 75)


def _mini_market(start, minutes, trades_rows, marks_rows=None, funding_rates=None):
    import numpy as np
    from spot_agent.perpetual_history import MINUTE
    from spot_agent.perpetual_regime_replay import Market

    market = object.__new__(Market)
    market.start = start
    market.end = start + minutes * MINUTE
    market.rules = {"BTC-USDT-SWAP": InstrumentRules(*map(d, ("0.01", "1", "1", "1", "500", "0.004", "100")))}
    market.trade = {"BTC-USDT-SWAP": np.array(trades_rows, dtype=float)}
    market.mark = {"BTC-USDT-SWAP": np.array(marks_rows if marks_rows is not None else [r[:5] for r in trades_rows], dtype=float)}
    market.funding = {"BTC-USDT-SWAP": funding_rates or {}}
    market.features = {}
    return market


def test_replay_does_not_allow_lookahead_reentry_on_intrabar_1m_exit():
    import asyncio

    from spot_agent.perpetual_history import MINUTE
    from spot_agent.perpetual_regime import Brackets, Signal
    from spot_agent.perpetual_regime_replay import replay

    start = MINUTE
    trades = [
        [0,          100, 100, 100, 100, 10],
        [MINUTE,     100, 100.2, 99.8, 100, 10],
        [2 * MINUTE, 100, 100.2, 99.8, 100, 10],
        [3 * MINUTE, 100, 105.0, 99.9, 104, 10],
        [4 * MINUTE, 104, 104.2, 103.8, 104, 10],
    ]
    market = _mini_market(start, 4, trades)
    bracket = Brackets(stop_atr=1.0, target_r=2.0, hold=60)
    signals = [
        Signal(MINUTE, "BTC-USDT-SWAP", "channel", 1, 1.0, 1.0, bracket),      # enters at 2m (step 2), exits intrabar at 3m (trade_1m)
        Signal(2 * MINUTE, "BTC-USDT-SWAP", "channel", 1, 1.0, 1.0, bracket),  # tries to enter at 3m (step 3) -> MUST be rejected
        Signal(3 * MINUTE, "BTC-USDT-SWAP", "channel", 1, 1.0, 1.0, bracket),  # enters at 4m (step 4) -> allowed
    ]
    result, closed_trades, _ = asyncio.run(replay(market, signals, funding_charge=d(0), maximum_positions=1))
    assert result["skipped"].get("instrument_position_open") == 1
    assert len(closed_trades) == 1 and closed_trades[0]["exit_evidence"] == "trade_1m"
    assert result["open_positions"] == 1

    # Contrast: true minute-open exit (trade_1m_open via hold=1) DOES close before entries at 3m.
    short_hold = Brackets(stop_atr=1.0, target_r=10.0, hold=1)
    open_exit_signals = [
        Signal(MINUTE, "BTC-USDT-SWAP", "channel", 1, 1.0, 1.0, short_hold),     # enters at 2m, expires at 3m (trade_1m_open)
        Signal(2 * MINUTE, "BTC-USDT-SWAP", "channel", 1, 1.0, 1.0, short_hold), # enters at 3m
    ]
    res2, trades2, _ = asyncio.run(replay(market, open_exit_signals, funding_charge=d(0), maximum_positions=1))
    assert res2["skipped"].get("instrument_position_open", 0) == 0
    assert trades2[0]["exit_evidence"] == "trade_1m_open"
    assert len(trades2) == 2


def test_market_init_handles_unaligned_start_for_8h_funding(tmp_path):
    import json

    from spot_agent.perpetual_history import MINUTE
    from spot_agent.perpetual_regime_replay import Market

    step_8h = 8 * 60 * MINUTE
    start = step_8h + 60 * MINUTE  # 09:00 UTC, unaligned to 8h boundary
    end = 2 * step_8h + 2 * MINUTE
    rules_file = tmp_path / "rules.json"
    rules_file.write_text(json.dumps({
        "BTC-USDT-SWAP": {
            "tick": "0.01", "contract_value": "1", "lot": "1", "min_size": "1",
            "max_tier_size": "500", "maintenance_rate": "0.004", "max_leverage": "100",
        }
    }), encoding="utf-8")
    bars = [[ts, 100.0, 101.0, 99.0, 100.0, 10.0] for ts in range(start - MINUTE, end, MINUTE)]
    (tmp_path / "BTC-USDT-SWAP-trades.json").write_text(json.dumps(bars), encoding="utf-8")
    (tmp_path / "BTC-USDT-SWAP-marks.json").write_text(json.dumps([r[:5] for r in bars]), encoding="utf-8")
    funding = [[step_8h, 0.0001], [2 * step_8h, 0.0002]]
    (tmp_path / "BTC-USDT-SWAP-funding.json").write_text(json.dumps(funding), encoding="utf-8")

    market = Market(tmp_path, rules_file, start, end, instruments=("BTC-USDT-SWAP",))
    assert market.funding["BTC-USDT-SWAP"] == {2 * step_8h: 0.0002}


def test_replay_closes_delayed_l2_exit_crossing_end():
    import asyncio

    from spot_agent.perpetual_history import MINUTE
    from spot_agent.perpetual_regime import Brackets, Signal
    from spot_agent.perpetual_regime_replay import Exit, replay

    start = MINUTE
    end = 4 * MINUTE
    trades = [
        [0,          100, 100, 100, 100, 10],
        [MINUTE,     100, 100.2, 99.8, 100, 10],
        [2 * MINUTE, 100, 100.2, 99.8, 100, 10],
        [3 * MINUTE, 100, 105.0, 99.9, 104, 10],
    ]
    market = _mini_market(start, 3, trades)
    bracket = Brackets(stop_atr=1.0, target_r=2.0, hold=60)
    signals = [Signal(MINUTE, "BTC-USDT-SWAP", "channel", 1, 1.0, 1.0, bracket)]

    class StubTape:
        verify_all = True

        async def verify_entry(self, inst, at, opening):
            return at

        async def refine(self, inst, position, at, entered=None):
            return Exit(inst, end - 500, "take_profit", 102.0, "ordered_trades")

    # exit_delay_ms pushes execution past `end` (even by >1 minute) while trigger_at < end.
    delay = MINUTE + 1500
    executed = (end - 500) + delay
    exit_books = {("BTC-USDT-SWAP", executed): [102.1, 102.2, 1000, 1000, executed]}
    result, closed_trades, equity = asyncio.run(
        replay(market, signals, tape=StubTape(), funding_charge=d(0), exit_books=exit_books, exit_delay_ms=delay)
    )
    assert result["open_positions"] == 0
    assert len(closed_trades) == 1
    assert closed_trades[0]["trigger_at"] == end - 500
    assert closed_trades[0]["closed_at"] == executed
    assert closed_trades[0]["exit_evidence"] == "ordered_trigger_l2_exit"
    assert equity[-1] == pytest.approx(result["ending_equity"])


def test_research_cli_wires_start_and_end_into_validate_market(tmp_path, monkeypatch):
    import sys

    import spot_agent.perpetual_regime_research as research

    captured = {}

    def fake_market(folder, rules, start, end, **kw):
        captured["args"] = (folder, rules, start, end)
        return object()

    async def fake_validate(market, *args):
        captured["validated"] = True

    monkeypatch.setattr(research, "Market", fake_market)
    monkeypatch.setattr(research, "validate", fake_validate)
    monkeypatch.setattr(sys, "argv", [
        "prog", "validate", "--out", str(tmp_path / "out"), "--start", "2026-09-01", "--end", "2026-10-01",
    ])
    research.main()
    assert captured["validated"] is True
    assert captured["args"][2:] == (research.date("2026-09-01"), research.date("2026-10-01"))
