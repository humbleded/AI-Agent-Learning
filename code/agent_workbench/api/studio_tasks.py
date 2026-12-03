"""Private per-account snapshots of the studio's question, stream events and citations."""
import json
import time
from typing import Annotated, Literal
import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from platform_auth import principal
from platform_storage import database

router = APIRouter(prefix="/api/studio/tasks")
HISTORY_LIMIT = 100
SUMMARY = "id, title, status, created_at, updated_at"
Count = Annotated[int, Field(ge=0, le=2**31 - 1)]


class StudioFields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Source(StudioFields):
    citation_id: str = Field(pattern=r"^K[1-9][0-9]?$")
    source_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=1024)
    relative_path: str = Field(min_length=1, max_length=4096)
    excerpt: str = Field(max_length=8192)


class Step(StudioFields):
    node: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=1024)
    query: str | None = Field(default=None, max_length=1000)


class IndexStats(StudioFields):
    candidate_count: Count
    read_count: Count
    read_failed_count: Count
    empty_count: Count
    indexed_file_count: Count
    chunk_count: Count
    skipped_count: Count


class Result(StudioFields):
    answer: str = Field(min_length=1, max_length=16000)
    sources: list[Source] = Field(max_length=8)
    refused: bool
    search_count: Count
    reason_code: Literal["NO_READABLE_DOCUMENTS", "INSUFFICIENT_EVIDENCE", "INVALID_CITATIONS"] | None = None
    next_step: str | None = Field(default=None, max_length=2048)
    answer_provider: str | None = Field(default=None, max_length=128)
    mode: Literal["hybrid", "bm25"] | None = None
    tokens: Count | None = None


class TaskSnapshot(StudioFields):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    status: Literal["running", "completed", "error"]
    result: Result | None = None
    sources: list[Source] = Field(default_factory=list, max_length=8)
    steps: list[Step] = Field(default_factory=list, max_length=32)
    index_stats: IndexStats | None = None
    error: str | None = Field(default=None, max_length=2048)
    error_next_step: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def terminal_event(self):
        if self.status == "completed" and self.result is None:
            raise ValueError("completed task requires its final result")
        if self.status == "error" and not (self.error or "").strip():
            raise ValueError("failed task requires its error message")
        return self

    def columns(self):
        data = self.model_dump(exclude_unset=True)
        columns = {"title": self.title, "question": self.question, "status": self.status,
                   "error": self.error, "error_next_step": self.error_next_step}
        for field in ("result", "sources", "steps", "index_stats"):
            value = data.get(field, [] if field in ("sources", "steps") else None)
            columns[field + "_json"] = json.dumps(value, ensure_ascii=False, separators=(",", ":")) if value is not None else None
        return columns


def _owner(request):
    user = principal(request)
    return {"tenant": user.tenant, "owner": user.username}


def _detail(conn, keys):
    row = conn.execute(f"SELECT {SUMMARY}, question, result_json, sources_json, steps_json, index_stats_json,"
                       " error, error_next_step FROM studio_tasks WHERE tenant=:tenant AND owner=:owner AND id=:id",
                       keys).fetchone()
    if row is None:
        raise HTTPException(404, "未找到这条工作室任务。")
    task = dict(row)
    for field in ("result", "sources", "steps", "index_stats"):
        value = task.pop(field + "_json")
        task[field] = json.loads(value) if value is not None else None
    return task


def _write_time(conn, owner):
    # Under the writer lock, even simultaneous requests receive distinct, sortable milliseconds.
    latest = conn.execute("SELECT MAX(updated_at) FROM studio_tasks WHERE tenant=:tenant AND owner=:owner",
                          owner).fetchone()[0]
    return max(time.time_ns() // 1_000_000, (latest or 0) + 1)


@router.get("")
def list_tasks(request: Request):
    with database() as conn:
        rows = conn.execute(f"SELECT {SUMMARY} FROM studio_tasks WHERE tenant=:tenant AND owner=:owner"
                            " ORDER BY updated_at DESC LIMIT :limit", {**_owner(request), "limit": HISTORY_LIMIT})
        return {"items": [dict(row) for row in rows]}


@router.get("/{task_id}")
def read_task(task_id: str, request: Request):
    with database() as conn:
        return _detail(conn, {**_owner(request), "id": task_id})


@router.post("", status_code=201)
def create_task(body: TaskSnapshot, request: Request):
    owner = _owner(request)
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        keys = {**owner, "id": uuid.uuid4().hex, "now": _write_time(conn, owner)}
        conn.execute("""
            INSERT INTO studio_tasks(id, tenant, owner, title, question, status, result_json, sources_json,
                                     steps_json, index_stats_json, error, error_next_step, created_at, updated_at)
            VALUES (:id,:tenant,:owner,:title,:question,:status,:result_json,:sources_json,
                    :steps_json,:index_stats_json,:error,:error_next_step,:now,:now)""", {**keys, **body.columns()})
        conn.execute("""
            DELETE FROM studio_tasks WHERE id IN (
                SELECT id FROM studio_tasks WHERE tenant=:tenant AND owner=:owner
                ORDER BY updated_at DESC LIMIT -1 OFFSET :limit)""", {**owner, "limit": HISTORY_LIMIT})
        return _detail(conn, keys)


@router.put("/{task_id}")
def update_task(task_id: str, body: TaskSnapshot, request: Request):
    owner = _owner(request)
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        keys = {**owner, "id": task_id, "now": _write_time(conn, owner)}
        conn.execute("""
            UPDATE studio_tasks SET title=:title, question=:question, status=:status, result_json=:result_json,
                sources_json=:sources_json, steps_json=:steps_json, index_stats_json=:index_stats_json,
                error=:error, error_next_step=:error_next_step, updated_at=:now
            WHERE tenant=:tenant AND owner=:owner AND id=:id""", {**keys, **body.columns()})
        return _detail(conn, keys)


@router.delete("/{task_id}", status_code=204)
def delete_task(task_id: str, request: Request):
    with database() as conn:
        deleted = conn.execute("DELETE FROM studio_tasks WHERE tenant=:tenant AND owner=:owner AND id=:id",
                               {**_owner(request), "id": task_id})
        if not deleted.rowcount:
            raise HTTPException(404, "未找到这条工作室任务。")
    return Response(status_code=204)
