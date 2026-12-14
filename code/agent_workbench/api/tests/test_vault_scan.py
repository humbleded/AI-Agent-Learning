"""Use temporary directories and real SQLite indexes, never the configured notebook mount."""
import importlib.util
from pathlib import Path
import sys
from unittest.mock import Mock

from langchain_core.messages import AIMessage
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rag_v2


path = Path(__file__).resolve().parents[3] / "stage6/engineering_docs_rag/knowledge_agent.py"
spec = importlib.util.spec_from_file_location("workbench_vault_scan_tests", path)
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)


@pytest.fixture
def indexed(tmp_path, monkeypatch):
    for key in ("WORKBENCH_REDIS_URL", "WORKBENCH_PRODUCTION", "DEEPSEEK_API_KEY",
                "WORKBENCH_RERANK_API_KEY", "WORKBENCH_EMBEDDING_API_KEY", "WORKBENCH_MODEL_PRESET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "alpha")
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", "sqlite:///" + (tmp_path / "vault.db").as_posix())
    root = tmp_path / "notes"
    monkeypatch.setattr(core, "VAULT_ROOT", root)
    for scope in core.SCOPES:
        (root / scope).mkdir(parents=True)
    note = root / "02-Concepts" / "concept.md"
    note.write_text("knowledge_marker", encoding="utf-8")
    stats = {}
    retrieval = core.persistent_index("alpha", "hybrid", stats)
    assert stats["scan_status"] == "complete"
    assert retrieval.search("knowledge_marker")[0]["source_id"] == core.source_id(note)
    return note, retrieval


@pytest.mark.parametrize("failure", ["missing_root", "empty_mount", "missing_scope", "permission", "metadata"])
def test_incomplete_directory_scan_retains_index_but_denies_unverified_sources(indexed, monkeypatch, failure):
    note, retrieval = indexed
    store = retrieval.store
    upload_id = store.put_text("alpha", "local", "普通文档", "upload_marker")
    previous = store.catalog("alpha", "vault")
    with monkeypatch.context() as scoped:
        if failure in {"missing_root", "empty_mount"}:
            scoped.setattr(core, "VAULT_ROOT", note.parents[2] / "offline")
            if failure == "empty_mount":
                core.VAULT_ROOT.mkdir()
        elif failure == "missing_scope":
            note.parent.rename(note.parents[1] / "detached")
        elif failure == "permission":
            scandir = core.os.scandir

            def deny(path):
                if Path(path) == note.parent:
                    raise PermissionError("private-path")
                return scandir(path)

            scoped.setattr(core.os, "scandir", deny)
        else:
            scoped.setattr(core, "source_size", Mock(side_effect=PermissionError("private-path")))
        stats = {}
        current = core.persistent_index("alpha", "bm25", stats)
        expected = "unavailable" if failure in {"missing_root", "empty_mount"} else "partial"
        assert stats["scan_status"] == core.knowledge_status("alpha")["scan_status"] == expected
        assert stats["indexed_file_count"] == 1 and "private-path" not in str(stats)
        assert store.catalog("alpha", "vault") == previous
        assert current.search("knowledge_marker") == retrieval.search("knowledge_marker") == []
        assert current.search("upload_marker")[0]["source_id"] == upload_id
    if failure == "missing_scope":
        (note.parents[1] / "detached").rename(note.parent)
    assert retrieval.search("knowledge_marker")[0]["source_id"] == core.source_id(note)


@pytest.mark.parametrize("limit", ["MAX_FILES", "MAX_TOTAL_BYTES", "MAX_FILE_BYTES"])
def test_exceeding_any_scan_budget_never_purges_stored_sources(indexed, monkeypatch, limit):
    note, retrieval = indexed
    monkeypatch.setattr(core, limit, 0)
    stats = {}
    assert core.persistent_index("alpha", "bm25", stats) is None
    assert stats["scan_status"] == "limit_exceeded" and stats["skipped_count"] == 1
    assert retrieval.store.counts("alpha") == (1, 1)
    assert retrieval.search("knowledge_marker") == []
    with pytest.raises(ValueError, match="source_not_found"):
        core.read_source(core.source_id(note), tenant="alpha")


def test_explicit_deletion_stops_warm_retrieval_before_trusted_cleanup(indexed):
    note, retrieval = indexed
    note.unlink()
    # A second tool call can happen after the first lookup populated the cache.
    assert retrieval.search("knowledge_marker") == []
    assert retrieval.store.counts("alpha") == (1, 1)
    # Another unreadable file prevents retiring the snapshot, even though it is no longer visible.
    invalid = note.with_name("invalid.md")
    invalid.write_bytes(b"\xff")
    stats = {}
    assert core.persistent_index("alpha", "bm25", stats) is None
    assert stats["scan_status"] == "partial" and stats["read_failed_count"] == 1
    assert retrieval.store.counts("alpha") == (1, 1)
    invalid.unlink()
    stats = {}
    assert core.persistent_index("alpha", "bm25", stats) is None
    assert stats["scan_status"] == "complete"
    assert retrieval.store.counts("alpha") == (0, 0)


@pytest.mark.parametrize("blank", ["", " \t\r\n\u3000", "\ufeff\n "])
def test_sync_cleared_note_revokes_cached_results_and_original(indexed, monkeypatch, blank):
    note, retrieval = indexed
    ident = core.source_id(note)
    query = core.query_index("alpha", "bm25", {})
    assert query.search("knowledge_marker")[0]["source_id"] == ident
    note.write_text(blank, encoding="utf-8")
    # Even if a cache invalidation cannot be delivered, old readers must stop returning the text.
    monkeypatch.setattr(rag_v2.platform_cache, "invalidate", Mock(side_effect=ConnectionError))
    stats = {}
    assert core.persistent_index("alpha", "hybrid", stats) is None
    assert stats["scan_status"] == "complete" and stats["empty_count"] == stats["read_count"] == 1
    assert stats["indexed_file_count"] == stats["chunk_count"] == 0
    assert retrieval.store.sync_snapshot("alpha")["manifest"] == []
    assert retrieval.store.counts("alpha") == (0, 0)
    assert retrieval.search("knowledge_marker") == query.search("knowledge_marker") == []
    assert core.query_index("alpha", "bm25", {}) is None
    with pytest.raises(ValueError, match="source_not_found"):
        core.read_source(ident, tenant="alpha")
    note.write_text("replacement_marker", encoding="utf-8")
    assert core.persistent_index("alpha", "bm25", {}).search("replacement_marker")[0]["source_id"] == ident
    assert core.read_source(ident, tenant="alpha")["content"] == "replacement_marker"


def test_partial_sync_clears_only_confirmed_blank_and_retains_unreadable_or_missing(indexed):
    note, retrieval = indexed
    corrupt = note.with_name("bad.md")
    missing = note.with_name("missing.md")
    corrupt.write_text("good_copy", encoding="utf-8")
    missing.write_text("keep_copy", encoding="utf-8")
    core.persistent_index("alpha", "bm25", {})
    previous = retrieval.store.catalog("alpha", "vault")
    note.write_text("\n", encoding="utf-8")
    corrupt.write_bytes(b"\xff")
    missing.unlink()
    stats = {}
    current = core.persistent_index("alpha", "bm25", stats)
    assert stats["scan_status"] == "partial" and stats["read_failed_count"] == stats["empty_count"] == 1
    assert stats["indexed_file_count"] == 1
    assert current.search("knowledge_marker") == retrieval.search("knowledge_marker") == []
    assert core.read_source(core.source_id(corrupt), tenant="alpha")["content"] == "good_copy"
    assert retrieval.store.sync_snapshot("alpha")["manifest"] == [core.source_id(corrupt)]
    previous.pop("vault:" + core.source_id(note))
    assert retrieval.store.catalog("alpha", "vault") == previous


def test_blank_cleanup_cannot_delete_concurrent_replacement(indexed, monkeypatch):
    note, retrieval = indexed
    ident = core.source_id(note)
    store = retrieval.store
    read = core.read_document

    def replace_after_catalog(path):
        doc = read(path)
        store.put_parts("alpha", "vault:" + ident, "concept", "replacement", ["replacement"],
                        origin="vault", source_id=ident, relative_path=doc.metadata["relative_path"])
        return doc

    monkeypatch.setattr(core, "read_document", replace_after_catalog)
    note.write_text("", encoding="utf-8")
    stats = {}
    core.persistent_index("alpha", "bm25", stats)
    assert stats["scan_status"] == "partial" and stats["index_failed_count"] == 1
    assert store.read_source("alpha", ident, vault_ids={ident})["content"] == "replacement"
    assert ident not in store.sync_snapshot("alpha")["manifest"]


def test_expired_sync_cannot_clear_note(indexed):
    note, retrieval = indexed
    store = retrieval.store
    generation = store.begin_sync("alpha")
    store.finish_sync("alpha", generation, "failed", {})
    note.write_text("", encoding="utf-8")
    with pytest.raises(rag_v2.SyncBusy):
        core.persistent_index("alpha", "bm25", {}, sync_generation=generation)
    assert store.counts("alpha") == (1, 1)


def test_failed_blank_cleanup_cannot_reauthorize_stale_text_on_read_failure(indexed, monkeypatch):
    note, retrieval = indexed
    ident = core.source_id(note)
    query = core.query_index("alpha", "bm25", {})
    note.write_text("  ", encoding="utf-8")
    with monkeypatch.context() as fault:
        fault.setattr(rag_v2.RagStore, "delete", Mock(side_effect=RuntimeError))
        stats = {}
        assert core.persistent_index("alpha", "bm25", stats) is None
        assert stats["scan_status"] == "partial" and stats["index_failed_count"] == 1
    assert retrieval.store.counts("alpha") == (1, 1)
    assert retrieval.search("knowledge_marker") == query.search("knowledge_marker") == []
    note.write_bytes(b"\xff")
    assert core.persistent_index("alpha", "bm25", {}) is None
    with pytest.raises(ValueError, match="source_not_found"):
        core.read_source(ident, tenant="alpha")
    note.write_text("", encoding="utf-8")
    assert core.persistent_index("alpha", "bm25", {}) is None
    assert retrieval.store.counts("alpha") == (0, 0)


def test_vault_refresh_over_quota_does_not_break_existing_answers(indexed, monkeypatch):
    note, _ = indexed
    monkeypatch.setattr(rag_v2, "MAX_TENANT_CHUNKS", 1)
    note.with_name("extra.md").write_text("cannot_fit", encoding="utf-8")
    sync_stats = {}
    core.persistent_index("alpha", "hybrid", sync_stats)
    assert sync_stats["index_failed_count"] == 1
    events = list(core.stream_knowledge("knowledge_marker", tenant="alpha"))
    stats = next(event["data"] for event in events if event["event"] == "index")
    assert stats["capacity_error"] == "TENANT_CHUNK_LIMIT_EXCEEDED"
    assert events[-1]["event"] == "final" and not events[-1]["data"]["refused"]
    assert events[-1]["data"]["sources"][0]["source_id"] == core.source_id(note)


def test_offline_status_and_stream_hide_vault_even_when_tenant_matches(indexed, monkeypatch):
    note, retrieval = indexed
    retrieval.store.put_text("alpha", "local", "普通文档", "upload_marker")
    monkeypatch.setattr(core, "scan_sources", Mock(side_effect=AssertionError("guest must not scan")))
    status = core.knowledge_status("alpha", offline_only=True)
    assert status["modes"] == ["bm25"] and status["answer_provider"] == "local:extractive"
    assert status["scopes"] == [] and status["stored_document_count"] == 1
    with pytest.raises(ValueError, match="source_not_found"):
        core.read_source(core.source_id(note), tenant="alpha", offline_only=True)
    result = list(core.stream_knowledge("upload_marker", tenant="alpha", offline_only=True))[-1]["data"]
    assert result["mode"] == "bm25" and result["answer_provider"] == "local:extractive"
    assert result["model_calls"] == 0 and result["search_count"] == 1


def test_answer_model_calls_are_independent_of_search_count(indexed, monkeypatch):
    model = Mock(model_name="fixture-model")
    model.bind_tools.return_value.invoke.side_effect = [
        AIMessage(content="", tool_calls=[{"id": "q1", "name": "search_knowledge", "args": {"query": "knowledge_marker"}}]),
        AIMessage(content="笔记记录了 knowledge_marker。[K1]"),
    ]
    monkeypatch.setattr(core, "create_model", lambda: model)
    monkeypatch.setattr(core, "answer_provider", lambda _: model.model_name)
    result = list(core.stream_knowledge("knowledge_marker", tenant="alpha", mode="bm25"))[-1]["data"]
    assert result["mode"] == "bm25" and result["answer_provider"] == model.model_name
    assert result["model_calls"] == 2 and result["search_count"] == 1
