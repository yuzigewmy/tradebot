import pytest

from spot_agent.contracts import PortfolioInput
from spot_agent.portfolio import assess_portfolio


def inputs(**changes):
    values = dict(quantity=1, available_quantity=1, cash=900, exit_price=90, risk_percent=2, max_weight_percent=50, fee_percent=0.1, slippage_percent=0.1)
    return PortfolioInput(**(values | changes))


def test_existing_risk_is_deducted_and_costs_are_included():
    result = assess_portfolio(inputs(), 100, True)
    assert 0 < result["additional_quantity"] < 1
    assert result["existing_risk"] + result["additional_quantity"] * result["risk_per_new_coin"] <= result["risk_budget"] + 1e-8
    assert result["unrealized_pnl"] is None


def test_addition_satisfies_post_fee_weight_and_cash():
    result = assess_portfolio(inputs(quantity=0, available_quantity=0, cash=1000, risk_percent=10, max_weight_percent=5), 100, True)
    x = result["additional_quantity"]
    assert x * result["buy_cost_per_coin"] <= 1000
    post_equity = 1000 - x * (result["buy_cost_per_coin"] - 100)
    assert x * 100 / post_equity <= 0.05 + 1e-10


def test_trim_reaches_weight_after_sale_costs():
    result = assess_portfolio(inputs(quantity=10, available_quantity=10, cash=0, max_weight_percent=50, fee_percent=2, slippage_percent=5), 100, True)
    sold = result["trim_to_weight_quantity"]
    equity_after = 1000 - sold * (100 - 100 * 0.98 * 0.95)
    assert (10 - sold) * 100 / equity_after <= 0.5 + 1e-10


@pytest.mark.parametrize("changes,eligible", [({"exit_price": 110}, True), ({}, False), ({"available_quantity": 0.5}, True), ({"risk_percent": 0.1}, True)])
def test_invalid_exit_unready_locked_or_exhausted_risk_blocks_additions(changes, eligible):
    result = assess_portfolio(inputs(**changes), 100, eligible)
    assert result["additional_quantity"] == 0
    assert result["reasons"]
    assert result["max_sell_quantity"] <= 1


def test_zero_equity_emits_only_zero_cash_reason():
    result = assess_portfolio(inputs(quantity=0, available_quantity=0, cash=0), 100, True)
    assert result["equity"] == 0
    assert result["additional_quantity"] == 0
    assert result["reasons"] == ["可用现金为0。"]
    exhausted = assess_portfolio(inputs(risk_percent=0.1), 100, True)
    assert "已有持仓已占满本次资金的风险预算。" in exhausted["reasons"]
    capped = assess_portfolio(inputs(quantity=5, available_quantity=5, cash=500, max_weight_percent=50), 100, True)
    assert "已达到单币权重上限。" in capped["reasons"]


def test_exit_above_price_clamps_risk_per_new_coin_to_zero():
    result = assess_portfolio(inputs(exit_price=110), 100, True)
    assert result["risk_per_new_coin"] == 0
    assert result["additional_quantity"] == 0
    assert "退出参考价须低于当前价格，才能估计新增多头风险。" in result["reasons"]
