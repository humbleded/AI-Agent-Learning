"""Real local indices, signed API calls and simulated provider faults."""
from contextlib import contextmanager
import json
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

import main
import rag_lexical
import rag_providers
import rag_v2


client = TestClient(main.app)
TENANT = "demo-team"


@pytest.fixture
def store(tmp_path, monkeypatch):
    for key in ("WORKBENCH_MODEL_PRESET", "WORKBENCH_REDIS_URL", "WORKBENCH_PRODUCTION",
                "WORKBENCH_EMBEDDING_API_KEY", "WORKBENCH_RERANK_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", "sqlite:///" + (tmp_path / "search.db").as_posix())
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "vault-owner")
    service = rag_v2.get_store()
    service.put_text(TENANT, "first", "配置", "工单服务默认端口为 8000")
    service.put_text(TENANT, "second", "部署", "工单服务默认端口和部署策略")
    service.put_text("private", "other", "其他", "工单服务默认端口为 9999")
    service.put_text(TENANT, "archived", "旧资料", "工单服务默认端口为 7777", origin="vault")
    return service


def test_debug_stages_match_answer_candidates_and_respect_auth(store, owner_client, monkeypatch):
    monkeypatch.setattr(rag_providers.LocalRerank, "rank", lambda self, q, passages: list(reversed(range(len(passages)))))
    path = "/api/knowledge/debug"
    query = {"question": "工单服务默认端口"}
    with TestClient(main.app) as other:
        assert other.post(path, json=query).status_code == 401
        guest = other.post("/api/auth/guest").json()["access_token"]
        assert other.post(path, json=query, headers={"Authorization": "Bearer " + guest}).status_code == 403
    for bad in ({"question": " "}, {**query, "tenant": "private"}, {**query, "mode": "other"}):
        assert client.post(path, json=bad).status_code == 422
    response = client.post(path, json=query)
    assert response.status_code == 200
    data = response.json()
    assert "9999" not in response.text and "7777" not in response.text
    assert not data["rerank_degraded"]
    for stage in ("keyword", "vector", "fusion", "reranked"):
        assert [s["rank"] for s in data[stage]] == [1, 2]
    assert data["fusion"][0]["score"] > 0
    assert "端口" in data["keyword"][0]["matched_terms"]
    assert data["fusion"][-1]["chunk_id"] == data["reranked"][0]["chunk_id"]
    found = store.search(TENANT, query["question"])
    assert [s["chunk_id"] for s in found] == [s["chunk_id"] for s in data["sources"]]
    assert [s["citation_id"] for s in data["sources"]] == ["K1", "K2"]
    keyword = client.post(path, json={**query, "mode": "bm25"}).json()
    assert keyword["keyword"] and not any(keyword[stage] for stage in ("vector", "fusion", "reranked"))
    assert client.post(path, json={"question": "nonsense_marker"}).json()["sources"] == []


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 401, 403, 404])
def test_temporary_errors_only_fall_back_to_scoped_fusion(store, status, monkeypatch):
    response = httpx.Response(status, request=httpx.Request("POST", "https://fixture.invalid"))
    monkeypatch.setattr(store.reranker, "rank", Mock(side_effect=httpx.HTTPStatusError(
        "private-provider-error", request=response.request, response=response)))
    if status in (401, 403, 404):
        with pytest.raises(httpx.HTTPStatusError):
            store.retrieve(TENANT, "工单服务", debug=True)
    else:
        data = store.retrieve(TENANT, "工单服务", debug=True)
        assert data["rerank_degraded"] and data["rerank_reason"] == "reranker_unavailable"
        assert [s["chunk_id"] for s in data["fusion"]] == [s["chunk_id"] for s in data["sources"]]
        assert "private-provider-error" not in str(data)


def test_fallback_reaches_sse_trace_and_studio_result(store, owner_client, monkeypatch):
    monkeypatch.setattr(rag_providers.LocalRerank, "rank", Mock(side_effect=httpx.ReadTimeout("sensitive details")))
    query = {"question": "工单服务默认端口"}
    debug = client.post("/api/knowledge/debug", json=query).json()
    assert debug["rerank_degraded"] and debug["rerank_reason"] == "reranker_timeout"
    response = client.post("/api/knowledge/stream", json=query)
    assert response.status_code == 200 and "sensitive details" not in response.text
    parts = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
    assert parts[-2]["rerank_degraded"] and parts[-1]["rerank_reason"] == "reranker_timeout"
    report = parts[-1]["citation_check"]
    assert report["offsets"] == {"K1": 0, "K2": 0}
    assert report["claim_count"] == 2 and report["coverage"] == 1
    saved = client.post("/api/studio/tasks", json={**query, "title": "诊断", "status": "completed", "result": parts[-1]})
    assert saved.status_code == 201 and saved.json()["result"] == parts[-1]
    traces = client.get("/api/observability/traces").json()["items"]
    trace = next(t for t in traces if t["id"] == response.headers["x-trace-id"])
    assert "sensitive details" not in str(trace) and query["question"] not in str(trace)
    assert any(s.get("code") == "reranker_timeout" for s in trace["spans"])
    assert any(s.get("citation_coverage") == 1 and s["unsupported_count"] == 0 for s in trace["spans"])


def test_keyword_index_reused_for_distinct_queries_then_invalidated(store, monkeypatch):
    tokenizer = Mock(wraps=rag_lexical.terms)
    monkeypatch.setattr(rag_lexical, "terms", tokenizer)
    assert store.search(TENANT, "工单", "bm25")
    assert tokenizer.call_count == 2
    statements = []
    @sa.event.listens_for(store.engine, "before_cursor_execute")
    def log_sql(connection, cursor, statement, *args):
        statements.append(statement)
    assert store.search(TENANT, "部署", "bm25")
    assert tokenizer.call_count == 2 and all("rag_chunks.body" not in query for query in statements)
    store.put_text(TENANT, "second", "部署", "新的端口")
    assert store.search(TENANT, "部署策略", "bm25") == []
    assert tokenizer.call_count == 4
    monkeypatch.setattr(rag_lexical, "MAX_CACHED_CHARS", 1)
    store.delete(TENANT, "first")
    for term in ("新的", "端口"):
        assert store.search(TENANT, term, "bm25")[0]["excerpt"] == "新的端口"
    assert tokenizer.call_count == 6


def test_verified_offsets_and_changed_or_revoked_evidence(store):
    core = main.knowledge_core()
    text = "😀手册\n监听端口 8000"
    store.put_parts(TENANT, "manual", "手册", text, ["监听端口 8000"])
    retriever = core.query_index(TENANT, "bm25", {})
    card = {**retriever.search("手册")[0], "citation_id": "K1"}
    answer = "监听端口为 8000。[K1]还可以访问外网。"
    checked, reason, report = core.verify_answer(answer, [card], retriever)
    assert checked == answer and reason is None
    assert report["coverage"] == .5 and report["unsupported_count"] == 1
    assert report["offsets"] == {"K1": 4} and "缺少引用" in report["warnings"][0]
    checked, reason, report = core.verify_answer("监听端口为 9000。[K1]", [card], retriever)
    assert reason == "INVALID_CITATIONS" and "9000" not in checked
    assert report["coverage"] == 0 and "数值" in report["warnings"][0]
    store.put_text(TENANT, "manual", "手册", "changed")
    _, reason, report = core.verify_answer(answer, [card], retriever)
    assert reason == "INVALID_CITATIONS" and not report["offsets"]
    assert "定位" in report["warnings"][0]
    assert store.citation_locations("private", [card]) == {}


def test_postgres_dialect_compiles_authorized_debug_and_position_statements(store, monkeypatch):
    # This tests SQL construction only. Reuse SQLite rows for the portable SELECTs.
    dialect = postgresql.dialect()
    statements = []
    local = store.engine

    @contextmanager
    def connect():
        with local.connect() as conn:
            def compile_statement(stmt):
                sql = str(stmt.compile(dialect=dialect))
                statements.append(sql)
                if "set_config(" in sql or "strpos(" in sql:
                    return []
                if "<=>" in sql:
                    return SimpleNamespace(all=lambda: [])
                return conn.execute(stmt)
            yield SimpleNamespace(execute=compile_statement)

    monkeypatch.setattr(store, "engine", SimpleNamespace(connect=connect, dialect=dialect))
    result = store.retrieve(TENANT, "工单服务", debug=True)
    assert result["sources"]
    store.citation_locations(TENANT, [{**result["sources"][0], "citation_id": "K1"}])
    vector = next(stmt for stmt in statements if "<=>" in stmt)
    options = next(stmt for stmt in statements if "hnsw.iterative_scan" in stmt)
    assert "FROM pg_extension" in options and ">= ARRAY[0,8]" in options
    position = next(stmt for stmt in statements if "strpos(" in stmt)
    assert "ORDER BY rag_chunks.embedding <=>" in vector and "rag_documents.provider =" in vector
    assert "strpos(rag_documents.body, rag_chunks.body)" in position
    for sql in (vector, position):
        assert "rag_documents.tenant =" in sql and "rag_documents.origin !=" in sql


def test_timeout_fallback_does_not_promote_authorized_title_only_lead(store, monkeypatch):
    store.put_text(TENANT, "title-match", "工单服务", "单独的定义卡")
    monkeypatch.setattr(store.reranker, "rank", Mock(side_effect=httpx.ConnectError("fixture")))
    data = store.retrieve(TENANT, "工单服务", debug=True)
    assert data["rerank_degraded"] and not data["title_leads"]
    assert [s["chunk_id"] for s in data["sources"]] == [s["chunk_id"] for s in data["fusion"]]
