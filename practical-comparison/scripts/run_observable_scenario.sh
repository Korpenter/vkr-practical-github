#!/usr/bin/env bash
# Bring the stand up, generate baseline traffic, inject a fault while traffic
# continues, then remediate and generate recovery traffic.

set -euo pipefail

SCENARIO="${1:-memory}"
WARMUP_SECONDS="${WARMUP_SECONDS:-30}"
FAULT_SECONDS="${FAULT_SECONDS:-75}"
RECOVERY_SECONDS="${RECOVERY_SECONDS:-30}"
REQUEST_INTERVAL_SECONDS="${REQUEST_INTERVAL_SECONDS:-0.5}"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

usage() {
    cat <<'USAGE'
Usage:
  scripts/run_observable_scenario.sh [s1|s2|s3|s4|s5|s6|s7|s8|s9]

Aliases:
  s1, db, db_crash             DB crash
  s2, db_slow                  Slow PostgreSQL queries through payment-service
  s3, error_rate               Intermittent payment errors
  s4, false_lead               Slow user-service + load on gateway
  s5, memory                   Payment memory leak
  s6, compound                 Payment memory leak + DB slow
  s7, cpu                      Gateway CPU spike
  s8, disk_fill                PostgreSQL disk pressure
  s9, connection_leak          order-service DB connection leak

Environment knobs:
  WARMUP_SECONDS=30              baseline traffic duration before fault
  FAULT_SECONDS=75               traffic duration while service is degraded
  RECOVERY_SECONDS=30            traffic duration after remediation
  REQUEST_INTERVAL_SECONDS=0.5   pause between traffic batches
  DISK_FILL_MB=400               S8 junk data size
  LEAK_REQUESTS=70               S9 direct /orders requests after injection

Examples:
  scripts/run_observable_scenario.sh s4
  WARMUP_SECONDS=10 FAULT_SECONDS=70 RECOVERY_SECONDS=20 scripts/run_observable_scenario.sh s1
USAGE
}

log() {
    printf '[%(%H:%M:%S)T] %s\n' -1 "$*"
}

die() {
    log "ERROR: $*"
    exit 1
}

http_code() {
    local code
    code="$(curl -sS -o /dev/null -w "%{http_code}" -m 5 "$@" 2>/dev/null || true)"
    if [[ -z "$code" ]]; then
        code="000"
    fi
    printf '%s' "$code"
}

wait_http_ok() {
    local name="$1"
    local url="$2"
    local timeout_seconds="${3:-120}"
    local start="$SECONDS"

    log "Waiting for ${name}: ${url}"
    while (( SECONDS - start < timeout_seconds )); do
        if curl -fsS -m 3 "$url" >/dev/null 2>&1; then
            log "${name} is ready"
            return 0
        fi
        sleep 2
    done

    die "${name} did not become ready in ${timeout_seconds}s"
}

wait_stack() {
    wait_http_ok "api-gateway" "http://localhost:8080/health"
    wait_http_ok "user-service" "http://localhost:8081/health"
    wait_http_ok "payment-service" "http://localhost:8083/health"
    wait_http_ok "order-service" "http://localhost:8082/health"
    wait_http_ok "Prometheus" "http://localhost:9090/-/healthy"
    wait_http_ok "Grafana" "http://localhost:3000/api/health"
}

cleanup_injections() {
    log "Cleaning testbed injection state before scenario"
    docker compose stop load-generator >/dev/null 2>&1 || true
    docker exec db-primary psql -U appuser -d appdb -c "TRUNCATE TABLE junk_data;" >/dev/null 2>&1 || true
    docker restart api-gateway user-service order-service payment-service >/dev/null
    wait_http_ok "api-gateway after cleanup" "http://localhost:8080/health" 90
    wait_http_ok "user-service after cleanup" "http://localhost:8081/health" 90
    wait_http_ok "payment-service after cleanup" "http://localhost:8083/health" 90
    wait_http_ok "order-service after cleanup" "http://localhost:8082/health" 90
}

traffic_batch() {
    local phase="$1"
    local idx="$2"
    local ok=0
    local fail=0
    local code

    code="$(http_code "http://localhost:8080/api/users")"
    if [[ "$code" =~ ^[23] ]]; then ok=$((ok + 1)); else fail=$((fail + 1)); fi

    code="$(http_code \
        -X POST "http://localhost:8080/api/orders" \
        -H "Content-Type: application/json" \
        -d "{\"product\":\"demo-${phase}-${idx}\",\"amount\":42}")"
    if [[ "$code" =~ ^[23] ]]; then ok=$((ok + 1)); else fail=$((fail + 1)); fi

    code="$(http_code "http://localhost:8082/orders")"
    if [[ "$code" =~ ^[23] ]]; then ok=$((ok + 1)); else fail=$((fail + 1)); fi

    printf '%s %s' "$ok" "$fail"
}

run_traffic() {
    local phase="$1"
    local duration="$2"
    local start="$SECONDS"
    local idx=0
    local total_ok=0
    local total_fail=0
    local result ok fail

    log "Traffic phase '${phase}' started for ${duration}s"
    while (( SECONDS - start < duration )); do
        idx=$((idx + 1))
        result="$(traffic_batch "$phase" "$idx")"
        ok="${result%% *}"
        fail="${result##* }"
        total_ok=$((total_ok + ok))
        total_fail=$((total_fail + fail))

        if (( idx % 10 == 0 )); then
            log "Traffic '${phase}': batches=${idx}, ok=${total_ok}, failed=${total_fail}"
        fi
        sleep "$REQUEST_INTERVAL_SECONDS"
    done

    log "Traffic phase '${phase}' done: batches=${idx}, ok=${total_ok}, failed=${total_fail}"
}

snapshot() {
    local label="$1"
    local target="results/mas_resolution/${SCENARIO}_${label}_observation.json"

    if python3 mas_adapter/run_mas.py >/dev/null 2>&1; then
        cp results/mas_resolution/latest_observation.json "$target"
        log "Saved observation snapshot: ${target}"
    else
        log "Observation snapshot failed; continuing scenario"
    fi
}

inject_fault() {
    case "$SCENARIO" in
        s1|db|database|db_crash)
            SCENARIO="s1"
            log "Injecting DB crash: docker stop db-primary"
            docker stop db-primary >/dev/null
            ;;
        s2|db_slow|slow_db)
            SCENARIO="s2"
            log "Injecting slow DB queries through payment-service"
            curl -fsS -X POST "http://localhost:8083/inject/db_slow?delay=3" >/dev/null
            ;;
        s3|error_rate|payment_errors)
            SCENARIO="s3"
            log "Injecting intermittent payment failures"
            curl -fsS -X POST "http://localhost:8083/inject/error_rate?rate=0.5" >/dev/null
            ;;
        s4|false_lead|slow_user_load)
            SCENARIO="s4"
            log "Injecting slow user-service and starting load-generator"
            curl -fsS -X POST "http://localhost:8081/inject/slow?delay=3" >/dev/null
            docker compose --profile load up -d load-generator >/dev/null
            ;;
        s5|memory|memory_leak|leak)
            SCENARIO="s5"
            log "Injecting memory leak in payment-service"
            curl -fsS -X POST "http://localhost:8083/inject/memory_leak" >/dev/null
            ;;
        s6|compound|memory_db_slow)
            SCENARIO="s6"
            log "Injecting compound fault: payment memory leak + DB slow"
            curl -fsS -X POST "http://localhost:8083/inject/memory_leak" >/dev/null
            curl -fsS -X POST "http://localhost:8083/inject/db_slow?delay=2" >/dev/null
            ;;
        s7|cpu|cpu_spike)
            SCENARIO="s7"
            log "Injecting CPU spike in api-gateway"
            curl -fsS -X POST "http://localhost:8080/inject/cpu_spike" >/dev/null
            ;;
        s8|disk_fill|disk)
            SCENARIO="s8"
            log "Injecting DB disk pressure through order-service"
            curl -fsS -X POST "http://localhost:8082/inject/disk_fill?size_mb=${DISK_FILL_MB:-400}" >/dev/null
            ;;
        s9|connection_leak|pool_exhaustion)
            SCENARIO="s9"
            log "Injecting connection leak in order-service"
            curl -fsS -X POST "http://localhost:8082/inject/connection_leak" >/dev/null
            log "Opening leaked connections with ${LEAK_REQUESTS:-70} direct /orders requests"
            for _ in $(seq 1 "${LEAK_REQUESTS:-70}"); do
                (curl -sS -m 5 "http://localhost:8082/orders" >/dev/null 2>&1 || true) &
            done
            wait
            ;;
        -h|--help|help)
            usage
            exit 0
            ;;
        *)
            usage
            die "Unknown scenario '${SCENARIO}'"
            ;;
    esac
}

fix_fault() {
    case "$SCENARIO" in
        s1)
            log "Fixing DB crash: docker start db-primary"
            docker start db-primary >/dev/null
            wait_http_ok "payment-service after DB recovery" "http://localhost:8083/health" 90
            wait_http_ok "order-service after DB recovery" "http://localhost:8082/health" 90
            ;;
        s2|s3)
            log "Fixing payment-service injected fault: docker restart payment-service"
            docker restart payment-service >/dev/null
            wait_http_ok "payment-service after restart" "http://localhost:8083/health" 90
            ;;
        s4)
            log "Fixing slow user-service and stopping load-generator"
            docker compose stop load-generator >/dev/null 2>&1 || true
            docker restart user-service >/dev/null
            wait_http_ok "user-service after restart" "http://localhost:8081/health" 90
            ;;
        s5)
            log "Fixing memory leak: docker restart payment-service"
            docker restart payment-service >/dev/null
            wait_http_ok "payment-service after restart" "http://localhost:8083/health" 90
            ;;
        s6)
            log "Fixing compound fault: docker restart payment-service"
            docker restart payment-service >/dev/null
            wait_http_ok "payment-service after compound fix" "http://localhost:8083/health" 90
            ;;
        s7)
            log "Fixing CPU spike: docker restart api-gateway"
            docker restart api-gateway >/dev/null
            wait_http_ok "api-gateway after restart" "http://localhost:8080/health" 90
            ;;
        s8)
            log "Fixing DB disk pressure: truncate junk_data and restart order-service"
            docker exec db-primary psql -U appuser -d appdb -c "TRUNCATE TABLE junk_data;" >/dev/null
            docker restart order-service >/dev/null
            wait_http_ok "order-service after disk cleanup" "http://localhost:8082/health" 90
            ;;
        s9)
            log "Fixing connection leak: docker restart order-service"
            docker restart order-service >/dev/null
            wait_http_ok "order-service after leak restart" "http://localhost:8082/health" 90
            ;;
    esac
}

print_where_to_look() {
    cat <<EOF

Open while the script is running:
  Grafana dashboard:  http://localhost:3000/d/mini-ecommerce-stand/mini-e-commerce-incident-stand
  Prometheus alerts:  http://localhost:9090/alerts
  Alertmanager:       http://localhost:9093

Useful PromQL:
  up
  order_db_up
  payment_db_up
  payment_memory_leak_mb
  payment_error_rate_injection
  payment_db_slow_delay_seconds
  gateway_cpu_spike_active
  gateway_upstream_duration_seconds_bucket
  order_leaked_connections
  order_disk_fill_mb
  rate(gateway_requests_total[1m])
  rate(order_requests_total[1m])

EOF
}

main() {
    print_where_to_look

    log "Starting Docker Compose stand"
    docker compose up -d --build
    wait_stack
    cleanup_injections

    snapshot "baseline_before_warmup"
    run_traffic "warmup" "$WARMUP_SECONDS"
    snapshot "after_warmup"

    inject_fault
    snapshot "after_injection"
    run_traffic "degraded" "$FAULT_SECONDS"
    snapshot "during_degradation"

    fix_fault
    snapshot "after_fix"
    run_traffic "recovery" "$RECOVERY_SECONDS"
    snapshot "after_recovery"

    log "Scenario '${SCENARIO}' complete"
    log "Check Grafana and Prometheus now; the stand is left running."
}

main "$@"
