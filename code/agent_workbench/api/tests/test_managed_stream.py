"""Live signed routes, ASGI disconnect, races and matching business outcomes."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

import incident_runs
import main
import platform_auth
from platform_storage import database
import rag_v2
import studio_tasks
import telemetry
import verify_migrations

client = TestClient(main.app)
TASKS = "/api/studio/tasks"
TRACE = "/api/observability/traces/"
QUERY = {"question": "Sirius 配置端口", "mode": "bm25"}
ANSWER = {"answer": "示例答案", "refused": False, "sources": [], "search_count": 1}


@pytest.fixture(autouse=True)
def isolation(tmp_path, monkeypatch):
    for key in ("DEEPSEEK_API_KEY", "WORKBENCH_EMBEDDING_API_KEY", "WORKBENCH_RERANK_API_KEY",
                "WORKBENCH_INCIDENT_POSTGRES_DSN", "WORKBENCH_MODEL_PRESET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", "sqlite:///" + (tmp_path / "isolated.db").as_posix())
    monkeypatch.setenv("WORKBENCH_INCIDENT_DB", str(tmp_path / "incident.db"))


def other_user(regression_account, tenant):
    password, account = regression_account
    path = Path(os.environ["WORKBENCH_ACCOUNTS_FILE"])
    neighbor = {**account, "username": "other-" + tenant, "tenant": tenant, "role": "user"}
    path.write_text(json.dumps([*json.loads(path.read_text()), neighbor]))
    data = client.post("/api/auth/login", json={"username": neighbor["username"], "password": password}).json()
    return {"Authorization": "Bearer " + data["access_token"]}


def test_signed_stream_restores_real_answer_with_links_and_protects_terminal(owner_client, regression_account):
    source = rag_v2.get_store().put_text("demo-team", "sirius", "Sirius", "Sirius 配置端口为 7410。")
    assert client.get(TASKS).json()["server_stream"]
    stream = client.post(TASKS + "/stream", json=QUERY)
    assert stream.status_code == 200 and "event: final" in stream.text
    url = TASKS + "/" + stream.headers["x-task-id"]
    detail = client.get(url).json()
    assert detail["status"] == "completed" and detail["trace_id"] == stream.headers["x-trace-id"]
    assert detail["steps"] and detail["index_stats"]["chunk_count"] == 1
    assert detail["result"]["sources"][0]["source_id"] == source
    assert client.put(url, json={"title": "rewrite", "status": "running", "question": "x"}).status_code == 409
    assert client.post(url + "/cancel").status_code == 409
    trace = client.get(TRACE + detail["trace_id"]).json()
    assert trace["business_outcome"] == "completed" and trace["task_id"] == detail["id"]
    assert 0 <= trace["first_token_ms"] <= trace["elapsed_ms"]
    assert trace["first_token_event"] == "final" and "Sirius" not in str(trace)
    assert all(s["start_ms"] >= 0 and s["status"] == "ok" for s in trace["spans"])
    for tenant in ("demo-team", "private"):
        headers = other_user(regression_account, tenant)
        assert client.get(url, headers=headers).status_code == 404
        assert client.post(url + "/cancel", headers=headers).status_code == 404
        assert client.get(TRACE + detail["trace_id"], headers=headers).status_code == 404
        assert client.get("/api/observability/metrics", headers=headers).json()["first_token_count"] == 0


def delayed_core(monkeypatch, release):
    def parts(*args, **kwargs):
        yield {"event": "step", "data": {"node": "index", "label": "preparing"}}
        assert release.wait(10)
        yield {"event": "final", "data": ANSWER}
    monkeypatch.setattr(main, "knowledge_core", lambda: SimpleNamespace(stream_knowledge=parts))


def test_disconnect_after_headers_cannot_leave_studio_running(owner_client, monkeypatch):
    release = threading.Event()
    delayed_core(monkeypatch, release)
    headers = {}

    async def disconnect():
        path = TASKS + "/stream"
        started = asyncio.Event()
        scope = {"type": "http", "http_version": "1.1", "server": ("test", 80), "client": ("localhost", 0),
                 "scheme": "http", "method": "POST", "path": path, "query_string": b"",
                 "headers": [(b"authorization", client.headers["authorization"].encode()),
                             (b"content-type", b"application/json")]}
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": json.dumps(QUERY).encode(), "more_body": False}
            await started.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                headers.update(dict(message["headers"]))
                started.set()

        await asyncio.wait_for(main.app(scope, receive, send), timeout=5)

    try:
        asyncio.run(disconnect())
        url = TASKS + "/" + headers[b"x-task-id"].decode()
        assert client.get(url).json()["status"] == "running"
    finally:
        release.set()
    for _ in range(100):
        trace = client.get(TRACE + headers[b"x-trace-id"].decode())
        if trace.status_code == 200:
            break
        time.sleep(.02)
    assert trace.json()["business_outcome"] == "completed"
    assert client.get(url).json()["result"] == ANSWER


@pytest.mark.parametrize("action", ["cancel", "expire"])
def test_stop_and_timeout_win_over_late_answer(action, owner_client, monkeypatch):
    release = threading.Event()
    delayed_core(monkeypatch, release)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(client.post, TASKS + "/stream", json=QUERY)
        try:
            for _ in range(150):
                items = client.get(TASKS).json()["items"]
                if items:
                    break
                time.sleep(.02)
            url = TASKS + "/" + items[0]["id"]
            if action == "cancel":
                assert client.post(url + "/cancel").json()["status"] == "cancelled"
                assert client.post(url + "/cancel").status_code == 409
            else:
                with database() as conn:
                    conn.execute("UPDATE studio_runs SET deadline=1")
                assert client.get(url).json()["status"] == "error"
        finally:
            release.set()
        response = result.result(timeout=10)
    assert "event: final" not in response.text
    row = client.get(url).json()
    expected = "cancelled" if action == "cancel" else "error"
    assert row["status"] == expected and row["result"] is None
    assert client.get(TRACE + row["trace_id"]).json()["business_outcome"] == expected


@pytest.mark.parametrize("event", ["refused", "error"])
@pytest.mark.parametrize("path", [TASKS + "/stream", "/api/knowledge/stream"])
def test_http_success_does_not_hide_refusal_or_provider_failure(owner_client, monkeypatch, path, event):
    def parts(*args, **kwargs):
        if event == "error":
            raise RuntimeError("sensitive provider failure")
        with telemetry.span("retrieval", "rag.rerank_fallback") as fields:
            fields.update(code="reranker_timeout", source_ids=["abc"])
        yield {"event": "final", "data": {**ANSWER, "refused": True, "rerank_degraded": True}}
    monkeypatch.setattr(main, "knowledge_core", lambda: SimpleNamespace(stream_knowledge=parts))
    response = client.post(path, json=QUERY)
    trace = client.get(TRACE + response.headers["x-trace-id"]).json()
    assert response.status_code == trace["status"] == 200 and trace["business_outcome"] == event
    assert "sensitive" not in response.text + str(trace)
    metrics = client.get("/api/observability/metrics").json()
    assert metrics["error_rate"] == (event == "error") and metrics["count"] == 1
    if event == "refused":
        stage = trace["spans"][0]
        assert stage["source_ids"] == ["abc"] and stage["code"] == "reranker_timeout"
        assert metrics["degradation_rate"] == 1
    else:
        assert metrics["first_token_p95_ms"] is None
        if path.startswith(TASKS):
            assert client.get(TASKS + "/" + trace["task_id"]).json()["status"] == "error"


@pytest.mark.parametrize("outcome", ["pending", "stopped:evidence_insufficient", "stopped:tool_failure",
                                      "stopped:model_failure"])
def test_created_diagnosis_preserves_distinct_outcomes(owner_client, monkeypatch, outcome):
    evidence = {"service_logs": {"events": [{"event": "pool_wait", "count": 2}]},
                "config_snapshot": {"request_timeout_ms": 1500, "db_pool_size": 12},
                "health_status": {"health": "degraded"}}
    monkeypatch.setattr(incident_runs, "collect", lambda *_: (None, [], "tool_timeout")
                        if outcome.endswith("tool_failure") else (evidence, [], None))
    if outcome.endswith("model_failure"):
        monkeypatch.setattr(incident_runs, "reasoning", lambda *_: ("", None, [], "model_timeout"))
    response = client.post("/api/incidents/runs", json={
        "preset_id": "no_signals" if outcome.endswith("insufficient") else "normal", "retry_budget": 0})
    trace = client.get(TRACE + response.headers["x-trace-id"]).json()
    assert trace["status"] == response.status_code == 201
    assert trace["run_id"] == response.json()["thread_id"] and trace["business_outcome"] == outcome


def test_guest_quota_trace_and_aggregate_are_private(owner_client, monkeypatch):
    monkeypatch.setattr(main, "knowledge_core", lambda: SimpleNamespace(stream_knowledge=lambda *a, **kw: iter([
        {"event": "final", "data": ANSWER}])))
    guest = {"Authorization": "Bearer " + client.post("/api/auth/guest").json()["access_token"]}
    assert client.post(TASKS + "/stream", json=QUERY, headers=guest).status_code == 403
    assert client.post(TASKS + "/any/cancel", headers=guest).status_code == 403
    for _ in range(10):
        assert client.post("/api/knowledge/stream", json=QUERY, headers=guest).status_code == 200
    refreshed = {"Authorization": "Bearer " + client.post("/api/auth/guest").json()["access_token"]}
    quota = client.post("/api/knowledge/stream", json=QUERY, headers=refreshed)
    assert quota.status_code == 429
    assert client.get(TRACE + quota.headers["x-trace-id"], headers=refreshed).status_code == 403
    assert client.get("/api/observability/metrics", headers=guest).status_code == 403
    result = client.get("/api/observability/public-summary?include_metrics=true", headers=guest)
    assert result.json()["metrics"]["outcomes"]["quota_exceeded"] == 1
    assert quota.headers["x-trace-id"] not in result.text and "Sirius" not in result.text


def test_metrics_nearest_rank_and_unknowns():
    assert telemetry.aggregate([])["error_rate"] is None
    stats = telemetry.aggregate([{"elapsed_ms": i} for i in range(1, 21)])
    assert stats["p95_ms"] == 19 and stats["degradation_rate"] is None and stats["first_token_count"] == 0


def test_isolated_migration_never_uses_ambient_database(monkeypatch):
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", "invalid://unusable")
    report = verify_migrations.verify()
    assert report["versions"][-4:] == [verify_migrations.PREVIOUS, verify_migrations.HEAD, "base", verify_migrations.HEAD]


def test_studio_worker_rejection_fails_closed_with_trace(owner_client, monkeypatch):
    def reject(*args):
        raise RuntimeError("executor shutting down")
    monkeypatch.setattr(studio_tasks._pool, "submit", reject)
    response = client.post(TASKS + "/stream", json=QUERY)
    assert response.status_code == 503
    item, = client.get(TASKS).json()["items"]
    trace = client.get(TRACE + response.headers["x-trace-id"]).json()
    assert item["status"] == trace["business_outcome"] == "error" and item["id"] == trace["task_id"]
