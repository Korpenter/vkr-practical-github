"""User Service — авторизация и профили пользователей.

Бизнес-эндпоинты:
  GET /users  → список пользователей (mock)

Инжекция отказов:
  POST /inject/slow?delay=3 → добавляет задержку (sleep) к ответам
  POST /inject/reset        → сброс
  GET  /inject/status       → состояние активных инжекций
"""

import os, time, threading
from datetime import datetime, timezone
from flask import Flask, jsonify, request
from prometheus_client import (
    Counter, Histogram, Gauge,
    generate_latest, CONTENT_TYPE_LATEST,
)

app = Flask(__name__)

REQUEST_COUNT = Counter(
    "user_requests_total", "Total requests", ["endpoint", "status"]
)
REQUEST_LATENCY = Histogram(
    "user_request_duration_seconds", "Request latency", ["endpoint"]
)
SLOW_ACTIVE = Gauge("user_slow_injection_active", "1 if slow injection active")
SLOW_DELAY_SECONDS = Gauge("user_slow_injection_delay_seconds", "Injected user-service delay")

_slow_seconds = 0.0
_injected_at: str | None = None
_lock = threading.Lock()

MOCK_USERS = [
    {"id": 1, "name": "Alice", "email": "alice@example.com"},
    {"id": 2, "name": "Bob", "email": "bob@example.com"},
    {"id": 3, "name": "Charlie", "email": "charlie@example.com"},
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_delay(default: float = 5.0) -> float:
    raw = request.args.get("delay", str(default))
    try:
        delay = float(raw)
    except ValueError as exc:
        raise ValueError("delay must be a float") from exc
    if delay < 0:
        raise ValueError("delay must be >= 0")
    return delay


@app.route("/users")
def list_users():
    with REQUEST_LATENCY.labels(endpoint="/users").time():
        with _lock:
            delay = _slow_seconds
        if delay > 0:
            time.sleep(delay)
        REQUEST_COUNT.labels("/users", 200).inc()
        return jsonify(MOCK_USERS)


@app.route("/health")
def health():
    return jsonify({"status": "ok", "service": "user-service"})


@app.route("/metrics")
def metrics():
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}


@app.route("/inject/slow", methods=["POST"])
def inject_slow():
    global _slow_seconds, _injected_at
    try:
        delay = _parse_delay()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    with _lock:
        _slow_seconds = delay
        if delay > 0:
            _injected_at = _utc_now()
        elif delay == 0:
            _injected_at = None
    SLOW_ACTIVE.set(1 if delay > 0 else 0)
    SLOW_DELAY_SECONDS.set(delay)
    return jsonify({"injected": "slow", "delay_s": delay})


@app.route("/inject/status")
def inject_status():
    with _lock:
        active_faults = [f"slow({_slow_seconds:g})"] if _slow_seconds > 0 else []
        injected_at = _injected_at
    return jsonify(
        {
            "service": "user-service",
            "active_faults": active_faults,
            "injected_at": injected_at,
        }
    )


@app.route("/inject/reset", methods=["POST"])
def inject_reset():
    global _slow_seconds, _injected_at
    with _lock:
        _slow_seconds = 0.0
        _injected_at = None
    SLOW_ACTIVE.set(0)
    SLOW_DELAY_SECONDS.set(0)
    return jsonify({"status": "faults_cleared"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8081)
