#!/usr/bin/env bash
# kill_db.sh — Сценарий 1: Каскадный отказ базы данных
# Останавливает контейнер db-primary, имитируя аварийное падение PostgreSQL.
# Зависимые сервисы (order-service, payment-service) теряют подключение к БД.

set -euo pipefail
echo "[$(date '+%H:%M:%S')] Инжекция: остановка db-primary..."
docker stop db-primary
echo "[$(date '+%H:%M:%S')] db-primary остановлен. Каскадный отказ активен."
echo ""
echo "Для восстановления: docker start db-primary"
