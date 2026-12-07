from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from agy_bridge.acp import (
    AgyAcpClient,
    format_messages_as_prompt,
    resolve_agy_binary,
)

acp_client = AgyAcpClient()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    # Pre-warm the persistent `agy acp` process on server startup.
    await acp_client.start()
    try:
        yield
    finally:
        await acp_client.stop()


app = FastAPI(
    title="agy-bridge-api",
    version="0.2.0",
    description="Local OpenAI-compatible HTTP bridge powered by a warm Antigravity ACP server (agy acp).",
    lifespan=lifespan,
)

# Allow browser extensions (chrome-extension://...) and local web apps to connect.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ChatMessage(BaseModel):
    role: str
    content: str | list[dict[str, Any]]


class ChatCompletionRequest(BaseModel):
    model: str = Field(default="default")
    messages: list[ChatMessage]
    stream: bool = Field(default=False)


@app.get("/health")
async def health() -> dict[str, Any]:
    try:
        agy_bin = resolve_agy_binary()
        return {
            "status": "ok",
            "mode": "acp",
            "warm": acp_client.is_running,
            "agy_bin": agy_bin,
        }
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/v1/models")
async def get_models() -> dict[str, Any]:
    models = await acp_client.list_models()
    created = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": m.id,
                "object": "model",
                "created": created,
                "owned_by": "antigravity",
                "display_name": m.display_name,
            }
            for m in models
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(body: ChatCompletionRequest, request: Request) -> Any:
    try:
        prompt = format_messages_as_prompt([m.model_dump() for m in body.messages])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    model_name = (body.model or "default").strip() or "default"
    timeout_seconds = int(os.environ.get("AGY_BRIDGE_TIMEOUT", "0") or "0")

    if body.stream:
        async def event_stream() -> AsyncIterator[str]:
            sent_role = False
            try:
                async for delta in acp_client.stream_prompt(
                    prompt=prompt,
                    model=model_name,
                    timeout_seconds=timeout_seconds,
                ):
                    if await request.is_disconnected():
                        break

                    chunk_delta: dict[str, str] = {"content": delta}
                    if not sent_role:
                        chunk_delta["role"] = "assistant"
                        sent_role = True

                    chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "delta": chunk_delta,
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(chunk)}\n\n"

                final_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": "stop",
                        }
                    ],
                }
                yield f"data: {json.dumps(final_chunk)}\n\n"
                yield "data: [DONE]\n\n"
            except Exception as exc:
                error_payload = {
                    "error": {
                        "message": str(exc),
                        "type": "antigravity_bridge_error",
                    }
                }
                yield f"data: {json.dumps(error_payload)}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # Non-streaming JSON response
    chunks: list[str] = []
    try:
        async for delta in acp_client.stream_prompt(
            prompt=prompt,
            model=model_name,
            timeout_seconds=timeout_seconds,
        ):
            chunks.append(delta)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    full_text = "".join(chunks)
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model_name,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": full_text},
                "finish_reason": "stop",
            }
        ],
    }


def run() -> None:
    host = os.environ.get("AGY_BRIDGE_HOST", "127.0.0.1")
    port = int(os.environ.get("AGY_BRIDGE_PORT", "4312"))
    uvicorn.run("agy_bridge.main:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    run()
