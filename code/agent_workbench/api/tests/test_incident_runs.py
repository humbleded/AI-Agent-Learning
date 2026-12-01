"""Product review regression tests, including a real MCP stdio round trip."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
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
import incident_runs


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
            assert {t.name for t in (await session.list_tools()).tools} == set(incident_runs.TOOL_NAMES)
            valid = await session.call_tool("service_logs", {"service": "payment"})
            payload = valid.structuredContent or json.loads(valid.content[0].text)
            assert payload["events"][0]["count"] == 12 and payload["source"] == "operator_snapshot"
            for name, args in [("service_logs", {"service": "payment", "limit": 100}),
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
