"""Cross-layer checks against temporary SQL databases and signed API sessions."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
from threading import Barrier
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import platform_cache as cache
import platform_storage
import rag_providers
import rag_v2

client = TestClient(main.app)
TENANT = "demo-team"


@pytest.fixture
def store(tmp_path, monkeypatch):
    for key in ("WORKBENCH_REDIS_URL", "WORKBENCH_PRODUCTION", "WORKBENCH_MODEL_PRESET",
                "WORKBENCH_EMBEDDING_API_KEY", "WORKBENCH_RERANK_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", "sqlite:///" + (tmp_path / "rag.sqlite3").as_posix())
    monkeypatch.setenv("WORKBENCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", TENANT)
    cache._backend.cache_clear()
    return rag_v2.get_store()


def pending(store):
    with store.engine.connect() as conn:
        return dict(conn.execute(sa.select(rag_v2.invalidations.c.tenant, rag_v2.invalidations.c.generation)).all())


def test_scope_switch_blocks_warm_cache_titles_vectors_practice_and_originals(
        store, owner_client, monkeypatch, tmp_path, regression_account):
    core = main.knowledge_core()
    monkeypatch.setattr(core, "VAULT_ROOT", tmp_path)
    folder = tmp_path / "02-Concepts"
    folder.mkdir()
    note = folder / "OnlyTitle.md"
    note.write_text("vault_only_marker sharedterm", encoding="utf-8")
    vault_id = core.source_id(note)
    uploaded = store.put_text(TENANT, "own", "上传", "upload_only_marker sharedterm")
    other = store.put_text("team-b", "private", "私有", "private_only_marker")
    retrievers = [core.persistent_index(TENANT, mode, {}) for mode in ("bm25", "hybrid")]
    original = "/api/knowledge/source/"
    assert client.get(original + vault_id).status_code == 200
    assert client.get(original + other).status_code == 404
    for retriever in retrievers:
        for term in ("OnlyTitle", "vault_only_marker"):
            assert retriever.search(term)[0]["source_id"] == vault_id
            with monkeypatch.context() as hit:
                hit.setattr(retriever.store, "_search", Mock(side_effect=AssertionError("cache miss")))
                assert retriever.search(term)[0]["source_id"] == vault_id
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "team-b")
    for retriever in retrievers:
        for term in ("OnlyTitle", "vault_only_marker"):
            assert retriever.search(term) == []
            # Even a stale caller passing the old allowlist cannot override the current tenant.
            assert store.search(TENANT, term, retriever.mode, vault_ids={vault_id}) == []
        assert retriever.search("upload_only_marker")[0]["source_id"] == uploaded
        assert retriever.search("private_only_marker") == []
    rank = Mock(wraps=store.reranker.rank)
    monkeypatch.setattr(store.reranker, "rank", rank)
    assert store.search(TENANT, "sharedterm", vault_ids={vault_id})[0]["source_id"] == uploaded
    rank.assert_called_once_with("sharedterm", ["upload_only_marker sharedterm"])
    assert [row["source_id"] for row in store.practice_chunks(TENANT)] == [uploaded]
    monkeypatch.setattr(core, "create_model", Mock(side_effect=AssertionError("no authorized evidence")))
    practice = client.post("/api/practice/questions", json={"topic": "vault_only_marker"})
    assert practice.status_code == 422 and practice.json()["error"]["code"] == "PRACTICE_NO_EVIDENCE"
    assert client.get(original + vault_id).status_code == 404
    assert store.read_parts(TENANT, "vault:" + vault_id, vault_ids={vault_id}) == []
    assert client.get(original + uploaded).status_code == 200
    assert client.get("/api/knowledge/status").json()["stored_document_count"] == 1
    response = client.post("/api/knowledge/stream", json={"question": "vault_only_marker"})
    assert "INSUFFICIENT_EVIDENCE" in response.text and vault_id not in response.text
    assert store.counts(TENANT) == (2, 2)  # Revocation needs no destructive cleanup.
    password, account = regression_account
    other_account = {**account, "username": "reader-b", "tenant": "team-b"}
    Path(os.environ["WORKBENCH_ACCOUNTS_FILE"]).write_text(json.dumps([account, other_account]), encoding="utf-8")
    token = client.post("/api/auth/login", json={"username": "reader-b", "password": password}).json()["access_token"]
    headers = {"Authorization": "Bearer " + token}
    # Transferring access alone cannot trigger a background import from a question.
    assert vault_id not in client.post("/api/knowledge/stream", json={"question": "vault_only_marker"}, headers=headers).text
    assert client.post("/api/knowledge/sync", headers=headers).status_code == 202
    assert vault_id in client.post("/api/knowledge/stream", json={"question": "vault_only_marker"}, headers=headers).text
    assert client.get(original + uploaded, headers=headers).status_code == 404
    assert client.get(original + other, headers=headers).status_code == 200


def test_atomic_tenant_capacity_rejects_growth_and_allows_shrinking(store, monkeypatch):
    monkeypatch.setattr(rag_v2, "MAX_TENANT_CHUNKS", 3)
    first = store.put_parts("a", "one", "first", "stable item", ["stable", "item"])
    store.put_text("a", "two", "second", "another")
    store.put_text("b", "one", "other tenant", "private")
    assert store.search("a", "stable")[0]["source_id"] == first
    with pytest.raises(ValueError, match="tenant_chunk_limit_exceeded"):
        store.put_text("a", "three", "third", "overflow")
    with pytest.raises(ValueError, match="tenant_chunk_limit_exceeded"):
        store.put_parts("a", "one", "changed", "too many pieces", ["too", "many", "pieces"])
    assert store.read_source("a", first)["content"] == "stable item"
    assert store.counts("a") == (2, 3) and store.counts("b") == (1, 1)
    assert store.search("a", "stable")[0]["source_id"] == first
    assert store.search("a", "overflow") == [] and not pending(store)
    assert store.put_text("a", "one", "first", "shorter") == first
    store.put_text("a", "three", "third", "fits")
    assert store.counts("a") == (3, 3)
    assert store.search("a", "shorter")[0]["source_id"] == first


def test_competing_writers_on_independent_engines_cannot_both_take_last_slot(store, monkeypatch):
    monkeypatch.setattr(rag_v2, "MAX_TENANT_CHUNKS", 2)
    store.put_text("a", "base", "existing", "original")
    second = rag_v2.RagStore(rag_v2.create_engine(str(store.engine.url)), *rag_providers.providers(True))
    barrier = Barrier(2, timeout=10)

    def write(pair):
        writer, name = pair
        embed = writer.embedding.embed

        def simultaneous(texts):
            result = embed(texts)
            barrier.wait()
            return result

        with monkeypatch.context() as local:
            local.setattr(writer.embedding, "embed", simultaneous)
            try:
                writer.put_text("a", name, name, name)
                return "stored"
            except ValueError as exc:
                return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(write, [(store, "first"), (second, "second")]))
    assert sorted(result) == ["stored", "tenant_chunk_limit_exceeded"]
    assert store.counts("a") == (2, 2) and store.search("a", "original")
    second.engine.dispose()


def test_failed_outbox_insert_rolls_back_document_replacement(store, monkeypatch):
    source = store.put_text("a", "one", "first", "original")
    monkeypatch.setattr(rag_v2, "_enqueue_invalidation", Mock(side_effect=RuntimeError("interrupted")))
    with pytest.raises(RuntimeError, match="interrupted"):
        store.put_text("a", "one", "first", "replacement")
    assert store.read_source("a", source)["content"] == "original"
    assert store.search("a", "original") and not store.search("a", "replacement")
    assert not pending(store)


def test_job_reconciles_uncertain_result_after_commit(store, owner_client, monkeypatch):
    import platform_jobs

    write = platform_jobs.index_text

    def lose_ack(*args):
        write(*args)
        raise RuntimeError("result lost after commit")

    monkeypatch.setattr(platform_jobs, "index_text", lose_ack)
    job = client.post("/api/imports", json={"title": "handbook", "content": "already committed"}).json()
    done = client.get("/api/imports/" + job["id"]).json()
    assert done["status"] == "succeeded" and done["attempts"] == 1
    assert store.read_source(TENANT, done["source_id"])["content"] == "already committed"
    assert store.counts(TENANT) == (1, 1)


def test_committed_import_survives_redis_failure_and_recovers_once(store, owner_client, monkeypatch):
    body = {"title": "手册", "content": "committed_marker"}
    headers = {"Idempotency-Key": "replay-one"}
    with monkeypatch.context() as failure:
        invalidate = Mock(side_effect=cache.BackendUnavailable("redis unavailable"))
        failure.setattr(cache, "invalidate", invalidate)
        first = client.post("/api/imports", json=body, headers=headers)
        assert first.status_code == 202
        job = first.json()["id"]
        done = client.get("/api/imports/" + job).json()
        assert done["status"] == "succeeded" and done["error_code"] is None and done["progress"] == 100
        assert client.post("/api/imports", json=body, headers=headers).json() == done
        invalidate.assert_called_once_with(TENANT)
        with platform_storage.database() as conn:
            assert conn.execute("SELECT content FROM imports WHERE id=?", (job,)).fetchone()[0] == body["content"]
        assert store.read_source(TENANT, done["source_id"])["content"] == body["content"]
        assert store.counts(TENANT) == (1, 1) and set(pending(store)) == {TENANT}
        assert rag_v2.retry_invalidations() == 0
    # Process-local state is lost, the durable pending generation is not.
    rag_v2._engine.cache_clear()
    recovered = rag_v2.get_store()
    assert rag_v2.retry_invalidations() == 1 and rag_v2.retry_invalidations() == 0
    assert not pending(recovered) and cache.backend().get(cache.cache_key("generation", TENANT))
    assert recovered.search(TENANT, "committed_marker")[0]["source_id"] == done["source_id"]
    assert client.get("/api/imports/" + job).json() == done


def test_older_ack_cannot_drop_newer_invalidation_or_return_stale_results(store, monkeypatch):
    store.put_text("a", "one", "first", "old_version")
    assert store.search("a", "old_version")
    with monkeypatch.context() as failure:
        failure.setattr(cache, "invalidate", Mock(side_effect=cache.BackendUnavailable()))
        store.put_text("a", "one", "first", "new_version")
        old_generation = pending(store)["a"]
        assert store.search("a", "old_version") == [] and store.search("a", "new_version")
        store.delete("a", "one")
        assert store.search("a", "new_version") == []
    assert rag_v2._deliver(store.engine, "a", old_generation)
    assert pending(store)["a"] != old_generation
    assert rag_v2.retry_invalidations() == 1 and not pending(store)


def test_cache_degrades_only_for_retrieval_and_keeps_quotas_closed(store, owner_client, monkeypatch):
    source = store.put_text(TENANT, "one", "document", "lookup")
    user_query = {"question": "lookup"}
    guest_token = client.post("/api/auth/guest").json()["access_token"]
    guest = {"Authorization": "Bearer " + guest_token}
    unavailable = Mock(side_effect=cache.BackendUnavailable("sensitive backend detail"))
    backend = cache.backend()
    for operation in ("get", "set", "count"):
        monkeypatch.setattr(backend, operation, unavailable)
    assert store.search(TENANT, "lookup")[0]["source_id"] == source
    for response in (
        client.post("/api/auth/guest"),
        client.post("/api/auth/login", json={"username": "test", "password": "test"}),
        client.post("/api/knowledge/stream", headers=guest, json=user_query),
        client.post("/api/knowledge/stream", json=user_query),
    ):
        assert response.status_code == 503 and "sensitive" not in response.text
    assert client.post("/api/imports", headers=guest).status_code == 403


@pytest.mark.parametrize("failed", ["database", "state", "cache"])
def test_health_separates_liveness_from_dependency_failures(store, monkeypatch, failed):
    assert client.get("/api/health/ready").status_code == 200
    failure = Mock(side_effect=RuntimeError("private connection detail"))
    target, name = {"database": (store.engine, "connect"), "state": (platform_storage, "database"),
                    "cache": (cache.backend(), "ping")}[failed]
    monkeypatch.setattr(target, name, failure)
    assert client.get("/api/health/live").json() == {"status": "ok"}
    failure.assert_not_called()
    response = client.get("/api/health/ready")
    assert response.status_code == 503 and "private" not in response.text
    assert response.json() == {"status": "not_ready",
                               "checks": {key: key != failed for key in ("database", "state", "cache")}}
    assert client.get("/api/health/other").status_code == 401
