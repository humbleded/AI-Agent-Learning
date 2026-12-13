"""Seed and verify the public library inside the configured API container."""
import json
from pathlib import Path
import sys
import time
import uuid

from fastapi import HTTPException

from platform_auth import PUBLIC_GUEST
from platform_media import persist
from platform_storage import MemoryInput, database
from rag_v2 import get_store


SAMPLES = Path(__file__).with_name("public_samples")
MEDIA = (
    ("ops-gateway-topology.png", "image/png", "online-vision"),
    ("checkout-slo-card.jpg", "image/jpeg", "online-vision"),
    ("maintenance-notice.wav", "audio/wav", "online-asr-deepseek"),
)
MEMORIES = (
    MemoryInput(kind="preference", content="希望排障回答先给结论，再列出验证步骤和对应资料来源。",
                source="公开样本 · 回答偏好"),
    MemoryInput(kind="procedural", content="收到结算服务延迟告警后，先核对网关延迟和缓存连接，再检查数据库连接数。",
                source="公开样本 · 值班排查手册"),
)


def indexed_samples():
    """Public inventory only. A file on disk or a metadata-only row cannot answer a prompt."""
    tenant = PUBLIC_GUEST.tenant
    store = get_store(offline_only=True)
    ready = []
    if any("默认端口" in text or "TICKET_PORT=" in text for text in store.read_parts(tenant, "public-quickstart")):
        ready.append("quickstart.md")
    required = {name: provider for name, _, provider in MEDIA}
    with database() as conn:
        rows = conn.execute(
            "SELECT id,name,provider,description,source_id,kind FROM media "
            "WHERE tenant=? AND owner=? AND parsed=1 AND source_id IS NOT NULL AND length(body)>0",
            (tenant, PUBLIC_GUEST.username)).fetchall()
    for row in rows:
        name = row["name"]
        if name in ready or row["provider"] != required.get(name):
            continue
        marker = "图像描述：" if row["kind"] == "image" else "音频转写："
        if not row["description"].partition(marker)[2].strip():
            continue
        try:
            doc = store.read_source(tenant, row["source_id"])
        except ValueError as exc:
            if exc.args == ("source_not_found",):
                continue
            raise
        if (doc["title"] == name and doc["content"] == row["description"]
                and store.read_parts(tenant, "media:" + row["id"])):
            ready.append(name)
    return sorted(ready)


def seed_memories():
    now = int(time.time())
    user = PUBLIC_GUEST
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for memory in MEMORIES:
            ident = uuid.uuid5(uuid.NAMESPACE_URL, f"workbench:public-memory:{memory.kind}").hex
            conn.execute(
                "INSERT INTO memory (id,tenant,owner,kind,content,source,created_at,updated_at,expires_at) "
                "VALUES (?,?,?,?,?,?,?,?,NULL) ON CONFLICT(id) DO NOTHING",
                (ident, user.tenant, user.username, memory.kind, memory.content, memory.source, now, now))
            row = conn.execute("SELECT kind,content,source,expires_at FROM memory WHERE id=? AND tenant=? AND owner=?",
                               (ident, user.tenant, user.username)).fetchone()
            if not row or tuple(row) != (memory.kind, memory.content, memory.source, None):
                raise RuntimeError("public_memory_conflict")


def seed():
    store = get_store()
    if store.engine.dialect.name != "postgresql":
        raise RuntimeError("public_seed_requires_postgresql")
    for name, mime, provider in MEDIA:
        row = persist(PUBLIC_GUEST, name, mime, (SAMPLES / name).read_bytes(), required_provider=provider)
        source = store.read_source(PUBLIC_GUEST.tenant, row["source_id"])
        parts = store.read_parts(PUBLIC_GUEST.tenant, "media:" + row["id"])
        if source["title"] != name or source["content"] != row["description"] or not parts:
            raise RuntimeError("public_media_index_verification_failed")
        print(json.dumps({key: row[key] for key in ("name", "provider", "description", "source_id")},
                         ensure_ascii=False), flush=True)
    seed_memories()
    print(json.dumps({"memories_verified": len(MEMORIES)}))


if __name__ == "__main__":
    try:
        seed()
    except HTTPException as exc:
        sys.exit(f"种子入库失败（HTTP {exc.status_code}）：{exc.detail}")
    except Exception as exc:
        # Connection errors may contain private addresses or credentials.
        safe = {"public_memory_conflict", "public_seed_requires_postgresql", "public_media_index_verification_failed"}
        reason = str(exc) if isinstance(exc, RuntimeError) and str(exc) in safe else type(exc).__name__
        sys.exit(f"种子入库失败：{reason}")
