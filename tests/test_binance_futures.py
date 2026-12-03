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


def test_binance_sizes_to_exchange_step_and_checks_min_notional_at_limit():
    rules = BinanceRules(D("0.1"), D("0.001"), D("0.001"), D("10"), D("100"))
    assert rules.quantity(D("61499.9"), D("128.425925850"), sizing_price=D("61500")) == D("0.002")
    assert rules.quantity(D("49999"), D("128.425925850"), sizing_price=D("50000")) is None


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


def test_sdk_sends_entry_and_protection_with_distinct_client_ids(monkeypatch):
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
    assert sdk.enter("BTCUSDT", True, D("80000.1"), D("0.09"), "tb-test-entry", 1200)["executedQty"] == "0.03"
    assert sdk.protect("BTCUSDT", True, D("79500.2"), "stop", "tb-test-sl")["algoStatus"] == "NEW"
    (_, entry_path, entry), (_, stop_path, stop) = calls
    assert (entry_path, entry["side"], entry["timeInForce"], entry["newClientOrderId"], entry["recvWindow"]) == (
        "/fapi/v1/order", "BUY", "IOC", "tb-test-entry", "1200")
    assert (stop_path, stop["side"], stop["type"], stop["closePosition"], stop["clientAlgoId"]) == (
        "/fapi/v1/algoOrder", "SELL", "STOP_MARKET", "true", "tb-test-sl")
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
                assert args[:4] == ("BTCUSDT", True, D("80000.1"), D("0.037"))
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
            return {"bid": 79999.9, "ask": 80000, "last": 80000, "mark": 80000,
                    "ask_size": 2, "bid_size": 2, "ticker_at": now}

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


def test_sdk_fills_chunks_long_holds_and_funding_paginates(monkeypatch):
    sdk = BinanceFutures(BinanceSettings("demo", "test-key", "test-secret"))
    day = 86_400_000
    start, end = 1_700_000_000_000, 1_700_000_000_000 + 15 * day
    fill_windows = []

    def fake_request(method, **kw):
        if method == "account_trade_list":
            assert kw["end_time"] - kw["start_time"] <= 6 * day
            fill_windows.append((kw["start_time"], kw["end_time"]))
            if len(fill_windows) == 1:
                return [{"id": 1, "time": start + 10, "qty": "1"}]
            if len(fill_windows) == 3:
                return [{"id": 1, "time": start + 10, "qty": "1"}, {"id": 2, "time": end - 10, "qty": "1"}]
            return []
        if method == "get_income_history":
            assert kw["limit"] == 1000
            if kw["start_time"] == start:
                return [{"tranId": i, "time": start + i, "asset": "USDT", "income": "-0.01"} for i in range(1000)]
            return [{"tranId": 999, "time": start + 999, "asset": "USDT", "income": "-0.01"},
                    {"tranId": 1000, "time": start + 1500, "asset": "USDT", "income": "-0.02"}]
        raise AssertionError(method)

    monkeypatch.setattr(sdk, "request", fake_request)
    rows = sdk.fills("BTCUSDT", start, end)
    assert len(fill_windows) == 3
    assert [r["id"] for r in rows] == [1, 2]
    fund = sdk.funding("BTCUSDT", start, end)
    assert len(fund) == 1001 and fund[-1]["tranId"] == 1000


def test_trade_protects_legacy_review_basis_trail_restart_and_stale_quote_retry(tmp_path, monkeypatch):
    import sqlite3
    from spot_agent.binance_execution import BinancePositionReview, BinanceTrade, TradeLedger

    now = 1795419280000
    monkeypatch.setattr("spot_agent.binance_execution.now_ms", lambda: now)
    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-only")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")
    rules = BinanceRules(D(".1"), D(".001"), D(".001"), D("10"), D("100"))

    # 1) Stale quote retries within entry window & recv_window compensates market.offset
    seen_windows = []
    quote_calls = 0

    class EntryExchange:
        async def call(self, action, *args):
            if action == "prepare":
                return D("100")
            if action == "enter":
                seen_windows.append(args[5])
                return {"orderId": 7, "status": "NEW", "executedQty": "0", "updateTime": now}
            if action == "order":
                return {"orderId": 7, "status": "NEW", "executedQty": "0", "updateTime": now}
            raise AssertionError(action)

    class OffsetMarket:
        offset = 2200

        def now(self):
            return now

        async def quote(self, inst):
            nonlocal quote_calls
            quote_calls += 1
            return {"bid": 79999.9, "ask": 80000.0, "last": 80000.0, "mark": 80000.0,
                    "ask_size": 2, "bid_size": 2, "ticker_at": now - 5000 if quote_calls == 1 else now}

    async def run_all():
        with sqlite3.connect(tmp_path / "entry.sqlite") as conn:
            ledger = TradeLedger(conn, "acct")
            sig = {"id": "BTC:stale-retry", "instrument": "BTC-USDT-SWAP", "trade_agent_id": "trade-r",
                   "side": "long", "entry": 80000.1, "stop_loss": 79000.0, "take_profit": 82000.0,
                   "expires_at": now + 3500, "exit_at": now + 60_000, "verified_quote": {"funding_at": now + 100_000}}
            ledger.add(sig)
            w = BinanceTrade(sig, {}, ledger, EntryExchange(), OffsetMarket(), rules, lambda _: None, "demo")
            assert await w.step() is None  # stale quote -> retry instead of entry_unfilled
            assert "entry_sent" not in w.state
            await w.step()  # fresh quote -> submits with offset-safe recv_window
            assert seen_windows == [3700]

        # 2) Legacy trade without stop_anchor does not crash when model_configured() is True;
        #    basis dislocation (last < desired) skips trail; pending_stop recovers after crash & rev>=1000 fits 36 chars
        algos = {"tb-stop": {"algoStatus": "NEW"}, "tb-target": {"algoStatus": "NEW"}}
        last_px = 2000.0

        class TrailExchange:
            async def call(self, action, *args):
                if action == "position":
                    return {"positionAmt": "0.05", "entryPrice": "2000", "markPrice": "2070", "liquidationPrice": "1800"}
                if action == "algo":
                    return algos.get(args[0])
                if action == "cancel":
                    algos[args[0]]["algoStatus"] = "CANCELED"
                    return
                if action == "protect":
                    algos[args[4]] = {"algoStatus": "NEW"}
                    return algos[args[4]]
                raise AssertionError(action)

        class TrailMarket:
            def now(self):
                return now

            async def quote(self, inst):
                return {"bid": last_px - 0.1, "ask": last_px, "last": last_px, "mark": 2070.0,
                        "ask_size": 5, "bid_size": 5, "ticker_at": now}

        async def noop_run(self):
            await asyncio.Future()

        monkeypatch.setattr(BinancePositionReview, "run", noop_run)

        with sqlite3.connect(tmp_path / "trail.sqlite") as conn:
            ledger = TradeLedger(conn, "acct")
            base_sig = {"id": "ETH:trail-1", "instrument": "ETH-USDT-SWAP", "trade_agent_id": "trade-t",
                        "side": "long", "entry": 2000.0, "stop_loss": 1960.0, "take_profit": 2200.0,
                        "atr": 20.0, "breakeven_r": 1.5, "trailing_atr": 2.2,
                        "expires_at": now + 10_000, "exit_at": now + 60_000,
                        "verified_quote": {"funding_at": now + 100_000}}
            ledger.add(base_sig)
            order = {"orderId": 1, "status": "FILLED", "executedQty": "0.05", "updateTime": now}
            w = BinanceTrade(base_sig, {"entry_sent": now, "entry": order, "protected": True,
                                        "active_stop": 1960.0, "brackets": {"stop": now, "target": now}},
                             ledger, TrailExchange(), TrailMarket(), rules, lambda _: None, "demo", model=object())
            algos[w.protections["stop"]] = {"algoStatus": "NEW"}
            algos[w.protections["target"]] = {"algoStatus": "NEW"}
            await w.step()
            # No KeyError despite missing stop_anchor & advice not spawned; basis dislocation prevented trailing
            assert w.advice is None
            assert w.state.get("stop_rev") is None

            # Old stop already TRIGGERED while pending_stop saved -> clears pending_stop without canceling or moving stop
            algos[w.protections["stop"]]["algoStatus"] = "TRIGGERED"
            w.save(pending_stop={"old_id": w.protections["stop"], "rev": 1, "price": 2010.0, "mark": 2070.0})
            await w.step()
            assert w.state["pending_stop"] is None
            assert w.state.get("stop_rev") is None

            # Crash recovery: old stop already CANCELED on Binance while pending_stop was saved
            algos[w.protections["stop"]]["algoStatus"] = "CANCELED"
            w.save(pending_stop={"old_id": w.protections["stop"], "rev": 1000, "price": 2010.0, "mark": 2070.0})
            await w.step()
            assert w.state["pending_stop"] is None
            assert w.state["stop_rev"] == 1000
            new_stop_id = w.protection_ids()["stop"]
            assert len(new_stop_id) <= 36
            assert algos[new_stop_id]["algoStatus"] == "NEW"

            # When stop_anchor IS present, BinancePositionReview starts cleanly
            w.signal = base_sig | {"event": {"setup": {"stop_anchor": 1980.0}}}
            await w.step()
            assert w.advice is not None
            await w.stop_advice()

    asyncio.run(run_all())
