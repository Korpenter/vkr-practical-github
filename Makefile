SHELL := /bin/bash

PYTHON := .venv/bin/python
PIP := .venv/bin/pip
MODEL := google/gemini-3.1-flash-lite
TOOLS_BATCH := full_clean_hybrid_tools_s1_s12_seed42_20260517_fixed
HYBRID_BATCH := full_clean_hybrid_f_seed42_20260517_fixed

export OPENROUTER_API_KEY

.PHONY: all check-key setup docker-up benchmark summary verify docker-down

all: check-key setup docker-up benchmark summary verify

check-key:
	@if [ -z "$$OPENROUTER_API_KEY" ]; then \
		echo "ERROR: set OPENROUTER_API_KEY first, for example:"; \
		echo "  OPENROUTER_API_KEY=<key> make all"; \
		exit 1; \
	fi

setup:
	python3 -m venv .venv
	$(PYTHON) -m pip install -r requirements.txt

docker-up:
	cd practical-comparison && docker compose down -v
	cd practical-comparison && docker compose up -d --build
	sleep 15

benchmark:
	cd prototype && ../$(PYTHON) run_benchmark.py \
		--all \
		--mode hybrid+tools \
		--seed 42 \
		--llm-provider openrouter \
		--llm-model $(MODEL) \
		--output results/docker_mas/$(TOOLS_BATCH)
	cd prototype && ../$(PYTHON) run_benchmark.py \
		--scenario S10,S11,S12 \
		--mode hybrid \
		--seed 42 \
		--llm-provider openrouter \
		--llm-model $(MODEL) \
		--output results/docker_mas/$(HYBRID_BATCH)

summary:
	cd prototype && ../$(PYTHON) docker_mas_summary.py \
		--root results/docker_mas \
		--batch $(TOOLS_BATCH) \
		--batch $(HYBRID_BATCH)

verify:
	$(PYTHON) scripts/audit_leakage.py
	$(PYTHON) -m pytest prototype/test_no_http_post_tool.py -q

docker-down:
	cd practical-comparison && docker compose down -v
