"""Product review regression tests, including a real MCP stdio round trip."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest


API = Path(__file__).resolve().parents[1]
STAGE8 = API.parents[1] / "stage8/incident_change_review_agent"
sys.path.insert(0, str(API))
sys.path.insert(0, str(STAGE8))
import incident_graph
import incident_index
import incident_runs
import incident_tools


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_INCIDENT_DB", str(tmp_path / "checkpoints.db"))
    monkeypatch.delenv("WORKBENCH_INCIDENT_POSTGRES_DSN", raising=False)
    monkeypatch.delenv("WORKBENCH_INCIDENT_SNAPSHOT_DIR", raising=False)
    monkeypatch.setattr(incident_runs, "identity", lambda r: SimpleNamespace(
        tenant=r.headers.get("test-tenant", "A"), username=r.headers.get("test-user", "owner"),
        role=r.headers.get("test-role", "user")))
    app = FastAPI()
    app.include_router(incident_runs.router_for(lambda: incident_graph))
    return TestClient(app)


PREFIX = "/api/incidents/runs"


def test_real_mcp_and_checkpoint_restart(client):
    response = client.post(PREFIX, json={"mode": "multi"})
    assert response.status_code == 201
    run = response.json()
    assert run["status"] == "pending" and run["metrics"]["tokens"] == 0
    assert run["metrics"]["tool_calls"] == 3 and run["metrics"]["handoffs"] == 1
    assert run["metrics"]["elapsed_ms"] > 0
    assert set(run["handoff"]["evidence_ids"]) == set(incident_runs.TOOL_NAMES)
    assert all(val["source"] == "bundled_demo" for val in run["evidence"].values())
    audit = [event for event in run["trace"] if event["kind"] == "tool"]
    assert len({event["call_id"] for event in audit}) == 3
    assert all(event["started_at"] and event["policy"] == "payment_readonly"
               and event["error_code"] is None for event in audit)
    url = PREFIX + "/" + run["thread_id"]
    assert client.get(url, headers={"test-tenant": "B"}).status_code == 404
    assert client.get(url + "/history", headers={"test-user": "second"}).status_code == 404
    assert client.post(url + "/resume", json={"decision": "approve", "idempotency_key": "retry-key"},
                       headers={"test-role": "guest"}).status_code == 403
    # A newly started interpreter and fresh SQLite connection must find the pending interrupt.
    script = """
import sys, incident_graph as core, incident_runs as api
from langgraph.types import Command
thread = api.digest(["A", "owner", sys.argv[1]])
config = {"configurable":{"thread_id":thread}}
with api.storage(thread, serialize_resume=True) as saver:
    graph = core.build_review_graph(saver, None, None)
    assert graph.get_state(config).interrupts
    graph.invoke(Command(resume={"decision":"approve", "idempotency_key":"retry-key"}), config)
    assert graph.get_state(config).values["status"] == "completed"
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(API), str(STAGE8)]), "PYTHONDONTWRITEBYTECODE": "1"}
    subprocess.run([sys.executable, "-c", script, run["thread_id"]], env=env, check=True, timeout=60)
    duplicate = client.post(url + "/resume", json={"decision": "approve", "idempotency_key": "retry-key"})
    assert duplicate.status_code == 200 and duplicate.json()["status"] == "completed"
    history = client.get(url + "/history").json()["snapshots"]
    assert [s["status"] for s in history] == ["running", "reviewing", "pending", "completed"]
    assert sum(e["kind"] == "approval" for e in history[-1]["trace"]) == 1


def local_evidence(*_):
    return {"service_logs": {"events": [{"event": "pool_wait", "count": 2}]},
            "config_snapshot": {"request_timeout_ms": 1500, "db_pool_size": 12},
            "health_status": {"health": "degraded"}}, [], None


@pytest.mark.parametrize(("decision", "text", "status"), [("edit", "调整后先做小流量验证", "completed"),
                                                          ("reject", None, "rejected")])
def test_concurrent_approval_is_recorded_once(client, monkeypatch, decision, text, status):
    monkeypatch.setattr(incident_runs, "collect", local_evidence)
    run = client.post(PREFIX, json={"mode": "single"}).json()
    url = PREFIX + "/" + run["thread_id"] + "/resume"
    body = {"decision": decision, "idempotency_key": "once-only"}
    if text:
        body["text"] = text
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: client.post(url, json=body), range(2)))
    assert [r.status_code for r in results] == [200, 200]
    assert results[0].json() == results[1].json()
    result = results[0].json()
    assert result["status"] == status and result["proposal"] == (text or run["proposal"])
    assert [e["kind"] for e in result["trace"]].count("approval") == 1
    assert client.post(url, json={"decision": "approve", "idempotency_key": "a-new-key"}).status_code == 409
    assert client.post(url, json={"decision": "edit", "idempotency_key": "once-only"}).status_code == 422


@pytest.mark.parametrize(("preset", "reason"), [("step_limit", "max_steps_reached"),
                                                ("no_signals", "evidence_insufficient")])
def test_stops_before_tool_or_model(client, monkeypatch, preset, reason):
    monkeypatch.setattr(incident_runs, "collect", lambda *_: pytest.fail("unexpected tool"))
    result = client.post(PREFIX, json={"preset_id": preset, "provider": "online"}).json()
    assert result["status"] == "stopped" and result["stop_reason"] == reason
    assert result["metrics"] == {"elapsed_ms": 0, "tokens": 0, "tool_calls": 0, "handoffs": 0}


def test_resume_from_durable_proposal_before_interrupt_record(client):
    run_id = uuid4()
    thread = incident_runs.digest(["A", "owner", str(run_id)])
    config = {"configurable": {"thread_id": thread}}
    with incident_runs.storage(thread) as saver:
        graph = incident_graph.build_review_graph(saver, lambda: local_evidence(),
            lambda role, evidence, handoff, provider: incident_runs.reasoning(role, evidence, handoff, provider, None))
        graph.invoke({"mode": "single", "preset_id": "normal", "provider": "local", "status": "running"},
                     config, interrupt_before=["approval"], durability="sync")
        assert graph.get_state(config).next == ("approval",) and not graph.get_state(config).interrupts
    response = client.post(PREFIX + "/" + str(run_id) + "/resume",
                           json={"decision": "approve", "idempotency_key": "after-crash"})
    assert response.status_code == 200 and response.json()["status"] == "completed"


def test_mcp_discovery_arguments_and_allowlist(tmp_path):
    snapshot = tmp_path / "config.json"
    snapshot.write_text(json.dumps({"service": "payment", "logs": [{"event": "request_ok", "count": 12}],
        "config": {"request_timeout_ms": 5000, "db_pool_size": 10}, "health": "healthy"}), encoding="utf-8")
    async def check():
        params = StdioServerParameters(command=sys.executable, args=[str(incident_runs.MCP_SERVER)],
            env={"WORKBENCH_INCIDENT_SNAPSHOT": str(snapshot), "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert {t.name for t in tools} == set(incident_runs.TOOL_NAMES)
            assert all(t.annotations.readOnlyHint and not t.annotations.openWorldHint for t in tools)
            valid = await session.call_tool("service_logs", {"service": "payment"})
            payload = valid.structuredContent or json.loads(valid.content[0].text)
            assert payload["events"][0]["count"] == 12 and payload["source"] == "operator_snapshot"
            for name, args in [("service_logs", {"service": "payment", "limit": 100}),
                               ("service_logs", {"service": "payment", "limit": "2"}),
                               ("health_status", {"service": "payment", "path": "invalid"}),
                               ("health_status", {"service": "other"}), ("restart", {})]:
                assert (await session.call_tool(name, args)).isError
    asyncio.run(check())


def test_online_usage_and_output_budget(monkeypatch):
    calls = []
    class Client:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=self)
        def __enter__(self): return self
        def __exit__(self, *args): return None
        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(usage=SimpleNamespace(total_tokens=17), choices=[
                SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="review"))])
    monkeypatch.setenv("WORKBENCH_INCIDENT_API_KEY", "test-placeholder")
    monkeypatch.setenv("WORKBENCH_INCIDENT_MODEL", "test-model")
    monkeypatch.setattr(incident_runs, "OpenAI", Client)
    reason = lambda evidence: incident_runs.reasoning("reviewer", evidence, {}, "online", lambda *_: nullcontext({}))
    text, tokens, trace, error = reason(local_evidence()[0])
    assert (text, tokens, error) == ("review", 17, None) and trace[0]["tokens"] == 17
    assert reason({"large": "a" * 4000})[-1] == "model_input_limit"
    assert len(calls) == 1 and calls[0]["max_completion_tokens"] == 192


def test_deepseek_single_key_preset_for_incident_reasoning(monkeypatch):
    init_kwargs = []
    create_kwargs = []
    class Client:
        def __init__(self, **kwargs):
            init_kwargs.append(kwargs)
            self.chat = SimpleNamespace(completions=self)
        def __enter__(self): return self
        def __exit__(self, *args): return None
        def create(self, **kwargs):
            create_kwargs.append(kwargs)
            return SimpleNamespace(usage=SimpleNamespace(total_tokens=21), choices=[
                SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="ds review"))])
    for key in ("WORKBENCH_INCIDENT_API_KEY", "WORKBENCH_INCIDENT_BASE_URL", "WORKBENCH_INCIDENT_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WORKBENCH_MODEL_PRESET", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")
    monkeypatch.setattr(incident_runs, "OpenAI", Client)
    text, tokens, _, error = incident_runs.reasoning("reviewer", local_evidence()[0], {}, "online", lambda *_: nullcontext({}))
    assert (text, tokens, error) == ("ds review", 21, None)
    assert init_kwargs[0]["base_url"] == "https://api.deepseek.com/v1"
    assert create_kwargs[0]["model"] == "deepseek-flash"
    assert create_kwargs[0]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_atomic_start_visible_during_run_and_after_restart(client, monkeypatch):
    entered, release = Event(), Event()
    calls = []

    def delayed(*args):
        calls.append(True)
        entered.set()
        assert release.wait(timeout=15)
        return local_evidence()

    monkeypatch.setattr(incident_runs, "collect", delayed)
    headers = {"Idempotency-Key": "retry-ticket-01"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(client.post, PREFIX, json={}, headers=headers)
        try:
            assert entered.wait(timeout=15)
            run_id = client.get(PREFIX + "?status=running").json()["items"][0]["thread_id"]
            replay = client.post(PREFIX, json={"mode": "single"}, headers=headers)
            assert replay.status_code == 202 and replay.json()["thread_id"] == run_id
            assert client.post(PREFIX, json={"mode": "multi"}, headers=headers).status_code == 409
        finally:
            release.set()
        first = future.result()
    assert first.status_code == 201 and first.json()["status"] == "pending"
    restarted = FastAPI()
    restarted.include_router(incident_runs.router_for(lambda: incident_graph))
    with TestClient(restarted) as client2:
        assert client2.get(PREFIX + "?status=pending").json()["items"][0]["thread_id"] == run_id
        replay = client2.post(PREFIX, json={}, headers=headers)
        assert replay.status_code == 200 and replay.json() == first.json()
        assert client2.post(PREFIX + "/" + run_id + "/resume",
                            json={"decision": "reject", "idempotency_key": "rejected-once"}).status_code == 200
        assert client2.get(PREFIX + "?status=pending").json()["items"] == []
        completed = client2.get(PREFIX + "?status=completed").json()["items"][0]
        assert completed["graph_status"] == "rejected" and completed["thread_id"] == run_id
        assert "key_hash" not in completed and "tenant" not in completed
    assert len(calls) == 1


def test_directory_filters_pagination_and_start_keys_are_scoped(client):
    headers = {"Idempotency-Key": "scoped-key"}
    bodies = [{"preset_id": p} for p in ("no_signals", "step_limit")]
    first = client.post(PREFIX, json=bodies[0], headers=headers).json()
    second = client.post(PREFIX, json=bodies[1]).json()
    assert client.post(PREFIX, json={}, headers={"Idempotency-Key": "bad key!"}).status_code == 422
    for foreign in ({"test-user": "other"}, {"test-tenant": "other"}):
        assert client.get(PREFIX + "?tenant=A&owner=owner", headers=foreign).json()["items"] == []
        run = client.post(PREFIX, json=bodies[0], headers={**headers, **foreign}).json()
        assert run["thread_id"] != first["thread_id"]
        assert client.get(PREFIX + "/" + run["thread_id"]).status_code == 404
    assert client.get(PREFIX, headers={"test-role": "guest"}).status_code == 403
    assert client.post(PREFIX, json={}, headers={"test-role": "guest"}).status_code == 403
    recent = client.get(PREFIX + "?status=failed&limit=1").json()
    assert recent["has_more"] and recent["items"][0]["thread_id"] == second["thread_id"]
    earlier = client.get(PREFIX + "?limit=1&offset=1").json()
    assert not earlier["has_more"] and earlier["items"][0]["thread_id"] == first["thread_id"]
    assert client.get(PREFIX + "?status=bogus").status_code == 422
    assert client.get(PREFIX + "?limit=101").status_code == 422


def test_interrupted_start_recovers_or_fails_without_restarting_tools(client, monkeypatch):
    monkeypatch.setattr(incident_runs, "collect", local_evidence)
    run = client.post(PREFIX, json={}).json()
    who = SimpleNamespace(tenant="A", username="owner")
    with incident_runs.storage(None) as saver:
        directory = incident_index.Directory(saver, who)
        missing, _ = directory.claim(incident_runs.RunInput().model_dump(), None, None)
        directory.execute("UPDATE incident_runs SET updated_at=?,status='running',graph_status='running'",
                          "2000-01-01T00:00:00+00:00")
    monkeypatch.setattr(incident_runs, "collect", lambda *_: pytest.fail("unexpected tool"))
    assert client.get(PREFIX + "?status=pending").json()["items"][0]["thread_id"] == run["thread_id"]
    assert client.get(PREFIX + "/" + missing).json()["stop_reason"] == "execution_interrupted"
    assert client.get(PREFIX + "/" + missing + "/history").json()["snapshots"] == []


def test_unexpected_execution_failure_is_listed_and_never_retried(client, monkeypatch):
    def fail(*_):
        raise RuntimeError("sensitive internal exception")

    monkeypatch.setattr(incident_runs, "collect", fail)
    headers = {"Idempotency-Key": "failed-run"}
    first = client.post(PREFIX, json={}, headers=headers)
    assert first.status_code == 503 and "sensitive" not in first.text
    monkeypatch.setattr(incident_runs, "collect", lambda *_: pytest.fail("unexpected retry"))
    failed = client.get(PREFIX + "?status=failed").json()["items"][0]
    replay = client.post(PREFIX, json={}, headers=headers)
    assert replay.status_code == 200 and replay.json()["thread_id"] == failed["thread_id"]
    assert replay.json()["stop_reason"] == "execution_failed"


def test_saved_proposal_repairs_directory_even_after_process_error(client, monkeypatch):
    monkeypatch.setattr(incident_runs, "collect", local_evidence)
    run_id = client.post(PREFIX, json={}).json()["thread_id"]
    who = SimpleNamespace(tenant="A", username="owner")
    with incident_runs.storage(None) as saver:
        directory = incident_index.Directory(saver, who)
        directory.publish(run_id, {"status": "failed", "stop_reason": "execution_failed"})
    assert client.get(PREFIX + "/" + run_id).json()["status"] == "pending"
    assert client.get(PREFIX + "?status=pending").json()["items"][0]["stop_reason"] is None


def test_tool_validation_failure_persists_redacted_checkpoint_audit(client, monkeypatch):
    async def invalid(*args, **kwargs):
        return SimpleNamespace(isError=False, structuredContent={
            "service": "payment", "source": "bundled_demo", "health": "sensitive"
        })

    async def fetch(tenant, trace, span):
        return await incident_tools.read_tool(SimpleNamespace(call_tool=invalid), "health_status",
                                              {"service": "payment"}, "bundled_demo", trace, span)

    monkeypatch.setattr(incident_runs, "fetch_tools", fetch)
    monkeypatch.setattr(incident_runs, "reasoning", lambda *_: pytest.fail("unchecked tool response"))
    run = client.post(PREFIX, json={}).json()
    assert run["status"] == "stopped" and run["stop_reason"] == "tool_result_invalid"
    assert run["evidence"] is None and run["metrics"]["tool_calls"] == 1
    history = client.get(PREFIX + "/" + run["thread_id"] + "/history")
    saved = history.json()["snapshots"][-1]["trace"][0]
    assert saved["error_code"] == "tool_result_invalid" and saved["call_id"] == run["trace"][0]["call_id"]
    assert "sensitive" not in history.text


@pytest.mark.parametrize(("name", "args", "returned", "code"), [
    ("unknown-sensitive", {}, None, "tool_denied"),
    ("health_status", {"service": "payment", "path": "sensitive"}, None, "tool_arguments_invalid"),
    ("service_logs", {"service": "payment", "limit": "2"}, None, "tool_arguments_invalid"),
    ("config_snapshot", {"service": "other"}, None, "tool_arguments_invalid"),
    ("health_status", {"service": "payment"}, TimeoutError(), "tool_timeout"),
    ("health_status", {"service": "payment"}, OSError("sensitive"), "tool_transport_error"),
    ("health_status", {"service": "payment"}, None, "tool_unavailable"),
    ("health_status", {"service": "payment"}, {"health": "sensitive"}, "tool_result_invalid"),
    ("config_snapshot", {"service": "payment"}, {"request_timeout_ms": True, "db_pool_size": 2},
     "tool_result_invalid"),
    ("health_status", {"service": "payment"}, {"health": "healthy", "source": "operator_snapshot"},
     "tool_result_invalid"),
    ("service_logs", {"service": "payment", "limit": 1},
     {"events": [{"event": "pool_wait", "count": 1}] * 2}, "tool_result_invalid"),
])
def test_mcp_policy_and_redacted_error_audit(name, args, returned, code):
    calls, trace, fields = [], [], {}

    async def call(*a, **kwargs):
        calls.append(a)
        if isinstance(returned, Exception):
            raise returned
        return SimpleNamespace(isError=returned is None, structuredContent={
            "source": "bundled_demo", "service": "payment", **(returned or {})
        })

    with pytest.raises(incident_tools.ToolError, match=code):
        asyncio.run(incident_tools.read_tool(SimpleNamespace(call_tool=call), name, args, "bundled_demo",
                                             trace, lambda *_: nullcontext(fields)))
    assert len(calls) == int(code not in {"tool_denied", "tool_arguments_invalid"})
    assert fields["code"] == trace[0]["error_code"] == code
    assert trace[0]["outcome"] == "failed" and trace[0]["elapsed_ms"] >= 0
    assert "sensitive" not in json.dumps(trace)
