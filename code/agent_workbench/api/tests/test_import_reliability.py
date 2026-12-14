"""Exercise imports through signed HTTP requests and separate queue / document databases."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import SQLAlchemyError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import app
import platform_jobs as jobs
from platform_storage import database
import rag_providers
import rag_sources
import rag_v2

client = TestClient(app)
DOCUMENT = {"title": "运行手册", "content": "Heathrow 配置 9918。"}
IMPORTS = "/api/imports"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch, owner_client):
    for key in ("WORKBENCH_DATABASE_URL", "WORKBENCH_EMBEDDING_API_KEY", "WORKBENCH_RERANK_API_KEY",
                "WORKBENCH_MODEL_PRESET", "WORKBENCH_PRODUCTION"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path / "rag"))


def test_simultaneous_idempotency_replays_and_conflicts(monkeypatch):
    headers = {"Idempotency-Key": "operation-35"}
    index = Mock(wraps=jobs.index_text)
    monkeypatch.setattr(jobs, "index_text", index)
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: client.post(IMPORTS, headers=headers, json=DOCUMENT), range(4)))
    assert {response.status_code for response in responses} == {202}
    assert len({response.json()["id"] for response in responses}) == 1
    done = client.post(IMPORTS, headers=headers, json=DOCUMENT).json()
    assert done["status"] == "succeeded" and done["attempts"] == 1
    assert "content" not in done
    assert client.post(IMPORTS, headers=headers, json={**DOCUMENT, "content": "修改"}).status_code == 409
    assert index.call_count == 1 and rag_v2.get_store().counts("demo-team") == (1, 1)
    with database() as conn:
        assert conn.execute("SELECT content FROM imports").fetchone()[0] == DOCUMENT["content"]
        conn.execute("UPDATE imports SET updated_at=1")
    jobs._purge_finished()
    assert client.get(IMPORTS + "/" + done["id"]).status_code == 404
    with database() as conn:
        assert conn.execute("SELECT count(*) FROM import_runs").fetchone()[0] == 0


def test_legacy_purge_grace_is_fixed_and_does_not_extend_new_jobs(monkeypatch):
    now = 2 * jobs.RETENTION_SECONDS
    monkeypatch.setenv("WORKBENCH_LEGACY_IMPORT_PURGE_AFTER", str(now + 60))
    monkeypatch.setattr(jobs, "time", SimpleNamespace(time=lambda: now))
    with database() as conn:
        conn.executemany("""INSERT INTO imports(id,tenant,owner,title,content,status,progress,updated_at)
                            VALUES (?,'test','member','title','body',?,100,1)""",
                         [("legacy", "succeeded"), ("current", "failed"), ("pending", "queued")])
        conn.execute("INSERT INTO import_runs(job_id) VALUES ('current')")
    jobs._purge_finished()
    with database() as conn:
        assert {row[0] for row in conn.execute("SELECT id FROM imports")} == {"legacy", "pending"}
    now += 60
    jobs._purge_finished()
    with database() as conn:
        assert [row[0] for row in conn.execute("SELECT id FROM imports")] == ["pending"]


def test_retry_backoff_owner_boundaries_and_manual_recovery(monkeypatch, tmp_path, regression_account):
    now = 5000
    monkeypatch.setattr(jobs, "time", SimpleNamespace(time=lambda: now))
    fail = Mock(side_effect=RuntimeError("sensitive provider response"))
    with monkeypatch.context() as fault:
        fault.setattr(jobs, "index_text", fail)
        job = client.post(IMPORTS, json=DOCUMENT).json()["id"]
        url = IMPORTS + "/" + job
        for attempt, delay in ((1, 5), (2, 10)):
            status = client.get(url).json()
            assert status["status"] == "queued" and status["attempts"] == attempt
            assert status["next_retry_at"] == now + delay
            assert status["error_code"] == "INDEX_FAILED" and not status["retryable"]
            assert client.post(url + "/retry").status_code == 409
            now += delay - 1
            jobs.drain()
            assert fail.call_count == attempt
            now += 1
            jobs.drain()
        failure = client.get(url)
        assert "sensitive" not in failure.text
        status = failure.json()
        assert status["status"] == "failed" and status["retryable"] and status["error"]
        assert client.get(IMPORTS).json()["items"] == [status]
        assert status["attempts"] == status["max_attempts"] == fail.call_count == 3
        assert client.post(IMPORTS, json=DOCUMENT).json() == status
    # An authenticated user in the same tenant, a different tenant and a guest cannot retry.
    password, account = regression_account
    others = [{**account, "username": name, "tenant": tenant} for name, tenant in
              (("neighbor", account["tenant"]), ("outsider", "other-team"))]
    (tmp_path / "accounts.json").write_text(json.dumps([account, *others]), encoding="utf8")
    for other in others:
        token = client.post("/api/auth/login", json={"username": other["username"], "password": password}).json()
        headers = {"Authorization": "Bearer " + token["access_token"]}
        assert client.get(IMPORTS, headers=headers).json()["items"] == []
        assert client.get(url, headers=headers).status_code == 404
        assert client.post(url + "/retry", headers=headers).status_code == 404
    guest = {"Authorization": "Bearer " + client.post("/api/auth/guest").json()["access_token"]}
    assert client.get(IMPORTS, headers=guest).status_code == 403
    assert client.post(url + "/retry", headers=guest).status_code == 403
    assert client.post(url + "/retry").status_code == 202
    done = client.get(url).json()
    assert done["status"] == "succeeded" and not done["error"] and done["attempts"] == 1
    assert client.post(url + "/retry").status_code == 409
    assert rag_v2.get_store().read_source("demo-team", done["source_id"])["content"] == DOCUMENT["content"]


def test_history_preserves_active_tasks_and_paginates_without_exposing_content(monkeypatch):
    first = client.post(IMPORTS, json=DOCUMENT).json()
    monkeypatch.setattr(jobs, "drain", lambda: None)
    second = client.post(IMPORTS, json={**DOCUMENT, "title": "待处理"}).json()
    page = client.get(IMPORTS, params={"limit": 1})
    assert page.json() == {"items": [second], "has_more": True, "retention_days": 7}
    assert "content" not in page.text and DOCUMENT["content"] not in page.text
    page = client.get(IMPORTS, params={"limit": 1, "offset": 1}).json()
    assert page["items"][0]["id"] == first["id"] and not page["has_more"]
    assert page["items"][0]["status"] == "succeeded"
    assert client.get(IMPORTS, params={"limit": 101}).status_code == 422
    assert client.get(IMPORTS, params={"offset": -1}).status_code == 422


def test_pasting_a_removed_document_creates_one_new_task_and_keeps_history():
    job = client.post(IMPORTS, json=DOCUMENT).json()["id"]
    old = client.get(f"{IMPORTS}/{job}").json()
    assert client.delete("/api/rag/documents/" + old["source_id"]).status_code == 200
    new = client.post(IMPORTS, json=DOCUMENT).json()["id"]
    assert new != job
    assert client.post(IMPORTS, json=DOCUMENT).json()["id"] == new
    assert {row["id"] for row in client.get(IMPORTS).json()["items"]} == {job, new}
    assert rag_v2.get_store().counts("demo-team") == (1, 1)


def test_worker_reclaims_after_last_commit_without_reindexing(monkeypatch):
    with monkeypatch.context() as fault:
        fault.setattr(jobs, "_finish", Mock(side_effect=RuntimeError("interrupted acknowledgement")))
        job = client.post(IMPORTS, json=DOCUMENT).json()["id"]
    assert client.get(IMPORTS + "/" + job).json()["status"] == "running"
    assert rag_v2.get_store().counts("demo-team") == (1, 1)
    with database() as conn:
        conn.execute("UPDATE imports SET updated_at=1")
        conn.execute("UPDATE import_runs SET attempts=?", (jobs.MAX_ATTEMPTS,))
    monkeypatch.setattr(jobs, "index_text", lambda *args: pytest.fail("document already committed"))
    jobs.drain()
    done = client.get(IMPORTS + "/" + job).json()
    assert done["status"] == "succeeded" and done["source_id"] and done["attempts"] == jobs.MAX_ATTEMPTS


def _unacknowledged_import(monkeypatch, headers=None):
    with monkeypatch.context() as fault:
        fault.setattr(jobs, "_finish", Mock(side_effect=RuntimeError("lost acknowledgement")))
        job = client.post(IMPORTS, json=DOCUMENT, headers=headers).json()["id"]
    assert client.get(f"{IMPORTS}/{job}").json()["status"] == "running"
    source = rag_v2.digest("demo-team", "import:" + job)[:24]
    assert rag_v2.get_store().read_source("demo-team", source)["content"] == DOCUMENT["content"]
    return job, "/api/rag/documents/" + source


def test_delete_before_ack_prevents_reclaim_and_allows_fresh_paste(monkeypatch):
    job, path = _unacknowledged_import(monkeypatch)
    assert client.delete(path).status_code == 200
    with database() as conn:
        conn.execute("UPDATE imports SET updated_at=1")
    jobs.drain()
    assert rag_v2.get_store().counts("demo-team") == (0, 0)
    done = client.get(f"{IMPORTS}/{job}").json()
    assert done["status"] == "succeeded" and done["source_id"] == path.split("/")[-1]
    assert not done["retryable"] and done["attempts"] == 1
    assert client.post(f"{IMPORTS}/{job}/retry").status_code == 409
    fresh = client.post(IMPORTS, json=DOCUMENT).json()["id"]
    assert fresh != job and client.post(IMPORTS, json=DOCUMENT).json()["id"] == fresh
    assert rag_v2.get_store().counts("demo-team") == (1, 1)


@pytest.mark.parametrize("state", ["queued", "failed", "retry_in_flight"])
def test_delete_fences_retries_after_commit_and_failed_reconciliation(monkeypatch, state):
    headers = {"Idempotency-Key": "replay-after-delete"}
    index = jobs.index_text

    def lose_result(*args):
        index(*args)
        raise RuntimeError("response lost")

    with monkeypatch.context() as fault:
        fault.setattr(jobs, "index_text", lose_result)
        fault.setattr(jobs, "_committed_source", Mock(side_effect=RuntimeError("read unavailable")))
        if state != "queued":
            fault.setattr(jobs, "MAX_ATTEMPTS", 1)
        job = client.post(IMPORTS, json=DOCUMENT, headers=headers).json()["id"]
    url = f"{IMPORTS}/{job}"
    source = rag_v2.digest("demo-team", "import:" + job)[:24]
    status = client.get(url).json()
    assert status["status"] == ("queued" if state == "queued" else "failed")
    assert status["error_code"] == "INDEX_FAILED"
    path = "/api/rag/documents/" + source
    if state == "retry_in_flight":
        started, release = threading.Event(), threading.Event()

        def slow_index(*args):
            started.set()
            assert release.wait(10)
            return index(*args)

        monkeypatch.setattr(jobs, "index_text", slow_index)
        with ThreadPoolExecutor(max_workers=1) as pool:
            late = pool.submit(client.post, url + "/retry")
            try:
                assert started.wait(10)
                assert client.delete(path).status_code == 200
            finally:
                release.set()
            assert late.result().status_code == 202
    else:
        assert client.delete(path).status_code == 200
    done = client.get(url).json()
    assert done["status"] == "succeeded" and done["source_id"] == source
    assert done["next_retry_at"] is None and done["error_code"] is None
    assert client.post(url + "/retry").status_code == 409
    assert client.post(IMPORTS, json=DOCUMENT, headers=headers).json() == done
    assert rag_v2.get_store().counts("demo-team") == (0, 0)


def test_delete_legacy_import_needs_no_run_record_or_retained_body(monkeypatch):
    job, path = _unacknowledged_import(monkeypatch)
    with database() as conn:
        conn.execute("DELETE FROM import_runs")
        conn.execute("UPDATE imports SET content=''")
    assert client.delete(path).status_code == 200
    with database() as conn:
        row = conn.execute("SELECT status,lease,content FROM imports WHERE id=?", (job,)).fetchone()
        assert tuple(row) == ("succeeded", None, "")
        assert conn.execute("SELECT count(*) FROM import_runs").fetchone()[0] == 0


def test_delete_scope_and_failed_queue_commit_preserve_original(monkeypatch, tmp_path, regression_account):
    job, path = _unacknowledged_import(monkeypatch)
    store = rag_v2.get_store()
    assert client.delete(path, params={"version": "stale"}).status_code == 409
    # Another tenant can have a document with the same internal ID.
    other = store.put_text("other-team", "import:" + job, **DOCUMENT)
    assert client.delete("/api/rag/documents/" + other).status_code == 404
    # Delete that other tenant's row through an authorized catalog request.
    # A queue update by job ID alone would incorrectly settle the first tenant.
    password, account = regression_account
    outsider = {**account, "username": "outsider", "tenant": "other-team"}
    (tmp_path / "accounts.json").write_text(json.dumps([account, outsider]), encoding="utf8")
    token = client.post("/api/auth/login", json={"username": "outsider", "password": password}).json()
    headers = {"Authorization": "Bearer " + token["access_token"]}
    assert client.delete("/api/rag/documents/" + other, headers=headers).status_code == 200
    assert client.get(f"{IMPORTS}/{job}").json()["status"] == "running"
    with database() as conn:
        conn.execute("""CREATE TRIGGER reject_ack BEFORE UPDATE ON imports
                        BEGIN SELECT RAISE(ABORT, 'queue unavailable'); END""")
    assert client.delete(path).status_code == 503
    assert store.counts("demo-team") == (1, 1)
    with database() as conn:
        conn.execute("DROP TRIGGER reject_ack")
    assert client.delete(path).status_code == 200
    assert store.counts("demo-team") == (0, 0)


def test_lost_delete_response_cannot_reopen_job(monkeypatch):
    job, path = _unacknowledged_import(monkeypatch)
    delete = rag_v2.RagStore.delete

    def lose_response(*args, **kwargs):
        assert delete(*args, **kwargs)
        raise RuntimeError("interrupted after commit")

    monkeypatch.setattr(rag_v2.RagStore, "delete", lose_response)
    assert client.delete(path).status_code == 503
    with database() as conn:
        conn.execute("UPDATE imports SET updated_at=1")
    assert not jobs._work_one()
    assert client.get(f"{IMPORTS}/{job}").json()["status"] == "succeeded"
    assert rag_v2.get_store().counts("demo-team") == (0, 0)


def test_reclaimed_worker_cannot_commit_a_late_embedding(monkeypatch):
    with monkeypatch.context() as pause:
        pause.setattr(jobs, "drain", lambda: None)
        job = client.post(IMPORTS, json=DOCUMENT).json()["id"]
    started, release = threading.Event(), threading.Event()
    embed = rag_providers.FeatureHash.embed

    def slow(self, texts):
        if started.is_set():
            raise ValueError("tenant_chunk_limit_exceeded")
        started.set()
        assert release.wait(10)
        return embed(self, texts)

    monkeypatch.setattr(rag_providers.FeatureHash, "embed", slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        late = pool.submit(jobs._work_one)
        try:
            assert started.wait(10)
            with database() as conn:
                conn.execute("UPDATE imports SET updated_at=1")
            assert jobs._work_one()
        finally:
            release.set()
        assert late.result()
    status = client.get(IMPORTS + "/" + job).json()
    assert status["status"] == "failed" and status["error_code"] == "TENANT_CHUNK_LIMIT_EXCEEDED"
    assert status["attempts"] == 2 and status["retryable"]
    assert rag_v2.get_store().counts("demo-team") == (0, 0)


def test_polling_survives_unavailable_maintenance_dependencies(monkeypatch):
    failed = Mock(side_effect=RuntimeError("unavailable"))
    drained = threading.Event()
    monkeypatch.setattr(jobs, "purge_expired_memories", failed)
    monkeypatch.setattr(rag_v2, "retry_invalidations", failed)
    monkeypatch.setattr(jobs, "drain", drained.set)

    async def run():
        async with jobs.worker_lifespan(None):
            assert await asyncio.to_thread(drained.wait, 5)

    asyncio.run(run())
    assert failed.call_count == 2


def test_sample_retry_reports_kept_versions_and_can_target_one_file(tmp_path, monkeypatch):
    monkeypatch.setattr(rag_sources, "SAMPLE_DIR", tmp_path)
    quickstart, config = tmp_path / "quickstart.md", tmp_path / "config.txt"
    quickstart.write_text("original_mark", encoding="utf8")
    config.write_text(" ", encoding="utf8")
    endpoint = "/api/rag/import"
    first = client.post(endpoint).json()
    assert first["count"] == 1 and len(first["file_errors"]) == 2
    assert all(not item["previous_retained"] for item in first["file_errors"])
    quickstart.write_text(" ", encoding="utf8")
    config.write_text("new_mark", encoding="utf8")
    monkeypatch.setattr(rag_v2, "MAX_TENANT_CHUNKS", 1)
    failed = client.post(endpoint, json={"file_names": ["quickstart.md", "config.txt"]}).json()
    assert failed["count"] == 0
    assert [(item["code"], item["previous_retained"]) for item in failed["file_errors"]] == [
        ("EMPTY_CONTENT", True), ("TENANT_CHUNK_LIMIT_EXCEEDED", False)]
    assert rag_v2.get_store().search("demo-team", "original_mark", "bm25")
    monkeypatch.setattr(rag_v2, "MAX_TENANT_CHUNKS", 2)
    result = client.post(endpoint, json={"file_names": ["config.txt"]}).json()
    assert result["count"] == 1 and not result["file_errors"]
    assert result["documents"][0]["page_content"] == "new_mark"
    for invalid in ([], ["../quickstart.md"], ["unknown.md"]):
        assert client.post(endpoint, json={"file_names": invalid}).status_code == 422


def test_reuse_read_error_stays_with_its_file(tmp_path, monkeypatch):
    monkeypatch.setattr(rag_sources, "SAMPLE_DIR", tmp_path)
    (tmp_path / "quickstart.md").write_text("keep_me", encoding="utf8")
    endpoint = "/api/rag/import"
    assert client.post(endpoint, json={"file_names": ["quickstart.md"]}).json()["count"] == 1
    (tmp_path / "config.txt").write_text("second_document", encoding="utf8")
    monkeypatch.setattr(rag_v2.RagStore, "read_parts", Mock(side_effect=SQLAlchemyError("private detail")))
    response = client.post(endpoint, json={"file_names": ["quickstart.md", "config.txt"]})
    assert response.status_code == 200 and "private detail" not in response.text
    assert [doc["page_content"] for doc in response.json()["documents"]] == ["second_document"]
    error, = response.json()["file_errors"]
    assert error["code"] == "INDEX_FAILED" and error["previous_retained"]
    assert rag_v2.get_store().search("demo-team", "keep_me", "bm25")
