#!/usr/bin/env bash
# memory_leak.sh — Сценарий 2: Утечка памяти в payment-service
# Активирует эндпоинт /inject/memory_leak, который каждую секунду
# выделяет ~1 МБ памяти в растущий список.

set -euo pipefail
echo "[$(date '+%H:%M:%S')] Инжекция: memory leak в payment-service..."
curl -s -X POST http://localhost:8083/inject/memory_leak | python3 -m json.tool
echo "[$(date '+%H:%M:%S')] Memory leak активирован."
echo ""
echo "Для сброса: curl -X POST http://localhost:8083/inject/reset"
