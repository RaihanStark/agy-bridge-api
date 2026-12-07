HOST ?= 127.0.0.1
PORT ?= 4312
VENV := .venv
PYTHON := $(VENV)/bin/python
UVICORN := $(VENV)/bin/uvicorn

.PHONY: help install run dev health test clean

help:
	@echo "Available targets:"
	@echo "  make install  - Create .venv and install dependencies"
	@echo "  make run      - Start agy-bridge-api on $(HOST):$(PORT)"
	@echo "  make dev      - Start agy-bridge-api with auto-reload"
	@echo "  make health   - Check /health endpoint"
	@echo "  make test     - Send a streaming test prompt to /v1/chat/completions"
	@echo "  make clean    - Remove .venv, caches, and build artifacts"

install:
	python3 -m venv $(VENV)
	$(VENV)/bin/pip install -e .

run:
	$(UVICORN) agy_bridge.main:app --host $(HOST) --port $(PORT)

dev:
	$(UVICORN) agy_bridge.main:app --host $(HOST) --port $(PORT) --reload

health:
	@curl -s http://$(HOST):$(PORT)/health && echo ""

test:
	@curl -sN http://$(HOST):$(PORT)/v1/chat/completions \
		-H "Content-Type: application/json" \
		-d '{"model":"default","stream":true,"messages":[{"role":"user","content":"Reply with exactly: BRIDGE_OK"}]}' && echo ""

clean:
	rm -rf $(VENV) build dist src/*.egg-info
	find . -type d -name "__pycache__" -exec rm -rf {} +
