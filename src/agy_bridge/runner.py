from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\r")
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


async def list_models() -> list[ModelInfo]:
    """Run `agy models` and parse the available model IDs."""
    agy_bin = resolve_agy_binary()
    proc = await asyncio.create_subprocess_exec(
        agy_bin,
        "models",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return []

    raw = ANSI_ESCAPE_RE.sub("\n", stdout.decode("utf-8", errors="replace"))
    models: list[ModelInfo] = []
    for line in raw.splitlines():
        cleaned = line.strip()
        if not cleaned or "Fetching available models" in cleaned:
            continue
        parts = re.split(r"\s{2,}", cleaned, maxsplit=1)
        model_id = parts[0].strip()
        if not model_id or " " in model_id:
            continue
        display_name = parts[1].strip() if len(parts) > 1 else model_id
        models.append(ModelInfo(id=model_id, display_name=display_name))
    return models


async def stream_agy_prompt(
    prompt: str,
    model: str | None = None,
    timeout_seconds: int = 0,
) -> AsyncIterator[str]:
    """Stream text deltas from `agy --output-format=stream-json`."""
    agy_bin = resolve_agy_binary()
    args = [
        agy_bin,
        "--output-format=stream-json",
        "--disable-slash-commands",
    ]

    clean_model = (model or "").strip()
    if clean_model and clean_model.lower() not in IGNORED_MODELS:
        args.append(f"--model={clean_model}")

    if timeout_seconds > 0:
        args.append(f"--print-timeout={timeout_seconds}s")

    args.append(f"--print={prompt}")

    cwd = os.environ.get("AGY_BRIDGE_CWD")
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if not cwd:
        temp_dir = tempfile.TemporaryDirectory(prefix="agy-bridge-")
        cwd = temp_dir.name

    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=4 * 1024 * 1024,
    )

    yielded_any = False
    try:
        assert proc.stdout is not None
        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                break

            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue

            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue

            event_type = payload.get("event")
            if event_type == "step_update":
                step = payload.get("step_update") or {}
                if step.get("step_type") == "agent_response":
                    delta = step.get("text_delta")
                    if isinstance(delta, str) and delta:
                        yielded_any = True
                        yield delta
            elif event_type == "result":
                result = payload.get("result") or {}
                status = str(result.get("status", "")).upper()
                if status and status != "SUCCESS":
                    err_msg = result.get("error") or result.get("response") or f"agy returned status {status}"
                    raise RuntimeError(str(err_msg))
                if not yielded_any:
                    final_text = result.get("response")
                    if isinstance(final_text, str) and final_text:
                        yielded_any = True
                        yield final_text

        returncode = await proc.wait()
        if returncode != 0 and not yielded_any:
            stderr_bytes = await proc.stderr.read() if proc.stderr else b""
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                stderr_text or f"agy exited with non-zero status {returncode}"
            )
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                proc.kill()
        raise
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                proc.kill()
        if temp_dir is not None:
            temp_dir.cleanup()
