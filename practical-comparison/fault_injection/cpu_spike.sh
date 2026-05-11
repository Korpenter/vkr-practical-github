#!/usr/bin/env bash
# cpu_spike.sh — Сценарий 3: Перегрузка CPU в api-gateway
# Активирует эндпоинт /inject/cpu_spike, запускающий 4 потока
# бесконечных вычислений.

set -euo pipefail
echo "[$(date '+%H:%M:%S')] Инжекция: CPU spike в api-gateway..."
curl -s -X POST http://localhost:8080/inject/cpu_spike | python3 -m json.tool
echo "[$(date '+%H:%M:%S')] CPU spike активирован."
echo ""
echo "Для сброса: curl -X POST http://localhost:8080/inject/reset"
