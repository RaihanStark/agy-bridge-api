from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

IGNORED_MODELS = {"", "default", "auto", "antigravity"}


@dataclass
class ModelInfo:
    id: str
    display_name: str


def resolve_agy_binary() -> str:
    configured = os.environ.get("AGY_BIN")
    if configured:
        return configured

    found = shutil.which("agy")
    if found:
        return found

    default_path = os.path.expanduser("~/.gemini/antigravity-cli/bin/agy")
    if os.path.isfile(default_path):
        return default_path

    raise FileNotFoundError(
        "Could not find the `agy` CLI binary. Make sure Antigravity CLI is installed and on PATH, "
        "or set the AGY_BIN environment variable."
    )


def format_messages_as_prompt(messages: list[dict[str, Any]]) -> str:
    """Convert OpenAI-style chat messages into a single prompt string."""
    normalized: list[tuple[str, str]] = []
    for msg in messages:
        role = str(msg.get("role", "user")).strip().lower()
        content = msg.get("content", "")
        if isinstance(content, list):
            parts = [
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            text = "\n".join(p for p in parts if p)
        else:
            text = str(content)

        if text.strip():
            normalized.append((role, text))

    if not normalized:
        raise ValueError("Request must include at least one non-empty message.")

    if len(normalized) == 1 and normalized[0][0] == "user":
        return normalized[0][1]

    blocks: list[str] = []
    for role, text in normalized:
        if role == "system":
            blocks.append(f"[System Instructions]\n{text}")
        elif role == "assistant":
            blocks.append(f"[Assistant]\n{text}")
        else:
            blocks.append(f"[User]\n{text}")

    return "\n\n".join(blocks)


class AgyAcpClient:
    """Manages a single warm `agy acp` stdio JSON-RPC server process."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._session_queues: dict[str, asyncio.Queue[str | BaseException | None]] = {}
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._cwd: str = ""
        self._cached_models: list[ModelInfo] = []

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        async with self._start_lock:
            if self.is_running:
                return

            await self._cleanup_process()

            agy_bin = resolve_agy_binary()
            configured_cwd = os.environ.get("AGY_BRIDGE_CWD")
            if configured_cwd:
                self._cwd = configured_cwd
            else:
                self._temp_dir = tempfile.TemporaryDirectory(prefix="agy-bridge-acp-")
                self._cwd = self._temp_dir.name

            self._proc = await asyncio.create_subprocess_exec(
                agy_bin,
                "acp",
                cwd=self._cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=4 * 1024 * 1024,
            )
            self._reader_task = asyncio.create_task(self._reader_loop())

            await self._request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                },
            )

    async def stop(self) -> None:
        async with self._start_lock:
            await self._cleanup_process()

    async def _cleanup_process(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None

        if self._proc is not None:
            if self._proc.returncode is None:
                self._proc.terminate()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=3)
                except asyncio.TimeoutError:
                    self._proc.kill()
                    await self._proc.wait()
            self._proc = None

        err = RuntimeError("agy acp process stopped")
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()

        for q in self._session_queues.values():
            q.put_nowait(err)
        self._session_queues.clear()

        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    async def _send(self, payload: dict[str, Any]) -> None:
        if not self.is_running or self._proc is None or self._proc.stdin is None:
            raise RuntimeError("agy acp process is not running")

        line = (json.dumps(payload) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(line)
            await self._proc.stdin.drain()

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float | None = 60.0,
    ) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        try:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params,
                }
            )
            if timeout and timeout > 0:
                response = await asyncio.wait_for(fut, timeout=timeout)
            else:
                response = await fut
        finally:
            self._pending.pop(req_id, None)

        if "error" in response and response["error"] is not None:
            err = response["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise RuntimeError(f"ACP {method} error: {msg}")

        return response.get("result") or {}

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params,
            }
        )

    async def _reader_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    break

                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue

                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # 1. Response to a client->server request
                if "id" in msg and "method" not in msg:
                    req_id = msg["id"]
                    fut = self._pending.get(req_id)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                    continue

                method = msg.get("method")

                # 2. Server->client notification (streaming chunks)
                if method == "session/update":
                    params = msg.get("params") or {}
                    sid = params.get("sessionId")
                    update = params.get("update") or {}
                    if (
                        sid
                        and sid in self._session_queues
                        and update.get("sessionUpdate") == "agent_message_chunk"
                    ):
                        content = update.get("content") or {}
                        if content.get("type") == "text":
                            text = content.get("text")
                            if isinstance(text, str) and text:
                                self._session_queues[sid].put_nowait(text)
                    continue

                # 3. Server->client request (e.g. permission prompt) -> reject cleanly
                if "id" in msg and method:
                    try:
                        await self._send(
                            {
                                "jsonrpc": "2.0",
                                "id": msg["id"],
                                "error": {
                                    "code": -32601,
                                    "message": f"Method {method} is not supported by agy-bridge-api",
                                },
                            }
                        )
                    except Exception:
                        pass
        finally:
            stderr_text = ""
            if self._proc and self._proc.stderr:
                try:
                    stderr_bytes = await asyncio.wait_for(self._proc.stderr.read(), timeout=1)
                    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
            err = RuntimeError(
                f"agy acp process exited unexpectedly{': ' + stderr_text if stderr_text else ''}"
            )
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()
            for q in self._session_queues.values():
                q.put_nowait(err)

    def _update_models_cache(self, session_result: dict[str, Any]) -> None:
        models_block = session_result.get("models") or {}
        available = models_block.get("availableModels") or []
        if available:
            self._cached_models = [
                ModelInfo(
                    id=str(item.get("modelId", "")),
                    display_name=str(item.get("name") or item.get("modelId", "")),
                )
                for item in available
                if item.get("modelId")
            ]

    async def list_models(self) -> list[ModelInfo]:
        if self._cached_models:
            return self._cached_models

        await self.start()
        result = await self._request(
            "session/new",
            {"cwd": self._cwd, "mcpServers": []},
        )
        self._update_models_cache(result)
        sid = result.get("sessionId")
        if sid:
            try:
                await self._request("session/close", {"sessionId": sid}, timeout=10.0)
            except Exception:
                pass
        return self._cached_models

    async def stream_prompt(
        self,
        prompt: str,
        model: str | None = None,
        timeout_seconds: int = 0,
    ) -> AsyncIterator[str]:
        """Create an isolated session on the warm ACP daemon and stream text chunks."""
        await self.start()

        session_result = await self._request(
            "session/new",
            {"cwd": self._cwd, "mcpServers": []},
        )
        self._update_models_cache(session_result)
        sid = session_result.get("sessionId")
        if not sid:
            raise RuntimeError("ACP session/new did not return a sessionId")

        clean_model = (model or "").strip()
        if clean_model and clean_model.lower() not in IGNORED_MODELS:
            await self._request(
                "session/set_model",
                {"sessionId": sid, "modelId": clean_model},
            )

        queue: asyncio.Queue[str | BaseException | None] = asyncio.Queue()
        self._session_queues[sid] = queue

        async def run_prompt() -> None:
            try:
                await self._request(
                    "session/prompt",
                    {
                        "sessionId": sid,
                        "prompt": [{"type": "text", "text": prompt}],
                    },
                    timeout=float(timeout_seconds) if timeout_seconds > 0 else None,
                )
                queue.put_nowait(None)
            except BaseException as exc:
                queue.put_nowait(exc)

        prompt_task = asyncio.create_task(run_prompt())

        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, BaseException):
                    raise item
                yield item
        except asyncio.CancelledError:
            try:
                await self._notify("session/cancel", {"sessionId": sid})
            except Exception:
                pass
            prompt_task.cancel()
            raise
        finally:
            self._session_queues.pop(sid, None)
            if not prompt_task.done():
                prompt_task.cancel()
            try:
                await self._request("session/close", {"sessionId": sid}, timeout=10.0)
            except Exception:
                pass
