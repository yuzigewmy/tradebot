import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest

from spot_agent import api
from spot_agent.bark import push_signal
from spot_agent.binance_sdk import BinanceSettings
from spot_agent.perpetual_trade import TradeNotice


SIGNAL = {"id": "demo-1", "trade_agent_id": "trade-demo", "execution_mode": "demo", "exchange": "Binance",
          "instrument": "BTC-USDT-SWAP", "side": "short", "strategy": "btc_squeeze_don14", "entry": 45000.0,
          "take_profit": 41000.0, "stop_loss": 46000.0, "net_reward_risk": 3.7, "expires_at": 1796101200000,
          "risk_percent": 9, "leverage": 15, "model_review": "private-test-data"}


@pytest.mark.parametrize("enabled", [True, False])
def test_bark_runs_once_at_publication_even_if_entry_fails(tmp_path, monkeypatch, enabled):
    sent = []
    started, release = asyncio.Event(), asyncio.Event()

    async def wire(request):
        assert request.method == "POST" and str(request.url) == "https://api.day.app/push"
        sent.append(json.loads(request.content))
        started.set()
        await release.wait()
        return httpx.Response(200, json={"code": 200})

    @asynccontextmanager
    async def runtime(directory, settings, on_signal, on_trade):
        def publish():
            on_signal(SIGNAL)
            on_trade(TradeNotice("trade-demo", "closed", SIGNAL["instrument"], "失败", "模拟拒单"))

        yield {api.INSTRUMENTS[0]: SimpleNamespace(model_client=None, start=lambda mode: None, publish=publish)}

    monkeypatch.setenv("BARK_DEVICE_KEY", "test-key" if enabled else "")
    monkeypatch.setattr(api.BinanceSettings, "from_env", lambda: BinanceSettings("demo"))
    monkeypatch.setattr(api, "binance_monitors", runtime)
    monkeypatch.setattr(api, "ROOT", tmp_path)
    monkeypatch.setattr(api, "default_user_store_path", lambda: tmp_path / "users.json")
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(wire), **kw))

    async def scenario():
        app = FastAPI()
        async with api.lifespan(app):
            try:
                app.state.perpetual[api.INSTRUMENTS[0]].publish()
                if enabled:
                    await asyncio.wait_for(started.wait(), 1)
                pending = app.state.wechat.trade_outbox
                assert list(pending) == ["trade-demo:entry_signal", "trade-demo:closed"]
                assert not any(item["delivered"] for item in pending.values())
            finally:
                release.set()

    asyncio.run(scenario())
    assert len(sent) == int(enabled)
    if enabled:
        payload, = sent
        assert payload["device_key"] == "test-key"
        assert all(text in payload["title"] for text in ("BTC", "做空", "Demo", "开仓信号"))
        assert all(text in payload["body"] for text in ("45000", "41000", "46000", "尚未确认成交"))
        assert "private-test-data" not in str(payload)


@pytest.mark.parametrize("failure", ["timeout", "http", "rejected", "invalid"])
def test_bark_failure_logs_no_key_or_message(failure, caplog):
    def wire(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("test-key", request=request)
        if failure == "invalid":
            return httpx.Response(200, text="test-key")
        return httpx.Response(503 if failure == "http" else 200, json={"code": 400, "message": "test-key"})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            await push_signal(client, "test-key", SIGNAL)

    asyncio.run(scenario())
    assert "Bark" in caplog.text and "BTC" in caplog.text
    assert "test-key" not in caplog.text and "45000" not in caplog.text
