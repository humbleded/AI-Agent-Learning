"""Shared Redis counters and generation-scoped retrieval cache."""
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

    def __init__(self, *, clock=None):
        self.entries = {}
        self.lock = threading.RLock()
        self.clock = clock or (lambda: time.monotonic())

    def ping(self):
        return True

    def get(self, key):
        with self.lock:
            value, until = self.entries.get(key, (None, 0))
            if until <= self.clock():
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
            self.entries[key] = (value, self.clock() + ttl)
            return True

    def replace_if_current(self, key, expected, value):
        with self.lock:
            if self.get(key) != expected or expected is None:
                return False
            self.entries[key] = (value, self.entries[key][1])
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

    def ping(self):
        return self._run(self.client.ping)

    def get(self, key):
        return self._run(self.client.get, key)

    def set(self, key, value, ttl, *, nx=False):
        return self._run(self.client.set, key, value, ex=ttl, nx=nx)

    def replace_if_current(self, key, expected, value):
        # Compare the exact bytes, including the claim nonce. Never revive expired state.
        script = """
        if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
        local remaining = redis.call('PTTL', KEYS[1])
        if remaining <= 0 then return 0 end
        redis.call('PSETEX', KEYS[1], remaining, ARGV[2])
        return 1
        """
        return bool(self._run(self.client.eval, script.strip(), 1, key, expected, value))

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
    if not backend().set(cache_key("generation", tenant), secrets.token_hex(16), 86400):
        raise BackendUnavailable("generation not updated")


def cached_search(tenant, key, compute, *, cacheable=lambda result: True):
    # Only retrieval may bypass Redis. Never suppress errors from compute, authentication or quotas.
    try:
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
    except (BackendUnavailable, json.JSONDecodeError):
        return compute()
    result = compute()
    if not cacheable(result):
        return result
    try:
        store.set(entry, json.dumps(result, ensure_ascii=False), 120)
    except BackendUnavailable:
        pass
    return result
