"""Live signed routes, ASGI disconnect, races and matching business outcomes."""
import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
import pytest
from starlette.middleware.errors import ServerErrorMiddleware

import incident_runs
import main
import platform_auth
import platform_cache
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
MARKER = "SIRIUS_OLD_PORT"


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


@pytest.fixture
def studio_document(owner_client, monkeypatch):
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "other-team")
    store = rag_v2.get_store()
    store.put_text("demo-team", "sirius", "Sirius", f"Sirius 配置端口为 7410。{MARKER}")
    return store


def change_document(store, action):
    if action == "delete":
        assert store.delete("demo-team", "sirius")
    elif action == "replace":
        store.put_text("demo-team", "sirius", "Sirius", "Sirius 配置端口已更新为 7420。")


def cached_studio_query(store, monkeypatch, mode, provider, *, followup=False):
    if provider == "model":
        core = main.knowledge_core()
        model = Mock(model_name="fixture-model")
        queries = [QUERY["question"], MARKER] if followup else [QUERY["question"]]
        searches = [AIMessage(content="", tool_calls=[{"id": f"q{i}", "name": "search_knowledge",
                                                        "args": {"query": query}}])
                    for i, query in enumerate(queries)]
        model.bind_tools.return_value.invoke.side_effect = searches + [AIMessage(content=f"端口标记为 {MARKER}。[K1]")]
        monkeypatch.setattr(core, "answer_provider", lambda _: model.model_name)
        monkeypatch.setattr(core, "create_model", lambda: model)
    assert MARKER in str(store.search("demo-team", QUERY["question"], mode))
    cache = platform_cache.backend()
    read = cache.get
    hits = []

    def observe(key):
        raw = read(key)
        if key.startswith("wb:v2:retrieval:") and raw and MARKER in raw:
            hits.append(key)
        return raw

    monkeypatch.setattr(cache, "get", observe)
    return hits


def studio_scope():
    return {"type": "http", "http_version": "1.1", "server": ("test", 80), "client": ("localhost", 0),
            "scheme": "http", "method": "POST", "path": TASKS + "/stream", "query_string": b"",
            "headers": [(b"authorization", client.headers["authorization"].encode()),
                        (b"content-type", b"application/json")]}


async def stream_studio_query(query, send):
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": json.dumps(query).encode(), "more_body": False}
        await asyncio.Event().wait()

    await asyncio.wait_for(main.app(studio_scope(), receive, send), timeout=15)


def studio_event(message):
    body = message.get("body", b"").decode()
    if body.startswith("event: "):
        event, data = body.strip().split("\n", 1)
        return event.removeprefix("event: "), json.loads(data.removeprefix("data: "))


def paused_studio_stream(monkeypatch, query, pause_at, on_pause):
    # The ASGI send callback controls the actual reader. The real background producer
    # must finish committing and queueing the complete answer before the reader resumes.
    submit = studio_tasks._pool.submit
    workers, events = [], []

    def record_worker(*args, **kwargs):
        worker = submit(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(studio_tasks._pool, "submit", record_worker)

    async def send(message):
        if not (item := studio_event(message)):
            return
        events.append(item)
        if item[0] == pause_at:
            worker, = workers
            await asyncio.wrap_future(worker)
            await asyncio.to_thread(on_pause, events[0][1]["id"])

    asyncio.run(stream_studio_query(query, send))
    assert events[0][0] == "task" and events[-1][0] == "final"
    return events


def assert_invalid_result(result):
    assert result["refused"] and result["reason_code"] == "INVALID_CITATIONS"
    assert result["sources"] == [] and MARKER not in str(result)
    report = result["citation_check"]
    assert report["offsets"] == {} and report["coverage"] is None
    assert report["claim_count"] == report["unsupported_count"] == 0


def start_document_change(store, action):
    # A broken delivery lock must fail the test, not hang executor shutdown.
    finished = Future()

    def write():
        try:
            change_document(store, action)
        except Exception as exc:
            finished.set_exception(exc)
        else:
            finished.set_result(None)

    threading.Thread(target=write, daemon=True).start()
    return finished


def observe_document_commit(monkeypatch):
    committed = threading.Event()
    invalidate = rag_v2._deliver

    def after_commit(*args, **kwargs):
        # RagStore calls invalidation only after the document transaction commits.
        committed.set()
        return invalidate(*args, **kwargs)

    monkeypatch.setattr(rag_v2, "_deliver", after_commit)
    return committed


@pytest.mark.parametrize("target", ["retrieval", "final"])
@pytest.mark.parametrize("action", ["delete", "replace"])
def test_studio_change_after_encoding_before_asgi_send(studio_document, monkeypatch, target, action):
    committed = observe_document_commit(monkeypatch)
    encode = main.sse
    writers, sent = [], []

    def race_after_encoding(event, data):
        frame = encode(event, data)
        if event == target and not writers:
            assert MARKER in frame
            writers.append(start_document_change(studio_document, action))
            assert committed.wait(1)
        return frame

    async def send(message):
        already_committed = committed.is_set()
        if item := studio_event(message):
            sent.append((*item, already_committed))

    monkeypatch.setattr(main, "sse", race_after_encoding)
    asyncio.run(stream_studio_query(QUERY, send))
    writer, = writers
    writer.result(timeout=3)
    assert committed.is_set() and sent[-1][0] == "final"
    assert any(name == target and done for name, _, done in sent)
    for name, data, already_committed in sent:
        if already_committed:
            assert MARKER not in str(data)
            if name == "final":
                assert_invalid_result(data)
    history = client.get(TASKS + "/" + sent[0][1]["id"]).json()
    assert_invalid_result(history["result"])


@pytest.mark.parametrize("target", ["retrieval", "final"])
@pytest.mark.parametrize("pause", ["synchronous", "asynchronous"])
def test_studio_rechecks_after_framework_send_wrapper(studio_document, monkeypatch, target, pause):
    # Delay the framework's forwarding step, before the server's callback has
    # received the message. A document change here must win over the old frame.
    original = ServerErrorMiddleware.__call__
    dispatch = studio_tasks._EvidenceFrame.dispatch
    changed, callbacks, received = [], [], []

    async def delayed_forward(self, scope, receive, send):
        async def forward(message):
            item = studio_event(message)
            if item and item[0] == target and not changed:
                assert MARKER in str(item[1])
                writer = start_document_change(studio_document, "delete")
                if pause == "synchronous":
                    writer.result(timeout=3)
                else:
                    await asyncio.wait_for(asyncio.wrap_future(writer), timeout=3)
                changed.append(target)
            await send(message)

        await original(self, scope, receive, forward)

    async def observe(frame, message, send):
        callbacks.append(send)
        return await dispatch(frame, message, send)

    async def transport(message):
        item = studio_event(message)
        if item and changed:
            received.append(item)

    monkeypatch.setattr(ServerErrorMiddleware, "__call__", delayed_forward)
    monkeypatch.setattr(studio_tasks._EvidenceFrame, "dispatch", observe)
    asyncio.run(stream_studio_query(QUERY, transport))
    assert changed == [target] and received[0][0] == target
    assert MARKER not in str(received)
    assert_invalid_result(received[-1][1])
    assert callbacks and all(callback is transport for callback in callbacks)


@pytest.mark.parametrize("consumer", ["slow", "blocked", "cancel"])
def test_studio_pending_commit_does_not_wait_for_consumer(studio_document, monkeypatch, consumer):
    # The writer starts inside the final, locked version check. Its transaction
    # cannot commit before the transport receives this still-authorized frame.
    encode, check = main.sse, rag_v2.RagStore._current_chunks
    write = rag_v2._tenant_write
    committed = observe_document_commit(monkeypatch)
    encoded, attempted = threading.Event(), threading.Event()
    writers, delivered = [], []

    def mark_final(event, data):
        frame = encode(event, data)
        if event == "final":
            encoded.set()
        return frame

    def begin_write(*args, **kwargs):
        attempted.set()
        return write(*args, **kwargs)

    def race_after_check(self, *args, **kwargs):
        current = check(self, *args, **kwargs)
        if encoded.is_set() and kwargs.get("connection") is not None and not writers:
            writers.append(start_document_change(studio_document, "delete"))
            assert attempted.wait(.5)
            assert not committed.wait(.03)
        return current

    monkeypatch.setattr(main, "sse", mark_final)
    monkeypatch.setattr(rag_v2, "_tenant_write", begin_write)
    monkeypatch.setattr(rag_v2.RagStore, "_current_chunks", race_after_check)

    async def send(message):
        done = committed.is_set()
        item = studio_event(message)
        if not item or item[0] != "final":
            return
        delivered.append((done, item[1]))
        if consumer == "cancel":
            raise asyncio.CancelledError
        if consumer == "slow":
            assert await asyncio.to_thread(committed.wait, 1.5)
        else:
            # Simulate a synchronous transport stall, with a hard test deadline.
            assert committed.wait(1.5)

    try:
        asyncio.run(stream_studio_query(QUERY, send))
    except asyncio.CancelledError:
        assert consumer == "cancel"
    writer, = writers
    writer.result(timeout=3)
    (done, final), = delivered
    assert not done and MARKER in final["answer"] and not final["refused"]
    assert committed.is_set()


def test_studio_fails_closed_on_busy_sqlite_delivery_lock(studio_document, monkeypatch):
    # Use a separate database connection, so an in-process mutex alone cannot pass.
    encode = main.sse
    blocked, finished = threading.Event(), threading.Event()
    finals, acquired = [], []

    def hold_database():
        with studio_document.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            acquired.append(time.monotonic())
            blocked.set()
            finished.wait(5)

    def block_after_encoding(event, data):
        frame = encode(event, data)
        if event == "final" and not blocked.is_set():
            assert MARKER in frame
            threading.Thread(target=hold_database, daemon=True).start()
            assert blocked.wait(1)
        return frame

    async def send(message):
        item = studio_event(message)
        if item and item[0] == "final":
            assert time.monotonic() - acquired[0] < 2.5
            finals.append(item[1])
            finished.set()

    monkeypatch.setattr(main, "sse", block_after_encoding)
    try:
        asyncio.run(stream_studio_query(QUERY, send))
    finally:
        finished.set()
    assert blocked.is_set()
    final, = finals
    assert_invalid_result(final)
    start_document_change(studio_document, "delete").result(timeout=3)


def test_studio_writer_cannot_overtake_a_claimed_but_unsent_frame(studio_document, monkeypatch):
    claim = studio_tasks._EvidenceFrame._claim
    committed = observe_document_commit(monkeypatch)
    writers, received = [], []

    def delay_after_claim(frame):
        offered = claim(frame)
        if frame.event == "final" and offered:
            writers.append(start_document_change(studio_document, "delete"))
            # Simulate preemption after permission was granted but before send starts.
            committed.wait(.55)
        return offered

    async def send(message):
        done = committed.is_set()
        item = studio_event(message)
        if item and item[0] == "final":
            received.append((done, item[1]))

    monkeypatch.setattr(studio_tasks._EvidenceFrame, "_claim", delay_after_claim)
    asyncio.run(stream_studio_query(QUERY, send))
    writer, = writers
    writer.result(timeout=3)
    (done, result), = received
    if done:
        assert_invalid_result(result)
    else:
        assert not result["refused"] and MARKER in result["answer"]


def test_studio_expired_final_cannot_be_claimed_after_writer_commits(studio_document, monkeypatch):
    claim = studio_tasks._EvidenceFrame._claim
    committed = observe_document_commit(monkeypatch)
    delayed = []

    def delay_final(frame):
        if frame.event == "final":
            assert MARKER in frame.data["answer"]
            writer = start_document_change(studio_document, "delete")
            # Stall the event loop beyond the 200 ms handoff window. The DB
            # worker must release the lock independently before we try to claim.
            time.sleep(.25)
            writer.result(timeout=2)
            assert committed.is_set()
            delayed.append(frame.event)
        return claim(frame)

    monkeypatch.setattr(studio_tasks._EvidenceFrame, "_claim", delay_final)
    response = client.post(TASKS + "/stream", json=QUERY)
    response.raise_for_status()
    assert delayed == ["final"]
    final = response.text.split("event: final\ndata: ")[-1]
    assert MARKER not in final
    assert_invalid_result(json.loads(final))


@pytest.mark.parametrize("mode", ["bm25", "hybrid"])
@pytest.mark.parametrize("provider", ["local", "model"])
@pytest.mark.parametrize("action", ["delete", "replace", "unchanged"])
def test_studio_rechecks_enqueued_results_on_delivery_and_history(studio_document, monkeypatch, mode, provider, action):
    hits = cached_studio_query(studio_document, monkeypatch, mode, provider)

    def revoke_after_commit(task_id):
        with database() as conn:
            row = conn.execute("SELECT status, result_json FROM studio_tasks WHERE id=?", (task_id,)).fetchone()
        assert row[0] == "completed" and MARKER in row[1]
        assert hits
        change_document(studio_document, action)

    events = paused_studio_stream(monkeypatch, {**QUERY, "mode": mode}, "task", revoke_after_commit)
    assert any(name == "retrieval" for name, _ in events)
    final = events[-1][1]
    history = client.get(TASKS + "/" + events[0][1]["id"]).json()
    assert history["status"] == "completed"
    for payload in (events, history):
        assert "chunk_id" not in str(payload) and "versions" not in str(payload)
    if action == "unchanged":
        assert not final["refused"] and MARKER in final["answer"]
        assert final["model_calls"] == (2 if provider == "model" else 0)
        assert final["citation_check"]["offsets"] == {"K1": 0}
        assert history["result"] == final and history["sources"] == final["sources"]
    else:
        assert MARKER not in str(events)
        assert_invalid_result(final)
        assert MARKER not in str(history) and history["sources"] == []
        assert_invalid_result(history["result"])


@pytest.mark.parametrize("provider", ["local", "model"])
def test_studio_rechecks_final_after_retrieval_was_already_sent(studio_document, monkeypatch, provider):
    hits = cached_studio_query(studio_document, monkeypatch, "bm25", provider)
    events = paused_studio_stream(monkeypatch, QUERY, "retrieval", lambda _: change_document(studio_document, "delete"))
    sent = next(i for i, (name, _) in enumerate(events) if name == "retrieval")
    assert hits and MARKER in str(events[sent])
    assert MARKER not in str(events[sent + 1:])
    assert_invalid_result(events[-1][1])


def test_studio_revoked_derived_search_term_hidden_in_queued_events_and_history(studio_document, monkeypatch):
    hits = cached_studio_query(studio_document, monkeypatch, "bm25", "model", followup=True)
    events = paused_studio_stream(monkeypatch, QUERY, "task", lambda _: change_document(studio_document, "replace"))
    assert hits and events[-1][1]["search_count"] == 2
    assert MARKER not in str(events)
    assert_invalid_result(events[-1][1])
    history = client.get(TASKS + "/" + events[0][1]["id"]).json()
    assert MARKER not in str(history)
    assert_invalid_result(history["result"])


@pytest.mark.parametrize("action", ["delete", "replace"])
def test_studio_rechecks_before_persisting_completed_answer(studio_document, monkeypatch, action):
    persist = studio_tasks._persist
    revoked = []

    def before_write(keys, body):
        if body.status == "completed" and not revoked:
            assert MARKER in body.result.answer
            change_document(studio_document, action)
            revoked.append(keys["id"])
        return persist(keys, body)

    monkeypatch.setattr(studio_tasks, "_persist", before_write)
    response = client.post(TASKS + "/stream", json=QUERY)
    response.raise_for_status()
    assert revoked == [response.headers["x-task-id"]]
    with database() as conn:
        row = conn.execute("SELECT result_json, sources_json FROM studio_tasks WHERE id=?", revoked).fetchone()
    assert MARKER not in row[0] + row[1]
    assert_invalid_result(json.loads(row[0]))
    final = response.text.split("event: final\ndata: ")[-1]
    assert_invalid_result(json.loads(final))


@pytest.mark.parametrize("saved_by", ["server", "browser"])
def test_studio_history_checks_entire_version_even_when_excerpt_is_unchanged(studio_document, saved_by):
    response = client.post(TASKS + "/stream", json=QUERY)
    url = TASKS + "/" + response.headers["x-task-id"]
    detail = client.get(url).json()
    if saved_by == "browser":
        body = {k: detail[k] for k in ("title", "question", "status", "sources", "result", "steps")}
        saved = client.post(TASKS, json=body)
        saved.raise_for_status()
        url = TASKS + "/" + saved.json()["id"]
    previous = client.get(url).json()["result"]
    assert not previous["refused"] and MARKER in previous["answer"]
    source, = previous["sources"]
    parts = [source["excerpt"], "新版附录，正文片段完全保留。"]
    assert studio_document.put_parts("demo-team", "sirius", "Sirius", "\n".join(parts), parts) == source["source_id"]
    history = client.get(url).json()
    assert history["status"] == "completed" and history["sources"] == []
    assert MARKER not in str(history)
    assert_invalid_result(history["result"])


@pytest.mark.parametrize("changed", ["source_id", "title", "relative_path", "excerpt"])
def test_studio_legacy_history_requires_all_original_source_fields(studio_document, changed):
    response = client.post(TASKS + "/stream", json=QUERY)
    assert MARKER in response.text
    # Recreate a pre-upgrade snapshot with no corresponding version record.
    with database() as conn:
        conn.execute("""
            INSERT INTO studio_tasks(id,tenant,owner,title,question,status,result_json,sources_json,steps_json,
                                     created_at,updated_at)
            SELECT 'legacy',tenant,owner,title,question,status,result_json,sources_json,steps_json,created_at,updated_at
            FROM studio_tasks WHERE id=?
        """, (response.headers["x-task-id"],))
    before = client.get(TASKS + "/legacy").json()
    assert not before["result"]["refused"] and MARKER in before["result"]["answer"]
    old, = before["sources"]
    current = {**old, changed: "new-" + old[changed]}
    studio_document.put_parts("demo-team", "sirius", current["title"], current["excerpt"], [current["excerpt"]],
                              relative_path=current["relative_path"], source_id=current["source_id"])
    legacy = client.get(TASKS + "/legacy").json()
    assert legacy["status"] == "completed" and legacy["sources"] == []
    assert MARKER not in str(legacy)
    assert_invalid_result(legacy["result"])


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
        started = asyncio.Event()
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

        await asyncio.wait_for(main.app(studio_scope(), receive, send), timeout=5)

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
