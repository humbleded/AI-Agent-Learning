from pathlib import Path
from unittest.mock import Mock

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

import rag_providers
import rag_sources
from rag_v2 import RagStore, create_engine, get_store


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", "sqlite:///" + (tmp_path / "rag.db").as_posix())
    for key in ("WORKBENCH_REDIS_URL", "WORKBENCH_EMBEDDING_API_KEY", "WORKBENCH_RERANK_API_KEY",
                "WORKBENCH_MODEL_PRESET", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    return get_store()


def test_persistent_tenant_versions_and_cached_results(store):
    first = store.put_text("red", "manual", "设置", "端口设置 TICKET_PORT=8000")
    other = store.put_text("blue", "manual", "设置", "只有蓝色租户能读。")
    assert first != other
    reopened = RagStore(create_engine(str(store.engine.url)), *rag_providers.providers(True))
    assert reopened.read_source("red", first)["content"].endswith("8000")
    with pytest.raises(ValueError, match="source_not_found"):
        reopened.read_source("blue", first)
    for mode in ("bm25", "hybrid"):
        assert store.search("red", "TICKET_PORT", mode)[0]["source_id"] == first
        assert store.search("blue", "TICKET_PORT", mode) == []
        assert store.search("red", "nothingmatched987", mode) == []
    assert store.put_text("red", "manual", "设置", "新设置 TICKET_PORT=8100") == first
    assert "8100" in store.search("red", "TICKET_PORT")[0]["excerpt"]
    assert store.counts("red") == (1, 1)
    store.delete("red", "manual")
    assert store.search("red", "TICKET_PORT") == []
    assert store.counts("red") == (0, 0)
    assert store.counts("blue") == (1, 1)


@pytest.mark.parametrize("query", ["Serialization", "Serialization是什么？", "什么是序列化", "序列化 的定义"])
def test_exact_topic_returns_first_substantive_chunk_instead_of_index(store, query):
    store.put_text("t", "course", "课程索引", "Serialization是什么？序列化的定义。课程目录。")
    parts = ["---\ntopic: Serialization\n---\n# 目录\n- [[序列化]]",
             "序列化把数据转换成可存储或传输的表示。", "这里说明序列化格式的版本兼容性。"]
    source = store.put_parts("t", "concept", "序列化(Serialization)", "\n\n".join(parts), parts)
    for mode in ("bm25", "hybrid"):
        first = store.search("t", query, mode)[0]
        assert (first["source_id"], first["excerpt"]) == (source, parts[1])
        assert store.search("other", query, mode) == []
        assert store.search("t", "版本兼容性", mode)[0]["excerpt"] == parts[2]


def test_embedding_failure_never_partially_replaces_source(store, monkeypatch):
    key = store.put_text("t", "doc", "title", "version1")
    monkeypatch.setattr(store.embedding, "embed", Mock(side_effect=RuntimeError("offline")))
    with pytest.raises(RuntimeError):
        store.put_text("t", "doc", "title", "version2")
    assert store.read_source("t", key)["content"] == "version1"


def test_local_vectors_and_reranking_are_real_and_deterministic():
    e, r = rag_providers.providers(True)
    a, b, c = e.embed(["端口配置 端口号", "端口配置", "unrelated"])
    dot = lambda x, y: sum(i*j for i, j in zip(x, y))
    assert len(a) == 384 and dot(a, a) == pytest.approx(1)
    assert dot(a, b) > dot(a, c)
    assert r.rank("端口配置", ["无关文字", "查询端口配置"]) == [1, 0]


def test_online_response_validation_and_offline_forcing(monkeypatch):
    monkeypatch.setenv("WORKBENCH_EMBEDDING_API_KEY", "fixture")
    monkeypatch.setenv("WORKBENCH_RERANK_API_KEY", "fixture")
    monkeypatch.setenv("WORKBENCH_RERANK_PROTOCOL", "rerank")
    e, r = rag_providers.providers()
    monkeypatch.setattr(e, "post", lambda *args: {"data": [{"index": 0, "embedding": [0.5]}]})
    with pytest.raises(ValueError, match="dimension"):
        e.embed(["q"])
    monkeypatch.setattr(r, "post", lambda *args: {"results": [{"index": 9, "relevance_score": 1.0}]})
    with pytest.raises(ValueError, match="reranker_index_invalid"):
        r.rank("q", ["fixture"])
    assert isinstance(rag_providers.providers(True)[0], rag_providers.FeatureHash)


@pytest.mark.parametrize(("indices", "expected"), [
    ([2, 1, 0], [2, 1, 0]), ([2, 0], [2, 0, 1]), ([1], [1, 0, 2]),
    ([], None), ([0, 0], None), ([3], None), ([-1], None), (["1"], None),
    ([True], None), ([1.0], None), ({"0": 1}, None),
])
def test_chat_rerank_preserves_ranked_prefix_and_rejects_invalid_indices(monkeypatch, indices, expected):
    import json

    monkeypatch.setenv("WORKBENCH_RERANK_PROTOCOL", "chat")
    reranker = rag_providers.OnlineRerank("RERANK", "test", key="fixture")
    reply = {"choices": [{"message": {"content": json.dumps({"indices": indices})}}]}
    monkeypatch.setattr(reranker, "post", lambda *args: reply)
    if expected is None:
        with pytest.raises(ValueError, match="reranker_index_invalid"):
            reranker.rank("query", ["a", "b", "c"])
    else:
        assert reranker.rank("query", ["a", "b", "c"]) == expected


def _chat_reply(content, finish="stop"):
    return {"choices": [{"finish_reason": finish, "message": {"content": content}}]}


def _chat_store(store, monkeypatch, replies):
    monkeypatch.setenv("WORKBENCH_RERANK_PROTOCOL", "chat")
    store.reranker = rag_providers.OnlineRerank("RERANK", "fixture", key="fixture")
    store.reranker.post = Mock(side_effect=replies)
    for i in range(3):
        store.put_text("red", str(i), "Docker", f"docker ps 容器运行状态 {i}")
    return store.reranker.post


@pytest.mark.parametrize("bad", [_chat_reply('{"indices":[2,', "length"),
                                  _chat_reply('{"indices":[0]}', "length"), _chat_reply("   ")])
def test_chat_rerank_recovers_once_with_numbered_passages_and_no_cached_fallback(store, monkeypatch, bad):
    import json
    import telemetry

    post = _chat_store(store, monkeypatch, [bad, _chat_reply('{"indices":[2,1,0]}')])
    trace = {"spans": []}
    token = telemetry._active.set(trace)
    try:
        result = store.retrieve("red", "docker ps 命令查看容器", "hybrid", debug=True)
    finally:
        telemetry._active.reset(token)
    assert post.call_count == 2 and not result["rerank_degraded"] and result["rerank_reason"] is None
    assert [r["chunk_id"] for r in result["reranked"]] == [r["chunk_id"] for r in reversed(result["fusion"])]
    first, retry = [call.args[1] for call in post.call_args_list]
    assert first["messages"][0] != retry["messages"][0]
    for body in (first, retry):
        assert not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(body)
        assert '{"indices":' in body["messages"][0]["content"]
        assert json.loads(body["messages"][1]["content"])["passages"] == [
            {"index": i, "text": r["excerpt"]} for i, r in enumerate(result["fusion"])]
    assert [s["name"] for s in trace["spans"]].count("rag.rerank_retry") == 1
    assert not trace.get("degraded")


@pytest.mark.parametrize(("bad", "reason"), [
    (_chat_reply('{"indices":[2,', "length"), "reranker_truncated"),
    (_chat_reply("  "), "reranker_empty"),
    (_chat_reply('{"indices":[1,1]}'), "reranker_index_invalid"),
])
def test_failed_rerank_retry_keeps_fusion_and_is_never_cached(store, monkeypatch, bad, reason):
    post = _chat_store(store, monkeypatch, [_chat_reply("", "length"), bad, _chat_reply('{"indices":[2,0,1]}')])
    failed = store.retrieve("red", "docker ps")
    assert post.call_count == 2 and failed["rerank_degraded"] and failed["rerank_reason"] == reason
    recovered = store.retrieve("red", "docker ps")
    assert post.call_count == 3 and not recovered["rerank_degraded"]
    assert recovered["sources"][0] == failed["sources"][2]


def test_rerank_retry_rechecks_visibility_before_sending_any_passage_again(store, monkeypatch):
    def revoke(*args):
        assert store.delete("red", "0")
        return _chat_reply("", "length")

    post = _chat_store(store, monkeypatch, revoke)
    result = store.retrieve("red", "docker ps")
    assert post.call_count == 1 and result["rerank_degraded"] and len(result["sources"]) == 2
    assert all("运行状态 0" not in r["excerpt"] for r in result["sources"])


def test_chat_rerank_filtered_response_is_not_retried_or_accepted(store, monkeypatch):
    post = _chat_store(store, monkeypatch, [_chat_reply('{"indices":[1,2,0]}', "content_filter")])
    result = store.retrieve("red", "docker ps")
    assert post.call_count == 1 and result["rerank_reason"] == "reranker_response_invalid"


def test_migration_round_trip(monkeypatch, tmp_path):
    url = "sqlite:///" + (tmp_path / "migration.db").as_posix()
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", url)
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(cfg, "0001_rag_catalog")
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql("""INSERT INTO rag_documents
            (tenant, document_id, source_id, origin, title, relative_path, body, fingerprint, input_fields, provider)
            VALUES ('legacy', 'guide', 's', 'upload', 'test', 'note', 'retained', 'hash', '{}', 'local')""")
    command.upgrade(cfg, "head")
    assert sorted(sa.inspect(engine).get_table_names()) == [
        "alembic_version", "rag_cache_invalidations", "rag_chunks", "rag_documents", "rag_sync_state"]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT body FROM rag_documents").scalar_one() == "retained"
    command.downgrade(cfg, "0001_rag_catalog")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT body FROM rag_documents").scalar_one() == "retained"
    command.downgrade(cfg, "base")
    assert sa.inspect(engine).get_table_names() == ["alembic_version"]
    engine.dispose()


def test_low_memory_samples_reuse_and_file_errors(store, monkeypatch, tmp_path):
    import shutil
    for name in rag_sources.SAMPLES:
        shutil.copyfile(rag_sources.SAMPLE_DIR / name, tmp_path / name)
    monkeypatch.setattr(rag_sources, "SAMPLE_DIR", tmp_path)
    first = rag_sources.import_samples("t", offline_only=True)
    assert first["count"] >= 3 and not first["file_errors"]
    assert "HANDOVER_READY" in " ".join(r["page_content"] for r in first["documents"])
    original = rag_sources.sample_parts
    spy = Mock(wraps=original)
    monkeypatch.setattr(rag_sources, "sample_parts", spy)
    assert rag_sources.import_samples("t", offline_only=True) == first
    spy.assert_not_called()
    (tmp_path / "handover.pdf").write_bytes(b"%PDF-1.7 corrupt")
    (tmp_path / "quickstart.md").write_text(" \n", encoding="utf-8")
    (tmp_path / "config.txt").write_text("REPLACEMENT_MARKER", encoding="utf-8")
    mixed = rag_sources.import_samples("t", offline_only=True)
    assert {e["code"] for e in mixed["file_errors"]} == {"EMPTY_CONTENT", "PARSE_FAILED"}
    assert store.search("t", "HANDOVER_READY", "bm25")
    assert store.search("t", "REPLACEMENT_MARKER", "bm25")
    assert store.counts("t")[0] == 3


def test_guest_stream_uses_only_scoped_rows_and_zero_online_calls(store, monkeypatch):
    import importlib.util
    path = Path(__file__).resolve().parents[3] / "stage6/engineering_docs_rag/knowledge_agent.py"
    spec = importlib.util.spec_from_file_location("rag_v2_knowledge_test", path)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    key = store.put_text("interview", "demo", "公开样例", "端口配置为 8000")
    store.put_text("private", "demo", "私有", "端口配置为 9000")
    monkeypatch.setattr(core, "create_model", Mock(side_effect=AssertionError("no model calls")))
    monkeypatch.setattr(core, "scan_sources", Mock(side_effect=AssertionError("no vault reads")))
    monkeypatch.setenv("WORKBENCH_EMBEDDING_API_KEY", "fixture")
    result = list(core.stream_knowledge("端口配置", tenant="interview", mode="hybrid", offline_only=True))[-1]["data"]
    assert not result["refused"] and result["mode"] == "bm25" and result["tokens"] == 0
    assert result["sources"][0]["source_id"] == key and "8000" in result["answer"] and "9000" not in str(result)
    missing = list(core.stream_knowledge("zzzzz", tenant="interview", offline_only=True))[-1]["data"]
    assert missing["refused"] and missing["reason_code"] == "INSUFFICIENT_EVIDENCE"


def test_vault_failed_refresh_keeps_snapshot_but_removed_file_loses_access(store, monkeypatch, tmp_path):
    import importlib.util
    path = Path(__file__).resolve().parents[3] / "stage6/engineering_docs_rag/knowledge_agent.py"
    spec = importlib.util.spec_from_file_location("rag_v2_vault_test", path)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    monkeypatch.setattr(core, "VAULT_ROOT", tmp_path)
    folder = tmp_path / "02-Concepts"
    folder.mkdir()
    source = folder / "manual.md"
    source.write_text("PORT=8000", encoding="utf-8")
    tenant = core.vault_tenant()
    core.persistent_index(tenant, "bm25", {})
    source.write_bytes(b"\xff")
    stats = {}
    core.persistent_index(tenant, "bm25", stats)
    assert stats["read_failed_count"] == 1
    assert core.read_source(core.source_id(source), tenant)["content"] == "PORT=8000"
    source.unlink()
    with pytest.raises(ValueError, match="source_not_found"):
        core.read_source(core.source_id(source), tenant)
    core.persistent_index(tenant, "bm25", {})
    assert store.counts(tenant) == (0, 0)


def test_deepseek_single_key_preset_configures_rerank_and_disables_thinking(monkeypatch):
    for key in ("WORKBENCH_EMBEDDING_API_KEY", "WORKBENCH_RERANK_API_KEY", "WORKBENCH_RERANK_BASE_URL",
                "WORKBENCH_RERANK_MODEL", "WORKBENCH_RERANK_PROTOCOL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WORKBENCH_MODEL_PRESET", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")
    e, r = rag_providers.providers()
    assert isinstance(e, rag_providers.FeatureHash)
    assert isinstance(r, rag_providers.OnlineRerank)
    assert r.url == "https://api.deepseek.com/v1" and r.model == "deepseek-flash"
    captured = []
    def fake_post(path, payload):
        captured.append((path, payload))
        return {"choices": [{"message": {"content": '{"indices": [1, 0]}'}}]}
    monkeypatch.setattr(r, "post", fake_post)
    assert r.rank("端口", ["无关", "端口 8000"]) == [1, 0]
    assert captured[0][0] == "/chat/completions" and captured[0][1]["thinking"] == {"type": "disabled"}
    assert isinstance(rag_providers.providers(offline_only=True)[1], rag_providers.LocalRerank)


@pytest.mark.parametrize(("body", "reason"), [
    ('{"choices":[{"message":{"content":"{\\"indices\\":[0, 1, 2]}"}}]}', "reranker_index_invalid"),
    ('{"choices":[{"message":{"content":"not JSON"}}]}', "reranker_response_invalid"),
    ('{"choices":[]}', "reranker_response_invalid"),
    ('not JSON', "provider_json_invalid"),
])
def test_invalid_online_rerank_keeps_tenant_fusion_order_and_trace(store, monkeypatch, body, reason):
    import json
    import httpx
    import telemetry

    red = [store.put_text("red", str(i), "配置", f"工单服务默认端口 {port}") for i, port in enumerate([8000, 8001])]
    store.put_text("blue", "0", "配置", "工单服务默认端口 9999")
    monkeypatch.setenv("WORKBENCH_RERANK_PROTOCOL", "chat")
    store.reranker = rag_providers.OnlineRerank("RERANK", "fixture", key="fixture")
    raw_response = httpx.Response(200, text=body, request=httpx.Request("POST", "https://fixture.invalid"))
    post = Mock(return_value=raw_response)
    monkeypatch.setattr(rag_providers.httpx, "post", post)
    trace = {"spans": []}
    token = telemetry._active.set(trace)
    try:
        found = store.search("red", "工单服务默认端口", "hybrid")
    finally:
        telemetry._active.reset(token)
    sent = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])["passages"]
    assert [{"index": i, "text": row["excerpt"]} for i, row in enumerate(found)] == sent
    assert {row["source_id"] for row in found} == set(red)
    fallback = next(s for s in trace["spans"] if s["name"] == "rag.rerank_fallback")
    assert fallback["code"] == reason
    assert fallback["source_ids"] == [row["source_id"] for row in found]


def test_rerank_timeout_degrades_unless_explicitly_strict(store, monkeypatch):
    import httpx

    store.put_text("red", "manual", "工单", "工单服务默认端口 8000")
    monkeypatch.setenv("WORKBENCH_RERANK_TIMEOUT_SECONDS", "1.5")
    store.reranker = rag_providers.OnlineRerank("RERANK", "fixture", key="fixture")
    post = Mock(side_effect=httpx.ReadTimeout("timeout"))
    monkeypatch.setattr(rag_providers.httpx, "post", post)
    result = store.retrieve("red", "工单服务", "hybrid")
    assert result["rerank_degraded"] and result["rerank_reason"] == "reranker_timeout"
    assert "8000" in result["sources"][0]["excerpt"]
    assert post.call_args.kwargs["timeout"] == 1.5
    store.search("red", "工单服务", "hybrid")
    assert post.call_count == 2  # Retry the provider after a temporary failure.
    monkeypatch.setenv("WORKBENCH_RERANK_FALLBACK", "0")
    store.reranker = rag_providers.OnlineRerank("RERANK", "fixture", key="fixture")
    with pytest.raises(httpx.ReadTimeout):
        store.search("red", "工单服务", "hybrid")
