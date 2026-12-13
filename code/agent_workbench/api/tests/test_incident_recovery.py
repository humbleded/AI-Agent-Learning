"""Regression coverage for retries, cancellation and immutable paired evidence."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

API = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API))
sys.path.insert(0, str(API.parents[1] / "stage8/incident_change_review_agent"))
import incident_graph
import incident_runs
import telemetry

PREFIX = "/api/incidents/runs"
APPROVE = {"decision": "approve", "idempotency_key": "approved-once"}


def evidence(*_):
    data = {"service_logs": {"events": [{"event": "pool_wait", "count": 2}]},
            "config_snapshot": {"request_timeout_ms": 1500, "db_pool_size": 12},
            "health_status": {"health": "degraded"}}
    events = [{"kind": "tool", "name": name, "elapsed_ms": 0.1} for name in data]
    return data, events, None


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_INCIDENT_DB", str(tmp_path / "incidents.db"))
    monkeypatch.delenv("WORKBENCH_INCIDENT_POSTGRES_DSN", raising=False)
    monkeypatch.setattr(incident_runs, "collect", evidence)
    monkeypatch.setattr(incident_graph, "sleep", lambda _: None)
    monkeypatch.setattr(incident_runs, "identity", lambda request: SimpleNamespace(
        tenant=request.headers.get("test-tenant", "A"), username=request.headers.get("test-user", "alice"),
        role=request.headers.get("test-role", "user")))
    app = FastAPI()
    app.include_router(incident_runs.router_for(lambda: incident_graph))
    with TestClient(app) as instance:
        yield instance


def test_reviewer_retry_does_not_replay_collector_or_tools(client, monkeypatch):
    reads, calls = [], []

    def collect(*_):
        reads.append("tools")
        return evidence()

    def reason(role, *_):
        calls.append(role)
        if calls == ["collector", "reviewer"]:
            raise TimeoutError("sensitive provider details")
        return "facts", 11, [{"kind": "model", "role": role, "tokens": 11}], None

    monkeypatch.setattr(incident_runs, "collect", collect)
    monkeypatch.setattr(incident_runs, "reasoning", reason)
    run = client.post(PREFIX, json={"mode": "multi", "provider": "online"}).json()
    assert run["status"] == "pending" and run["retries_used"] == 1
    assert reads == ["tools"] and calls == ["collector", "reviewer", "reviewer"]
    assert run["metrics"]["tool_calls"] == 3 and run["model_calls"] == 3
    assert run["metrics"]["tokens"] is None
    assert [e["name"] for e in run["trace"] if e["kind"] == "retry"] == ["reviewer"]
    assert "sensitive" not in client.get(f"{PREFIX}/{run['thread_id']}/history").text


@pytest.mark.parametrize(("budget", "code", "category", "attempts"), [
    (0, "tool_timeout", "recoverable", 1), (2, "tool_transport_error", "recoverable", 3),
    (2, "tool_result_invalid", "permanent_failure", 1), (1, "tool_denied", "permanent_failure", 1),
])
def test_retry_budget_and_permanent_errors(client, monkeypatch, budget, code, category, attempts):
    calls = []

    def broken(*_):
        calls.append(1)
        return {}, [{"kind": "tool", "error_code": code, "elapsed_ms": 0}], code

    monkeypatch.setattr(incident_runs, "collect", broken)
    run = client.post(PREFIX, json={"retry_budget": budget}).json()
    assert run["stop_reason"] == code and run["failure_kind"] == category
    assert run["metrics"]["tool_calls"] == len(calls) == attempts
    assert run["retries_used"] == attempts - 1
    assert client.post(f"{PREFIX}/{run['thread_id']}/cancel").status_code == 409


def test_budget_is_shared_across_nodes_and_cannot_exceed_server_cap(client, monkeypatch):
    attempts = []

    def collect(*_):
        attempts.append("collect")
        return ({}, [], "diagnostics_busy") if len(attempts) == 1 else evidence()

    def reason(role, *_):
        attempts.append(role)
        return "", None, [{"kind": "model", "role": role}], "model_timeout"

    monkeypatch.setattr(incident_runs, "collect", collect)
    monkeypatch.setattr(incident_runs, "reasoning", reason)
    for budget in (True, -1, 3, 0.5):
        assert client.post(PREFIX, json={"retry_budget": budget}).status_code == 422
    run = client.post(PREFIX, json={"retry_budget": 1, "provider": "online"}).json()
    assert attempts == ["collect", "collect", "diagnostician"]
    assert run["retries_used"] == 1 and run["stop_reason"] == "model_timeout"
    stopped = client.post(PREFIX, json={"preset_id": "no_signals", "retry_budget": 2}).json()
    assert stopped["failure_kind"] == "business_stop" and stopped["retries_used"] == 0


def test_cancel_running_prevents_late_work_and_replay(client, monkeypatch):
    entered, release = Event(), Event()

    def delayed(*_):
        entered.set()
        assert release.wait(timeout=10)
        return evidence()

    monkeypatch.setattr(incident_runs, "collect", delayed)
    monkeypatch.setattr(incident_runs, "reasoning", lambda *_: pytest.fail("inference after cancellation"))
    headers = {"Idempotency-Key": "cancel-running"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(client.post, PREFIX, json={}, headers=headers)
        try:
            assert entered.wait(timeout=10)
            ident = client.get(PREFIX + "?status=running").json()["items"][0]["thread_id"]
            assert client.post(f"{PREFIX}/{ident}/cancel").json()["status"] == "cancelled"
        finally:
            release.set()
        result = future.result().json()
    assert result["status"] == "cancelled" and result["stop_reason"] == "user_cancelled"
    assert client.get(PREFIX + "?status=cancelled").json()["items"][0]["thread_id"] == ident
    assert client.post(PREFIX, json={}, headers=headers).json()["status"] == "cancelled"
    assert client.post(f"{PREFIX}/{ident}/resume", json=APPROVE).status_code == 409


def test_cancellation_and_approval_are_mutually_exclusive(client):
    run = client.post(PREFIX, json={}).json()
    base = f"{PREFIX}/{run['thread_id']}"
    for headers, status in (({"test-role": "guest"}, 403), ({"test-tenant": "B"}, 404), ({"test-user": "B"}, 404)):
        assert client.post(base + "/cancel", headers=headers).status_code == status
    with ThreadPoolExecutor(max_workers=2) as pool:
        cancel = pool.submit(client.post, base + "/cancel")
        approval = pool.submit(client.post, base + "/resume", json=APPROVE)
        assert sorted([cancel.result().status_code, approval.result().status_code]) == [200, 409]
    final = client.get(base).json()
    assert final["status"] in ("cancelled", "completed")
    assert client.get(base + "/history").json()["snapshots"][-1]["status"] == final["status"]
    assert client.post(base + "/cancel").status_code == 409


def test_pending_cancellation_is_a_durable_final_checkpoint(client):
    run = client.post(PREFIX, json={}).json()
    base = f"{PREFIX}/{run['thread_id']}"
    assert client.post(base + "/cancel").json()["status"] == "cancelled"
    checkpoint = client.get(base + "/history").json()["snapshots"][-1]
    assert checkpoint["status"] == "cancelled" and not checkpoint["next"]
    assert checkpoint["trace"][-1]["kind"] == "cancellation"
    assert client.post(base + "/resume", json=APPROVE).status_code == 409


def test_comparison_reads_once_validates_owner_and_freezes_pre_edit_score(client, monkeypatch):
    comparison = str(uuid4())
    params = {"comparison_id": comparison}
    url = f"{PREFIX}/comparisons/{comparison}"
    assert client.post(PREFIX, json={**params, "mode": "multi"}).status_code == 404
    single = client.post(PREFIX, json=params).json()
    monkeypatch.setattr(incident_runs, "collect", lambda *_: pytest.fail("snapshot re-read"))
    assert client.post(PREFIX, json=params).json() == single
    for headers, status in (({"test-role": "guest"}, 403), ({"test-tenant": "B"}, 404), ({"test-user": "B"}, 404)):
        assert client.get(url, headers=headers).status_code == status
        assert client.post(PREFIX, headers=headers, json={**params, "mode": "multi"}).status_code == status
    for change in ({"provider": "online"}, {"preset_id": "no_signals"}, {"retry_budget": 2}):
        assert client.post(PREFIX, json={**params, "mode": "multi", **change}).status_code == 409
    edit = {"decision": "edit", "text": "new recommendation", "idempotency_key": "changed-after"}
    assert client.post(f"{PREFIX}/{single['thread_id']}/resume", json=edit).status_code == 200
    multi = client.post(PREFIX, json={**params, "mode": "multi"}).json()
    report = client.get(url).json()
    digest = sha256(json.dumps(evidence()[0], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert report["comparison_id"] == single["comparison_id"] == multi["comparison_id"] == comparison
    assert report["evidence_hash"] == single["evidence_hash"] == multi["evidence_hash"] == digest
    assert report["evidence_snapshot_id"] == single["evidence_snapshot_id"] == multi["evidence_snapshot_id"]
    assert report["shared"]["tool_calls"] == 3 and multi["metrics"]["tool_calls"] == 0
    assert report["single_run_id"] != report["multi_run_id"]
    for mode, run in (("single", single), ("multi", multi)):
        arm = report[mode]
        assert arm["run_id"] == run["thread_id"] == report[mode + "_run_id"]
        assert arm["facts_matched"] == arm["facts_total"] == 4 and arm["key_fact_coverage"] == 1
        assert arm["elapsed_ms"] >= 0 and arm["tokens"] == arm["model_calls"] == arm["tool_calls"] == 0
        assert arm["handoffs"] == int(mode == "multi")


def test_same_snapshot_comparison_records_partial_coverage_and_observed_usage(client, monkeypatch):
    def reason(role, *_):
        text = "pool_wait × 2，连接池上限 123，健康 degraded"
        return text, 7, [{"kind": "model", "role": role, "tokens": 7}], None

    monkeypatch.setattr(incident_runs, "reasoning", reason)
    comparison = str(uuid4())
    for mode in ("single", "multi"):
        result = client.post(PREFIX, json={"comparison_id": comparison, "mode": mode, "provider": "online"})
        assert result.status_code == 201
    report = client.get(f"{PREFIX}/comparisons/{comparison}").json()
    assert report["single"]["model_calls"] == 1 and report["multi"]["model_calls"] == 2
    assert report["single"]["tokens"] == 7 and report["multi"]["tokens"] == 14
    assert report["single"]["key_fact_coverage"] == report["multi"]["key_fact_coverage"] == 0.5


def test_corrupt_snapshot_does_not_fall_back_to_fresh_tools(client, monkeypatch):
    ident = str(uuid4())
    client.post(PREFIX, json={"comparison_id": ident})
    monkeypatch.setattr(incident_runs, "collect", lambda *_: pytest.fail("unexpected tool"))
    monkeypatch.setattr(incident_graph, "evidence_digest", lambda *_: "bad digest")
    result = client.post(PREFIX, json={"comparison_id": ident, "mode": "multi"})
    assert result.status_code == 409
    assert len(client.get(PREFIX).json()["items"]) == 1


def test_shared_collection_retry_leaves_same_budget_in_both_arms(client, monkeypatch):
    reads, roles = [], []

    def collect(*_):
        reads.append(1)
        return ({}, [], "tool_timeout") if len(reads) == 1 else evidence()

    def timeout(role, *_):
        roles.append(role)
        raise TimeoutError()

    monkeypatch.setattr(incident_runs, "collect", collect)
    monkeypatch.setattr(incident_runs, "reasoning", timeout)
    ident = str(uuid4())
    for mode in ("single", "multi"):
        result = client.post(PREFIX, json={"comparison_id": ident, "mode": mode, "provider": "online"}).json()
        assert result["retries_used"] == 1 and result["model_calls"] == 1
    report = client.get(f"{PREFIX}/comparisons/{ident}").json()
    assert report["shared"]["retries_used"] == 1 and len(reads) == 2
    assert roles == ["diagnostician", "collector"]
    assert report["single"]["tokens"] is None and report["multi"]["key_fact_coverage"] is None


def test_http_created_does_not_mask_business_outcome(client, monkeypatch):
    traces = {}
    app = FastAPI()

    @app.middleware("http")
    async def attach_user(request, call_next):
        request.state.principal = incident_runs.identity(request)
        return await call_next(request)

    app.add_middleware(telemetry.TraceMiddleware)
    app.include_router(incident_runs.router_for(lambda: incident_graph))
    monkeypatch.setattr(telemetry, "save_trace", lambda _, record: traces.update({record["id"]: record}))
    monkeypatch.setattr(incident_runs, "resolve_online_model", lambda: (None, None, None))
    with TestClient(app) as http:
        for params, expected in (({}, "pending"), ({"preset_id": "no_signals"}, "stopped:evidence_insufficient"),
                                 ({"provider": "online"}, "stopped:model_failure"), ({}, "stopped:tool_failure")):
            if expected == "stopped:tool_failure":
                monkeypatch.setattr(incident_runs, "collect", lambda *_: ({}, [], "tool_result_invalid"))
            response = http.post(PREFIX, json=params)
            trace = traces[response.headers["x-trace-id"]]
            assert response.status_code == trace["status"] == 201
            assert trace["business_outcome"] == expected and trace["run_id"] == response.json()["thread_id"]
