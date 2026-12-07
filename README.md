# agy-bridge-api

A lightweight local **OpenAI-compatible HTTP bridge** powered by your authenticated **Antigravity CLI (`agy`)**, with no Gemini or OpenAI API key required.

Works with browser extensions (like `upwork-toolkit`), `curl`, or any client that speaks `POST /v1/chat/completions` (both SSE streaming and non-streaming JSON).

> **Why `agy` CLI instead of `google-antigravity` Python SDK?**
> The `google-antigravity` Python SDK currently requires a `GEMINI_API_KEY` or Vertex AI credentials. Wrapping `agy --output-format=stream-json` reuses your existing Antigravity login with zero API keys.

## Quick Start

```bash
cd /home/han/Projects/agy-bridge-api
make run
```

Other handy targets: `make dev` (auto-reload), `make install` (setup `.venv`), `make health`, `make test`, `make clean`.

The server listens on `http://127.0.0.1:4312` by default (override with `make run PORT=4313`).

## Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Health check + resolved `agy` binary path |
| `GET` | `/v1/models` | Lists available Antigravity models (`agy models`) |
| `POST` | `/v1/chat/completions` | OpenAI-compatible chat completions (`stream: true` SSE or `stream: false` JSON) |

## Test with `curl`

```bash
# Health check
curl http://127.0.0.1:4312/health

# Streaming completion
curl -N http://127.0.0.1:4312/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "default",
    "stream": true,
    "messages": [{"role": "user", "content": "Say hello in 5 words."}]
  }'
```

## Environment Variables

- `AGY_BRIDGE_HOST`: Bind host (default: `127.0.0.1`)
- `AGY_BRIDGE_PORT`: Bind port (default: `4312`)
- `AGY_BIN`: Explicit path to `agy` binary (auto-detected by default)
- `AGY_BRIDGE_TIMEOUT`: Optional per-request timeout in seconds (`0` = no limit)
- `AGY_BRIDGE_CWD`: Working directory for `agy` (defaults to an isolated temp directory per request)
