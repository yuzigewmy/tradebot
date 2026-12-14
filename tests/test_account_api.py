import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from spot_agent import account_api
from spot_agent.account_api import AccountReader, BEIJING, analyze_income, income_window, router, snapshot
from spot_agent.binance_monitor import STRATEGIES, BinanceMonitor
from spot_agent.binance_sdk import BinanceSettings
from spot_agent.perpetual_btc import BTC_STRATEGY


def test_wallet_budget_and_hedged_exposure_use_different_account_fields():
    asset = {"asset": "USDT", "walletBalance": "100", "marginBalance": "102", "availableBalance": "20",
             "unrealizedProfit": "2", "positionInitialMargin": "12", "openOrderInitialMargin": "3", "maintMargin": "1"}
    position = {"marginAsset": "USDT", "entryPrice": "100", "markPrice": "100", "liquidationPrice": "80",
                "unRealizedProfit": "0", "positionInitialMargin": "3"}
    rows = [position | {"symbol": "BTCUSDT", "positionAmt": "1", "notional": "100"},
            position | {"symbol": "ETHUSDT", "positionAmt": "-.6", "notional": "-60", "liquidationPrice": "110"}]
    data = snapshot({"assets": [asset]}, rows)
    assert data["order_plan"]["margin"] == 25
    assert data["order_plan"]["notional"] == 750
    assert not data["order_plan"]["available_covers_margin"]
    assert data["risk"]["gross_notional"] == 160
    assert data["risk"]["net_notional"] == 40
    assert data["risk"]["shock_up"] == Decimal("0.4")
    assert data["positions"][1]["liquidation_distance_pct"] == 10


def test_income_keeps_transfers_separate_and_uses_beijing_dates():
    stamp = int(datetime(2026, 11, 25, 0, 30, tzinfo=BEIJING).timestamp() * 1000)
    sample = {"time": stamp, "asset": "USDT"}
    data = analyze_income([sample | {"incomeType": "TRANSFER", "income": "22"},
                           sample | {"incomeType": "COMMISSION", "income": "-0.15"},
                           sample | {"incomeType": "REALIZED_PNL", "income": "2"},
                           sample | {"incomeType": "COMMISSION", "income": "-1", "asset": "BNB"}], income_window(stamp))
    assert data["daily"][0]["date"] == "2026-11-19"
    assert data["daily"][-1]["date"] == "2026-11-25"
    assert data["totals"]["transfer"] == 22
    assert data["totals"]["realized"] + data["totals"]["commission"] == Decimal("1.85")
    with_bal = analyze_income([sample | {"incomeType": "TRANSFER", "income": "22"},
                               sample | {"incomeType": "COMMISSION", "income": "-0.15"},
                               sample | {"incomeType": "REALIZED_PNL", "income": "2"}],
                              income_window(stamp), wallet_balance=Decimal("50"))
    curve = with_bal["balance_curve"]
    assert curve[0]["label"] == "期初" and curve[0]["balance"] == Decimal("26.15")
    assert curve[-1]["date"] == "2026-11-25" and curve[-1]["balance"] == Decimal("50")
    assert curve[-1]["cum_trade"] == Decimal("1.85")


def test_account_data_requires_local_same_origin_and_cannot_be_cached():
    class Reader:
        async def read(self, section):
            assert section == "snapshot"
            return {"wallet": Decimal("1.00000001")}

    app = FastAPI()
    app.include_router(router)
    app.state.account_reader = Reader()
    app.state.perpetual = {instrument: BinanceMonitor(instrument, SimpleNamespace(client=None), None, None,
                                                      BinanceSettings("demo"), None) for instrument in STRATEGIES}
    local = TestClient(app, client=("127.0.0.1", 50000))
    remote = TestClient(app, client=("192.168.1.10", 50000))
    headers = {"Sec-Fetch-Site": "same-origin"}
    assert local.get("/api/account").status_code == 403
    assert local.get("/api/account/income", headers=headers | {"X-Forwarded-For": "192.168.1.10"}).status_code == 403
    assert remote.get("/api/account", headers=headers).status_code == 403
    response = local.get("/api/account", headers=headers)
    assert response.json() == {"wallet": "1.00000001", "strategy_sizing": {
        "BTC-USDT-SWAP": {"risk_percent": 9, "margin_percent": None, "leverage": 15},
        "ETH-USDT-SWAP": {"risk_percent": 9, "margin_percent": None, "leverage": 15},
        "SOL-USDT-SWAP": {"risk_percent": 9, "margin_percent": None, "leverage": 10},
        "DOGE-USDT-SWAP": {"risk_percent": 4.5, "margin_percent": None, "leverage": 5},
        "ADA-USDT-SWAP": {"risk_percent": 2.25, "margin_percent": None, "leverage": 5},
        "XRP-USDT-SWAP": {"risk_percent": 2.25, "margin_percent": None, "leverage": 5},
    }}
    assert response.headers["cache-control"] == "no-store"

    app.state.perpetual["BTC-USDT-SWAP"].selected_strategy = BTC_STRATEGY
    response = local.get("/api/account", headers=headers)
    assert response.json()["strategy_sizing"]["BTC-USDT-SWAP"] == {
        "risk_percent": None, "margin_percent": 25, "leverage": 30,
    }


def test_account_reader_attaches_cached_fx_and_handles_fx_failure(monkeypatch):
    reader = AccountReader(settings=None)
    monkeypatch.setattr(reader, "fetch", lambda section: {"mode": "live", "as_of": 1, "wallet": {"wallet": Decimal("10")}})
    calls = 0

    def fake_fx():
        nonlocal calls
        calls += 1
        return {"usd_cny": Decimal("6.664"), "as_of": 2, "source": "ExchangeRate-API"}

    monkeypatch.setattr(account_api, "fetch_usd_cny", fake_fx)
    first = asyncio.run(reader.read("snapshot"))
    second = asyncio.run(reader.read("snapshot"))
    assert first["fx"]["usd_cny"] == Decimal("6.664")
    assert second["fx"]["usd_cny"] == Decimal("6.664")
    assert calls == 1

    reader_fail = AccountReader(settings=None)
    monkeypatch.setattr(reader_fail, "fetch", lambda section: {"mode": "live", "as_of": 1})
    monkeypatch.setattr(account_api, "fetch_usd_cny", lambda: (_ for _ in ()).throw(httpx.ConnectError("offline")))
    failed = asyncio.run(reader_fail.read("snapshot"))
    assert failed["fx"] is None

    # F-9: Malformed FX responses (null rates, Infinity, boolean) never raise 500 or cache non-finite rates
    for bad_body in ({"rates": None}, {"rates": {"CNY": None}}, {"rates": {"CNY": "Infinity"}}, {"rates": {"CNY": True}}):
        monkeypatch.setattr(account_api.httpx, "get", lambda url, timeout=4.0, b=bad_body: httpx.Response(200, json=b, request=httpx.Request("GET", url)))
        monkeypatch.setattr(account_api, "fetch_usd_cny", account_api.fetch_usd_cny)
        r = AccountReader(settings=None)
        monkeypatch.setattr(r, "fetch", lambda section: {"mode": "live", "as_of": 1})
        assert asyncio.run(r.read("snapshot"))["fx"] is None
