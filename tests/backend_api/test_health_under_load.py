"""GET /health answers while every worker thread is busy.

Sync endpoints such as POST /chat/message run in Starlette's thread pool, and
a streamed chat holds a thread while it waits on the LLM or a tool. A probe
that waits for a free thread fails under load, and Kubernetes then restarts
the pod, cutting every open stream. So /health must not need a thread.
"""

from __future__ import annotations

import threading

import anyio
import anyio.to_thread
import httpx

import sme_chatbot.api.main as main_mod


def test_health_answers_while_every_worker_thread_is_busy():
    app = main_mod.create_app()
    release = threading.Event()

    async def scenario() -> httpx.Response:
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = 1  # one worker thread, about to be taken
        async with anyio.create_task_group() as tg:
            tg.start_soon(anyio.to_thread.run_sync, release.wait)
            while limiter.borrowed_tokens < 1:
                await anyio.sleep(0.01)
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    with anyio.fail_after(5):
                        return await client.get("/health")
            finally:
                release.set()

    response = anyio.run(scenario)
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
