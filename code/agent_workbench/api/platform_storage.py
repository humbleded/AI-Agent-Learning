"""Tenant-owned long-term memories and upload/job state in a bounded SQLite store."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import unicodedata
from typing import Literal
import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from platform_auth import principal
from rag_providers import terms

router = APIRouter(prefix="/api/memory")
_schema_lock = threading.Lock()
_initialized = set()
SCHEMA = """
CREATE TABLE IF NOT EXISTS memory(
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, owner TEXT NOT NULL,
 kind TEXT NOT NULL, content TEXT NOT NULL, source TEXT NOT NULL,
 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, expires_at INTEGER);
CREATE INDEX IF NOT EXISTS memory_owner ON memory(tenant,owner,updated_at);
CREATE INDEX IF NOT EXISTS memory_expiry ON memory(expires_at) WHERE expires_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS media(
 id TEXT NOT NULL, tenant TEXT NOT NULL, owner TEXT NOT NULL, name TEXT NOT NULL,
 mime TEXT NOT NULL, kind TEXT NOT NULL, provider TEXT NOT NULL, description TEXT NOT NULL,
 body BLOB NOT NULL, source_id TEXT, created_at INTEGER NOT NULL,
 lease TEXT, lease_until INTEGER NOT NULL DEFAULT 0, parsed INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(tenant,id));
CREATE INDEX IF NOT EXISTS media_tenant ON media(tenant,created_at);
CREATE TABLE IF NOT EXISTS imports(
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, owner TEXT NOT NULL,
 title TEXT NOT NULL, content TEXT NOT NULL, status TEXT NOT NULL, progress INTEGER NOT NULL,
 source_id TEXT, updated_at INTEGER NOT NULL, lease TEXT);
CREATE INDEX IF NOT EXISTS imports_pending ON imports(status,updated_at);
CREATE INDEX IF NOT EXISTS imports_owner ON imports(tenant,owner,updated_at DESC,id);
-- Existing queues retain their original rows. A legacy job gets its run record on first claim.
CREATE TABLE IF NOT EXISTS import_runs(
 job_id TEXT PRIMARY KEY REFERENCES imports(id) ON DELETE CASCADE,
 request_key TEXT UNIQUE, payload_hash TEXT,
 attempts INTEGER NOT NULL DEFAULT 0, next_retry_at INTEGER NOT NULL DEFAULT 0,
 error_code TEXT);
CREATE TABLE IF NOT EXISTS studio_tasks(
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, owner TEXT NOT NULL,
 title TEXT NOT NULL, question TEXT NOT NULL, status TEXT NOT NULL, result_json TEXT,
 sources_json TEXT NOT NULL, steps_json TEXT NOT NULL, index_stats_json TEXT,
 error TEXT, error_next_step TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS studio_tasks_owner ON studio_tasks(tenant,owner,updated_at DESC);
CREATE TABLE IF NOT EXISTS studio_runs(
 task_id TEXT PRIMARY KEY REFERENCES studio_tasks(id) ON DELETE CASCADE,
 trace_id TEXT NOT NULL, deadline INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS studio_deadlines ON studio_runs(deadline);
CREATE TABLE IF NOT EXISTS studio_evidence(
 task_id TEXT PRIMARY KEY REFERENCES studio_tasks(id) ON DELETE CASCADE,
 versions_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS security_accounts(
 username TEXT PRIMARY KEY, tenant TEXT NOT NULL, role TEXT NOT NULL,
 credential_tag TEXT NOT NULL, token_version INTEGER NOT NULL, session_version TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS security_audit(
 id INTEGER PRIMARY KEY AUTOINCREMENT, created_at_ms INTEGER NOT NULL, tenant TEXT,
 actor TEXT, event TEXT NOT NULL, status INTEGER NOT NULL, target TEXT, reason TEXT, client_tag TEXT);
CREATE INDEX IF NOT EXISTS security_audit_tenant ON security_audit(tenant,id DESC);
"""


@contextmanager
def database():
    path = Path(os.getenv("WORKBENCH_STATE_DIR", ".workbench-data")).resolve() / "platform.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        with _schema_lock:
            if path not in _initialized:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA)
                columns = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
                for name, definition in (("lease","TEXT"),("lease_until","INTEGER NOT NULL DEFAULT 0"),
                                         ("parsed","INTEGER NOT NULL DEFAULT 0")):
                    if name not in columns:
                        conn.execute(f"ALTER TABLE media ADD COLUMN {name} {definition}")
                _initialized.add(path)
        with conn:
            yield conn
    finally:
        conn.close()


_unsafe = re.compile(
    r"(ignore|override|disregard|forget|bypass).{0,35}(instruction|previous|above|rule|prompt|system)|"
    r"(system|assistant|developer|tool)\s*[:：]|<\||\[/?inst\]|"
    r"(忽略|无视|绕过|覆盖|忘掉).{0,18}(指令|规则|提示|之前|以上|限制)|"
    r"(泄露|输出|获取|透露).{0,12}(密钥|密码|凭据|系统提示)|"
    r"(api[_ -]?key|access[_ -]?token|password|authorization)\s*[:=]|"
    r"-----begin .{0,16}private key|\bsk-[a-zA-Z0-9_-]{16,}", re.I)


class MemoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["preference", "semantic", "episodic", "procedural"]
    content: str = Field(min_length=1, max_length=480)
    source: str = Field(min_length=1, max_length=100)
    ttl_seconds: int | None = Field(default=None, ge=1, le=31536000)

    @field_validator("content", "source")
    @classmethod
    def validate_data(cls, value):
        value = unicodedata.normalize("NFKC", value).strip()
        if not value or any(unicodedata.category(c).startswith("C") for c in value) or _unsafe.search(value):
            raise ValueError("memory must contain plain reference data")
        return value


def _owner(user):
    return user.tenant, user.username


def purge_expired_memories():
    with database() as conn:
        return conn.execute("DELETE FROM memory WHERE expires_at<=?", (int(time.time()),)).rowcount


def _active(conn, user, item=None):
    now = int(time.time())
    params = (*_owner(user), now)
    condition = "tenant=? AND owner=? AND (expires_at IS NULL OR expires_at>?)"
    if item is not None:
        condition += " AND id=?"
        params = (*params, item)
    return conn.execute("SELECT id,kind,content,source,created_at,updated_at,expires_at FROM memory WHERE "
                        + condition + " ORDER BY updated_at DESC,id", params)


@router.get("")
def memories(request: Request):
    with database() as conn:
        return {"items": [dict(row) for row in _active(conn, principal(request))]}


MIN_MEMORY_COVERAGE = .25
_common = {"如何", "怎么", "什么", "么是", "是什", "使用", "可以", "请问", "应该", "需要", "the", "is", "to",
           "how", "what", "in", "of", "and", "for", "with", "can", "do", "my", "on"}


def _keywords(text):
    normalized = unicodedata.normalize("NFKC", text)
    return {term for term in terms(normalized) if len(term) >= 2 and term not in _common}


def _relevant(user, question):
    query = _keywords(question)
    if user.role == "guest" or not query:
        return []
    matches = []
    with database() as conn:
        for row in _active(conn, user):
            words = _keywords(row["content"])
            hits = len(query & words)
            if hits / len(query) >= MIN_MEMORY_COVERAGE:
                matches.append((hits, row, words))
    return sorted(matches, key=lambda match: match[0], reverse=True)[:4]


def memory_terms(user, question: str = ""):
    """Legacy local callers only. Never append extracted terms to a provider's query."""
    words = []
    for _, row, _ in _relevant(user, question):
        words.extend(re.findall(r"[\w-]{2,32}", row["content"], flags=re.UNICODE)[:4])
    return list(dict.fromkeys(words))[:12]


class MemoryContext:
    """Local personalization for one question. Only non-content receipts survive a search."""

    def __init__(self, user, question):
        self.user = user
        self.question = question
        self.used = {}

    def weight(self, tenant, result):
        # Re-read live rows after provider calls and even on a cache hit. Leave fallback order intact.
        sources = result["sources"]
        if tenant != self.user.tenant or not sources or result["rerank_degraded"]:
            return result
        matches = _relevant(self.user, self.question)
        if not matches:
            return result
        documents = [_keywords(card["title"] + " " + card["excerpt"]) for card in sources]
        scores = [0.0] * len(documents)
        for hits, row, words in matches:
            overlaps = [len(words & document) for document in documents]
            if not any(overlaps):
                continue
            count = sum(score > 0 for score in overlaps)
            self.used[row["id"]] = {"id": row["id"], "kind": row["kind"],
                                    "reason": f"与提问有 {hits} 个共同关键词，为 {count} 条相关资料在本地加权。"}
            for i, score in enumerate(overlaps):
                # Normalizing per memory preserves distinguishing terms even for long shared phrases.
                scores[i] += score / len(words)
        # Preserve previous order for ties. Never modify objects held by the shared retrieval cache.
        order = sorted(range(len(sources)), key=scores.__getitem__, reverse=True)
        return {**result, "sources": [sources[i] for i in order]}

    def receipt(self):
        return {"used_memories": list(self.used.values())}


@router.post("", status_code=201)
def add_memory(body: MemoryInput, request: Request):
    user, item, now = principal(request), uuid.uuid4().hex, int(time.time())
    expiry = now + body.ttl_seconds if body.ttl_seconds else None
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM memory WHERE tenant=? AND owner=? AND expires_at<=?", (*_owner(user), now))
        if conn.execute("SELECT count(*) FROM memory WHERE tenant=? AND owner=?", _owner(user)).fetchone()[0] >= 100:
            raise HTTPException(409, "每个账号最多保存 100 条有效记忆。")
        conn.execute("INSERT INTO memory VALUES (?,?,?,?,?,?,?,?,?)",
                     (item, *_owner(user), body.kind, body.content, body.source, now, now, expiry))
        return dict(_active(conn, user, item).fetchone())


@router.put("/{item}")
def change_memory(item: str, body: MemoryInput, request: Request):
    user, now = principal(request), int(time.time())
    with database() as conn:
        cursor = conn.execute("UPDATE memory SET kind=?,content=?,source=?,updated_at=?,expires_at=? "
                              "WHERE tenant=? AND owner=? AND id=? AND (expires_at IS NULL OR expires_at>?)",
                              (body.kind, body.content, body.source, now, now+body.ttl_seconds if body.ttl_seconds else None,
                               *_owner(user), item, now))
        if not cursor.rowcount:
            raise HTTPException(404, "未找到这条记忆。")
        return dict(_active(conn,user,item).fetchone())


@router.delete("/{item}", status_code=204)
def delete_memory(item: str, request: Request):
    with database() as conn:
        if not conn.execute("DELETE FROM memory WHERE tenant=? AND owner=? AND id=?",
                            (*_owner(principal(request)), item)).rowcount:
            raise HTTPException(404, "未找到这条记忆。")
    return Response(status_code=204)
