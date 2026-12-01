"""Shared Redis counters, job snapshots and generation-scoped retrieval cache."""
import hashlib
import json
import os
import secrets
import threading
import time
from functools import lru_cache


class BackendUnavailable(RuntimeError):
    pass


class MemoryBackend:
    name = "memory"

    def __init__(self):
        self.entries = {}
        self.lock = threading.RLock()

    def get(self, key):
        with self.lock:
            value, until = self.entries.get(key, (None, 0))
            if until <= time.monotonic():
                self.entries.pop(key, None)
                return None
            return value

    def set(self, key, value, ttl, *, nx=False):
        with self.lock:
            if nx and self.get(key) is not None:
                return False
            if len(self.entries) >= 8192 and key not in self.entries:
                for expired in list(self.entries):
                    self.get(expired)
                if len(self.entries) >= 8192:
                    raise BackendUnavailable("memory capacity reached")
            self.entries[key] = (value, time.monotonic() + ttl)
            return True

    def count(self, key, ttl):
        with self.lock:
            value = self.get(key)
            if value is None:
                self.set(key, "1", ttl)
                return 1
            current = int(value) + 1
            self.entries[key] = (str(current), self.entries[key][1])
            return current


class RedisBackend:
    name = "redis"

    def __init__(self, url):
        from redis import Redis
        self.client = Redis.from_url(url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)

    def _run(self, fn, *args, **kwargs):
        from redis.exceptions import RedisError
        try:
            return fn(*args, **kwargs)
        except RedisError as exc:
            raise BackendUnavailable("redis unavailable") from exc

    def get(self, key):
        return self._run(self.client.get, key)

    def set(self, key, value, ttl, *, nx=False):
        return self._run(self.client.set, key, value, ex=ttl, nx=nx)

    def count(self, key, ttl):
        lua = "local n=redis.call('incr',KEYS[1]); if n==1 then redis.call('expire',KEYS[1],ARGV[1]) end; return n"
        return self._run(self.client.eval, lua, 1, key, ttl)


@lru_cache(maxsize=4)
def _backend(url, production):
    if url:
        return RedisBackend(url)
    if production:
        raise BackendUnavailable("production requires Redis")
    return MemoryBackend()


def backend():
    return _backend(os.getenv("WORKBENCH_REDIS_URL", ""), os.getenv("WORKBENCH_PRODUCTION") == "1")


def cache_key(category, *parts):
    data = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "wb:v2:" + category + ":" + hashlib.sha256(data.encode()).hexdigest()


def invalidate(tenant):
    backend().set(cache_key("generation", tenant), secrets.token_hex(16), 86400)


def cached_search(tenant, key, compute):
    store = backend()
    generation_key = cache_key("generation", tenant)
    generation = store.get(generation_key)
    if generation is None:
        store.set(generation_key, secrets.token_hex(16), 86400, nx=True)
        generation = store.get(generation_key)
    entry = cache_key("retrieval", tenant, generation, key)
    cached = store.get(entry)
    if cached is not None:
        return json.loads(cached)
    result = compute()
    store.set(entry, json.dumps(result, ensure_ascii=False), 120)
    return result
