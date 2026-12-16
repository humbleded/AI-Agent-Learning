"""Tenant-scoped document catalog, chunk store, lexical and vector retrieval."""
from collections import Counter
from contextlib import contextmanager, nullcontext
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from threading import RLock
import time
from uuid import uuid4

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.pool import StaticPool

import platform_cache
from rag_lexical import keyword_index
from rag_providers import DIM, FeatureHash, LocalRerank, providers, rerank_candidates, terms
_ANY_VERSION = object()
_ALL_STORED = object()
MAX_TENANT_CHUNKS = 12000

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
sa.Index("ix_rag_chunk_lookup", chunks.c.tenant, chunks.c.chunk_id)

# One pending generation per tenant. A newer generation supersedes earlier work.
invalidations = sa.Table(
    "rag_cache_invalidations", metadata,
    sa.Column("tenant", sa.String(120), primary_key=True),
    sa.Column("generation", sa.String(32), nullable=False),
    sa.Column("queued_at", sa.BigInteger, nullable=False),
)
sa.Index("ix_rag_invalidation_queue", invalidations.c.queued_at)

sync_state = sa.Table(
    "rag_sync_state", metadata,
    sa.Column("tenant", sa.String(120), primary_key=True),
    sa.Column("generation", sa.String(32), nullable=False),
    sa.Column("status", sa.String(24), nullable=False),
    sa.Column("started_at", sa.BigInteger, nullable=False),
    sa.Column("finished_at", sa.BigInteger),
    sa.Column("last_success_at", sa.BigInteger),
    sa.Column("stats", sa.JSON, nullable=False),
    sa.Column("manifest", sa.JSON),
)
SYNC_TIMEOUT = 1800


class SyncBusy(RuntimeError):
    pass


class DocumentChanged(RuntimeError):
    pass


class _LiveCandidates:
    """Revalidate only this search's candidate IDs, never passages or vectors."""

    def __init__(self, store, tenant, vault_ids, recheck):
        self.store = store
        self.tenant = tenant
        self.vault_ids = vault_ids
        self.recheck = recheck
        self.unchanged = True
        self.revoked = set()

    def current(self, candidates):
        pairs = {(doc["source_id"], doc["chunk_id"]) for doc in candidates}
        # Later stages (including title promotion) must not revive a dropped passage.
        pairs.difference_update(self.revoked)
        if not pairs:
            return set()
        allowed = self.vault_ids.intersection(source for source, _ in pairs)
        if allowed and self.recheck:
            allowed = allowed.intersection(self.recheck(allowed))
        found = self.store._current_chunks(self.tenant, pairs, allowed)
        if found != pairs:
            self.unchanged = False
            self.revoked.update(pairs - found)
        return {chunk for _, chunk in found}


def digest(*parts):
    return sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _visible(tenant, vault_ids):
    """The caller supplies the live manifest. A tenant name alone never grants vault access."""
    owner = os.getenv("WORKBENCH_VAULT_TENANT", "demo-team")
    allowed = sorted(set(vault_ids or ())) if tenant == owner else []
    condition = cards.c.origin != "vault"
    if allowed:
        condition = sa.or_(condition, cards.c.source_id.in_(allowed))
    return sa.and_(cards.c.tenant == tenant, condition), digest("source-scope-v1", owner, allowed)


def _tenant_lock_key(tenant):
    return int.from_bytes(sha256(("rag:" + tenant).encode()).digest()[:8], signed=True)


@contextmanager
def _tenant_write(engine, tenant):
    # Acquire the database lock before counting, including when the tenant has no rows yet.
    # The in-process lock also protects the single connection used by SQLite :memory:.
    postgres = engine.dialect.name == "postgresql"
    with (nullcontext() if postgres else engine.workbench_write_lock), engine.begin() as conn:
        if postgres:
            conn.execute(sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": _tenant_lock_key(tenant)})
        else:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        yield conn


@contextmanager
def tenant_delivery(engine, tenant):
    """Serialize the final version read and dispatch with catalog commits, not network I/O."""
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.exec_driver_sql("SET LOCAL lock_timeout = '250ms'")
            conn.exec_driver_sql("SET LOCAL statement_timeout = '800ms'")
            conn.execute(sa.text("SELECT pg_advisory_xact_lock_shared(:key)"), {"key": _tenant_lock_key(tenant)})
            yield conn
        return
    # SQLite has no per-tenant shared advisory lock. BEGIN IMMEDIATE excludes
    # writers even in WAL mode; the process lock also protects :memory:.
    if not engine.workbench_write_lock.acquire(timeout=0.25):
        raise TimeoutError("catalog busy")
    try:
        with engine.connect() as conn:
            previous = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
            try:
                conn.exec_driver_sql("PRAGMA busy_timeout=250")
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                yield conn
            finally:
                conn.rollback()
                conn.exec_driver_sql(f"PRAGMA busy_timeout={int(previous)}")
    finally:
        engine.workbench_write_lock.release()


def _enqueue_invalidation(conn, tenant):
    insert = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
    values = {"generation": uuid4().hex, "queued_at": time.time_ns()}
    conn.execute(insert(invalidations).values(tenant=tenant, **values).on_conflict_do_update(
        index_elements=["tenant"], set_=values))
    return values["generation"]


def _deliver(engine, tenant, generation):
    # The write is already durable. Even an acknowledgement failure is safe to retry.
    try:
        platform_cache.invalidate(tenant)
        with engine.workbench_write_lock, engine.begin() as conn:
            conn.execute(invalidations.delete().where(
                invalidations.c.tenant == tenant, invalidations.c.generation == generation))
    except Exception:
        return False
    return True


def retry_invalidations(limit=16):
    engine = _engine(normalized_url())
    with engine.connect() as conn:
        pending = conn.execute(sa.select(invalidations.c.tenant, invalidations.c.generation)
                               .order_by(invalidations.c.queued_at).limit(limit)).all()
    delivered = 0
    for tenant, generation in pending:
        if not _deliver(engine, tenant, generation):
            break  # Avoid multiplying Redis timeouts while the shared service is unavailable.
        delivered += 1
    return delivered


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
        self.cache_identity = digest(str(engine.url), id(engine) if engine.url.database in (None, ":memory:") else "")

    def status(self):
        return {"backend": self.engine.dialect.name, "embedding_provider": self.embedding.name,
                "rerank_provider": self.reranker.name, "dimensions": DIM,
                "vector_search": "pgvector-hnsw" if self.engine.dialect.name == "postgresql" else "exact-cosine",
                "modes": ["bm25", "hybrid"]}

    def sync_snapshot(self, tenant):
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(sync_state).where(sync_state.c.tenant == tenant)).mappings().first()
        if not row:
            return {"status": "never", "started_at": None, "finished_at": None, "last_success_at": None,
                    "stats": {}, "manifest": None}
        state = {key: value for key, value in row.items() if key not in ("tenant", "generation")}
        if state["status"] == "running" and state["started_at"] + SYNC_TIMEOUT <= time.time():
            state["status"] = "failed"
        return state

    def begin_sync(self, tenant):
        with _tenant_write(self.engine, tenant) as conn:
            current = conn.execute(sa.select(sync_state).where(sync_state.c.tenant == tenant)).first()
            now = int(time.time())
            if current and current.status == "running" and current.started_at + SYNC_TIMEOUT > now:
                raise SyncBusy
            values = dict(generation=uuid4().hex, status="running", started_at=now, finished_at=None)
            if current:
                conn.execute(sync_state.update().where(sync_state.c.tenant == tenant).values(**values))
            else:
                conn.execute(sync_state.insert().values(tenant=tenant, stats={}, **values))
            return values["generation"]

    def finish_sync(self, tenant, generation, status, stats, manifest=None):
        now = int(time.time())
        values = dict(status=status, stats=stats, finished_at=now)
        if manifest is not None:
            values["manifest"] = sorted(manifest)
        if status == "complete":
            values["last_success_at"] = now
        with _tenant_write(self.engine, tenant) as conn:
            conn.execute(sync_state.update().where(sync_state.c.tenant == tenant,
                         sync_state.c.generation == generation, sync_state.c.status == "running").values(**values))

    @staticmethod
    def _check_generation(conn, tenant, generation):
        if generation is not None and not conn.scalar(sa.select(sync_state.c.generation).where(
                sync_state.c.tenant == tenant, sync_state.c.generation == generation,
                sync_state.c.status == "running", sync_state.c.started_at > time.time() - SYNC_TIMEOUT)):
            raise SyncBusy

    def catalog(self, tenant, origin=None):
        stmt = sa.select(cards.c.document_id, cards.c.fingerprint, cards.c.source_id, cards.c.provider,
                         cards.c.input_fields, cards.c.relative_path).where(cards.c.tenant == tenant)
        if origin:
            stmt = stmt.where(cards.c.origin == origin)
        with self.engine.connect() as conn:
            return {r.document_id: r._asdict() for r in conn.execute(stmt)}

    def vault_paths(self, tenant, identifiers=None):
        stmt = sa.select(cards.c.source_id, cards.c.relative_path).where(
            cards.c.tenant == tenant, cards.c.origin == "vault")
        if identifiers is not None:
            stmt = stmt.where(cards.c.source_id.in_(identifiers))
        with self.engine.connect() as conn:
            return conn.execute(stmt.order_by(cards.c.relative_path)).all()

    def read_parts(self, tenant, document_id, *, vault_ids=None):
        visible, _ = _visible(tenant, vault_ids)
        with self.engine.connect() as conn:
            return list(conn.scalars(sa.select(chunks.c.body).select_from(chunks.join(cards)).where(
                visible, chunks.c.document_id == document_id).order_by(chunks.c.ordinal)))

    def practice_chunks(self, tenant):
        # Non-vault tenants draw from their own imported documents, in the same 12,000-chunk budget as search.
        stmt = (sa.select(cards.c.title, cards.c.source_id, chunks.c.chunk_id, chunks.c.body.label("excerpt"))
                .select_from(chunks.join(cards)).where(_visible(tenant, ())[0])
                .order_by(chunks.c.document_id, chunks.c.ordinal).limit(MAX_TENANT_CHUNKS + 1).execution_options(yield_per=100))
        with self.engine.connect() as conn:
            for n, row in enumerate(conn.execute(stmt).mappings()):
                if n == MAX_TENANT_CHUNKS:
                    raise ValueError("knowledge_index_limit")
                yield row

    def _current_chunks(self, tenant, versions, vault_ids, *, connection=None):
        # chunk_id incorporates the entire document fingerprint. Each check uses
        # a fresh transaction and the tenant/chunk index, with no lock over provider I/O.
        pair = (cards.c.source_id, chunks.c.chunk_id)
        stmt = sa.select(*pair).select_from(chunks.join(cards)).where(
            _visible(tenant, vault_ids)[0], chunks.c.tenant == tenant,
            chunks.c.chunk_id.in_([key for _, key in versions]))
        if connection is not None:
            return set(map(tuple, connection.execute(stmt))).intersection(versions)
        with self.engine.connect() as conn:
            return set(map(tuple, conn.execute(stmt))).intersection(versions)

    def has_practice_chunks(self, tenant, versions):
        return self._current_chunks(tenant, versions, ()) == set(versions)

    def counts(self, tenant, *, vault_ids=_ALL_STORED):
        # Internal storage accounting includes retained snapshots. Public status passes a manifest.
        visible = cards.c.tenant == tenant if vault_ids is _ALL_STORED else _visible(tenant, vault_ids)[0]
        with self.engine.connect() as conn:
            return tuple(conn.scalar(sa.select(sa.func.count()).select_from(table).where(visible))
                         for table in (cards, chunks.join(cards)))

    def put_text(self, tenant, document_id, title, content, *, origin="upload", relative_path=None, write_guard=nullcontext):
        return self.put_parts(tenant, document_id, title, content, split_text(content), origin=origin,
                              relative_path=relative_path, write_guard=write_guard)

    def put_parts(self, tenant, document_id, title, content, parts, *, origin="upload",
                  relative_path=None, input_fields=None, source_id=None, expected_version=_ANY_VERSION,
                  write_guard=nullcontext, force_reindex=False, sync_generation=None, reject_conflict=False):
        if not tenant or not document_id or not parts or any(not p.strip() for p in parts):
            raise ValueError("invalid_document")
        if len(parts) > MAX_TENANT_CHUNKS:
            raise ValueError("tenant_chunk_limit_exceeded")
        if len(content.encode()) > 8 * 1024 * 1024:
            raise ValueError("document_limit")
        source_id = source_id or digest(tenant, document_id)[:24]
        relative_path = relative_path or title
        fields = input_fields or {}
        fingerprint = digest(title, relative_path, content, parts, fields, self.embedding.name)
        criteria = (cards.c.tenant == tenant, cards.c.document_id == document_id)
        identical = sa.select(cards.c.fingerprint).where(*criteria, cards.c.origin == origin, cards.c.source_id == source_id)
        if not force_reindex:
            with self.engine.connect() as conn:
                if conn.scalar(identical) == fingerprint:
                    return source_id
        vectors = self.embedding.embed(parts)
        if len(vectors) != len(parts):
            raise ValueError("incomplete_embeddings")
        values = dict(tenant=tenant, document_id=document_id, source_id=source_id, title=title, origin=origin,
                      body=content, relative_path=relative_path, fingerprint=fingerprint, provider=self.embedding.name,
                      input_fields=fields)
        insert = pg_insert if self.engine.dialect.name == "postgresql" else sqlite_insert
        with write_guard(), _tenant_write(self.engine, tenant) as conn:
            self._check_generation(conn, tenant, sync_generation)
            # Two workers may have finished embedding identical input in parallel.
            if not force_reindex and conn.scalar(identical) == fingerprint:
                return source_id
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
                if reject_conflict or force_reindex:
                    raise DocumentChanged
                return source_id
            current, previous = conn.execute(sa.select(
                sa.func.count(), sa.func.count().filter(chunks.c.document_id == document_id)
            ).select_from(chunks).where(chunks.c.tenant == tenant)).one()
            if current - previous + len(parts) > MAX_TENANT_CHUNKS:
                raise ValueError("tenant_chunk_limit_exceeded")
            conn.execute(chunks.delete().where(chunks.c.tenant == tenant, chunks.c.document_id == document_id))
            conn.execute(chunks.insert(), [dict(tenant=tenant, document_id=document_id, ordinal=i, body=part,
                                               chunk_id=digest(tenant, document_id, fingerprint, i), embedding=vector)
                                           for i, (part, vector) in enumerate(zip(parts, vectors, strict=True))])
            generation = _enqueue_invalidation(conn, tenant)
        _deliver(self.engine, tenant, generation)
        return source_id

    def delete(self, tenant, document_id, *, expected_version=None, sync_generation=None):
        with _tenant_write(self.engine, tenant) as conn:
            self._check_generation(conn, tenant, sync_generation)
            stmt = cards.delete().where(cards.c.tenant == tenant, cards.c.document_id == document_id)
            if expected_version is not None:
                stmt = stmt.where(cards.c.fingerprint == expected_version)
            if not conn.execute(stmt).rowcount:
                return False
            generation = _enqueue_invalidation(conn, tenant)
        _deliver(self.engine, tenant, generation)
        return True

    def read_source(self, tenant, source_id, *, vault_ids=None):
        visible, _ = _visible(tenant, vault_ids)
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(cards.c.title, cards.c.relative_path, cards.c.source_id,
                                         cards.c.body.label("content")).where(
                                             visible, cards.c.source_id == source_id)).mappings().one_or_none()
        if row is None:
            raise ValueError("source_not_found")
        return dict(row)

    def citation_locations(self, tenant, sources, *, vault_ids=None):
        """Recheck authorization, chunk identity and verbatim source text in one DB query."""
        if not sources:
            return {}
        visible, _ = _visible(tenant, vault_ids)
        position = sa.func.strpos if self.engine.dialect.name == "postgresql" else sa.func.instr
        stmt = (sa.select(cards.c.source_id, chunks.c.chunk_id, chunks.c.body,
                          position(cards.c.body, chunks.c.body).label("position"))
                .select_from(chunks.join(cards))
                .where(visible, chunks.c.chunk_id.in_([row["chunk_id"] for row in sources])))
        with self.engine.connect() as conn:
            positions = {(s, k, text): pos - 1 for s, k, text, pos in conn.execute(stmt) if pos > 0}
        return {s["citation_id"]: positions[key] for s in sources
                if (key := (s["source_id"], s["chunk_id"], s["excerpt"])) in positions}

    def search(self, tenant, query, mode="hybrid", limit=4, *, vault_ids=None):
        return self.retrieve(tenant, query, mode, limit, vault_ids=vault_ids)["sources"]

    def current_sources(self, tenant, sources, *, vault_ids, recheck):
        live = _LiveCandidates(self, tenant, vault_ids, recheck)
        valid = live.current(sources)
        return [doc for doc in sources if doc["chunk_id"] in valid]

    def retrieve(self, tenant, query, mode="hybrid", limit=4, *, vault_ids=None, debug=False, recheck=None, weight=None):
        if mode not in ("bm25", "hybrid") or not tenant or not 1 <= limit <= 20 or not 1 <= len(query.strip()) <= 2000:
            raise ValueError("invalid_search")
        # The committed SQL version prevents stale cache hits even if Redis failed after a write.
        vault_ids = frozenset(vault_ids or ())
        live = _LiveCandidates(self, tenant, vault_ids, recheck)
        visible, scope_version = _visible(tenant, vault_ids)
        with self.engine.connect() as conn:
            revisions = [tuple(row) for row in conn.execute(sa.select(
                cards.c.document_id, cards.c.source_id, cards.c.fingerprint).where(visible).order_by(cards.c.document_id))]
        snapshot = digest(tenant, self.cache_identity, scope_version, revisions, MAX_TENANT_CHUNKS)
        key = digest("retrieval-v5", snapshot, mode, limit, query, self.embedding.name, self.reranker.name,
                     getattr(self.reranker, "timeout", None), getattr(self.reranker, "fallback", None))
        def compute():
            return self._search(visible, query, mode, limit, snapshot, revisions, debug, live,
                                weight if debug else None)
        # Never prolong an outage by caching fallback order. Debug requests replay all stages.
        if debug:
            return compute()
        result = platform_cache.cached_search(
            tenant, key, compute, cacheable=lambda result: live.unchanged and not result["rerank_degraded"])
        # Personalization stays outside the shared cache. Its live memory read may
        # block, so recheck document versions after weighting, even on a cache hit.
        if weight:
            result = weight(tenant, result)
        valid = live.current(result["sources"])
        return {**result, "sources": [doc for doc in result["sources"] if doc["chunk_id"] in valid]}

    def _search(self, visible, query, mode, limit, snapshot, revisions, debug, live, debug_weight):
        join = chunks.join(cards)
        cols = [chunks.c.chunk_id, chunks.c.body.label("excerpt"), cards.c.source_id,
                cards.c.title, cards.c.relative_path, cards.c.document_id, cards.c.fingerprint]
        pg = self.engine.dialect.name == "postgresql"
        pool = max(16, 4 * limit)
        query_terms = Counter(terms(query))
        output = {"sources": [], "rerank_degraded": False, "rerank_reason": None}
        if debug:
            output.update(keyword=[], vector=[], fusion=[], reranked=[], title_leads=[])
        if not query_terms:
            return output
        with self.engine.connect() as conn:
            def load():
                seen, docs = {}, {}
                rows = conn.execute(sa.select(*cols).select_from(join).where(visible)
                                    .order_by(chunks.c.document_id, chunks.c.ordinal).limit(MAX_TENANT_CHUNKS + 1))
                for row in rows:
                    if len(docs) >= MAX_TENANT_CHUNKS:
                        raise ValueError("knowledge_index_limit")
                    doc = row._asdict()
                    seen[doc.pop("document_id")] = (row.source_id, doc.pop("fingerprint"))
                    docs[row.chunk_id] = doc
                live.unchanged = seen == {doc_id: (src, rev) for doc_id, src, rev in revisions}
                return docs, live.unchanged
            index = keyword_index(snapshot, query_terms, load)
            docs = index.docs
            if not docs:
                return output
            lexical = index.search(query_terms)[:pool]
            def stage(pairs):
                return [{**docs[key], "rank": rank, "score": score} for rank, (key, score) in enumerate(pairs, 1)]
            if debug:
                output["keyword"] = stage(lexical)
                for hit in output["keyword"]:
                    present = set(terms(hit["excerpt"]))
                    hit["matched_terms"] = [term[:64] for term in query_terms if term in present][:12]
            ranking = [key for key, _ in lexical]
            if mode == "hybrid":
                vec = self.embedding.embed([query])[0]
                # Feature hashing may collide. For the local word-based model require actual term overlap.
                eligible = set(key for key, _ in lexical)
                if pg:
                    # pgvector 0.8+ can visit more HNSW candidates when tenant filtering discards neighbors.
                    # Older pgvector versions reserve the hnsw prefix and reject this setting.
                    # Keep it transaction-local and avoid issuing a second version query.
                    conn.execute(sa.text("""
                        SELECT set_config('hnsw.iterative_scan', 'strict_order', true)
                        FROM pg_extension WHERE extname='vector'
                          AND CAST(regexp_match(extversion, '^([0-9]+)[.]([0-9]+)') AS int[]) >= ARRAY[0,8]
                    """))
                    distance = chunks.c.embedding.op("<=>", return_type=sa.Float)(sa.type_coerce(vec, Vector(DIM)))
                    matches = conn.execute(sa.select(chunks.c.chunk_id, 1 - distance).select_from(join)
                                           .where(visible, cards.c.provider == self.embedding.name)
                                           .order_by(distance).limit(pool)).all()
                else:
                    result = conn.execute(sa.select(chunks.c.chunk_id, chunks.c.embedding).select_from(join).where(
                        visible, cards.c.provider == self.embedding.name))
                    matches = sorted(((key, sum(a*b for a, b in zip(vec, vector, strict=True))) for key, vector in result),
                                     key=lambda pair: (-pair[1], pair[0]))[:pool]
                vectors = [(key, score) for key, score in matches if key in docs and score is not None and score > 0.18
                           and (not isinstance(self.embedding, FeatureHash) or key in eligible
                                or query_terms.keys() & set(terms(docs[key]["excerpt"])))]
                fused = Counter()
                for ordered in [ranking, [key for key, _ in vectors]]:
                    for rank, key in enumerate(ordered, start=1):
                        fused[key] += 1 / (60 + rank)
                ranking = sorted(fused, key=lambda key: (-fused[key], key))[:pool]
                if debug:
                    output["vector"] = stage(vectors)
                    output["fusion"] = stage((key, fused[key]) for key in ranking)
        if mode == "hybrid" and ranking:
            # Embedding may have run for seconds. Fence every passage, not only the final top k.
            valid = live.current(docs[key] for key in ranking)
            ranking = [key for key in ranking if key in valid]
        if mode == "hybrid" and ranking:
            def still_visible():
                return live.current(docs[key] for key in ranking) == set(ranking)
            indices, reason = rerank_candidates(self.reranker, query, [docs[key]["excerpt"] for key in ranking],
                                                can_retry=still_visible)
            if reason:
                output.update(rerank_degraded=True, rerank_reason=reason)
            ranking = [ranking[i] for i in indices]
            if debug:
                output["reranked"] = stage((key, None) for key in ranking)
        # A course index can repeat the topic far more often than its definition.
        # For exact title/alias lookups, include the primary note before related material.
        # During a reranker outage the final order must be exactly the authorized RRF order.
        leads = [] if output["rerank_degraded"] else title_leads(query, docs)
        # Recheck after reranking, including title-only hits and discarded debug candidates.
        candidates = set(ranking).union(leads)
        stages = ("keyword", "vector", "fusion", "reranked")
        if debug:
            candidates.update(hit["chunk_id"] for name in stages for hit in output[name])
        valid = live.current(docs[key] for key in candidates)
        ranking = [key for key in ranking if key in valid]
        leads = [key for key in leads if key in valid]
        if output["rerank_degraded"]:
            from telemetry import span
            with span("retrieval", "rag.rerank_fallback") as trace:
                trace["code"] = output["rerank_reason"]
                trace["source_ids"] = [docs[key]["source_id"] for key in ranking[:limit]]
        lexical_only = mode == "bm25" or (isinstance(self.embedding, FeatureHash) and isinstance(self.reranker, LocalRerank))
        if lexical_only and not output["rerank_degraded"] and len(query_terms) >= 8:
            # A lone Chinese bigram in a long question is weak evidence for a literal extract.
            # Preserve named topics, technical identifiers, semantic providers and RRF fallback.
            def relevant(key):
                overlap = query_terms.keys() & set(terms(docs[key]["excerpt"]))
                return (len(overlap) > 1 or any(term.isascii() for term in overlap)
                        or overlap.intersection(terms(docs[key]["title"])))
            ranking = [key for key in ranking if relevant(key)]
        ranking = list(dict.fromkeys(leads + ranking))
        output["sources"] = [dict(docs[k]) for k in ranking[:limit]]
        if debug:
            if debug_weight and output["sources"] and not output["rerank_degraded"]:
                output = debug_weight(live.tenant, output)
                valid = live.current(docs[key] for key in valid)
                output["sources"] = [hit for hit in output["sources"] if hit["chunk_id"] in valid]
            for name in stages:
                output[name] = [hit for hit in output[name] if hit["chunk_id"] in valid]
                for rank, hit in enumerate(output[name], 1):
                    hit["rank"] = rank
            output["title_leads"] = [key for key in leads if key in valid]
        return output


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


@lru_cache(maxsize=8)
def _engine(url):
    return create_engine(url)


def get_store(offline_only=False):
    return RagStore(_engine(normalized_url()), *providers(offline_only))
