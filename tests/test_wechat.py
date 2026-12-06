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
                assert all(x in text for x in ("做多", "100000.1", "100101.3", "99981.1", "有效至"))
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
    assert sent[0].splitlines()[:2] == ["trade-example", "信号已发布"]
    assert all(term in sent[0] for term in ("币安 实盘", "做多", "100000.1", "99000.0", "104000.0"))
    assert sent[1] == "trade-example\n失败\n限价未成交。"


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

    monitor = SimpleNamespace(exchange="OKX", get_quote=broken_quote)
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
