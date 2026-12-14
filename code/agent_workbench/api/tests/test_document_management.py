"""HTTP tests use the bundled text PDF and temporary tenant catalogs only."""
from pathlib import Path
import sys
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import rag_documents
import rag_providers
import rag_sources
import rag_v2

client = TestClient(main.app)
DOCS = "/api/rag/documents"
SYNC = "/api/knowledge/sync"
TEAM = "demo-team"


@pytest.fixture
def store(owner_client, monkeypatch, tmp_path):
    for name in ("WORKBENCH_PRODUCTION", "WORKBENCH_MODEL_PRESET", "WORKBENCH_EMBEDDING_API_KEY",
                 "WORKBENCH_RERANK_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", "sqlite:///" + (tmp_path / "docs.db").as_posix())
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", TEAM)
    monkeypatch.setattr(main.knowledge_core(), "VAULT_ROOT", tmp_path / "notes")
    return rag_v2.get_store()


def upload(*files, versions=(), status=200):
    parts = [("files", file) for file in files]
    parts.extend(("versions", (None, version)) for version in versions)
    response = client.post(DOCS, files=parts)
    assert response.status_code == status
    return response.json()


def test_real_files_isolate_invalid_and_preserve_replaced_version(store):
    pdf = (rag_sources.SAMPLE_DIR / "handover.pdf").read_bytes()
    files = [
        ("手册.md", "部署方法\nrelease_marker", "text/markdown"),
        ("空白.txt", " \n ", "text/plain"),
        ("note.txt", b"\xef\xbb\xbfalpha_marker", "text/plain"),
        ("damaged.pdf", b"%PDF-bad", "application/pdf"),
        ("handover.PDF", pdf, "application/pdf"),
        ("HANDOVER.pdf", pdf, "application/pdf"),
        ("../malformed.txt", "bad", "text/plain"),
        ("bad.txt", b"\xff", "text/plain"),
    ]
    result = upload(*files)
    assert [e["code"] for e in result["file_errors"]] == [
        "EMPTY_CONTENT", "PARSE_FAILED", "DUPLICATE_NAME", "INVALID_NAME", "PARSE_FAILED"]
    assert [r["file_name"] for r in result["items"]] == ["手册.md", "note.txt", "handover.PDF"]
    assert store.search(TEAM, "HANDOVER_READY", "bm25")
    listing = client.get(DOCS).json()
    assert listing["document_count"] == 3
    assert listing["chunk_count"] == store.counts(TEAM)[1]
    assert listing["size_bytes"] == sum(row["size_bytes"] for row in listing["items"])
    doc = next(r for r in listing["items"] if r["file_type"] == "md")
    assert doc["origin"] == "file" and doc["size_bytes"] == len(files[0][1].encode())
    assert doc["file_bytes"] == doc["size_bytes"] and len(doc["version"]) == 64
    assert "release_marker" not in str(listing)
    result = upload(("手册.md", b"\x00", "text/plain"), ("note.txt", pdf, "text/plain"),
                    ("bad.md", b"plain", "application/pdf"), ("other.md", "next_marker", "text/plain"))
    assert len(result["items"]) == 1 and len(result["file_errors"]) == 3
    assert result["file_errors"][0]["previous_retained"]
    assert store.search(TEAM, "release_marker") and store.search(TEAM, "next_marker")
    changed = upload(("手册.md", "updated_only", "text/plain"), versions=[doc["version"]])["items"][0]
    assert changed["source_id"] == doc["source_id"] and not store.search(TEAM, "release_marker")
    url = DOCS + "/" + doc["source_id"]
    assert client.delete(url, params={"version": doc["version"]}).status_code == 409
    assert client.post(url + "/reindex", params={"version": doc["version"]}).status_code == 409
    assert store.search(TEAM, "updated_only")


def test_old_page_cannot_replace_newer_upload_or_recreate_deleted_file(store):
    initial = ("manual.md", "original_marker", "text/plain")
    newer = ("manual.md", "newer_marker", "text/plain")
    source = upload(initial)["items"][0]["source_id"]
    version = client.get(DOCS).json()["items"][0]["version"]
    assert upload(initial)["items"][0]["source_id"] == source  # Legacy replay is harmless.
    assert upload(newer, status=409)["file_errors"][0]["code"] == "DOCUMENT_CHANGED"
    assert upload(newer, versions=[version])["items"][0]["source_id"] == source
    stale = ("MANUAL.md", "stale_marker", "text/plain")
    result = upload(stale, versions=[version], status=409)
    assert not result["items"] and result["file_errors"][0]["code"] == "DOCUMENT_CHANGED"
    result = upload(("other.md", "another_marker", "text/plain"), stale, versions=["", version])
    assert [item["file_name"] for item in result["items"]] == ["other.md"]
    assert result["file_errors"][0]["code"] == "DOCUMENT_CHANGED"
    assert store.read_source(TEAM, source)["content"] == "newer_marker"
    latest = next(row for row in client.get(DOCS).json()["items"] if row["source_id"] == source)
    assert client.delete(DOCS + "/" + source, params={"version": latest["version"]}).status_code == 200
    assert upload(stale, versions=[latest["version"]], status=409)["file_errors"][0]["code"] == "DOCUMENT_CHANGED"
    assert store.counts(TEAM) == (1, 1)


def test_upload_version_is_checked_again_at_write_time(store, monkeypatch):
    source = upload(("manual.md", "original", "text/plain"))["items"][0]["source_id"]
    version = client.get(DOCS).json()["items"][0]["version"]
    original = rag_v2.RagStore.put_parts

    def competing_write(self, tenant, doc_id, title, body, parts, **kwargs):
        original(self, tenant, doc_id, title, "newer", ["newer"], **kwargs)
        return original(self, tenant, doc_id, title, body, parts, **kwargs)

    monkeypatch.setattr(rag_v2.RagStore, "put_parts", competing_write)
    result = upload(("manual.md", "stale", "text/plain"), versions=[version], status=409)
    assert result["file_errors"][0]["code"] == "DOCUMENT_CHANGED"
    assert store.read_source(TEAM, source)["content"] == "newer"


def test_legacy_replay_cannot_recreate_a_file_deleted_after_catalog_read(store, monkeypatch):
    file = ("manual.md", "existing_marker", "text/plain")
    upload(file)
    original = rag_v2.RagStore.put_parts

    def delete_before_write(self, tenant, doc_id, *args, **kwargs):
        assert self.delete(tenant, doc_id)
        return original(self, tenant, doc_id, *args, **kwargs)

    monkeypatch.setattr(rag_v2.RagStore, "put_parts", delete_before_write)
    assert upload(file, status=409)["file_errors"][0]["code"] == "DOCUMENT_CHANGED"
    assert store.counts(TEAM) == (0, 0)


def test_envelope_and_content_limits(store, monkeypatch):
    monkeypatch.setattr(rag_documents, "MAX_FILE_BYTES", 32)
    monkeypatch.setattr(rag_documents, "MAX_BATCH_BYTES", 64)
    result = upload(("large.md", b"x" * 33, "text/plain"), ("ok.txt", "ok", "text/plain"))
    assert result["file_errors"][0]["code"] == "FILE_LIMIT" and len(result["items"]) == 1
    assert client.post(DOCS, files={"files": ("big.pdf", b"x" * 65)}).status_code == 413
    assert client.post(DOCS, files={"other": ("file.txt", b"x")}).status_code == 422
    valid = ("valid.txt", "ok", "text/plain")
    upload(valid, versions=["bad-version"], status=422)
    upload(valid, versions=["", ""], status=422)
    upload(valid, ("second.md", "ok", "text/plain"), versions=[""], status=422)
    assert client.post(DOCS, json={"files": []}).status_code == 415
    assert client.post(DOCS, files=[("files", (str(i) + ".txt", b"a")) for i in range(9)]).status_code == 422
    assert store.counts(TEAM) == (1, 1)


def test_embedding_failure_isolated_reindex_work_is_real_and_delete_invalidates_search(store, monkeypatch):
    doc = upload(("manual.txt", "old_marker", "text/plain"))["items"][0]
    version = client.get(DOCS).json()["items"][0]["version"]
    url = DOCS + "/" + doc["source_id"]
    original = rag_providers.FeatureHash.embed
    calls = []

    def record(provider, parts):
        calls.extend(parts)
        if "failed_marker" in parts:
            raise RuntimeError("private_provider_error")
        return original(provider, parts)

    monkeypatch.setattr(rag_providers.FeatureHash, "embed", record)
    result = upload(("manual.txt", "failed_marker", "text/plain"), ("second.md", "healthy", "text/plain"),
                    versions=[version, ""])
    assert len(result["items"]) == 1 and result["file_errors"][0]["code"] == "INDEX_FAILED"
    assert "private_provider_error" not in str(result)
    assert store.search(TEAM, "old_marker", "bm25") and store.search(TEAM, "healthy", "bm25")
    calls.clear()
    assert client.post(url + "/reindex").json()["reindexed"] is True
    assert calls == ["old_marker"]
    assert client.delete(url).json()["deleted"] is True
    assert client.delete(url).status_code == client.post(url + "/reindex").status_code == 404
    assert not store.search(TEAM, "old_marker", "bm25") and store.counts(TEAM) == (1, 1)


def test_signed_tenant_and_read_only_boundaries(store, monkeypatch):
    foreign = store.put_text("other", "private", "private_title", "private_marker")
    foreign_url = DOCS + "/" + foreign
    assert "private" not in client.get(DOCS).text
    assert client.delete(foreign_url).status_code == client.post(foreign_url + "/reindex").status_code == 404
    assert store.search("other", "private_marker")
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "other")
    assert client.get(SYNC).json()["status"] == "disabled"
    assert client.post(SYNC).status_code == 404
    guest = TestClient(main.app)
    assert guest.get(DOCS).status_code == 401
    token = guest.post("/api/auth/guest").json()["access_token"]
    guest.headers["Authorization"] = "Bearer " + token
    for path in [DOCS, SYNC, foreign_url + "/reindex"]:
        assert guest.post(path).status_code == 403
    assert guest.delete(foreign_url).status_code == 403
    assert guest.get(DOCS).status_code == guest.get(SYNC).status_code == 403


def test_sync_is_explicit_persistent_and_revocation_blocks_warm_results(store, monkeypatch):
    core = main.knowledge_core()
    folder = core.VAULT_ROOT / "02-Concepts"
    folder.mkdir(parents=True)
    note = folder / "doc.md"
    note.write_text("vault_marker", encoding="utf-8")
    source_id = core.source_id(note)
    assert client.get(SYNC).json()["status"] == "never"
    with monkeypatch.context() as guard:
        guard.setattr(core, "scan_sources", Mock(side_effect=AssertionError("no auto-sync")))
        assert "NO_READABLE_DOCUMENTS" in client.post("/api/knowledge/stream", json={"question": "vault_marker"}).text
        assert not client.get("/api/knowledge/status").json()["available"]
        core.scan_sources.assert_not_called()
    assert client.post(SYNC).status_code == 202
    state = client.get(SYNC).json()
    assert state["status"] == "complete" and state["last_success_at"] and "manifest" not in state
    second = rag_v2.RagStore(rag_v2.create_engine(str(store.engine.url)), *rag_providers.providers(True))
    assert second.sync_snapshot(TEAM)["last_success_at"] == state["last_success_at"]
    second.engine.dispose()
    note.write_text("changed_marker", encoding="utf-8")
    with monkeypatch.context() as guard:
        guard.setattr(core, "scan_sources", Mock(side_effect=AssertionError("no directory walk")))
        guard.setattr(core, "read_document", Mock(side_effect=AssertionError("no body read")))
        for _ in range(2):
            response = client.post("/api/knowledge/stream", json={"question": "vault_marker", "mode": "bm25"})
            assert source_id in response.text and "changed_marker" not in response.text
        assert client.get(DOCS).json()["items"][0]["source_id"] == source_id
        assert client.get("/api/knowledge/source/" + source_id).json()["content"] == "vault_marker"
        note.unlink()
        assert client.get("/api/knowledge/source/" + source_id).status_code == 404
        assert client.get(DOCS).json()["items"] == []
        assert source_id not in client.post("/api/knowledge/stream", json={"question": "vault_marker"}).text
        core.scan_sources.assert_not_called()
        core.read_document.assert_not_called()
    assert store.counts(TEAM) == (1, 1)
    (folder / "bad.md").write_bytes(b"\xff")
    assert client.post(SYNC).status_code == 202
    partial = client.get(SYNC).json()
    assert partial["status"] == "partial" and partial["last_success_at"] == state["last_success_at"]
    assert store.counts(TEAM) == (1, 1)
    (folder / "bad.md").unlink()
    assert client.post(SYNC).status_code == 202 and store.counts(TEAM) == (0, 0)


def test_sync_claims_prevent_concurrent_replacements_and_recover_from_interruption(store, monkeypatch):
    generation = store.begin_sync(TEAM)
    assert client.get(SYNC).json()["status"] == "running"
    assert client.post(SYNC).status_code == 409
    monkeypatch.setattr(rag_v2, "SYNC_TIMEOUT", 0)
    assert client.get(SYNC).json()["status"] == "failed"
    replacement = store.begin_sync(TEAM)
    monkeypatch.setattr(rag_v2, "SYNC_TIMEOUT", 1800)
    with pytest.raises(rag_v2.SyncBusy):
        store.put_parts(TEAM, "doc", "stale", "text", ["text"], sync_generation=generation)
    store.finish_sync(TEAM, generation, "complete", {})
    assert client.get(SYNC).json()["status"] == "running"
    store.finish_sync(TEAM, replacement, "failed", {})
    assert client.get(SYNC).json()["last_success_at"] is None
    assert store.counts(TEAM) == (0, 0)
