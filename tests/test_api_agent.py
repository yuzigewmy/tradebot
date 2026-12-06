import asyncio
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest

from spot_agent.agent import AgentError, astream_response, responses_config, run_agent, stream_response, validate_answer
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
        "portfolio": None, "snapshot_id": "snapshot", "source": "synthetic",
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
