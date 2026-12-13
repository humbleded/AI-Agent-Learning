"""Mount the authenticated workbench platform and its restartable import worker."""
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Request

import platform_auth
from platform_auth import authenticate, principal
from platform_cache import BackendUnavailable, backend
import platform_jobs
import platform_media
import platform_storage
import studio_tasks
from platform_storage import memory_terms


def seed_interview():
    from rag_v2 import get_store
    path = Path(__file__).resolve().parents[2] / "stage6/engineering_docs_rag/sample_docs/quickstart.md"
    return get_store(offline_only=True).put_text("interview", "public-quickstart", "工单服务：快速开始",
                                                path.read_text(encoding="utf-8"), origin="public")


def install_platform(app):
    app.middleware("http")(authenticate)
    for router in (platform_auth.router, platform_storage.router, platform_media.router, platform_jobs.router,
                   studio_tasks.router):
        app.include_router(router)

    previous = app.router.lifespan_context
    @asynccontextmanager
    async def lifespan(application):
        async with (previous(application) as state, platform_jobs.worker_lifespan(application),
                    studio_tasks.recovery_lifespan()):
            yield state
    app.router.lifespan_context = lifespan

    @app.exception_handler(BackendUnavailable)
    async def unavailable(request, exc):
        return platform_auth.error(503)

    @app.get("/api/admin/platform")
    def status(request: Request):
        return {"role": principal(request).role, "cache": backend().name,
                "image_provider": platform_media.media_provider("image").name,
                "audio_provider": platform_media.media_provider("audio").name,
                "media_limit_bytes": platform_media.MAX_BYTES, "guest_queries_per_day": 10}


if __name__ == "__main__":
    import argparse
    args = argparse.ArgumentParser()
    args.add_argument("action", choices=["seed-interview"])
    args.parse_args()
    print(seed_interview())
