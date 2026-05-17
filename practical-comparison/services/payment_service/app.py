"""Payment Service — процессинг платежей.

Бизнес-эндпоинты:
  POST /pay → обработка платежа (mock)

Инжекция отказов:
  POST /inject/memory_leak → растущий list в памяти
  POST /inject/error_rate  → вероятностные HTTP 500 на /pay
  POST /inject/db_slow     → pg_sleep перед DB-запросами
  POST /inject/auth_failure → стабильные 500 с причиной только в логах
  POST /inject/reset       → очистка
  GET  /inject/status      → состояние активных инжекций
"""

import os, random, threading, time
from datetime import datetime, timezone
from flask import Flask, jsonify, request
import psycopg2
from prometheus_client import (
    Counter, Histogram, Gauge,
    generate_latest, CONTENT_TYPE_LATEST,
)

app = Flask(__name__)

DB_DSN = os.getenv(
    "DATABASE_URL",
    "host=db-primary port=5432 dbname=appdb user=appuser password=apppass",
)

REQUEST_COUNT = Counter(
    "payment_requests_total", "Total requests", ["endpoint", "status"]
)
REQUEST_LATENCY = Histogram(
    "payment_request_duration_seconds", "Request latency", ["endpoint"]
)
MEMORY_LEAK_MB = Gauge("payment_memory_leak_mb", "Approx leaked memory in MB")
DB_UP = Gauge("payment_db_up", "1 if payment-service can connect to PostgreSQL")
ERROR_RATE_INJECTION = Gauge("payment_error_rate_injection", "Injected /pay error rate")
DB_SLOW_DELAY_SECONDS = Gauge("payment_db_slow_delay_seconds", "Injected DB delay in seconds")
AUTH_FAILURE_ACTIVE = Gauge("payment_auth_failure_active", "1 if auth failure injection is active")

_leak_store: list = []
_leak_flag = threading.Event()
_fault_lock = threading.Lock()
_error_rate = 0.0
_db_slow_delay = 0.0
_auth_failure_active = False
_injected_at: str | None = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_float_arg(name: str, default: float, minimum: float, maximum: float | None = None) -> float:
    raw = request.args.get(name, str(default))
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a float") from exc
    if value < minimum or (maximum is not None and value > maximum):
        limit = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
        raise ValueError(f"{name} must be in range {limit}")
    return value


def _active_faults_locked() -> list[str]:
    faults: list[str] = []
    if _leak_flag.is_set():
        faults.append("memory_leak")
    if _error_rate > 0:
        faults.append(f"error_rate({_error_rate:g})")
    if _db_slow_delay > 0:
        faults.append(f"db_slow({_db_slow_delay:g})")
    if _auth_failure_active:
        faults.append("auth_failure")
    return faults


def _mark_injected_locked() -> None:
    global _injected_at
    _injected_at = _utc_now()


def _leak_loop():
    """Каждую секунду добавляет ~1 МБ в список."""
    while _leak_flag.is_set():
        _leak_store.append(bytearray(1024 * 1024))  # 1 MB
        MEMORY_LEAK_MB.set(len(_leak_store))
        threading.Event().wait(1.0)


def _get_db():
    return psycopg2.connect(DB_DSN, connect_timeout=1, application_name="payment-service")


def _current_error_rate() -> float:
    with _fault_lock:
        return _error_rate


def _current_db_slow_delay() -> float:
    with _fault_lock:
        return _db_slow_delay


def _auth_failure_enabled() -> bool:
    with _fault_lock:
        return _auth_failure_active


def _run_optional_db_slow(cur) -> None:
    delay = _current_db_slow_delay()
    if delay > 0:
        cur.execute("SELECT pg_sleep(%s)", (delay,))


def _check_db() -> bool:
    try:
        conn = _get_db()
        conn.close()
        DB_UP.set(1)
        return True
    except Exception:
        DB_UP.set(0)
        return False


@app.route("/pay", methods=["POST"])
def pay():
    with REQUEST_LATENCY.labels(endpoint="/pay").time():
        data = request.get_json(silent=True) or {}
        amount = data.get("amount", 0)
        if _auth_failure_enabled():
            print(
                "[payment-service] AUTH_CONFIG_ERROR: token issuer mismatch; "
                "payment provider credentials rejected",
                flush=True,
            )
            REQUEST_COUNT.labels("/pay", 500).inc()
            return jsonify({"error": "authentication provider rejected request"}), 500

        if random.random() < _current_error_rate():
            REQUEST_COUNT.labels("/pay", 500).inc()
            return jsonify({"error": "internal failure"}), 500

        # Проверяем связь с БД (логирование транзакций)
        try:
            conn = _get_db()
            cur = conn.cursor()
            _run_optional_db_slow(cur)
            cur.execute("SELECT 1")
            cur.close()
            conn.close()
        except Exception as e:
            REQUEST_COUNT.labels("/pay", 500).inc()
            return jsonify({"error": f"db unavailable: {e}"}), 500
    REQUEST_COUNT.labels("/pay", 200).inc()
    return jsonify({"status": "paid", "amount": amount})


@app.route("/health")
def health():
    db_ok = _check_db()
    status = "ok" if db_ok else "degraded"
    code = 200 if db_ok else 503
    return jsonify({"status": status, "service": "payment-service", "db": db_ok}), code


@app.route("/health/db")
def health_db():
    start = time.monotonic()
    conn = None
    try:
        conn = _get_db()
        cur = conn.cursor()
        _run_optional_db_slow(cur)
        cur.execute("SELECT 1")
        cur.execute("SELECT count(*) FROM pg_stat_activity")
        active_connections = int(cur.fetchone()[0])
        cur.execute("SHOW max_connections")
        max_connections = int(cur.fetchone()[0])
        cur.close()
        DB_UP.set(1)
        return jsonify(
            {
                "db_up": True,
                "latency_ms": int((time.monotonic() - start) * 1000),
                "active_connections": active_connections,
                "max_connections": max_connections,
            }
        )
    except Exception as exc:
        DB_UP.set(0)
        return jsonify(
            {
                "db_up": False,
                "latency_ms": int((time.monotonic() - start) * 1000),
                "active_connections": None,
                "max_connections": None,
                "error": str(exc),
            }
        ), 503
    finally:
        if conn is not None:
            conn.close()


@app.route("/metrics")
def metrics():
    _check_db()
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}


@app.route("/inject/memory_leak", methods=["POST"])
def inject_leak():
    try:
        initial_mb = int(_parse_float_arg("initial_mb", 0.0, 0.0, 256.0))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if initial_mb > len(_leak_store):
        for _ in range(initial_mb - len(_leak_store)):
            _leak_store.append(bytearray(1024 * 1024))
        MEMORY_LEAK_MB.set(len(_leak_store))

    if not _leak_flag.is_set():
        _leak_flag.set()
        t = threading.Thread(target=_leak_loop, daemon=True)
        t.start()
    with _fault_lock:
        _mark_injected_locked()
    return jsonify({"injected": "memory_leak"})


@app.route("/inject/error_rate", methods=["POST"])
def inject_error_rate():
    global _error_rate, _injected_at
    try:
        rate = _parse_float_arg("rate", 0.5, 0.0, 1.0)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    with _fault_lock:
        _error_rate = rate
        if rate > 0:
            _mark_injected_locked()
        elif not _active_faults_locked():
            _injected_at = None
    ERROR_RATE_INJECTION.set(rate)
    return jsonify({"injected": "error_rate", "rate": rate})


@app.route("/inject/db_slow", methods=["POST"])
def inject_db_slow():
    global _db_slow_delay, _injected_at
    try:
        delay = _parse_float_arg("delay", 3.0, 0.0)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    with _fault_lock:
        _db_slow_delay = delay
        if delay > 0:
            _mark_injected_locked()
        elif not _active_faults_locked():
            _injected_at = None
    DB_SLOW_DELAY_SECONDS.set(delay)
    return jsonify({"injected": "db_slow", "delay_s": delay})


@app.route("/inject/auth_failure", methods=["POST"])
def inject_auth_failure():
    global _auth_failure_active
    with _fault_lock:
        _auth_failure_active = True
        _mark_injected_locked()
    AUTH_FAILURE_ACTIVE.set(1)
    print(
        "[payment-service] AUTH_CONFIG_ERROR injected: invalid auth provider credentials",
        flush=True,
    )
    return jsonify({"injected": "auth_failure"})


@app.route("/inject/status")
def inject_status():
    with _fault_lock:
        return jsonify(
            {
                "service": "payment-service",
                "active_faults": _active_faults_locked(),
                "injected_at": _injected_at,
            }
        )


@app.route("/inject/reset", methods=["POST"])
def inject_reset():
    global _error_rate, _db_slow_delay, _auth_failure_active, _injected_at
    _leak_flag.clear()
    _leak_store.clear()
    MEMORY_LEAK_MB.set(0)
    ERROR_RATE_INJECTION.set(0)
    DB_SLOW_DELAY_SECONDS.set(0)
    AUTH_FAILURE_ACTIVE.set(0)
    with _fault_lock:
        _error_rate = 0.0
        _db_slow_delay = 0.0
        _auth_failure_active = False
        _injected_at = None
    return jsonify({"status": "faults_cleared"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8083)
