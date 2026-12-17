import asyncio
from collections import deque
import json
from types import SimpleNamespace

import httpx
import pytest

from spot_agent.perpetual_market import now_ms
from spot_agent.wechat_bridge import BindingStore, WechatBridge
from spot_agent.wechat_ilink import BASE_URL, ILink, ILinkError
from spot_agent.wechat_research import WechatResearch, signal_message


def test_owner_qr_reply_and_live_signal_use_same_bound_context(tmp_path):
    sent, questions = [], []

    def message(seq, owner, context, group=None):
        return {"seq": seq, "from_user_id": owner, "context_token": context, "group_id": group,
                "message_type": 1, "item_list": [{"type": 1, "text_item": {"text": "分析 BTC 永续"}}]}

    async def reply(text, conversation):
        questions.append(text)
        return "已收盘行情回复"

    async def scenario():
        store = BindingStore(tmp_path / "private" / "binding.json")
        ready, push = asyncio.Event(), asyncio.Event()
        first_poll = True

        async def wire(request):
            nonlocal first_poll
            path = request.url.path
            if path.endswith("/get_bot_qrcode"):
                assert request.method == "POST" and request.url.params["bot_type"] == "3"
                return httpx.Response(200, json={"qrcode": "ticket", "qrcode_img_content": f"{BASE_URL}/qr"})
            if path.endswith("/get_qrcode_status"):
                assert request.url.params["qrcode"] == "ticket"
                return httpx.Response(200, json={"status": "confirmed", "ilink_user_id": "owner", "ilink_bot_id": "bot",
                                                 "bot_token": "wx-secret", "baseurl": BASE_URL})
            assert request.headers["Authorization"] == "Bearer wx-secret"
            body = json.loads(request.content)
            if path.endswith("/getupdates"):
                if first_poll:
                    first_poll = False
                    owner = message(3, "owner", "owner-context")
                    return httpx.Response(200, json={"get_updates_buf": "cursor", "msgs": [
                        message(1, "stranger", "other"), message(2, "owner", "group", "group-id"), owner, owner]})
                assert body["get_updates_buf"] == "cursor"
                ready.set()
                await asyncio.Future()
            assert path.endswith("/sendmessage")
            sent.append(body["msg"])
            if body["msg"]["client_id"].startswith("spot-signal-"):
                push.set()
            return httpx.Response(200, json={"ret": 0})

        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as session:
            bridge = WechatBridge(ILink(session), store, reply, signal_message, lambda signal: signal["expires_at"] > now_ms())
            try:
                assert (await bridge.begin())["qr_available"] and bridge.qr.startswith(b"\x89PNG")
                await asyncio.wait_for(ready.wait(), 4)
                assert questions == ["分析 BTC 永续"] and len(sent) == 1
                assert bridge.view()["has_context"] and "wx-secret" not in str(bridge.view())
                assert store.load().context == "owner-context"
                signal = {"id": "btc-new", "instrument": "BTC-USDT-SWAP", "side": "long", "strategy": "pullback",
                          "entry": 100000.1, "stop_loss": 99981.1, "take_profit": 100101.3, "net_reward_risk": 2,
                          "expires_at": now_ms() + 20_000}
                bridge.publish(signal | {"id": "btc-expired", "expires_at": now_ms() - 1})
                bridge.publish(signal)
                await asyncio.wait_for(push.wait(), 4)
                assert len(sent) == 2
                alert = sent[-1]
                assert alert["to_user_id"] == "owner" and alert["context_token"] == "owner-context"
                text = alert["item_list"][0]["text_item"]["text"]
                assert all(x in text for x in ("做多", "100,000.1", "100,101.3", "99,981.1", "有效至"))
            finally:
                await bridge.unlink()
            assert store.load() is None

    asyncio.run(scenario())


def test_binance_signal_reaches_owner_after_trade_finishes_and_service_restarts(tmp_path):
    from spot_agent.perpetual_trade import TradeNotice
    from spot_agent.wechat_bridge import Binding

    signal = {"id": "btc-signal", "instrument": "BTC-USDT-SWAP", "side": "long", "strategy": "btc_trend_reclaim",
              "entry": 100000.1, "stop_loss": 99000.0, "take_profit": 104000.0, "net_reward_risk": 4,
              "expires_at": now_ms() - 1000, "execution_mode": "live", "exchange": "Binance",
              "trade_agent_id": "trade-example", "margin_percent": 25, "leverage": 30}
    sent = []

    async def scenario():
        store = BindingStore(tmp_path / "private" / "binding.json")
        store.save(Binding(base=BASE_URL, owner="owner", token="mock-key", context="owner-context"))
        finished = asyncio.Event()

        async def wire(request):
            if request.url.path.endswith("/getupdates"):
                await asyncio.Future()
            message = json.loads(request.content)["msg"]
            assert message["to_user_id"] == "owner"
            sent.append(message["item_list"][0]["text_item"]["text"])
            if len(sent) == 2:
                finished.set()
            return httpx.Response(200, json={"ret": 0})

        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as session:
            bridge = WechatBridge(ILink(session), store, None, signal_message, lambda _: False)
            bridge.publish(signal)
            bridge.publish_trade(TradeNotice("trade-example", "closed", signal["instrument"], "失败", "限价未成交。"))
            restored = WechatBridge(ILink(session), store, None, signal_message, lambda _: False)
            restored.start()
            try:
                await asyncio.wait_for(finished.wait(), 2)
            finally:
                await restored.close()

    asyncio.run(scenario())
    assert sent[0].splitlines()[:6] == [
        "🟢 BTC 做多｜币安 实盘开仓信号", "",
        "开仓参考　100,000.1 USDT", "止损价位　99,000.0 USDT", "止盈价位　104,000.0 USDT", "",
    ]
    assert sent[0].count("trade-example") == 1 and sent[0].endswith("trade-example")
    assert "尚未确认成交" in sent[0] and "入场有效至" in sent[0]
    assert sent[1] == "trade-example\n失败\n限价未成交。"


def test_binance_signal_is_persisted_before_executor_rejects_entry(tmp_path, monkeypatch):
    from spot_agent import binance_monitor
    from spot_agent.binance_sdk import BinanceSettings
    from spot_agent.perpetual_trade import TradeNotice

    bridge = WechatBridge(None, BindingStore(tmp_path / "wechat" / "binding.json"), None, signal_message, None)

    async def ready(*args, **kwargs):
        return dict.fromkeys(binance_monitor.STRATEGIES)

    async def account(self, operation):
        assert operation == "account"
        return "demo"

    def reject(executor, signal):
        key = signal["trade_agent_id"]
        assert not json.loads(bridge.trade_path.read_text())[key + ":entry_signal"]["delivered"]
        executor.notify(TradeNotice(key, "closed", signal["instrument"], "失败", "开仓被拒绝"))

    monkeypatch.setattr(binance_monitor.BinanceMarket, "sync_clock", ready)
    monkeypatch.setattr(binance_monitor.BinanceMarket, "rules", ready)
    monkeypatch.setattr(binance_monitor.BinanceFutures, "call", account)
    monkeypatch.setattr(binance_monitor.BinanceExecutor, "enqueue", reject)

    async def scenario():
        async with binance_monitor.binance_monitors(tmp_path, BinanceSettings("demo"), bridge.publish,
                                                    bridge.publish_trade) as monitors:
            monitors["BTC-USDT-SWAP"].journal.append({
                "id": "demo", "instrument": "BTC-USDT-SWAP", "side": "long", "strategy": "btc_trend_reclaim",
                "entry": 100, "stop_loss": 95, "take_profit": 120, "net_reward_risk": 4,
                "published_at": 1000, "expires_at": 121000, "execution_mode": "demo", "exchange": "Binance",
                "margin_percent": 25, "leverage": 30,
            })
        assert [v["notice"]["kind"] for v in bridge.trade_outbox.values()] == ["entry_signal", "closed"]

    asyncio.run(scenario())


def test_wechat_keeps_rejected_signal_ahead_of_failure_without_blocking_other_trades(tmp_path):
    from spot_agent.perpetual_trade import TradeNotice
    from spot_agent.wechat_bridge import Binding, MAX_TRADE_ILINK_RETRIES

    async def scenario():
        store = BindingStore(tmp_path / "wechat" / "binding.json")
        store.save(Binding(base=BASE_URL, owner="owner", token="mock", context="ctx"))
        sent = []
        rejected = True

        async def send(*args):
            if rejected and "开仓信号" in args[-1]:
                raise ILinkError("微信接口返回 -2", code=-2)
            sent.append(args[-1].splitlines()[-1])

        stub = SimpleNamespace(send_text=send)
        bridge = WechatBridge(stub, store, None, None, None)
        for agent, kind, body in (("t1", "entry_signal", "开仓信号"), ("t1", "closed", "开仓失败"), ("t2", "closed", "其他交易")):
            bridge.publish_trade(TradeNotice(agent, kind, "BTC-USDT-SWAP", "测试", body))
        bridge.trade_failures["t1:entry_signal"] = MAX_TRADE_ILINK_RETRIES - 1
        bridge.trade_task = asyncio.create_task(bridge.deliver_trades(bridge.binding))
        await asyncio.sleep(0)
        await bridge.close()
        assert sent == ["其他交易"]
        rejected = False
        restored = WechatBridge(stub, store, None, None, None)
        restored.trade_task = asyncio.create_task(restored.deliver_trades(restored.binding))
        await asyncio.sleep(0)
        await restored.close()
        assert sent == ["其他交易", "开仓信号", "开仓失败"]

    asyncio.run(scenario())


def test_wechat_prepare_failed_keeps_result_and_retries_without_owner_message(tmp_path, monkeypatch):
    from spot_agent.perpetual_trade import TradeNotice
    from spot_agent.wechat_bridge import Binding, MAX_TRADE_ILINK_RETRIES

    async def scenario():
        store = BindingStore(tmp_path / "wechat" / "binding.json")
        store.save(Binding(base=BASE_URL, owner="owner", token="mock", context="ctx"))
        attempts = []
        now = 100_000
        monkeypatch.setattr("spot_agent.wechat_bridge.now_ms", lambda: now)

        def wire(request):
            msg = json.loads(request.content)["msg"]
            attempts.append((msg["client_id"], msg["context_token"]))
            if len(attempts) <= MAX_TRADE_ILINK_RETRIES:
                return httpx.Response(200, json={"ret": -2, "errmsg": "prepare failed"})
            return httpx.Response(200, json={"ret": 0})

        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as session:
            bridge = WechatBridge(ILink(session), store, None, None, None)
            notice = TradeNotice("t1", "closed", "BTC-USDT-SWAP", "失败", "模拟拒单")
            bridge.publish_trade(notice)

            async def attempt():
                bridge.trade_task = asyncio.create_task(bridge.deliver_trades(bridge.binding))
                await asyncio.sleep(0)
                await bridge.close()

            for count, delay in enumerate([5, 15, 60, 300, 300], 1):
                await attempt()
                assert not json.loads(bridge.trade_path.read_text())[notice.key]["delivered"]
                assert bridge.view()["push_rejected"] and not bridge.binding.expired
                now += delay * 1000 - 1
                await attempt()
                assert len(attempts) == count
                now += 1
            await attempt()
            assert len(attempts) == MAX_TRADE_ILINK_RETRIES + 1 and len(set(attempts)) == 1
            assert bridge.trade_outbox[notice.key]["delivered"] and not bridge.view()["push_rejected"]

    asyncio.run(scenario())


def test_wechat_context_refresh_wakes_rejected_signal_before_result_after_restart(tmp_path):
    from spot_agent.perpetual_trade import TradeNotice
    from spot_agent.wechat_bridge import Binding
    from spot_agent.wechat_ilink import Message

    async def scenario():
        store = BindingStore(tmp_path / "wechat" / "binding.json")
        store.save(Binding(base=BASE_URL, owner="owner", token="mock", context="old"))
        sent = []
        finished = asyncio.Event()

        async def answer(text, conversation):
            return "收到"

        def wire(request):
            msg = json.loads(request.content)["msg"]
            if msg["context_token"] == "old":
                return httpx.Response(200, json={"errcode": -2})
            if msg["client_id"].startswith("spot-trade-"):
                sent.append(msg["item_list"][0]["text_item"]["text"].splitlines()[-1])
                if len(sent) == 2:
                    finished.set()
            return httpx.Response(200, json={"ret": 0})

        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as session:
            bridge = WechatBridge(ILink(session), store, answer, None, None)
            for kind, text in [("entry_signal", "开仓信号"), ("closed", "模拟拒单")]:
                bridge.publish_trade(TradeNotice("t1", kind, "BTC-USDT-SWAP", "模拟", text))
            bridge.trade_task = asyncio.create_task(bridge.deliver_trades(bridge.binding))
            await asyncio.sleep(0)
            await bridge.close()
            restored = WechatBridge(ILink(session), store, answer, None, None)
            assert restored.view()["push_rejected"] and not sent
            restored.trade_task = asyncio.create_task(restored.deliver_trades(restored.binding))
            await asyncio.sleep(0)
            await restored.reply(restored.binding, Message(seq=1, from_user_id="owner", context_token="new"))
            try:
                await asyncio.wait_for(finished.wait(), 1)
            finally:
                await restored.close()
            assert sent == ["开仓信号", "模拟拒单"]
            assert not restored.view()["push_rejected"]

    asyncio.run(scenario())


def test_wechat_rejects_untrusted_host_and_detects_expired_token():
    calls = []

    async def scenario():
        def wire(request):
            calls.append(request.url.host)
            return httpx.Response(200, json={"ret": -1, "errcode": -14})

        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as session:
            ilink = ILink(session)
            with pytest.raises(ILinkError):
                await ilink.updates("https://weixin.qq.com.example.org", "credential", "", 10)
            with pytest.raises(ILinkError) as error:
                await ilink.updates(BASE_URL, "credential", "", 10)
            assert error.value.expired
            assert calls == ["ilinkai.weixin.qq.com"]

    asyncio.run(scenario())


def test_chat_answers_freely_and_uses_read_only_tool_for_followup(monkeypatch):
    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-only")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")
    conversation = deque(maxlen=8)

    def stream(output):
        event = {"type": "response.completed", "response": {"status": "completed", "output": output}}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              text=f"event: response.completed\ndata: {json.dumps(event)}\n\n")

    def wire(request):
        data = json.loads(request.content)
        if data.get("stream") is not True:
            return httpx.Response(400, json={"error": {"code": "stream_required"}})
        inputs = data["input"]
        assert data["tool_choice"] == "auto" and data["store"] is False
        if len(inputs) == 1:
            assert inputs[0] == {"role": "user", "content": "介绍一下你自己"}
            text = "BOSS，我可以帮你处理日常问题和加密研究。"
        elif inputs[-1].get("type") == "function_call_output":
            assert json.loads(inputs[-1]["output"])["BTC-USDT-SWAP"]["running"] is True
            assert inputs[-1]["call_id"] == "read_status"
            text = "BOSS，BTC 永续监控正在运行。"
        else:
            assert inputs[1] == {"role": "assistant", "content": conversation[0][1]}
            return stream([{"type": "function_call", "name": "monitor_status", "call_id": "read_status", "arguments": "{}"}])
        return stream([{"type": "message", "content": [{"type": "output_text", "text": text}]}])

    async def scenario():
        monitor = SimpleNamespace(running=True, mode="observe", selected_strategy="all", status="online", market_note="行情在线", evaluation=None)
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as model:
            assistant = WechatResearch({"BTC-USDT-SWAP": monitor}, model)
            assert "日常问题" in await assistant.answer("介绍一下你自己", conversation)
            assert "正在运行" in await assistant.answer("刚说的那个监控开着吗？", conversation)

    asyncio.run(scenario())


def test_wechat_monitor_status_reports_live_auto_trading_and_s10_details():
    monitor = SimpleNamespace(
        exchange="Binance", settings=SimpleNamespace(mode="live"),
        running=True, mode="signals", selected_strategy="dual_trend_engine",
        status="online", market_note="策略已计算最新收盘 K 线", evaluation={"closed_at": 1795744800000},
    )
    assistant = WechatResearch({"BTC-USDT-SWAP": monitor}, None)
    result = asyncio.run(assistant.execute({"name": "monitor_status", "arguments": "{}"}))
    btc = result["BTC-USDT-SWAP"]
    assert btc["exchange"] == "Binance"
    assert btc["execution_mode"] == "live"
    assert btc["auto_trading"] is True
    assert btc["strategy_name"] == "S10 双引擎顺势"
    assert "S4" in btc["strategy_detail"] and "S3" in btc["strategy_detail"]
    assert "25%" in btc["sizing"] and "30 倍" in btc["sizing"]


def test_chat_does_not_publish_or_remember_partial_reply(monkeypatch):
    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-only")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")
    conversation = deque(maxlen=8)

    def wire(request):
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              text='data: {"type":"response.output_text.delta","delta":"半条回复"}\n\n')

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as model:
            assistant = WechatResearch({}, model)
            assert "本次模型对话未完成" in await assistant.answer("测试断流", conversation)
            assert not conversation

    asyncio.run(scenario())


def test_publish_notice_delivers_without_attribute_error_and_supervises_crashed_poll(tmp_path, caplog):
    from spot_agent.wechat_bridge import Binding

    sent = []

    async def scenario():
        store = BindingStore(tmp_path / "private" / "binding.json")
        store.save(Binding(base=BASE_URL, owner="owner", token="mock-key", context="owner-context"))
        delivered = asyncio.Event()

        async def wire(request):
            if request.url.path.endswith("/getupdates"):
                await asyncio.Future()
            message = json.loads(request.content)["msg"]
            sent.append(message["item_list"][0]["text_item"]["text"])
            delivered.set()
            return httpx.Response(200, json={"ret": 0})

        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as session:
            bridge = WechatBridge(ILink(session), store, None, signal_message, lambda _: False)
            bridge.publish_notice("reg:alice:1", "注册审核申请", "请审批 alice_01")
            bridge.start()
            try:
                await asyncio.wait_for(delivered.wait(), 2)
                await asyncio.sleep(0.05)
                assert not bridge.trade_task.done()
                assert list(bridge.conversation)[-1] == (
                    "[系统通知：注册审核申请]",
                    "system\n注册审核申请\n请审批 alice_01",
                )
            finally:
                await bridge.close()

        # Verify task supervision logs unexpected poll crash and reports offline instead of online
        async def crash_wire(request):
            if request.url.path.endswith("/getupdates"):
                raise RuntimeError("unexpected poll failure")
            return httpx.Response(200, json={"ret": 0})

        async with httpx.AsyncClient(transport=httpx.MockTransport(crash_wire)) as session:
            bridge = WechatBridge(ILink(session), store, None, signal_message, lambda _: False)
            bridge.transport = "online"
            bridge.start()
            bridge.transport = "online"
            try:
                await asyncio.sleep(0.05)
                assert bridge.poll_task.done()
                assert bridge.view()["connection"] == "offline"
            finally:
                await bridge.close()

    with caplog.at_level("ERROR"):
        asyncio.run(scenario())
    assert sent == ["system\n注册审核申请\n请审批 alice_01"]
    assert any("异常退出" in record.message for record in caplog.records)


def test_reply_caches_answer_across_send_text_retry_without_replaying_answer(tmp_path):
    from spot_agent.wechat_bridge import Binding
    from spot_agent.wechat_ilink import Message

    answer_calls = 0
    send_attempts = []

    async def fake_answer(text, conversation):
        nonlocal answer_calls
        answer_calls += 1
        reply_text = f"BOSS，已处理第 {answer_calls} 次：{text}"
        conversation.append((text, reply_text))
        return reply_text

    async def scenario():
        store = BindingStore(tmp_path / "private" / "binding.json")
        state = Binding(base=BASE_URL, owner="owner", token="mock-key")
        store.save(state)

        async def wire(request):
            assert request.url.path.endswith("/sendmessage")
            msg = json.loads(request.content)["msg"]
            send_attempts.append((msg["client_id"], msg["item_list"][0]["text_item"]["text"]))
            if len(send_attempts) == 1:
                raise httpx.ConnectError("transient network failure", request=request)
            return httpx.Response(200, json={"ret": 0})

        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as session:
            bridge = WechatBridge(ILink(session), store, fake_answer, signal_message, lambda _: False)
            incoming = Message.model_validate({
                "seq": 42,
                "from_user_id": "owner",
                "context_token": "ctx-42",
                "message_type": 1,
                "item_list": [{"type": 1, "text_item": {"text": "通过 alice_01"}}],
            })
            with pytest.raises(httpx.ConnectError):
                await bridge.reply(state, incoming)
            assert answer_calls == 1
            assert incoming.delivery_id in bridge.pending_replies
            assert incoming.delivery_id not in state.seen

            # Retrying the same message resends the cached text without re-running answer()
            await bridge.reply(state, incoming)
            assert answer_calls == 1
            assert len(bridge.conversation) == 1
            assert incoming.delivery_id in state.seen
            assert not bridge.pending_replies
            assert send_attempts[0] == send_attempts[1]

    asyncio.run(scenario())


def test_wechat_research_handles_value_key_index_errors_without_crashing(monkeypatch):
    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-only")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")

    async def broken_quote():
        raise ValueError("corrupted quote payload")

    monitor = SimpleNamespace(exchange="Binance", get_quote=broken_quote)
    assistant = WechatResearch({"BTC-USDT-SWAP": monitor}, None)

    tool_result = asyncio.run(
        assistant.execute({"name": "perpetual_quote", "arguments": json.dumps({"asset": "BTC"})})
    )
    assert tool_result == {"error": "本次未取得该工具的数据"}

    # Missing expected keys in completed model payload should not bubble KeyError out of answer()
    def malformed_wire(request):
        event = {"type": "response.completed", "response": {"status": "completed"}}
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=f"event: response.completed\ndata: {json.dumps(event)}\n\n",
        )

    async def scenario():
        conversation = deque(maxlen=8)
        async with httpx.AsyncClient(transport=httpx.MockTransport(malformed_wire)) as model:
            research = WechatResearch({}, model)
            reply = await research.answer("你好", conversation)
            assert "本次模型对话未完成" in reply
            assert not conversation

    asyncio.run(scenario())


def test_wechat_does_not_cache_error_reply_falls_back_on_reg_and_reports_offline_on_push_crash(tmp_path, monkeypatch):
    from spot_agent.perpetual_trade import TradeNotice
    from spot_agent.wechat_bridge import Binding, MAX_TRADE_ILINK_RETRIES
    from spot_agent.wechat_research import CHAT_ERROR_REPLY

    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-key")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")

    # R-8: compose_registration_notice falls back cleanly on output: null (TypeError) or missing output (KeyError)
    def null_output_wire(request):
        event = {"type": "response.completed", "response": {"status": "completed", "output": None}}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              text=f"data: {json.dumps(event)}\n\n")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(null_output_wire)) as model:
            research = WechatResearch({}, model)
            notice = await research.compose_registration_notice({"username": "alice_01", "display_name": "Alice", "note": "hi", "created_at_beijing": "2026-12-06 19:00:00"})
            assert "alice_01" in notice and "BOSS" in notice

        # R-6: Transient CHAT_ERROR_REPLY is NOT cached in pending_replies so recovery runs real answer()
        store = BindingStore(tmp_path / "wechat" / "binding.json")
        store.save(Binding(base=BASE_URL, owner="owner@im.wechat", token="tok", context="ctx"))
        answer_calls = 0
        send_calls = 0

        async def flaky_answer(text, conv):
            nonlocal answer_calls
            answer_calls += 1
            return CHAT_ERROR_REPLY if answer_calls == 1 else "BOSS，审批已完成。"

        async def wire(request):
            nonlocal send_calls
            if request.url.path.endswith("/sendmessage"):
                send_calls += 1
                if send_calls == 1:
                    return httpx.Response(503)
                return httpx.Response(200, json={"ret": 0})
            await asyncio.Future()

        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as session:
            bridge = WechatBridge(ILink(session), store, flaky_answer, lambda s: "", lambda s: True)
            msg = SimpleNamespace(delivery_id="m-err-1", from_user_id="owner@im.wechat", group_id="",
                                  message_type=1, context_token="ctx", text="通过 alice_01")
            with pytest.raises(Exception):
                await bridge.reply(bridge.binding, msg)
            assert "m-err-1" not in bridge.pending_replies
            await bridge.reply(bridge.binding, msg)
            assert answer_calls == 2 and "m-err-1" in bridge.binding.seen

            # R-8: view() reports offline when trade_task crashes or after stop_connection()
            bridge.transport = "online"
            async def boom():
                raise RuntimeError("push crashed")
            bridge.trade_task = asyncio.create_task(boom())
            bridge.trade_task.add_done_callback(lambda t: bridge._on_task_done("deliver_trades", t))
            await asyncio.sleep(0.02)
            assert bridge.view()["connection"] == "offline"
            bridge.transport = "online"
            bridge.trade_task = None
            await bridge.stop_connection()
            assert bridge.view()["connection"] == "offline"

        # Poison ILinkError notice cannot permanently starve subsequent trade notices
        sent_bodies = []
        poison_hits = [0]

        async def poison_wire(request):
            if request.url.path.endswith("/sendmessage"):
                body = json.loads(request.content)["msg"]["item_list"][0]["text_item"]["text"]
                if "poison" in body:
                    poison_hits[0] += 1
                    return httpx.Response(200, json={"ret": -99, "errmsg": "bad payload"})
                sent_bodies.append(body)
                return httpx.Response(200, json={"ret": 0})
            await asyncio.Future()

        store2 = BindingStore(tmp_path / "wechat2" / "binding.json")
        store2.save(Binding(base=BASE_URL, owner="owner@im.wechat", token="tok", context="ctx"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(poison_wire)) as session:
            b2 = WechatBridge(ILink(session), store2, flaky_answer, lambda s: "", lambda s: True)
            b2.publish_trade(TradeNotice("t1", "bad", "BTC-USDT-SWAP", "失败", "poison msg"))
            b2.publish_trade(TradeNotice("t2", "closed", "ETH-USDT-SWAP", "成功", "good trade alert"))
            b2.trade_failures["t1:bad"] = MAX_TRADE_ILINK_RETRIES - 1
            b2.start()
            try:
                for _ in range(40):
                    if sent_bodies:
                        break
                    await asyncio.sleep(0.05)
                assert any("good trade alert" in item for item in sent_bodies)
                # F-8: Poison notice is quarantined as delivered+failed so it stops hammering iLink
                assert b2.trade_outbox["t1:bad"]["delivered"] is True
                assert b2.trade_outbox["t1:bad"]["failed"] is True
                assert b2.delivery["status"] == "sent"
            finally:
                await b2.close()

        # F-10: httpx.InvalidURL falls back cleanly in compose_registration_notice & answer
        monkeypatch.setenv("SPOT_LLM_BASE_URL", "http://[bad-url")
        async with httpx.AsyncClient() as real_client:
            r_bad = WechatResearch({}, real_client)
            reg_msg = await r_bad.compose_registration_notice({"username": "bob", "display_name": "Bob", "note": "", "created_at_beijing": "2026-12-06 19:00:00"})
            assert "bob" in reg_msg
            chat_msg = await r_bad.answer("你好", deque(maxlen=8))
            assert chat_msg == CHAT_ERROR_REPLY

    asyncio.run(scenario())
