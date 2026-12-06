from decimal import Decimal

from spot_agent.perpetual_market import InstrumentRules
from spot_agent.perpetual_paper import PaperAccount, d


def test_fixed_margin_never_increases_size_and_charges_notional_funding_for_both_sides():
    rules = InstrumentRules(*map(d, ("0.01", "1", "1", "1", "500", "0.004", "100")))
    account = PaperAccount({"BTC": rules, "ETH": rules}, cash=d(1000), leverage=d(30), fixed_margin=d(250), funding_charge=d("0.002"))
    quote = {"bid": 100, "ask": 100, "bid_size": 1000, "ask_size": 1000, "mark": 100}
    base = {"strategy": "channel", "closed_at": 0, "stop_loss": 98, "take_profit": 104}
    assert account.enter("BTC", base | {"side": "long"}, quote, 1) == "entered"
    assert account.enter("ETH", base | {"side": "short", "stop_loss": 102, "take_profit": 96}, quote, 1) == "entered"
    for inst in ("BTC", "ETH"):
        assert account.positions[inst].margin == Decimal("250")
        account.fund(inst, -0.0001, 100, 2)
        assert account.positions[inst].funding == Decimal("-15.000")
    assert account.equity() == Decimal("962.5000")


def test_fixed_margin_skips_if_price_size_or_cash_cannot_support_the_order():
    rules = InstrumentRules(*map(d, ("0.01", "1", "1", "1", "500", "0.004", "100")))
    candidate = {"side": "long", "strategy": "channel", "closed_at": 0, "stop_loss": 98, "take_profit": 104}
    quote = {"ask": 100, "ask_size": 74, "mark": 100}
    account = PaperAccount({"BTC": rules}, cash=d(1000), leverage=d(30), fixed_margin=d(250))
    assert account.enter("BTC", candidate, quote, 1) == "insufficient_depth"
    account.cash = d(253)
    assert account.enter("BTC", candidate, quote | {"ask_size": 75}, 1) == "insufficient_cash"
    assert not account.positions


def test_paper_account_enforces_optional_max_notional_multiple():
    rules = InstrumentRules(*map(d, ("0.01", "1", "1", "1", "10000", "0.004", "50")))
    quote = {"bid": 100, "ask": 100, "bid_size": 10000, "ask_size": 10000, "mark": 100}
    # 0.5% risk_per_unit with 9% risk wants 180 contracts (18x notional); 15x leverage allows ~149; max_notional 10x caps at 100
    candidate = {"side": "long", "strategy": "macro", "closed_at": 0, "stop_loss": 99.5, "take_profit": 104, "risk_per_unit": 0.5}
    capped = PaperAccount({"BTC": rules}, cash=d(1000), leverage=d(15), risk=d("0.09"), max_notional_multiple=d(10))
    assert capped.enter("BTC", candidate, quote, 1) == "entered"
    assert capped.positions["BTC"].contracts == Decimal("100")

    uncapped = PaperAccount({"BTC": rules}, cash=d(1000), leverage=d(15), risk=d("0.09"))
    assert uncapped.enter("BTC", candidate, quote, 1) == "entered"
    assert uncapped.positions["BTC"].contracts > Decimal("100")


def test_settle_second_fallback_preserves_opening_stop_or_target_over_time_limit():
    import asyncio
    from spot_agent.perpetual_paper import settle_second

    rules = InstrumentRules(*map(d, ("0.01", "1", "1", "1", "1000", "0.004", "50")))

    async def no_ticks(_inst, _ts):
        return []

    async def run_case(side, stop, target, bar, expected_reason):
        account = PaperAccount({"SWAP": rules}, cash=d(1000), leverage=d(10), risk=d("0.05"))
        cand = {"side": side, "strategy": "s", "closed_at": 0, "stop_loss": stop, "take_profit": target,
                "risk_per_unit": 2, "exit_at": 2000}
        quote = {"bid": 100, "ask": 100, "bid_size": 100, "ask_size": 100, "mark": 100}
        assert account.enter("SWAP", cand, quote, 1000) == "entered"
        await settle_second(account, "SWAP", bar, [2000, 100, 100, 100, 100], 3000, no_ticks)
        trade, = account.trades
        assert trade["exit_reason"] == expected_reason
        assert trade["exit_evidence"] == "trade_1s_unmatched"
        assert trade["exit_reference"] == d(bar[1])

    async def scenario():
        # Long opening gaps to/beyond stop or target at exit_at -> must NOT be overwritten by time_limit
        await run_case("long", 98, 104, [2000, 97, 101, 97, 100, 1], "stop_loss")
        await run_case("long", 98, 104, [2000, 105, 106, 102, 104, 1], "take_profit")
        # Short opening gaps to/beyond stop or target at exit_at -> must NOT be overwritten by time_limit
        await run_case("short", 102, 96, [2000, 103, 104, 100, 101, 1], "stop_loss")
        await run_case("short", 102, 96, [2000, 95, 97, 94, 96, 1], "take_profit")
        # Opening strictly inside (stop, target) at exit_at -> time_limit at opening even if bar later touches stop/target
        await run_case("long", 98, 104, [2000, 101, 105, 97, 102, 1], "time_limit")
        await run_case("short", 102, 96, [2000, 99, 103, 95, 98, 1], "time_limit")

    asyncio.run(scenario())


def test_v1_v2_expiry_aligns_with_whole_second_entry_boundary():
    from spot_agent.contracts import TIMEFRAMES
    from spot_agent.perpetual_strategy import candidate_issue, priced_candidate

    t = 1794960000000
    expires_at = t + TIMEFRAMES["1m"]
    setup = {"side": "long", "strategy": "pullback", "close": 100.0, "atr": 1.0, "stop_anchor": 99.0}

    def quote_at(ts):
        return {"bid": 99.99, "ask": 100.01, "mark": 100.0, "last": 100.0,
                "funding_rate": 0.0, "funding_at": t + 3600_000, "ticker_at": ts, "mark_at": ts}

    for profile in ("v1", "v2"):
        # Exact whole second before expiry (59_000ms) -> entry_second is 59_000 < 60_000 -> accepted
        plan, reason = priced_candidate(setup, quote_at(expires_at - 1000), Decimal("0.01"), t, expires_at - 1000, profile=profile)
        assert reason is None and plan is not None
        assert candidate_issue(plan, setup, quote_at(expires_at - 1000), expires_at - 1000, profile=profile) is None

        # Sub-second in final second (59_001ms / 59_500ms) -> rounds to expires_at -> rejected
        for late_now in (expires_at - 999, expires_at - 500):
            late_plan, late_reason = priced_candidate(setup, quote_at(late_now), Decimal("0.01"), t, late_now, profile=profile)
            assert late_plan is None and late_reason == "开仓窗口已过期"
            assert candidate_issue(plan, setup, quote_at(late_now), late_now, profile=profile) == "模型复核结束时，开仓窗口已过期"
