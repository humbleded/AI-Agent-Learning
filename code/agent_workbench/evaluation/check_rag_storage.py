"""Verify an operator-provisioned isolated PostgreSQL/Redis deployment using public fixtures."""
import json
import os
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from alembic import command
from alembic.config import Config
import sqlalchemy as sa

from rag_v2 import get_store
import platform_cache


def run():
    if not os.environ.get("WORKBENCH_DATABASE_URL", "").startswith("postgresql"):
        raise RuntimeError("PostgreSQL verification requires an explicit database URL.")
    if not os.getenv("WORKBENCH_REDIS_URL"):
        raise RuntimeError("Redis verification requires an explicit Redis endpoint.")
    cfg = Config(str(Path(__file__).resolve().parents[1] / "api/alembic.ini"))
    command.upgrade(cfg, "head")
    store = get_store(offline_only=True)
    tenant = "rag-check-" + uuid4().hex
    neighbor = tenant + "-other"
    started = perf_counter()
    try:
        sid = store.put_text(tenant, "guide", "端口排查", "核对 TICKET_PORT=8100 端口配置与健康检查")
        store.put_text(tenant, "cache", "缓存", "缓存 TTL 失效")
        store.put_text(neighbor, "guide", "隔离资料", "核对 TICKET_PORT=9000 内部端口")
        found = {mode: store.search(tenant, "TICKET_PORT", mode) for mode in ("bm25", "hybrid")}
        assert all(results and results[0]["source_id"] == sid and "9000" not in str(results) for results in found.values())
        assert store.read_source(tenant, sid)["content"].startswith("核对")
        assert store.search(tenant, "TICKET_PORT", "hybrid") == found["hybrid"]
        store.put_text(tenant, "guide", "端口排查", "修改 TICKET_PORT=8101 后检查")
        assert "8101" in store.search(tenant, "TICKET_PORT", "hybrid")[0]["excerpt"]
        vec = json.dumps(store.embedding.embed(["TICKET_PORT"])[0])
        with store.engine.begin() as conn:
            versions = conn.execute(sa.text("SELECT current_setting('server_version'), extversion FROM pg_extension WHERE extname='vector'")).one()
            index = conn.execute(sa.text("SELECT indexdef FROM pg_indexes WHERE indexname='ix_rag_embedding_hnsw'")).scalar_one()
            sql = """EXPLAIN (ANALYZE, FORMAT JSON)
               SELECT c.chunk_id, 1 - (c.embedding <=> CAST(:v AS vector)) AS score
               FROM rag_chunks c JOIN rag_documents d USING (tenant, document_id)
               WHERE c.tenant=:tenant AND d.provider=:provider
               ORDER BY c.embedding <=> CAST(:v AS vector) LIMIT 16"""
            params = {"v": vec, "tenant": tenant, "provider": store.embedding.name}
            plan = conn.execute(sa.text(sql), params).scalar_one()[0]
            conn.execute(sa.text("SET LOCAL enable_seqscan = off"))
            conn.execute(sa.text("SET LOCAL enable_sort = off"))
            index_plan = conn.execute(sa.text(sql), params).scalar_one()[0]
        return {"postgresql": versions[0], "pgvector": versions[1], "cache": platform_cache.backend().name,
                "documents_chunks": store.counts(tenant), "bm25_returned": len(found["bm25"]),
                "hybrid_returned": len(found["hybrid"]), "tenant_isolated": True, "update_visible": True,
                "hnsw_index_registered": "USING hnsw" in index, "plan_root": plan["Plan"]["Node Type"],
                "default_plan_used_hnsw": "ix_rag_embedding_hnsw" in str(plan),
                "index_preference_used_hnsw": "ix_rag_embedding_hnsw" in str(index_plan),
                "query_execution_ms": plan["Execution Time"], "elapsed_ms": round((perf_counter()-started)*1000, 1)}
    finally:
        for owner, doc_id in ((tenant, "guide"), (tenant, "cache"), (neighbor, "guide")):
            store.delete(owner, doc_id)


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, indent=2))
