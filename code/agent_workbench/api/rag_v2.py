"""Tenant-scoped document catalog, chunk store, lexical and vector retrieval."""
from collections import Counter
from functools import lru_cache
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
from threading import RLock

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.pool import StaticPool

import platform_cache
from rag_providers import DIM, FeatureHash, InvalidProviderResponse, providers, terms
_ANY_VERSION = object()

metadata = sa.MetaData()
cards = sa.Table(
    "rag_documents", metadata,
    sa.Column("tenant", sa.String(120), primary_key=True),
    sa.Column("document_id", sa.String(350), primary_key=True),
    sa.Column("source_id", sa.String(24), nullable=False),
    sa.Column("origin", sa.String(24), nullable=False),
    sa.Column("title", sa.Text, nullable=False), sa.Column("relative_path", sa.Text, nullable=False),
    sa.Column("body", sa.Text, nullable=False), sa.Column("fingerprint", sa.String(64), nullable=False),
    sa.Column("input_fields", sa.JSON, nullable=False), sa.Column("provider", sa.Text, nullable=False),
    sa.UniqueConstraint("tenant", "source_id", name="uq_rag_source"),
)

chunks = sa.Table(
    "rag_chunks", metadata,
    sa.Column("tenant", sa.String(120), primary_key=True),
    sa.Column("document_id", sa.String(350), primary_key=True),
    sa.Column("ordinal", sa.Integer, primary_key=True),
    sa.Column("chunk_id", sa.String(64), nullable=False),
    sa.Column("body", sa.Text, nullable=False),
    sa.Column("embedding", sa.JSON().with_variant(Vector(DIM), "postgresql"), nullable=False),
    sa.ForeignKeyConstraint(["tenant", "document_id"], ["rag_documents.tenant", "rag_documents.document_id"],
                            ondelete="CASCADE"),
)
sa.Index("ix_rag_embedding_hnsw", chunks.c.embedding, postgresql_using="hnsw",
         postgresql_ops={"embedding": "vector_cosine_ops"}).ddl_if(dialect="postgresql")


def digest(*parts):
    return sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def split_text(content):
    from langchain_text_splitters import RecursiveCharacterTextSplitter
    return RecursiveCharacterTextSplitter(chunk_size=900, chunk_overlap=120,
                                          separators=["\n\n", "\n", "。", " ", ""]).split_text(content)


def normalized_url():
    url = os.getenv("WORKBENCH_DATABASE_URL")
    if not url:
        root = Path(os.getenv("WORKBENCH_DATA_DIR", Path(__file__).resolve().parents[2] / "stage6/engineering_docs_rag/.ingest_store"))
        root.mkdir(parents=True, exist_ok=True)
        return "sqlite:///" + (root.resolve() / "rag.sqlite3").as_posix()
    return url.replace("postgresql://", "postgresql+psycopg://", 1) if url.startswith("postgresql://") else url


def create_engine(url):
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15}
        if url in ("sqlite://", "sqlite:///:memory:"):
            kwargs["poolclass"] = StaticPool
    engine = sa.create_engine(url, **kwargs)
    if engine.dialect.name == "sqlite":
        @sa.event.listens_for(engine, "connect")
        def set_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")
        metadata.create_all(engine)
    engine.workbench_write_lock = RLock()
    return engine


class RagStore:
    def __init__(self, engine, embedding, reranker):
        self.engine = engine
        self.embedding = embedding
        self.reranker = reranker
        self.lock = engine.workbench_write_lock
        self.cache_identity = digest(str(engine.url), id(engine) if engine.url.database in (None, ":memory:") else "")

    def status(self):
        return {"backend": self.engine.dialect.name, "embedding_provider": self.embedding.name,
                "rerank_provider": self.reranker.name, "dimensions": DIM,
                "vector_search": "pgvector-hnsw" if self.engine.dialect.name == "postgresql" else "exact-cosine",
                "modes": ["bm25", "hybrid"]}

    def catalog(self, tenant, origin=None):
        stmt = sa.select(cards.c.document_id, cards.c.fingerprint, cards.c.source_id, cards.c.provider,
                         cards.c.input_fields).where(cards.c.tenant == tenant)
        if origin:
            stmt = stmt.where(cards.c.origin == origin)
        with self.engine.connect() as conn:
            return {r.document_id: r._asdict() for r in conn.execute(stmt)}

    def read_parts(self, tenant, document_id):
        with self.engine.connect() as conn:
            return list(conn.scalars(sa.select(chunks.c.body).where(
                chunks.c.tenant == tenant, chunks.c.document_id == document_id).order_by(chunks.c.ordinal)))

    def practice_chunks(self, tenant):
        # Non-vault tenants draw from their own imported documents, in the same 12,000-chunk budget as search.
        stmt = (sa.select(cards.c.title, cards.c.source_id, chunks.c.body.label("excerpt"))
                .select_from(chunks.join(cards)).where(chunks.c.tenant == tenant, cards.c.origin != "vault")
                .order_by(chunks.c.document_id, chunks.c.ordinal).limit(12001).execution_options(yield_per=100))
        with self.engine.connect() as conn:
            for n, row in enumerate(conn.execute(stmt).mappings()):
                if n == 12000:
                    raise ValueError("knowledge_index_limit")
                yield row

    def counts(self, tenant):
        with self.engine.connect() as conn:
            return tuple(conn.scalar(sa.select(sa.func.count()).select_from(table).where(table.c.tenant == tenant))
                         for table in [cards, chunks])

    def put_text(self, tenant, document_id, title, content, *, origin="upload", relative_path=None):
        return self.put_parts(tenant, document_id, title, content, split_text(content), origin=origin,
                              relative_path=relative_path)

    def put_parts(self, tenant, document_id, title, content, parts, *, origin="upload",
                  relative_path=None, input_fields=None, source_id=None, expected_version=_ANY_VERSION):
        if not tenant or not document_id or not parts or any(not p.strip() for p in parts):
            raise ValueError("invalid_document")
        if len(parts) > 12000 or len(content.encode()) > 8 * 1024 * 1024:
            raise ValueError("document_limit")
        source_id = source_id or digest(tenant, document_id)[:24]
        relative_path = relative_path or title
        fields = input_fields or {}
        fingerprint = digest(title, relative_path, content, parts, fields, self.embedding.name)
        criteria = (cards.c.tenant == tenant, cards.c.document_id == document_id)
        with self.engine.connect() as conn:
            if conn.scalar(sa.select(cards.c.fingerprint).where(*criteria)) == fingerprint:
                return source_id
        vectors = self.embedding.embed(parts)
        if len(vectors) != len(parts):
            raise ValueError("incomplete_embeddings")
        values = dict(tenant=tenant, document_id=document_id, source_id=source_id, title=title, origin=origin,
                      body=content, relative_path=relative_path, fingerprint=fingerprint, provider=self.embedding.name,
                      input_fields=fields)
        insert = pg_insert if self.engine.dialect.name == "postgresql" else sqlite_insert
        # Upsert the parent first. Its row lock serializes competing replacements of the same document.
        with self.lock, self.engine.begin() as conn:
            statement = insert(cards).values(**values)
            replacement = {k: v for k, v in values.items() if k not in ("tenant", "document_id")}
            if expected_version is None:
                statement = statement.on_conflict_do_nothing(index_elements=["tenant", "document_id"])
            elif expected_version is not _ANY_VERSION:
                statement = cards.update().where(*criteria, cards.c.fingerprint == expected_version).values(**replacement)
            else:
                statement = statement.on_conflict_do_update(
                    index_elements=["tenant", "document_id"], set_=replacement)
            if not conn.execute(statement).rowcount:
                return source_id
            conn.execute(chunks.delete().where(chunks.c.tenant == tenant, chunks.c.document_id == document_id))
            conn.execute(chunks.insert(), [dict(tenant=tenant, document_id=document_id, ordinal=i, body=part,
                                               chunk_id=digest(tenant, document_id, fingerprint, i), embedding=vector)
                                           for i, (part, vector) in enumerate(zip(parts, vectors, strict=True))])
        platform_cache.invalidate(tenant)
        return source_id

    def delete(self, tenant, document_id, *, expected_version=None):
        with self.lock, self.engine.begin() as conn:
            stmt = cards.delete().where(cards.c.tenant == tenant, cards.c.document_id == document_id)
            if expected_version is not None:
                stmt = stmt.where(cards.c.fingerprint == expected_version)
            conn.execute(stmt)
        platform_cache.invalidate(tenant)

    def read_source(self, tenant, source_id):
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(cards.c.title, cards.c.relative_path, cards.c.source_id,
                                         cards.c.body.label("content")).where(
                                             cards.c.tenant == tenant, cards.c.source_id == source_id)).mappings().one_or_none()
        if row is None:
            raise ValueError("source_not_found")
        return dict(row)

    def search(self, tenant, query, mode="hybrid", limit=4):
        if mode not in ("bm25", "hybrid") or not tenant or not 1 <= limit <= 20 or not 1 <= len(query.strip()) <= 2000:
            raise ValueError("invalid_search")
        # The committed SQL version prevents stale cache hits even if Redis failed after a write.
        with self.engine.connect() as conn:
            revisions = list(conn.scalars(sa.select(cards.c.fingerprint).where(
                cards.c.tenant == tenant).order_by(cards.c.document_id)))
        key = digest("title-lookup-v1", self.cache_identity, revisions, mode, limit, query, self.embedding.name, self.reranker.name)
        return platform_cache.cached_search(tenant, key, lambda: self._search(tenant, query, mode, limit))

    def _search(self, tenant, query, mode, limit):
        join = chunks.join(cards)
        cols = [chunks.c.chunk_id, chunks.c.body.label("excerpt"), cards.c.source_id,
                cards.c.title, cards.c.relative_path, cards.c.provider]
        pg = self.engine.dialect.name == "postgresql"
        pool = max(16, 4 * limit)
        query_terms = Counter(terms(query))
        if not query_terms:
            return []
        with self.engine.connect() as conn:
            rows = conn.execute(sa.select(*cols).select_from(join).where(chunks.c.tenant == tenant)
                                .order_by(chunks.c.document_id, chunks.c.ordinal).limit(12001)).mappings().all()
            if len(rows) > 12000:
                raise ValueError("knowledge_index_limit")
            if not rows:
                return []
            docs = {r["chunk_id"]: dict(r) for r in rows}
            lexical = bm25(query_terms, docs)[:pool]
            ranking = [key for key, _ in lexical]
            if mode == "hybrid":
                vec = self.embedding.embed([query])[0]
                # Feature hashing may collide. For the local word-based model require actual term overlap.
                eligible = set(key for key, _ in lexical)
                if pg:
                    # pgvector 0.8+ can visit more HNSW candidates when tenant filtering discards neighbors.
                    conn.execute(sa.text("SET LOCAL hnsw.iterative_scan = strict_order"))
                    matches = conn.execute(sa.text("""
                        SELECT c.chunk_id, 1 - (c.embedding <=> CAST(:v AS vector)) AS score
                        FROM rag_chunks c JOIN rag_documents d USING (tenant, document_id)
                        WHERE c.tenant = :tenant AND d.provider = :provider
                        ORDER BY c.embedding <=> CAST(:v AS vector) LIMIT :cap
                    """), {"v": json.dumps(vec), "tenant": tenant, "provider": self.embedding.name, "cap": pool}).all()
                else:
                    result = conn.execute(sa.select(chunks.c.chunk_id, chunks.c.embedding).select_from(join).where(
                        chunks.c.tenant == tenant, cards.c.provider == self.embedding.name))
                    matches = sorted(((key, sum(a*b for a, b in zip(vec, vector, strict=True))) for key, vector in result),
                                     key=lambda pair: (-pair[1], pair[0]))[:pool]
                vector_rank = [key for key, score in matches if key in docs and score is not None and score > 0.18
                               and (not isinstance(self.embedding, FeatureHash) or key in eligible
                                    or query_terms.keys() & set(terms(docs[key]["excerpt"])))]
                fused = Counter()
                for ordered in [ranking, vector_rank]:
                    for rank, key in enumerate(ordered, start=1):
                        fused[key] += 1 / (60 + rank)
                ranking = sorted(fused, key=lambda key: (-fused[key], key))[:pool]
        if mode == "hybrid" and ranking:
            try:
                indices = self.reranker.rank(query, [docs[key]["excerpt"] for key in ranking])
            except InvalidProviderResponse as cause:
                # Only discard the unusable reranking. The fused candidates already belong to this tenant.
                from telemetry import span
                with span("retrieval", "rag.rerank_fallback") as trace:
                    trace["code"] = str(cause)
                    trace["source_ids"] = [docs[key]["source_id"] for key in ranking[:limit]]
            else:
                ranking = [ranking[i] for i in indices]
        # A course index can repeat the topic far more often than its definition.
        # For exact title/alias lookups, include the primary note before related material.
        ranking = list(dict.fromkeys(title_leads(query, docs) + ranking))
        return [{field: value for field, value in docs[k].items() if field != "provider"} for k in ranking[:limit]]


def title_leads(query, docs):
    query = query.strip().rstrip("？?。").strip().casefold()
    topic = re.sub(r"^(?:什么是\s*|what is\s+)|(?:\s*(?:是什么|是什么意思|的?定义|的?概念))+$", "", query).strip()
    if not topic:
        return []
    leads = {}
    # SQL orders chunks from each document by ordinal. Skip metadata / link-only chunks.
    for key, doc in docs.items():
        if doc["source_id"] in leads:
            continue
        title = doc["title"].casefold()
        aliases = [part.strip() for part in re.split(r"[()（）]", title) if part.strip()]
        if topic not in (title, *aliases, " ".join(aliases), " ".join(reversed(aliases))):
            continue
        body = re.sub(r"^---[^\S\n]*\n.*?\n---(?:\n|$)", "", doc["excerpt"], count=1, flags=re.S)
        if any(line.strip() and not line.lstrip().startswith(("#", "- [[", "* [[")) for line in body.splitlines()):
            leads[doc["source_id"]] = key
    return list(leads.values())


def bm25(query_terms, docs):
    counters = {key: Counter(terms(doc["excerpt"])) for key, doc in docs.items()}
    avg = sum(sum(freq.values()) for freq in counters.values()) / len(counters) or 1
    weights = {}
    for term in query_terms:
        frequency = sum(term in counts for counts in counters.values())
        weights[term] = math.log1p((len(docs) - frequency + .5) / (frequency + .5))
    scores = []
    for key, counts in counters.items():
        norm = 1.2 * (.25 + .75 * sum(counts.values()) / avg)
        score = sum(weights[t] * counts[t] * 2.2 / (counts[t] + norm) for t in query_terms if t in counts)
        if score > 0:
            scores.append((key, score))
    return sorted(scores, key=lambda pair: (-pair[1], pair[0]))


@lru_cache(maxsize=8)
def _engine(url):
    return create_engine(url)


def get_store(offline_only=False):
    return RagStore(_engine(normalized_url()), *providers(offline_only))
