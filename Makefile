IMAGE   := orcorus/proxmox
VERSION := v1.0.0

.PHONY: lint fmt typecheck check build push smoke run

## Lint (ruff check)
lint:
	ruff check server.py

## Auto-format (ruff format)
fmt:
	ruff format server.py

## Type check (mypy)
typecheck:
	mypy server.py

## Run all static checks
check: lint typecheck

## Build the Docker image
build:
	docker build -t $(IMAGE):$(VERSION) -t $(IMAGE):latest .

## Push to registry (requires docker login)
push: build
	docker push $(IMAGE):$(VERSION)
	docker push $(IMAGE):latest

## Smoke test: run tools/list against the built image
smoke: build
	@printf \
	  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}\n{"jsonrpc":"2.0","method":"notifications/initialized","params":{}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n' \
	| timeout 20s docker run --rm -i \
	    -e HOST=pve.example.com \
	    -e PORT=8006 \
	    -e API_TOKEN=user@realm!id=00000000-0000-0000-0000-000000000000 \
	    $(IMAGE):$(VERSION) \
	| python3 -c "import sys,json;data=[json.loads(l) for l in sys.stdin if l.strip()];tools=next((d['result']['tools'] for d in data if d.get('result',{}).get('tools')),None);[print('OK -- '+str(len(tools))+' tools registered'),[print('  '+t['name']) for t in tools],sys.exit(0)] if tools else [print('FAIL -- no tools found in response',file=sys.stderr),sys.exit(1)]"

## Run interactively (requires HOST, PORT, API_TOKEN env vars)
run:
	docker run --rm -it \
	    -e HOST=$(HOST) \
	    -e PORT=$(PORT) \
	    -e API_TOKEN=$(API_TOKEN) \
	    $(IMAGE):$(VERSION)
