import asyncio
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest

from spot_agent.agent import (
    AgentError,
    arun_agent,
    astream_response,
    model_configured,
    response_text,
    responses_config,
    run_agent,
    stream_response,
    validate_answer,
)
from spot_agent.api import app


def test_api_demo_portfolio_export_and_input_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr("spot_agent.service.REPORTS", tmp_path)
    client = TestClient(app)
    response = client.post("/api/analyze", json={"source": "synthetic"})
    assert response.status_code == 200
    report = response.json()
    assert len(report["timeframes"]) == 3
    p = report["timeframes"]["1h"]["price"]
    position = {"quantity": 0, "available_quantity": 0, "cash": 10000, "exit_price": p * 0.95}
    repriced = client.post(f"/api/reports/{report['snapshot_id']}/portfolio", json=position).json()
    assert repriced["as_of"] == report["as_of"]
    assert repriced["portfolio"]["unrealized_pnl"] is None
    exported = client.get(f"/api/reports/{repriced['snapshot_id']}/markdown")
    assert exported.status_code == 200
    assert "合成演示" in exported.text
    assert client.post("/api/analyze", json={"source": "synthetic"}, headers={"Origin": "https://example.com"}).status_code == 403
    assert client.post(f"/api/reports/{report['snapshot_id']}/portfolio", json=position | {"available_quantity": 1}).status_code == 422


def test_model_missing_configuration_and_invented_references_are_visible(tmp_path, monkeypatch):
    monkeypatch.setattr("spot_agent.service.REPORTS", tmp_path)
    monkeypatch.delenv("SPOT_LLM_API_KEY", raising=False)
    client = TestClient(app)
    report = client.post("/api/analyze", json={"source": "synthetic"}).json()
    response = client.post(f"/api/reports/{report['snapshot_id']}/insight", json={})
    assert response.status_code == 409
    assert "未配置" in response.json()["error"]["message"]
    with pytest.raises(AgentError, match="不存在"):
        validate_answer(json.dumps({"answer": "观察结构。", "counter_evidence": ["动量未确认。"], "evidence_ids": ["fake"]}), ["1h:trend"])
    with pytest.raises(AgentError, match="数字"):
        validate_answer(json.dumps({"answer": "上涨80%", "counter_evidence": ["存在反证。"], "evidence_ids": ["1h:trend"]}), ["1h:trend"])


def test_agent_reads_evidence_tools_before_returning_answer(monkeypatch):
    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-only")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")
    monkeypatch.setenv("SPOT_LLM_SERVICE_TIER", "ultrafast")
    requests = []
    def model_response(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert request.url.path == "/v1/responses"
        assert payload["reasoning"] == {"effort": "high"}
        assert payload["store"] is False
        assert payload["stream"] is True
        assert payload["service_tier"] == "ultrafast"
        assert json.loads(payload["input"][0]["content"])["market"]["source"] == "synthetic"
        if len(requests) == 1:
            output = [{"id": "fc_one", "call_id": "call_one", "type": "function_call", "name": "get_evidence", "arguments": json.dumps({"ids": ["1h:trend"]})}]
        else:
            assert payload["input"][-1]["type"] == "function_call_output"
            assert payload["input"][-1]["call_id"] == "call_one"
            answer = {"answer": "趋势证据需要结构配合，等待确认。", "counter_evidence": ["均线有滞后性。"], "evidence_ids": ["1h:trend"]}
            output = [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(answer)}]}]
        event = {"type": "response.completed", "response": {"output": output, "status": "completed", "model": "test-model", "service_tier": "ultrafast"}}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=f"event: response.completed\ndata: {json.dumps(event)}\n\n")
    client = httpx.Client(transport=httpx.MockTransport(model_response))
    monkeypatch.setattr("spot_agent.agent.httpx.Client", lambda: client)
    report = {"evidence": [{"id": "1h:trend", "text": "computed"}], "snapshot_id": "snapshot", "source": "synthetic", "exchange": "synthetic", "symbol": "BTC/USDT", "as_of": 1794960000000}
    result = run_agent(report, "解释趋势")
    assert result["tool_calls"] == 1
    assert result["evidence_ids"] == ["1h:trend"]
    assert result["service_tier"] == "ultrafast"


def test_empty_reasoning_effort_defaults_to_high(monkeypatch):
    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-only")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")
    monkeypatch.setenv("SPOT_LLM_REASONING_EFFORT", "")
    _, _, payload = responses_config()
    assert payload["reasoning"] == {"effort": "high"}
    monkeypatch.setenv("SPOT_LLM_REASONING_EFFORT", "medium")
    _, _, payload = responses_config()
    assert payload["reasoning"] == {"effort": "medium"}


def test_agent_final_turn_forces_tool_choice_none(monkeypatch):
    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-only")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")
    monkeypatch.delenv("SPOT_LLM_SERVICE_TIER", raising=False)
    choices = []
    def model_response(request):
        payload = json.loads(request.content)
        choices.append(payload["tool_choice"])
        turn = len(choices) - 1
        if turn == 0:
            output = [{"id": "fc_0", "call_id": "call_0", "type": "function_call", "name": "get_evidence", "arguments": json.dumps({"ids": ["1h:trend"]})}]
        elif turn == 1:
            output = [{"id": "fc_1", "call_id": "call_1", "type": "function_call", "name": "get_market_context", "arguments": "{}"}]
        elif turn == 2:
            output = [{"id": "fc_2", "call_id": "call_2", "type": "function_call", "name": "get_portfolio", "arguments": "{}"}]
        else:
            answer = {"answer": "多周期结构需要确认，谨慎观察。", "counter_evidence": ["样本有限。"], "evidence_ids": ["1h:trend"]}
            output = [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(answer)}]}]
        event = {"type": "response.completed", "response": {"output": output, "status": "completed", "model": "test-model"}}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=f"event: response.completed\ndata: {json.dumps(event)}\n\n")
    client = httpx.Client(transport=httpx.MockTransport(model_response))
    monkeypatch.setattr("spot_agent.agent.httpx.Client", lambda: client)
    report = {
        "evidence": [{"id": "1h:trend", "text": "computed"}], "consensus": {"bias": "neutral"},
        "timeframes": {}, "portfolio": None, "snapshot_id": "snapshot", "source": "synthetic",
        "exchange": "synthetic", "symbol": "BTC/USDT", "as_of": 1794960000000,
    }
    result = run_agent(report, "解释结构")
    assert choices == [{"type": "function", "name": "get_evidence"}, "auto", "auto", "none"]
    assert result["tool_calls"] == 3


def test_stream_and_astream_enforce_wall_clock_deadline(monkeypatch):
    delta = json.dumps({"type": "response.output_text.delta", "delta": "x"})
    body = f"data: {delta}\n\ndata: {delta}\n\n"
    ticks = iter([0.0, 0.5, 1.5])
    monkeypatch.setattr("spot_agent.agent.time", SimpleNamespace(monotonic=lambda: next(ticks)))
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body))) as client:
        with pytest.raises(AgentError, match="时间上限"):
            stream_response(client, "https://model.example/v1/responses", {}, {}, timeout=1.0)

    async_ticks = iter([0.0, 0.5, 1.5])
    monkeypatch.setattr("spot_agent.agent.time", SimpleNamespace(monotonic=lambda: next(async_ticks)))
    async def run_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body))) as client:
            await astream_response(client, "https://model.example/v1/responses", {}, {}, timeout=1.0)
    with pytest.raises(TimeoutError, match="时间上限"):
        asyncio.run(run_async())


def test_stream_and_astream_flush_completed_event_without_trailing_blank_line():
    event = {"type": "response.completed", "response": {"output": [], "status": "completed", "model": "test-model"}}
    body = f"event: response.completed\ndata: {json.dumps(event)}\n"
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body))) as client:
        result = stream_response(client, "https://model.example/v1/responses", {}, {}, timeout=5.0)
    assert result == event["response"]

    async def run_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body))) as client:
            return await astream_response(client, "https://model.example/v1/responses", {}, {}, timeout=5.0)
    assert asyncio.run(run_async()) == event["response"]


def test_sse_truncated_eof_and_null_event_raise_agent_error_and_analyze_is_binance_only():
    from pydantic import ValidationError
    from spot_agent.agent import AgentError, astream_response, stream_response
    from spot_agent.contracts import AnalyzeInput

    assert AnalyzeInput().exchange == "binance"
    with pytest.raises(ValidationError):
        AnalyzeInput(exchange="okx")

    def truncated(request):
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text='data: {"type":"response.output_text')

    def null_event(request):
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text="data: null\n\n")

    def midstream_bad_json(request):
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text='data: {"type":"broken\n\n')

    def missing_response(request):
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text='data: {"type":"response.completed"}\n\n')

    def non_dict_response(request):
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text='data: {"type":"response.completed","response":"bad"}\n\n')

    with httpx.Client(transport=httpx.MockTransport(truncated)) as client:
        with pytest.raises(AgentError, match="完成前中断"):
            stream_response(client, "https://model.example/v1/responses", {}, {}, 5.0)
    for handler in (null_event, midstream_bad_json, missing_response, non_dict_response):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(AgentError):
                stream_response(client, "https://model.example/v1/responses", {}, {}, 5.0)

    async def run_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(truncated)) as client:
            with pytest.raises(AgentError, match="完成前中断"):
                await astream_response(client, "https://model.example/v1/responses", {}, {}, 5.0)
        for handler in (midstream_bad_json, missing_response, non_dict_response):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with pytest.raises(AgentError):
                    await astream_response(client, "https://model.example/v1/responses", {}, {}, 5.0)

    asyncio.run(run_async())


def test_config_whitespace_normalization_and_responses_suffix(monkeypatch):
    monkeypatch.setenv("SPOT_LLM_BASE_URL", "  https://model.example/v1/responses/  ")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "   ")
    monkeypatch.setenv("SPOT_LLM_MODEL", "  gpt-6.2-sol ")
    assert model_configured() is False

    monkeypatch.setenv("SPOT_LLM_API_KEY", "  sk-test-123  ")
    monkeypatch.setenv("SPOT_LLM_REASONING_EFFORT", "   ")
    monkeypatch.setenv("SPOT_LLM_SERVICE_TIER", "   ")
    monkeypatch.setenv("SPOT_LLM_ACTOR_AUTHORIZATION", "  actor-xyz  ")
    assert model_configured() is True
    url, headers, payload = responses_config()
    assert url == "https://model.example/v1/responses"
    assert headers == {
        "Authorization": "Bearer sk-test-123",
        "x-openai-actor-authorization": "actor-xyz",
    }
    assert payload["model"] == "gpt-6.2-sol"
    assert payload["reasoning"] == {"effort": "high"}
    assert "service_tier" not in payload


def test_response_text_filters_commentary_takes_final_message_and_rejects_refusal():
    output = [
        {"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "先看一小时均线..."}]},
        {"type": "message", "content": [{"type": "output_text", "text": "前置过渡说明"}]},
        {"type": "message", "content": [{"type": "output_text", "text": '{"answer":"定性结论"}'}]},
        {"type": "message", "content": []},
    ]
    assert response_text(output) == '{"answer":"定性结论"}'

    refusal_output = [
        {"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "思考中"}]},
        {"type": "message", "content": [{"type": "refusal", "refusal": "无法回答该请求"}]},
    ]
    with pytest.raises(AgentError, match="拒绝"):
        response_text(refusal_output)


def test_sse_heartbeats_error_details_invalid_url_timeout_and_redacted_http_log(caplog, monkeypatch):
    monkeypatch.setenv("SPOT_LLM_API_KEY", "custom-env-key-777")
    completed = {"type": "response.completed", "response": {"output": [], "status": "completed", "model": "m"}}
    heartbeat_body = f"data:\n\ndata:\ndata:   \n\ndata: {json.dumps(completed)}\n\n"
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=heartbeat_body))) as client:
        assert stream_response(client, "https://model.example/v1/responses", {}, {}, 5.0) == completed["response"]

    incomplete = {
        "type": "response.incomplete",
        "response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
    }
    failed = {
        "type": "response.failed",
        "response": {"status": "failed", "error": {"code": "rate_limit_exceeded", "message": "quota"}},
    }
    top_error = {"type": "error", "code": "context_length_exceeded", "message": "too long"}
    bad_status = {"type": "response.completed", "response": {"status": "incomplete", "output": []}}
    bad_output = {"type": "response.completed", "response": {"status": "completed", "output": None}}

    for event, pattern in [
        (incomplete, "max_output_tokens"),
        (failed, "rate_limit_exceeded"),
        (top_error, "context_length_exceeded"),
        (bad_status, "incomplete"),
        (bad_output, "缺少有效输出"),
    ]:
        text = f"data: {json.dumps(event)}\n\n"
        with httpx.Client(transport=httpx.MockTransport(lambda r, t=text: httpx.Response(200, text=t))) as client:
            with pytest.raises(AgentError, match=pattern):
                stream_response(client, "https://model.example/v1/responses", {}, {}, 5.0)

    def http_400(request):
        return httpx.Response(
            400,
            text="Invalid custom-env-key-777, sk-bare-env-secret-111, hdr-tok-222 and Bearer sk-live-secret-999",
        )

    with caplog.at_level("WARNING"):
        with httpx.Client(transport=httpx.MockTransport(http_400)) as client:
            with pytest.raises(httpx.HTTPStatusError):
                stream_response(
                    client,
                    "https://model.example/v1/responses",
                    {"Authorization": "Bearer hdr-tok-222"},
                    {},
                    5.0,
                )
            with pytest.raises(AgentError, match="地址格式无效"):
                stream_response(client, "http://bad:port/responses", {}, {}, 5.0)
    assert "model HTTP 400" in caplog.text
    assert "Bearer [REDACTED]" in caplog.text
    for leaked in ("custom-env-key-777", "sk-bare-env-secret-111", "hdr-tok-222", "sk-live-secret-999"):
        assert leaked not in caplog.text

    class HangingByteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.created"}\n\n'
            await asyncio.sleep(5)

    async def run_async_checks():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=heartbeat_body))) as client:
            assert await astream_response(client, "https://model.example/v1/responses", {}, {}, 5.0) == completed["response"]
            with pytest.raises(AgentError, match="地址格式无效"):
                await astream_response(client, "http://bad:port/responses", {}, {}, 5.0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=HangingByteStream()))) as client:
            with pytest.raises(TimeoutError, match="时间上限"):
                await astream_response(client, "https://model.example/v1/responses", {}, {}, 0.05)

    asyncio.run(run_async_checks())


def test_agent_market_context_quality_dedup_self_correction_and_usage(monkeypatch):
    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-only")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")

    with pytest.raises(AgentError, match="格式不符合"):
        validate_answer("{not-json", ["1h:trend"])
    with pytest.raises(AgentError, match="空白"):
        validate_answer(json.dumps({"answer": "   ", "counter_evidence": ["有效反证"], "evidence_ids": ["1h:trend"]}), ["1h:trend"])
    with pytest.raises(AgentError, match="空白"):
        validate_answer(json.dumps({"answer": "定性观察", "counter_evidence": ["   "], "evidence_ids": ["1h:trend"]}), ["1h:trend"])

    seen_payloads = []

    def model_response(request):
        payload = json.loads(request.content)
        seen_payloads.append(payload)
        assert all(tool.get("strict") is True for tool in payload["tools"])
        evidence_tool = next(t for t in payload["tools"] if t["name"] == "get_evidence")
        assert evidence_tool["parameters"]["properties"]["ids"]["maxItems"] == 2
        turn = len(seen_payloads) - 1
        if turn == 0:
            output = [{"id": "fc_0", "call_id": "c_0", "type": "function_call", "name": "get_evidence",
                       "arguments": json.dumps({"ids": ["1h:trend", "1h:trend"]})}]
            usage = {"input_tokens": 100, "output_tokens": 40, "total_tokens": 140, "output_tokens_details": {"reasoning_tokens": 25}}
        elif turn == 1:
            ev_out = json.loads(payload["input"][-1]["output"])
            assert len(ev_out) == 1 and ev_out[0]["id"] == "1h:trend"
            output = [{"id": "fc_1", "call_id": "c_1", "type": "function_call", "name": "get_market_context", "arguments": "{}"}]
            usage = {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150, "output_tokens_details": {"reasoning_tokens": 15}}
        elif turn == 2:
            ctx_out = json.loads(payload["input"][-1]["output"])
            assert ctx_out["has_portfolio"] is False
            assert ctx_out["timeframes"]["1h"]["quality"]["gap_count"] == 1
            assert ctx_out["timeframes"]["1h"]["cautions"] == ["历史存在缺口"]
            bad_answer = {"answer": "短线站上EMA20后观察。", "counter_evidence": ["历史存在缺口。"], "evidence_ids": ["1h:trend"]}
            output = [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(bad_answer)}]}]
            usage = {"input_tokens": 150, "output_tokens": 60, "total_tokens": 210, "output_tokens_details": {"reasoning_tokens": 35}}
        else:
            assert payload["tool_choice"] == "none"
            assert "1h:trend" in payload["input"][-1]["content"]
            good_answer = {
                "answer": "一小时短均线走平且历史存在缺口，暂以观察为主。",
                "counter_evidence": ["样本连续性受缺口限制。"],
                "evidence_ids": ["1h:trend", "1h:trend"],
            }
            output = [
                {"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "修正数字表述"}]},
                {"type": "message", "content": [{"type": "output_text", "text": json.dumps(good_answer)}]},
            ]
            usage = {"input_tokens": 180, "output_tokens": 50, "total_tokens": 230, "output_tokens_details": {"reasoning_tokens": 20}}
        event = {"type": "response.completed", "response": {"output": output, "status": "completed", "model": "test-model", "usage": usage}}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=f"data: {json.dumps(event)}\n\n")

    report = {
        "evidence": [{"id": "1h:trend", "text": "computed"}, {"id": "1h:structure", "text": "struct"}],
        "consensus": {"state": "数据条件不足"},
        "timeframes": {
            "1h": {
                "last_closed_at": 1794960000000,
                "ready": False,
                "quality": {"gap_count": 1, "stale": False},
                "cautions": ["历史存在缺口"],
            }
        },
        "portfolio": None,
        "snapshot_id": "snap-corr",
        "source": "import",
        "exchange": "csv",
        "symbol": "BTC/USDT",
        "as_of": 1794960000000,
    }
    RealClient = httpx.Client
    monkeypatch.setattr("spot_agent.agent.httpx.Client", lambda: RealClient(transport=httpx.MockTransport(model_response)))
    result = run_agent(report, "解释数据不足原因")
    assert len(seen_payloads) == 4
    assert result["tool_calls"] == 2
    assert result["evidence_ids"] == ["1h:trend"]
    assert result["usage"] == {"input_tokens": 550, "output_tokens": 180, "total_tokens": 730, "reasoning_tokens": 95}

    # Verify persistent violation fails after at most 1 retry, and extra tool argument keys are rejected
    retry_turns = 0

    def always_digits(request):
        nonlocal retry_turns
        retry_turns += 1
        if retry_turns == 1:
            output = [{"id": "fc_0", "call_id": "c_0", "type": "function_call", "name": "get_evidence",
                       "arguments": json.dumps({"ids": ["1h:trend"]})}]
        else:
            bad = {"answer": "上涨10%", "counter_evidence": ["反证"], "evidence_ids": ["1h:trend"]}
            output = [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(bad)}]}]
        event = {"type": "response.completed", "response": {"output": output, "status": "completed", "model": "test-model"}}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")

    monkeypatch.setattr("spot_agent.agent.httpx.Client", lambda: RealClient(transport=httpx.MockTransport(always_digits)))
    with pytest.raises(AgentError, match="数字"):
        run_agent(report, "解释趋势")
    assert retry_turns == 3

    def extra_arg_tool(request):
        output = [{"id": "fc_0", "call_id": "c_0", "type": "function_call", "name": "get_evidence",
                   "arguments": json.dumps({"ids": ["1h:trend"], "extra": True})}]
        event = {"type": "response.completed", "response": {"output": output, "status": "completed", "model": "test-model"}}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")

    monkeypatch.setattr("spot_agent.agent.httpx.Client", lambda: RealClient(transport=httpx.MockTransport(extra_arg_tool)))
    with pytest.raises(AgentError, match="契约"):
        run_agent(report, "解释趋势")


def test_async_insight_endpoint_lifespan_cleanup_timeout_and_concurrency_cap(tmp_path, monkeypatch):
    monkeypatch.setattr("spot_agent.service.REPORTS", tmp_path)
    monkeypatch.setenv("SPOT_BINANCE_MODE", "off")
    monkeypatch.delenv("WEB_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_AUTH_PASSWORD", raising=False)
    monkeypatch.setenv("SPOT_LLM_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("SPOT_LLM_API_KEY", "test-only")
    monkeypatch.setenv("SPOT_LLM_MODEL", "test-model")

    with TestClient(app) as live_client:
        assert app.state.insight_client is not None and not app.state.insight_client.is_closed
        report = live_client.post("/api/analyze", json={"source": "synthetic"}).json()
    assert app.state.insight_client is None
    assert app.state.insight_inflight == 0
    snapshot_id = report["snapshot_id"]

    # After lifespan exits, a plain TestClient(app) without lifespan must not hit a stale closed AsyncClient
    calls = 0

    def wire(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            output = [{"id": "fc_0", "call_id": "c_0", "type": "function_call", "name": "get_evidence",
                       "arguments": json.dumps({"ids": ["1h:trend"]})}]
        else:
            good = {"answer": "合成演示行情仅供参考，等待结构确认。", "counter_evidence": ["均线存在滞后。"], "evidence_ids": ["1h:trend"]}
            output = [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(good)}]}]
        event = {"type": "response.completed", "response": {"output": output, "status": "completed", "model": "test-model"}}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")

    RealAsyncClient = httpx.AsyncClient
    monkeypatch.setattr("spot_agent.agent.httpx.AsyncClient", lambda: RealAsyncClient(transport=httpx.MockTransport(wire)))
    offline_client = TestClient(app)
    ok_resp = offline_client.post(f"/api/reports/{snapshot_id}/insight", json={"question": "解释结构"})
    assert ok_resp.status_code == 200
    assert ok_resp.json()["evidence_ids"] == ["1h:trend"]

    # Async stream timeout translates cleanly to 409 AGENT JSON instead of unhandled 500
    async def timeout_stream(*args, **kwargs):
        raise TimeoutError("模型响应超过时间上限")

    monkeypatch.setattr("spot_agent.agent.astream_response", timeout_stream)
    timeout_resp = offline_client.post(f"/api/reports/{snapshot_id}/insight", json={"question": "超时测试"})
    assert timeout_resp.status_code == 409
    assert timeout_resp.json()["error"]["code"] == "AGENT"
    assert "时间上限" in timeout_resp.json()["error"]["message"]
    assert app.state.insight_inflight == 0

    # Concurrency cap rejects the 3rd simultaneous request with 409 and recovers cleanly after completion
    async def verify_concurrency():
        gate = asyncio.Event()
        entered = 0
        two_entered = asyncio.Event()

        async def slow_arun(rep, q, client=None):
            nonlocal entered
            entered += 1
            if entered == 2:
                two_entered.set()
            await gate.wait()
            return {"answer": "完成", "counter_evidence": ["反证"], "evidence_ids": ["1h:trend"],
                    "model": "m", "service_tier": None, "tool_calls": 1, "snapshot_id": rep["snapshot_id"], "usage": None}

        monkeypatch.setattr("spot_agent.api.arun_agent", slow_arun)
        transport = httpx.ASGITransport(app=app)
        async with RealAsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as ac:
            t1 = asyncio.create_task(ac.post(f"/api/reports/{snapshot_id}/insight", json={}))
            t2 = asyncio.create_task(ac.post(f"/api/reports/{snapshot_id}/insight", json={}))
            await asyncio.wait_for(two_entered.wait(), 2.0)
            busy_resp = await ac.post(f"/api/reports/{snapshot_id}/insight", json={})
            assert busy_resp.status_code == 409
            assert "请求较多" in busy_resp.json()["error"]["message"]
            gate.set()
            r1, r2 = await asyncio.gather(t1, t2)
            assert r1.status_code == 200 and r2.status_code == 200
            assert app.state.insight_inflight == 0
            after_resp = await ac.post(f"/api/reports/{snapshot_id}/insight", json={})
            assert after_resp.status_code == 200

    asyncio.run(verify_concurrency())
