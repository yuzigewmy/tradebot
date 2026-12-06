import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest

from spot_agent.binance_market import BinanceMarket, BinanceRules
from spot_agent.binance_sdk import BinanceError, BinanceFutures, BinanceSettings

D = Decimal


def test_binance_warmup_does_not_promote_the_forming_kline():
    market = BinanceMarket(None, "demo")
    clock = 180_001

    async def wire(path, **params):
        assert (path, params["symbol"], params["interval"]) == ("/fapi/v1/klines", "BTCUSDT", "1m")
        return [[ts, "100", "102", "99", "101", "10", ts + 59_999] for ts in (60_000, 120_000, 180_000)]

    market.get = wire
    bars, forming = asyncio.run(market.candles("BTC-USDT-SWAP", "1m", clock))
    assert [row[0] for row in bars] == [60_000, 120_000]
    assert forming[0] == 180_000


def test_binance_sizes_to_market_lot_and_checks_min_notional_at_mark():
    market = BinanceMarket(None, "demo")
    filters = [
        {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "100"},
        {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "10"},
        {"filterType": "MIN_NOTIONAL", "notional": "100"},
    ]

    async def wire(path):
        assert path == "/fapi/v1/exchangeInfo"
        return {"symbols": [{"symbol": symbol, "status": "TRADING", "contractType": "PERPETUAL",
                             "marginAsset": "USDT", "filters": filters} for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT")]}

    market.get = wire
    rules = asyncio.run(market.rules())["BTC-USDT-SWAP"]
    assert rules.quantity(D("61499.9"), D("128.425925850"), sizing_price=D("61500")) == D("0.002")
    assert rules.quantity(D("49999"), D("128.425925850"), sizing_price=D("50000")) is None
    assert rules.quantity(D("50000"), D("550000"), sizing_price=D("50000")) is None


def test_sdk_reads_usdt_wallet_balance_when_preparing_each_order(monkeypatch):
    sdk = BinanceFutures(BinanceSettings("demo", "test-key", "test-secret"))
    balances = iter([
        {"balance": "17.12345678", "availableBalance": "10"},
        {"balance": "40", "availableBalance": "30"},
        {"balance": "40", "availableBalance": "9.99"},
    ])

    def response(method, **params):
        if method == "futures_account_balance_v3":
            return [{"asset": "USDC", "balance": "1000"}, {"asset": "USDT", **next(balances)}]
        if method == "symbol_configuration":
            return [{"marginType": "ISOLATED", "leverage": 30, "isAutoAddMargin": False, "maxNotionalValue": "7500"}]
        assert method in {"position_information_v3", "current_all_open_orders", "current_all_algo_open_orders"}
        return []

    monkeypatch.setattr(sdk, "request", response)
    assert sdk.prepare("BTCUSDT") == D("4.280864195")
    assert sdk.prepare("ETHUSDT") == D("10")
    with pytest.raises(BinanceError, match="可用 USDT 余额不足"):
        sdk.prepare("ETHUSDT")


def test_binance_signal_does_not_filter_depth_using_the_paper_budget(tmp_path):
    from spot_agent.binance_monitor import BinanceMonitor
    from spot_agent.perpetual_btc import BTC_POLICY
    from spot_agent.perpetual_monitor import SignalJournal
    from spot_agent.wechat_research import signal_message

    instrument = "BTC-USDT-SWAP"
    closed_at = 1795419300000
    now = closed_at + 61_000
    monitor = BinanceMonitor(instrument, BinanceMarket(None, "demo"), None, SignalJournal(tmp_path / "signals.jsonl"),
                             BinanceSettings("demo"), BinanceRules(D(".1"), D(".001"), D(".001"), D("10"), D("100")))
    quote = {"ask": 61500, "bid": 61499.9, "mark": 61500, "last": 61500, "ask_size": 0.002,
             "ticker_at": now, "funding_at": now + 600_000}
    signal, issue = monitor.fixed_candidate(BTC_POLICY, {"closed_at": closed_at, "side": "long", "atr": 100}, quote, now)

    assert issue is None
    assert signal["margin_percent"] == 25
    assert "quantity" not in signal and "margin_budget" not in signal
    published = signal | {"instrument": instrument, "exchange": "Binance", "execution_mode": "demo"}
    assert "钱包余额的 25% × 30 倍" in signal_message(published)


@pytest.mark.parametrize("long, entry_side, stop_side", [(True, "BUY", "SELL"), (False, "SELL", "BUY")])
def test_sdk_sends_market_entry_and_protection_with_distinct_client_ids(monkeypatch, long, entry_side, stop_side):
    import hashlib
    import hmac
    import json
    from urllib.parse import parse_qs, urlparse

    import requests

    calls = []

    def request(self, method, url, **kw):
        parsed = urlparse(url)
        assert parsed.netloc == "demo-fapi.binance.com"
        assert kw["headers"]["X-MBX-APIKEY"] == "test-key"
        payload, signature = kw["params"].rsplit("&signature=", 1)
        assert hmac.new(b"test-secret", payload.encode(), hashlib.sha256).hexdigest() == signature
        args = {k: v[0] for k, v in parse_qs(payload).items()}
        calls.append((method, parsed.path, args))
        res = requests.Response()
        res.status_code = 200
        data = {"status": "EXPIRED", "executedQty": "0.03", "orderId": 42} if parsed.path.endswith("/order") else {"algoStatus": "NEW", "algoId": 43}
        res._content = json.dumps(data).encode()
        return res

    monkeypatch.setattr(requests.Session, "request", request)
    sdk = BinanceFutures(BinanceSettings("demo", "test-key", "test-secret"))
    assert sdk.api is not None
    assert sdk.enter("BTCUSDT", long, D("0.09"), "tb-test-entry", 1200)["executedQty"] == "0.03"
    assert sdk.protect("BTCUSDT", long, D("79500.2"), "stop", "tb-test-sl")["algoStatus"] == "NEW"
    (_, entry_path, entry), (_, stop_path, stop) = calls
    assert (entry_path, entry["side"], entry["type"], entry["quantity"]) == ("/fapi/v1/order", entry_side, "MARKET", "0.09")
    assert (entry["newClientOrderId"], entry["recvWindow"], entry["newOrderRespType"]) == ("tb-test-entry", "1200", "RESULT")
    assert "price" not in entry and "timeInForce" not in entry and "reduceOnly" not in entry
    assert (stop_path, stop["side"], stop["type"], stop["closePosition"], stop["clientAlgoId"]) == (
        "/fapi/v1/algoOrder", stop_side, "STOP_MARKET", "true", "tb-test-sl")
    assert "quantity" not in stop


def test_trade_recovers_partial_fill_then_cancels_sibling_on_settlement(tmp_path, monkeypatch):
    import sqlite3

    from spot_agent.binance_execution import BinanceTrade, TradeLedger

    now = 1795419280000
    signal = {"id": "BTC:case-1", "instrument": "BTC-USDT-SWAP", "trade_agent_id": "trade-example", "side": "long",
              "entry": 80000.1, "stop_loss": 79000, "take_profit": 82000, "expires_at": now + 10_000,
              "exit_at": now + 60_000, "verified_quote": {"funding_at": now + 100_000}}
    calls, notices = [], []
    algos = {}
    filled = {"orderId": 42, "status": "EXPIRED", "executedQty": ".03", "updateTime": now}
    position = {"positionAmt": ".03", "entryPrice": "79999.9", "liquidationPrice": "78000"}

    class Exchange:
        async def call(self, action, *args):
            calls.append(action)
            if action == "prepare":
                return D("100")
            if action == "enter":
                assert args[:3] == ("BTCUSDT", True, D("0.037"))
                raise BinanceError("network", unknown=True)
            if action == "order":
                return filled
            if action == "protect":
                self_path = args[-1]
                algos[self_path] = {"algoStatus": "NEW"}
                return algos[self_path]
            if action == "position":
                return position
            if action == "algo":
                return algos[args[0]]
            if action == "cancel":
                algos[args[0]]["algoStatus"] = "CANCELED"
                return
            if action == "fills":
                one = {"qty": ".03", "time": now, "commission": ".05", "commissionAsset": "USDT"}
                return [one | {"orderId": 42, "side": "BUY", "price": "79999.9", "realizedPnl": "0"},
                        one | {"orderId": 44, "side": "SELL", "price": "81999.9", "realizedPnl": "60"}]
            pytest.fail(f"Unexpected SDK action {action}")

    class Market:
        def now(self):
            return now

        async def quote(self, instrument):
            return {"bid": 80049.9, "ask": 80050, "last": 80050, "mark": 80050,
                    "ask_size": 0.001, "bid_size": 2, "ticker_at": now}

    monkeypatch.setattr("spot_agent.binance_execution.now_ms", lambda: now)
    rules = BinanceRules(D(".1"), D(".001"), D(".001"), D("10"), D("100"))
    file = tmp_path / "trades.sqlite"

    async def full_trade():
        nonlocal position
        with sqlite3.connect(file) as connection:
            ledger = TradeLedger(connection, "account")
            assert ledger.add(signal)
            worker = BinanceTrade(signal, {}, ledger, Exchange(), Market(), rules, notices.append, "demo")
            with pytest.raises(BinanceError, match="network"):
                await worker.step()
        with sqlite3.connect(file) as connection:
            ledger = TradeLedger(connection, "account")
            assert not ledger.add(signal)
            assert not ledger.add(signal | {"id": "BTC:case-2"})
            _, state = next(ledger.pending())
            worker = BinanceTrade(signal, state, ledger, Exchange(), Market(), rules, notices.append, "demo")
            await worker.step()
            assert calls.count("enter") == 1
            assert len(algos) == 2
            assert ledger.status(signal["id"]) == {"status": "protected", "margin_budget": 100.0}
            assert [n.kind for n in notices] == ["protected"]
            position = None
            algos[worker.protections["target"]] = {"algoStatus": "FINISHED", "actualOrderId": "44"}
            assert not await worker.step()
            assert await worker.step()
            assert algos[worker.protections["stop"]]["algoStatus"] == "CANCELED"
            outcome = ledger.outcome(signal["id"])
            assert outcome["status"] == "binance_closed" and outcome["pnl_usdt"] == 59.90
            assert [(n.kind, n.text.splitlines()[1]) for n in notices] == [("protected", "成功"), ("closed", "成功")]
            assert "止盈触发" in notices[-1].text and not list(ledger.pending())
            assert "保证金预算 100 USDT" in notices[0].text

    asyncio.run(full_trade())


def test_trade_flattens_only_open_size_when_protection_is_rejected(tmp_path):
    import sqlite3

    from spot_agent.binance_execution import BinanceTrade, TradeLedger

    now = 1795419280000
    signal = {"id": "ETH:case-1", "instrument": "ETH-USDT-SWAP", "trade_agent_id": "trade-eth", "side": "short",
              "entry": 2000.0, "stop_loss": 2040.0, "take_profit": 1940.0, "expires_at": now + 1000,
              "exit_at": now + 100_000, "verified_quote": {"funding_at": now + 200_000}}
    sent, notices = [], []

    class Exchange:
        async def call(self, action, *args):
            if action == "position":
                return {"positionAmt": "-1.25", "entryPrice": "2000", "liquidationPrice": "2060"}
            if action == "protect":
                assert args[3] == "stop"
                raise BinanceError("would trigger immediately", code=-2021)
            assert action == "close"
            sent.append(args)

    async def scenario():
        with sqlite3.connect(tmp_path / "trades.sqlite") as connection:
            ledger = TradeLedger(connection, "account")
            ledger.add(signal)
            order = {"orderId": 11, "status": "EXPIRED", "executedQty": "1.25", "updateTime": now}
            worker = BinanceTrade(signal, {"entry_sent": now, "entry": order}, ledger, Exchange(),
                                  SimpleNamespace(now=lambda: now), None, notices.append, "demo")
            await worker.step()
            assert sent[0][:3] == ("ETHUSDT", False, D("1.25"))
            assert "止损挂单被拒绝" in notices[0].body
            assert ledger.status(signal["id"])["status"] == "closing"

    asyncio.run(scenario())


def test_trade_uses_exchange_clock_for_entry_window_and_ignores_prior_fills_on_settle(tmp_path, monkeypatch):
    import sqlite3

    from spot_agent.binance_execution import BinanceTrade, TradeLedger

    exchange_now = 1795419280000
    # Local clock lags behind Binance by 2 seconds; entry window must still follow exchange time.
    monkeypatch.setattr("spot_agent.binance_execution.now_ms", lambda: exchange_now - 2000)
    signal = {"id": "BTC:clock-case", "instrument": "BTC-USDT-SWAP", "trade_agent_id": "trade-clock", "side": "long",
              "entry": 80000.1, "stop_loss": 79000, "take_profit": 82000, "expires_at": exchange_now + 600,
              "exit_at": exchange_now + 60_000, "verified_quote": {"funding_at": exchange_now + 100_000}}
    rules = BinanceRules(D(".1"), D(".001"), D(".001"), D("10"), D("100"))
    notices = []

    class Exchange:
        async def call(self, action, *args):
            if action == "prepare":
                return D("100")
            if action == "position":
                return None
            if action == "fills":
                return [
                    {"orderId": 10, "side": "SELL", "qty": ".03", "price": "79900", "time": exchange_now - 500,
                     "realizedPnl": "-10", "commission": ".05", "commissionAsset": "USDT"},
                    {"orderId": 42, "side": "BUY", "qty": ".03", "price": "80000", "time": exchange_now,
                     "realizedPnl": "0", "commission": ".05", "commissionAsset": "USDT"},
                    {"orderId": 44, "side": "SELL", "qty": ".03", "price": "81000", "time": exchange_now + 500,
                     "realizedPnl": "30", "commission": ".05", "commissionAsset": "USDT"},
                ]
            pytest.fail(f"Unexpected SDK action {action}")

    class Market:
        def now(self):
            return exchange_now

        async def quote(self, instrument):
            return {"bid": 79999.9, "ask": 80000, "last": 80000, "mark": 80000,
                    "ask_size": 2, "bid_size": 2, "ticker_at": exchange_now}

    async def scenario():
        with sqlite3.connect(tmp_path / "trades.sqlite") as connection:
            ledger = TradeLedger(connection, "account")
            ledger.add(signal)
            worker = BinanceTrade(signal, {}, ledger, Exchange(), Market(), rules, notices.append, "demo")
            assert await worker.step() is True
            assert ledger.outcome(signal["id"])["status"] == "entry_expired"

            settled_signal = signal | {"id": "BTC:settle-case", "expires_at": exchange_now + 10_000}
            ledger.add(settled_signal)
            order = {"orderId": 42, "status": "FILLED", "executedQty": ".03", "updateTime": exchange_now}
            settler = BinanceTrade(settled_signal, {"entry_sent": exchange_now, "entry": order}, ledger,
                                   Exchange(), Market(), rules, notices.append, "demo")
            assert await settler.step() is True
            outcome = ledger.outcome(settled_signal["id"])
            assert outcome["status"] == "binance_closed" and outcome["pnl_usdt"] == 29.9

    asyncio.run(scenario())


def test_sdk_fills_chunks_long_ranges_and_paginates_dense_batches(monkeypatch):
    sdk = BinanceFutures(BinanceSettings("demo", "test-key", "test-secret"))
    day = 86_400_000
    t0 = 1_795_000_000_000

    # 1. Single-call fast path within 6 days and < 1000 rows.
    calls = []

    def fast_request(method, **params):
        assert method == "account_trade_list"
        calls.append(params)
        return [{"id": 1, "time": t0 + 1000, "qty": "0.1"}]

    monkeypatch.setattr(sdk, "request", fast_request)
    assert sdk.fills("BTCUSDT", t0, t0 + 3 * day) == [{"id": 1, "time": t0 + 1000, "qty": "0.1"}]
    assert calls == [{"symbol": "BTCUSDT", "start_time": t0, "end_time": t0 + 3 * day, "limit": 1000}]

    # 2. 40-day holding window splits into <= 6-day chunks.
    calls.clear()
    trades = [
        {"id": 10, "time": t0 + 1000, "qty": "0.1"},
        {"id": 20, "time": t0 + 20 * day, "qty": "0.05"},
        {"id": 30, "time": t0 + 40 * day - 100, "qty": "0.05"},
    ]

    def chunked_request(method, **params):
        assert method == "account_trade_list"
        calls.append(params)
        assert params["end_time"] - params["start_time"] <= 6 * day
        assert params["limit"] == 1000
        return [row for row in trades if params["start_time"] <= row["time"] <= params["end_time"]]

    monkeypatch.setattr(sdk, "request", chunked_request)
    assert sdk.fills("BTCUSDT", t0, t0 + 40 * day) == trades
    assert len(calls) == 7

    # 3. Dense 1000+ trades sharing the same timestamp switch cleanly to from_id without start_time/end_time.
    calls.clear()
    dense = (
        [{"id": i, "time": t0 + 500} for i in range(1, 201)]
        + [{"id": i, "time": t0 + 1000} for i in range(201, 1451)]
        + [{"id": 1451, "time": t0 + 2000}]
        + [{"id": 1452, "time": t0 + 9999}]  # After end; must be excluded.
    )

    def dense_request(method, **params):
        assert method == "account_trade_list"
        calls.append(params)
        if "from_id" in params:
            assert "start_time" not in params and "end_time" not in params
            return [row for row in dense if row["id"] >= params["from_id"]][:params["limit"]]
        assert params["end_time"] - params["start_time"] <= 6 * day
        return [row for row in dense if params["start_time"] <= row["time"] <= params["end_time"]][:params["limit"]]

    monkeypatch.setattr(sdk, "request", dense_request)
    result = sdk.fills("BTCUSDT", t0, t0 + 3000)
    assert [row["id"] for row in result] == list(range(1, 1452))
    assert any("from_id" in call for call in calls)


def test_sdk_funding_requests_limit_1000_and_paginates(monkeypatch):
    sdk = BinanceFutures(BinanceSettings("demo", "test-key", "test-secret"))
    t0 = 1_795_000_000_000

    # 1. Single-call fast path passes limit=1000.
    calls = []

    def fast_request(method, **params):
        assert method == "get_income_history"
        calls.append(params)
        return [{"tranId": 1, "time": t0 + 1000, "income": "-0.1", "asset": "USDT"}]

    monkeypatch.setattr(sdk, "request", fast_request)
    assert len(sdk.funding("BTCUSDT", t0, t0 + 10_000)) == 1
    assert len(calls) == 1 and calls[0]["limit"] == 1000

    # 2. >1000 rows paginate forward and deduplicate boundary tranIds without losing same-ms records.
    calls.clear()
    rows = [{"tranId": i, "time": t0 + i * 1000, "income": "-0.01", "asset": "USDT"} for i in range(1, 1001)]
    rows.append({"tranId": 1001, "time": t0 + 1000 * 1000, "income": "-0.02", "asset": "USDT"})
    rows.extend({"tranId": i, "time": t0 + i * 1000, "income": "-0.01", "asset": "USDT"} for i in range(1002, 1251))

    def paged_request(method, **params):
        assert method == "get_income_history" and params["limit"] == 1000
        calls.append(params)
        return [row for row in rows if params["start_time"] <= row["time"] <= params["end_time"]][:params["limit"]]

    monkeypatch.setattr(sdk, "request", paged_request)
    got = sdk.funding("BTCUSDT", t0, t0 + 2_000_000)
    assert [row["tranId"] for row in got] == list(range(1, 1251))
    assert len(calls) == 2


def test_protect_reverts_bracket_on_rate_limit_and_retries_placement(tmp_path, monkeypatch):
    import sqlite3

    from spot_agent.binance_execution import BinanceTrade, TradeLedger

    clock = [1_795_419_280_000]
    signal = {"id": "ETH:rl-1", "instrument": "ETH-USDT-SWAP", "trade_agent_id": "trade-rl", "side": "long",
              "entry": 2000.0, "stop_loss": 1960.0, "take_profit": 2100.0, "expires_at": clock[0] + 10_000,
              "exit_at": clock[0] + 100_000, "verified_quote": {"funding_at": clock[0] + 200_000}}
    algos, closes, notices = {}, [], []
    attempts = {"stop": 0}

    class Exchange:
        async def call(self, action, *args):
            if action == "position":
                return {"positionAmt": "1.0", "entryPrice": "2000", "liquidationPrice": "1800"}
            if action == "protect":
                leg, client_id = args[3], args[4]
                if leg == "stop":
                    attempts["stop"] += 1
                    if attempts["stop"] == 1:
                        raise BinanceError("rate limited", code=429, retry_after=10)
                algos[client_id] = {"algoStatus": "NEW"}
                return algos[client_id]
            if action == "algo":
                return algos.get(args[0])
            if action == "close":
                closes.append(args)
                return
            pytest.fail(f"Unexpected SDK action {action}")

    monkeypatch.setattr("spot_agent.binance_execution.now_ms", lambda: clock[0])

    async def scenario():
        with sqlite3.connect(tmp_path / "rl.sqlite") as conn:
            ledger = TradeLedger(conn, "account")
            ledger.add(signal)
            order = {"orderId": 11, "status": "FILLED", "executedQty": "1.0", "updateTime": clock[0]}
            worker = BinanceTrade(signal, {"entry_sent": clock[0], "entry": order}, ledger, Exchange(),
                                  SimpleNamespace(now=lambda: clock[0]), None, notices.append, "demo")
            with pytest.raises(BinanceError) as exc_info:
                await worker.step()
            assert exc_info.value.retry_after == 10
            assert "stop" not in worker.state.get("brackets", {})
            assert not closes
            # Advance past the 6s grace period (simulating 10s retry_after sleep).
            clock[0] += 10_000
            await worker.step()
            assert worker.state["protected"] is True
            assert len(algos) == 2 and not closes
            assert [n.kind for n in notices] == ["protected"]

    asyncio.run(scenario())


def test_protect_rechecks_position_when_bracket_finishes_mid_step(tmp_path, monkeypatch):
    import sqlite3

    from spot_agent.binance_execution import BinanceTrade, TradeLedger

    now = 1_795_419_280_000
    signal = {"id": "BTC:race-1", "instrument": "BTC-USDT-SWAP", "trade_agent_id": "trade-race", "side": "long",
              "entry": 80000.0, "stop_loss": 79000.0, "take_profit": 82000.0, "expires_at": now + 10_000,
              "exit_at": now + 100_000, "verified_quote": {"funding_at": now + 200_000},
              "atr": 100.0, "breakeven_r": 1.0, "trailing_atr": 2.0}
    notices, closes = [], []
    positions = iter([
        {"positionAmt": "0.03", "entryPrice": "80000", "markPrice": "79000", "liquidationPrice": "75000"},
        None,  # Re-check inside protect(): SL just filled and flattened position.
        None,  # Next step(): enters settle().
    ])
    order = {"orderId": 42, "status": "FILLED", "executedQty": "0.03", "updateTime": now}
    algos = {}

    class Exchange:
        async def call(self, action, *args):
            if action == "position":
                return next(positions)
            if action == "algo":
                return algos[args[0]]
            if action == "cancel":
                algos[args[0]]["algoStatus"] = "CANCELED"
                return
            if action == "fills":
                return [
                    {"id": 1, "orderId": 42, "side": "BUY", "qty": "0.03", "price": "80000", "time": now,
                     "realizedPnl": "0", "commission": "0.1", "commissionAsset": "USDT"},
                    {"id": 2, "orderId": 44, "side": "SELL", "qty": "0.03", "price": "79000", "time": now + 1000,
                     "realizedPnl": "-30", "commission": "0.1", "commissionAsset": "USDT"},
                ]
            if action == "close":
                closes.append(args)
                return
            pytest.fail(f"Unexpected SDK action {action}")

    monkeypatch.setattr("spot_agent.binance_execution.now_ms", lambda: now)

    async def scenario():
        with sqlite3.connect(tmp_path / "race.sqlite") as conn:
            ledger = TradeLedger(conn, "account")
            ledger.add(signal)
            state = {"entry_sent": now, "entry": order, "protected": True, "active_stop": 79000.0,
                     "best_price": 80000.0, "brackets": {"stop": now - 10_000, "target": now - 10_000}}
            worker = BinanceTrade(signal, state, ledger, Exchange(),
                                  SimpleNamespace(now=lambda: now + 1000),
                                  BinanceRules(D(".1"), D(".001"), D(".001"), D("10"), D("100")),
                                  notices.append, "demo")
            algos[worker.protections["stop"]] = {"algoStatus": "FINISHED", "actualOrderId": "44"}
            algos[worker.protections["target"]] = {"algoStatus": "CANCELED"}
            assert await worker.step() is None
            assert not closes and not notices and "close_reason" not in worker.state
            assert await worker.step() is True
            assert [n.kind for n in notices] == ["closed"]
            assert "止损触发" in notices[0].body

    asyncio.run(scenario())


def test_trail_stop_checks_last_price_recovers_pending_stop_syncs_review_and_caps_client_id(tmp_path, monkeypatch):
    import sqlite3

    from spot_agent.binance_execution import BinanceTrade, TradeLedger

    now = 1_795_500_000_000
    # Deliberately omit "event" / "stop_anchor" to verify C1 + L2 resilience on BinancePositionReview.
    signal = {
        "id": "ETH:trail-1", "instrument": "ETH-USDT-SWAP", "trade_agent_id": "trade-trail",
        "side": "long", "entry": 2000.0, "stop_loss": 1960.0, "take_profit": 2180.0,
        "atr": 20.0, "breakeven_r": 1.5, "trailing_atr": 2.2,
        "expires_at": now + 10_000, "exit_at": now + 100_000,
        "verified_quote": {"funding_at": now + 200_000},
    }
    rules = BinanceRules(D("0.01"), D("0.001"), D("0.001"), D("10"), D("20"))
    position = {"positionAmt": "0.1", "entryPrice": "2000", "markPrice": "2070", "liquidationPrice": "1820"}
    quote_last = [2027.0]  # Too close to desired 2026 (min_step = 3.0) -> must defer trail!
    algos, notices, closes, protect_calls = {}, [], [], []
    protect_mode = ["ok"]

    class Exchange:
        async def call(self, action, *args):
            if action == "position":
                return position
            if action == "algo":
                return algos.get(args[0])
            if action == "cancel":
                algos[args[0]]["algoStatus"] = "CANCELED"
                return
            if action == "protect":
                protect_calls.append(args)
                mode = protect_mode[0]
                if mode == "rate_limit":
                    protect_mode[0] = "ok"
                    raise BinanceError("429", code=429, retry_after=10)
                if mode == "unknown_missing":
                    protect_mode[0] = "ok"
                    raise BinanceError("timeout", unknown=True)
                if mode == "unknown_accepted":
                    protect_mode[0] = "ok"
                    algos[args[4]] = {"algoStatus": "NEW", "trigger": args[2]}
                    raise BinanceError("timeout", unknown=True)
                algos[args[4]] = {"algoStatus": "NEW", "trigger": args[2]}
                return algos[args[4]]
            if action == "close":
                closes.append(args)
                return
            pytest.fail(f"Unexpected SDK action {action}")

    class Market:
        def now(self):
            return now

        async def quote(self, instrument):
            return {"bid": quote_last[0] - 0.1, "ask": quote_last[0], "last": quote_last[0],
                    "mark": float(position["markPrice"]), "ticker_at": now}

        async def candles(self, instrument, tf, as_of, *, limit=10):
            return [], None

    monkeypatch.setattr("spot_agent.binance_execution.now_ms", lambda: now)
    monkeypatch.setattr("spot_agent.binance_execution.model_configured", lambda: True)

    async def scenario():
        with sqlite3.connect(tmp_path / "trail.sqlite") as conn:
            ledger = TradeLedger(conn, "account")
            ledger.add(signal)
            order = {"orderId": 99, "status": "FILLED", "executedQty": "0.1", "updateTime": now}
            state = {"entry_sent": now, "entry": order, "protected": True, "active_stop": 1960.0,
                     "best_price": 2000.0, "brackets": {"stop": now, "target": now}}
            worker = BinanceTrade(signal, state, ledger, Exchange(), Market(), rules, notices.append, "demo", model=object())
            # Verify clientAlgoId length safety for high revision counts (<= 36 chars).
            assert worker.stop_id(999) == f"{worker.prefix}-stop-r999" and len(worker.stop_id(999)) == 36
            assert len(worker.stop_id(1000)) == 36 and worker.stop_id(1000).endswith("-stop-r1000")
            assert len(worker.stop_id(12345)) == 36 and worker.stop_id(12345).endswith("-stop-r12345")

            algos[worker.protections["stop"]] = {"algoStatus": "NEW"}
            algos[worker.protections["target"]] = {"algoStatus": "NEW"}

            # 1. CONTRACT_PRICE check: last=2027 is within min_step(3) of desired=2026 -> no cancel!
            await worker.step()
            assert worker.state.get("stop_rev") is None
            assert algos[worker.protections["stop"]]["algoStatus"] == "NEW"
            # C1 + L2: BinancePositionReview started without stop_anchor and tracks stop=1960.
            assert worker.advice_worker is not None and worker.advice_worker.stop == D("1960.0")
            assert worker.advice_worker.anchor == D("1960.0")

            # 2. Safe last price (2070), but protect(new_id) hits 429 retry_after=10 (H2 + H1 recovery).
            quote_last[0] = 2070.0
            protect_mode[0] = "rate_limit"
            with pytest.raises(BinanceError) as exc_info:
                await worker.step()
            assert exc_info.value.retry_after == 10
            assert worker.state.get("stop_rev") is None
            assert "pending_stop" in worker.state and not closes
            # Retry recovers pending_stop, places stop-r1, commits state, and syncs advice_worker.stop (L2)!
            await worker.step()
            assert worker.state["stop_rev"] == 1
            assert "pending_stop" not in worker.state
            assert worker.state["active_stop"] == 2026.0
            assert worker.advice_worker.stop == D("2026.0")
            assert algos[worker.protection_ids()["stop"]]["algoStatus"] == "NEW"
            assert not closes

            # 3. Trail again: protect(stop-r2) times out (unknown=True) and was NOT accepted -> restart recovers!
            position["markPrice"] = "2100"
            quote_last[0] = 2100.0
            protect_mode[0] = "unknown_missing"
            with pytest.raises(BinanceError, match="timeout"):
                await worker.step()
            assert worker.state["stop_rev"] == 1 and "pending_stop" in worker.state
            await worker.stop_advice()
            # Simulate process restart from persisted SQLite state.
            _, persisted = next(ledger.pending())
            restarted = BinanceTrade(signal, persisted, ledger, Exchange(), Market(), rules, notices.append, "demo", model=object())
            await restarted.step()
            assert restarted.state["stop_rev"] == 2
            assert restarted.state["active_stop"] == 2056.0
            assert "pending_stop" not in restarted.state
            # Restarted BinancePositionReview receives trailed active_stop=2056.0 (L2)!
            assert restarted.advice_worker is not None and restarted.advice_worker.stop == D("2056.0")

            # 4. Trail again: protect(stop-r3) times out (unknown=True) AFTER Binance accepted it -> commits without re-sending!
            position["markPrice"] = "2120"
            quote_last[0] = 2120.0
            protect_mode[0] = "unknown_accepted"
            before_calls = len(protect_calls)
            with pytest.raises(BinanceError, match="timeout"):
                await restarted.step()
            assert len(protect_calls) == before_calls + 1
            await restarted.step()
            assert len(protect_calls) == before_calls + 1  # Not re-sent!
            assert restarted.state["stop_rev"] == 3 and restarted.state["active_stop"] == 2076.0
            assert restarted.advice_worker.stop == D("2076.0")

            # 5. Pre-cancel check: if current stop already triggered before maybe_trail_stop, preserve stop_rev!
            position["markPrice"] = "2140"
            quote_last[0] = 2140.0
            algos[restarted.protection_ids()["stop"]] = {"algoStatus": "TRIGGERED", "updateTime": now}
            await restarted.maybe_trail_stop(position, D("0.1"))
            assert restarted.state["stop_rev"] == 3 and "pending_stop" not in restarted.state
            assert not closes
            await restarted.stop_advice()

    asyncio.run(scenario())


@pytest.mark.parametrize("offset, expires_delta, expected_window", [
    (2000, 2300, 3500),  # remaining=1500 + offset=2000 -> 3500
    (2000, 4500, 5000),  # remaining=3700 + offset=2000 -> capped at 5000
    (-300, 2300, 1500),  # negative offset does not shrink recvWindow
])
def test_submit_entry_compensates_recv_window_for_positive_market_offset(tmp_path, monkeypatch, offset, expires_delta, expected_window):
    import sqlite3

    from spot_agent.binance_execution import BinanceTrade, TradeLedger

    now = 1_795_419_280_000
    signal = {"id": f"BTC:offset-{offset}-{expires_delta}", "instrument": "BTC-USDT-SWAP",
              "trade_agent_id": "trade-offset", "side": "long", "entry": 80000.0,
              "stop_loss": 79000.0, "take_profit": 82000.0, "expires_at": now + expires_delta,
              "exit_at": now + 60_000, "verified_quote": {"funding_at": now + 100_000}}
    rules = BinanceRules(D(".1"), D(".001"), D(".001"), D("10"), D("100"))
    entered_windows = []

    class Exchange:
        async def call(self, action, *args):
            if action == "prepare":
                return D("100")
            if action == "enter":
                entered_windows.append(args[4])
                return {"orderId": 42, "status": "NEW", "executedQty": "0", "updateTime": now}
            if action == "order":
                return {"orderId": 42, "status": "NEW", "executedQty": "0", "updateTime": now}
            pytest.fail(f"Unexpected SDK action {action}")

    class Market:
        def __init__(self):
            self.offset = offset

        def now(self):
            return now

        async def quote(self, instrument):
            return {"bid": 79999.9, "ask": 80000.0, "last": 80000.0, "mark": 80000.0, "ticker_at": now}

    monkeypatch.setattr("spot_agent.binance_execution.now_ms", lambda: now - offset)

    async def scenario():
        with sqlite3.connect(tmp_path / "offset.sqlite") as conn:
            ledger = TradeLedger(conn, "account")
            ledger.add(signal)
            worker = BinanceTrade(signal, {}, ledger, Exchange(), Market(), rules, lambda _: None, "demo")
            await worker.step()
            assert entered_windows == [expected_window]

    asyncio.run(scenario())
