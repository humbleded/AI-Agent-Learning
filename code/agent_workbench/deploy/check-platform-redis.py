"""Check a dedicated real PG/Redis instance using unique documents and expiring keys."""
import concurrent.futures
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))
from fastapi import HTTPException
import platform_cache as cache
from platform_auth import Principal, limit
from platform_jobs import ImportDocument, drain, status, submit
from fastapi import BackgroundTasks
from rag_v2 import get_store


def main():
    if not (os.getenv("WORKBENCH_REDIS_URL") and os.getenv("WORKBENCH_DATABASE_URL", "").startswith("postgresql")):
        raise SystemExit("Configure a dedicated PostgreSQL and Redis instance.")
    tenant = "validation-"+uuid.uuid4().hex
    user = Principal("probe", tenant, "user")
    request = SimpleNamespace(state=SimpleNamespace(principal=user))
    redis = cache.backend()
    store = get_store(offline_only=True)
    if store.status()["backend"] != "postgresql" or redis.name != "redis":
        raise RuntimeError("expected PostgreSQL and Redis")
    checks = {"cache": redis.name, "database":"postgresql"}
    quota = cache.cache_key("probe-quota",tenant)
    def charge(_):
        try:
            limit("probe-quota",tenant,5,60)
            return True
        except HTTPException as exc:
            assert exc.status_code == 429
            return False
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        samples = list(pool.map(charge,range(12)))
    assert sum(samples) == 5 and int(redis.get(quota)) == 12
    checks.update(quota_accepted=sum(samples),quota_rejected=12-sum(samples),quota_ttl_s=redis.client.ttl(quota))
    ttl_key = cache.cache_key("probe-expiry",tenant)
    redis.set(ttl_key, "probe", 1)
    until = time.monotonic()+4
    while redis.get(ttl_key) is not None and time.monotonic()<until:
        time.sleep(.05)
    assert redis.get(ttl_key) is None
    checks["one_second_key_expired"] = True
    generation_key = cache.cache_key("generation",tenant)
    cleanup = ["probe"]
    try:
        store.put_text(tenant,"probe","试运行","Cerulean 路由版本 REVONE。")
        before = redis.get(generation_key)
        result = store.search(tenant,"Cerulean","bm25")
        assert "REVONE" in result[0]["excerpt"]
        assert store.search(tenant,"Cerulean","bm25") == result
        store.put_text(tenant,"probe","试运行","Cerulean 路由版本 REVTWO。")
        result = store.search(tenant,"Cerulean","bm25")
        assert redis.get(generation_key) != before and "REVTWO" in result[0]["excerpt"]
        checks["updated_excerpt_replaced_cached_result"] = True
        with tempfile.TemporaryDirectory() as state:
            os.environ["WORKBENCH_STATE_DIR"] = state
            # Jobs normally choose configured providers. Smoke validation stays offline.
            os.environ.pop("WORKBENCH_EMBEDDING_API_KEY", None)
            body = ImportDocument(title="任务复测", content="任务写入与缓存版本检查")
            before = redis.get(generation_key)
            job = submit(body, request, BackgroundTasks())
            cleanup.append("import:"+job["id"])
            drain()
            done = status(job["id"],request)
            assert done["progress"] == 100 and done["status"] == "succeeded"
            assert store.read_source(tenant, done["source_id"])["content"] == body.content
            assert submit(body, request, BackgroundTasks()) == done and done["attempts"] == 1
            assert redis.get(generation_key) not in (None, before)
            checks.update(job_status=done["status"], job_progress=done["progress"],
                          job_replay_deduplicated=True, job_updated_generation=True)
    finally:
        for doc in cleanup:
            store.delete(tenant,doc)
    print(json.dumps(checks, sort_keys=True))


if __name__ == "__main__":
    main()
