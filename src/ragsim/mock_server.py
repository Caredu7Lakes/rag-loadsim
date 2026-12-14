"""Servidor HTTP do RAG mock (FastAPI): /chat (JSON) e /chat/stream (SSE)."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import asdict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from ragsim.corpus import DomainPack
from ragsim.mock_rag import MockRag, MockRagConfig, RagHTTPError


class ChatIn(BaseModel):
    query: str
    user_id: str = Field("anon", max_length=128)
    session_id: str | None = Field(None, max_length=128)
    history: list[dict[str, str]] = Field(default_factory=list, max_length=50)


def _error(exc: RagHTTPError, request_id: str) -> JSONResponse:
    headers = {"x-request-id": request_id}
    if exc.retry_after_s is not None:
        headers["retry-after"] = f"{exc.retry_after_s:.2f}"
    return JSONResponse({"detail": exc.detail}, status_code=exc.status, headers=headers)


def create_app(pack: DomainPack, canary: str, cfg: MockRagConfig | None = None, seed: int = 0) -> FastAPI:
    rag = MockRag(pack, canary, cfg, seed=seed)
    app = FastAPI(title="ragsim mock RAG", version="0.1.0")
    app.state.rag = rag

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/stats")
    async def stats() -> dict:
        return asdict(rag.stats)

    @app.post("/chat")
    async def chat(body: ChatIn, request: Request) -> JSONResponse:
        rid = request.headers.get("x-request-id", str(uuid.uuid4()))
        usage: dict = {}
        try:
            parts = [c async for c in rag.stream(body.query, body.user_id, tuple(body.history), usage)]
        except RagHTTPError as exc:
            return _error(exc, rid)
        payload = {"answer": "".join(parts), "request_id": rid, "usage": usage}
        return JSONResponse(payload, headers={"x-request-id": rid})

    @app.post("/chat/stream", response_model=None)
    async def chat_stream(body: ChatIn, request: Request) -> StreamingResponse | JSONResponse:
        rid = request.headers.get("x-request-id", str(uuid.uuid4()))
        usage: dict = {}
        gen = rag.stream(body.query, body.user_id, tuple(body.history), usage)
        try:
            first = await anext(gen)
        except RagHTTPError as exc:
            await gen.aclose()
            return _error(exc, rid)
        except StopAsyncIteration:
            first = ""

        async def events() -> AsyncIterator[str]:
            try:
                if first:
                    yield f"data: {json.dumps({'delta': first}, ensure_ascii=False)}\n\n"
                async for chunk in gen:
                    yield f"data: {json.dumps({'delta': chunk}, ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps({'usage': usage})}\n\n"
                yield "data: [DONE]\n\n"
            finally:
                await gen.aclose()

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"x-request-id": rid, "cache-control": "no-cache"},
        )

    return app
