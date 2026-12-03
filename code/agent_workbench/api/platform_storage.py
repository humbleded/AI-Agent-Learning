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
CREATE TABLE IF NOT EXISTS studio_tasks(
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, owner TEXT NOT NULL,
 title TEXT NOT NULL, question TEXT NOT NULL, status TEXT NOT NULL, result_json TEXT,
 sources_json TEXT NOT NULL, steps_json TEXT NOT NULL, index_stats_json TEXT,
 error TEXT, error_next_step TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS studio_tasks_owner ON studio_tasks(tenant,owner,updated_at DESC);
"""


@contextmanager
def database():
    path = Path(os.getenv("WORKBENCH_STATE_DIR", ".workbench-data")).resolve() / "platform.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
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


def memory_terms(user, question: str = ""):
    """Personalization can boost recall only. No memory text is sent to a model as instructions."""
    with database() as conn:
        rows = list(_active(conn, user))
    query = set(re.findall(r"[a-z0-9_-]+|[\u3400-\u9fff]", question.casefold()))
    def overlap(row):
        return len(query.intersection(re.findall(r"[a-z0-9_-]+|[\u3400-\u9fff]", row["content"].casefold())))
    ranked = sorted(rows, key=overlap, reverse=True)
    words = []
    for row in ranked[:4]:
        words.extend(re.findall(r"[\w-]{2,32}", row["content"], flags=re.UNICODE)[:4])
    return list(dict.fromkeys(words))[:12]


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
