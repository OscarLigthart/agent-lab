# make all      Ollama + app + Vite dev server
# make app      the app only, with the built UI
# make stop     stop what was started here; make destroy also removes containers and image
.DEFAULT_GOAL := help
.PHONY: help all app ollama sandbox firecracker build stop destroy logs test

# With /dev/kvm (Linux), the app container gets it and runs code in Firecracker VMs. Without it
# (macOS), SANDBOX_BACKEND=auto falls back to the local backend, which is not isolated.
ifneq ($(wildcard /dev/kvm),)
COMPOSE := docker compose -f docker-compose.yml -f compose.kvm.yml
export KVM_GID := $(shell stat -c %g /dev/kvm)
else
COMPOSE := docker compose
endif

LOCAL_MODEL ?= gpt-oss:20b
OLLAMA_URL := http://localhost:11434
OLLAMA_PID := runtime/ollama.pid

help: ## Show the commands
	@grep -E '^[a-z]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-8s %s\n", $$1, $$2}'

all: ollama ## Ollama, the app, and Vite with hot reload
	$(COMPOSE) --profile dev up --build -d
	@echo "App: http://127.0.0.1:8000   Vite (hot reload): http://127.0.0.1:5173"

app: ## The app only, with the built UI, on http://127.0.0.1:8000
	$(COMPOSE) up --build -d api

sandbox: ## Run print('hello from the VM') once in the app image's sandbox backend
	$(COMPOSE) build api
	$(COMPOSE) run --rm --no-deps api python -m agent_lab.sandbox

firecracker: ## Build Firecracker, the guest kernel and root disk into runtime/firecracker (native runs)
	docker build --target firecracker-assets --output runtime/firecracker .
	@echo "Run natively with FIRECRACKER_DIR=runtime/firecracker (Linux with /dev/kvm only)"

build: ## Build the UI, then both wheels (agent-lab with the UI inside, agent-lab-core) into dist/
	cd packages/server/src/agent_lab_server/ui && npm ci && npm run build
	uv build --wheel --all-packages

# Native, not in Docker, so it can use the Mac GPU. An Ollama you started yourself is left alone.
ollama: ## Start Ollama and pull LOCAL_MODEL (default gpt-oss:20b) if it's missing
	@command -v ollama >/dev/null || { echo "Ollama is not installed: brew install ollama"; exit 1; }
	@if curl -sf $(OLLAMA_URL)/api/version >/dev/null; then echo "Ollama already running"; else \
	  nohup ollama serve > runtime/ollama.log 2>&1 & echo $$! > $(OLLAMA_PID); \
	  for i in $$(seq 30); do curl -sf $(OLLAMA_URL)/api/version >/dev/null && break; sleep 0.5; done; \
	  curl -sf $(OLLAMA_URL)/api/version >/dev/null || { echo "Ollama did not start, see runtime/ollama.log"; exit 1; }; \
	  echo "Ollama started (log: runtime/ollama.log)"; fi
	@ollama list | grep -q "^$(LOCAL_MODEL)[: ]" || ollama pull $(LOCAL_MODEL)

stop: ## Stop the containers, and Ollama if `make ollama` started it
	$(COMPOSE) --profile dev stop
	@if [ -f $(OLLAMA_PID) ]; then kill $$(cat $(OLLAMA_PID)) 2>/dev/null; rm -f $(OLLAMA_PID); echo "Ollama stopped"; fi

destroy: stop ## Also remove the containers, network and built image (keeps runtime/: threads and files)
	$(COMPOSE) --profile dev down --rmi local --remove-orphans

logs: ## Follow the container logs
	$(COMPOSE) --profile dev logs -f

test: ## Backend tests, then the UI type-check and build
	uv run pytest && (cd packages/server/src/agent_lab_server/ui && npm run build)
