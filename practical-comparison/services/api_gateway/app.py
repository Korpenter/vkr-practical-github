"""API Gateway — HTTP-роутинг к внутренним сервисам.

Бизнес-эндпоинты:
  GET  /api/users   → проксирование к user-service
  POST /api/orders  → проксирование к order-service

Инфраструктурные:
  GET  /health      → healthcheck
  GET  /metrics     → Prometheus-совместимые метрики

Инжекция отказов:
  POST /inject/cpu_spike   → бесконечный цикл в отдельном потоке
  POST /inject/timeout_mask → увеличивает timeout к upstream-сервисам
  POST /inject/wrong_upstream → подменяет URL order-service на неверный
  POST /inject/reset       → сброс инжектированных отказов
  GET  /inject/status      → состояние активных инжекций
"""

import os, threading, time
from datetime import datetime, timezone
from flask import Flask, jsonify, request
import requests
from prometheus_client import (
    Counter, Histogram, Gauge,
    generate_latest, CONTENT_TYPE_LATEST,
)

app = Flask(__name__)

# ---------- конфигурация ----------
USER_SERVICE = os.getenv("USER_SERVICE_URL", "http://user-service:8081")
ORDER_SERVICE = os.getenv("ORDER_SERVICE_URL", "http://order-service:8082")
DEFAULT_UPSTREAM_TIMEOUT_SECONDS = 5.0

# ---------- метрики ----------
REQUEST_COUNT = Counter(
    "gateway_requests_total", "Total requests", ["method", "endpoint", "status"]
)
REQUEST_LATENCY = Histogram(
    "gateway_request_duration_seconds", "Request latency", ["endpoint"]
)
UPSTREAM_LATENCY = Histogram(
    "gateway_upstream_duration_seconds",
    "Time waiting for upstream response",
    ["target"],
)
CPU_SPIKE_ACTIVE = Gauge("gateway_cpu_spike_active", "1 if CPU spike injected")
UPSTREAM_TIMEOUT_SECONDS = Gauge(
    "gateway_upstream_timeout_seconds", "Configured upstream timeout in seconds"
)
WRONG_UPSTREAM_ACTIVE = Gauge("gateway_wrong_upstream_active", "1 if wrong upstream URL is active")
UPSTREAM_TIMEOUT_SECONDS.set(DEFAULT_UPSTREAM_TIMEOUT_SECONDS)

# ---------- состояние отказов ----------
_cpu_spike_flag = threading.Event()
_fault_lock = threading.Lock()
_upstream_timeout_seconds = DEFAULT_UPSTREAM_TIMEOUT_SECONDS
_wrong_order_service_url: str | None = None
_injected_at: str | None = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_timeout(default: float = 30.0) -> float:
    raw = request.args.get("timeout", str(default))
    try:
        timeout = float(raw)
    except ValueError as exc:
        raise ValueError("timeout must be a float") from exc
    if timeout <= 0:
        raise ValueError("timeout must be > 0")
    return timeout


def _active_faults_locked() -> list[str]:
    faults: list[str] = []
    if _cpu_spike_flag.is_set():
        faults.append("cpu_spike")
    if _upstream_timeout_seconds != DEFAULT_UPSTREAM_TIMEOUT_SECONDS:
        faults.append(f"timeout_mask({_upstream_timeout_seconds:g})")
    if _wrong_order_service_url:
        faults.append("wrong_upstream(order-service)")
    return faults


def _current_upstream_timeout() -> float:
    with _fault_lock:
        return _upstream_timeout_seconds


def _current_order_service_url() -> str:
    with _fault_lock:
        return _wrong_order_service_url or ORDER_SERVICE


def _call_upstream(target: str, method: str, url: str, **kwargs):
    start = time.monotonic()
    try:
        return requests.request(method, url, timeout=_current_upstream_timeout(), **kwargs)
    finally:
        UPSTREAM_LATENCY.labels(target=target).observe(time.monotonic() - start)


def _cpu_loop():
    """Бесконечный цикл для имитации CPU spike."""
    while _cpu_spike_flag.is_set():
        _ = sum(i * i for i in range(10_000))


# ---------- бизнес-эндпоинты ----------
@app.route("/api/users", methods=["GET"])
def proxy_users():
    with REQUEST_LATENCY.labels(endpoint="/api/users").time():
        try:
            resp = _call_upstream("user-service", "GET", f"{USER_SERVICE}/users")
            status = resp.status_code
        except Exception:
            status = 502
            REQUEST_COUNT.labels("GET", "/api/users", status).inc()
            return jsonify({"error": "user-service unavailable"}), status
    REQUEST_COUNT.labels("GET", "/api/users", status).inc()
    return resp.json(), status


@app.route("/api/orders", methods=["POST"])
def proxy_orders():
    with REQUEST_LATENCY.labels(endpoint="/api/orders").time():
        try:
            resp = _call_upstream(
                "order-service",
                "POST",
                f"{_current_order_service_url()}/orders",
                json=request.get_json(silent=True),
            )
            status = resp.status_code
        except Exception as exc:
            print(f"[api-gateway] UPSTREAM_CONFIG_ERROR order-service: {exc}", flush=True)
            status = 502
            REQUEST_COUNT.labels("POST", "/api/orders", status).inc()
            return jsonify({"error": "order-service unavailable"}), status
    REQUEST_COUNT.labels("POST", "/api/orders", status).inc()
    return resp.json(), status


# ---------- инфраструктурные ----------
@app.route("/health")
def health():
    return jsonify({"status": "ok", "service": "api-gateway"})


@app.route("/metrics")
def metrics():
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}


# ---------- инжекция отказов ----------
@app.route("/inject/cpu_spike", methods=["POST"])
def inject_cpu():
    global _injected_at
    if not _cpu_spike_flag.is_set():
        _cpu_spike_flag.set()
        CPU_SPIKE_ACTIVE.set(1)
        for _ in range(4):  # 4 потока нагрузки
            t = threading.Thread(target=_cpu_loop, daemon=True)
            t.start()
    with _fault_lock:
        _injected_at = _utc_now()
    return jsonify({"injected": "cpu_spike"})


@app.route("/inject/timeout_mask", methods=["POST"])
def inject_timeout_mask():
    global _upstream_timeout_seconds, _injected_at
    try:
        timeout = _parse_timeout()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    with _fault_lock:
        _upstream_timeout_seconds = timeout
        if timeout != DEFAULT_UPSTREAM_TIMEOUT_SECONDS:
            _injected_at = _utc_now()
        elif not _active_faults_locked():
            _injected_at = None
    UPSTREAM_TIMEOUT_SECONDS.set(timeout)
    return jsonify({"injected": "timeout_mask", "timeout_s": timeout})


@app.route("/inject/wrong_upstream", methods=["POST"])
def inject_wrong_upstream():
    global _wrong_order_service_url, _injected_at
    target = request.args.get("url", "http://wrong-upstream.invalid:65535")
    with _fault_lock:
        _wrong_order_service_url = target
        _injected_at = _utc_now()
    WRONG_UPSTREAM_ACTIVE.set(1)
    print(
        f"[api-gateway] UPSTREAM_CONFIG_ERROR injected: ORDER_SERVICE_URL={target}",
        flush=True,
    )
    return jsonify({"injected": "wrong_upstream", "order_service_url": target})


@app.route("/inject/status")
def inject_status():
    with _fault_lock:
        return jsonify(
            {
                "service": "api-gateway",
                "active_faults": _active_faults_locked(),
                "injected_at": _injected_at,
            }
        )


@app.route("/inject/reset", methods=["POST"])
def inject_reset():
    global _upstream_timeout_seconds, _wrong_order_service_url, _injected_at
    _cpu_spike_flag.clear()
    CPU_SPIKE_ACTIVE.set(0)
    with _fault_lock:
        _upstream_timeout_seconds = DEFAULT_UPSTREAM_TIMEOUT_SECONDS
        _wrong_order_service_url = None
        _injected_at = None
    UPSTREAM_TIMEOUT_SECONDS.set(DEFAULT_UPSTREAM_TIMEOUT_SECONDS)
    WRONG_UPSTREAM_ACTIVE.set(0)
    return jsonify({"status": "faults_cleared"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
