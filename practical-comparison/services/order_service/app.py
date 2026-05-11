"""Order Service — создание заказов, зависит от payment-service и db.

Бизнес-эндпоинты:
  POST /orders → создание заказа (проверяет payment + db)
  GET  /orders → список заказов из БД

Инжекция:
  POST /inject/connection_leak → оставляет открытые DB-соединения
  POST /inject/disk_fill       → заполняет PostgreSQL мусорными данными
  POST /inject/db_lock         → создаёт lock contention в PostgreSQL
  POST /inject/reset           → сброс
  GET  /inject/status          → состояние активных инжекций
"""

import os, threading, time
from datetime import datetime, timezone
from flask import Flask, jsonify, request
import requests
import psycopg2
from prometheus_client import (
    Counter, Histogram, Gauge,
    generate_latest, CONTENT_TYPE_LATEST,
)

app = Flask(__name__)

PAYMENT_SERVICE = os.getenv("PAYMENT_SERVICE_URL", "http://payment-service:8083")
DB_DSN = os.getenv(
    "DATABASE_URL",
    "host=db-primary port=5432 dbname=appdb user=appuser password=apppass",
)

REQUEST_COUNT = Counter(
    "order_requests_total", "Total requests", ["endpoint", "status"]
)
REQUEST_LATENCY = Histogram(
    "order_request_duration_seconds", "Request latency", ["endpoint"]
)
DB_UP = Gauge("order_db_up", "1 if order-service can connect to PostgreSQL")
LEAKED_CONNECTIONS = Gauge("order_leaked_connections", "Number of leaked DB connections")
DISK_FILL_MB = Gauge("order_disk_fill_mb", "Approx amount of injected junk data in MB")
DB_LOCK_ACTIVE = Gauge("order_db_lock_active", "1 if DB lock contention is injected")
DB_LOCK_WAITERS = Gauge("order_db_lock_waiters", "Number of DB lock waiter sessions")

_fault_lock = threading.Lock()
_connection_leak_active = False
_leaked_connections: list = []
_disk_fill_mb = 0.0
_db_lock_active = False
_db_lock_connections: list = []
_db_lock_threads: list[threading.Thread] = []
_injected_at: str | None = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_float_arg(name: str, default: float, minimum: float) -> float:
    raw = request.args.get(name, str(default))
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a float") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum:g}")
    return value


def _active_faults_locked() -> list[str]:
    faults: list[str] = []
    if _connection_leak_active:
        faults.append("connection_leak")
    if _disk_fill_mb > 0:
        faults.append(f"disk_fill({_disk_fill_mb:g}mb)")
    if _db_lock_active:
        faults.append("db_lock")
    return faults


def _get_db(application_name: str = "order-service"):
    return psycopg2.connect(DB_DSN, connect_timeout=1, application_name=application_name)


def _maybe_leak_connection() -> None:
    with _fault_lock:
        active = _connection_leak_active
    if not active:
        return

    conn = _get_db(application_name="order-service-leak")
    cur = conn.cursor()
    cur.execute("SELECT 1")
    cur.close()
    with _fault_lock:
        _leaked_connections.append(conn)
        LEAKED_CONNECTIONS.set(len(_leaked_connections))


def _close_leaked_connections_locked() -> None:
    for conn in _leaked_connections:
        try:
            conn.close()
        except Exception:
            pass
    _leaked_connections.clear()
    LEAKED_CONNECTIONS.set(0)


def _close_db_lock_connections_locked() -> None:
    global _db_lock_active
    for conn in _db_lock_connections:
        try:
            conn.close()
        except Exception:
            pass
    _db_lock_connections.clear()
    _db_lock_active = False
    DB_LOCK_ACTIVE.set(0)
    DB_LOCK_WAITERS.set(0)


def _ensure_junk_table(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS junk_data (
            id SERIAL PRIMARY KEY,
            payload TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT now()
        )
        """
    )


def _ensure_lock_table(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS lock_probe (
            id INTEGER PRIMARY KEY,
            value INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT now()
        )
        """
    )
    cur.execute(
        """
        INSERT INTO lock_probe(id, value)
        VALUES (1, 0)
        ON CONFLICT (id) DO NOTHING
        """
    )


def _lock_waiter() -> None:
    conn = None
    try:
        conn = _get_db(application_name="order-service-db-lock-waiter")
        with _fault_lock:
            _db_lock_connections.append(conn)
            DB_LOCK_WAITERS.set(max(0, len(_db_lock_connections) - 1))
        cur = conn.cursor()
        cur.execute("SET lock_timeout = '120s'")
        cur.execute("UPDATE lock_probe SET value = value + 1, updated_at = now() WHERE id = 1")
        conn.rollback()
        cur.close()
    except Exception as exc:
        print(f"[order-service] db_lock waiter finished: {exc}", flush=True)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _check_db() -> bool:
    try:
        conn = _get_db()
        conn.close()
        DB_UP.set(1)
        return True
    except Exception:
        DB_UP.set(0)
        return False


def _init_db():
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id SERIAL PRIMARY KEY,
                product TEXT NOT NULL,
                amount NUMERIC NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT now()
            )
            """
        )
        _ensure_junk_table(cur)
        _ensure_lock_table(cur)
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"[order-service] DB init warning: {e}")


@app.route("/orders", methods=["POST"])
def create_order():
    with REQUEST_LATENCY.labels(endpoint="/orders").time():
        try:
            _maybe_leak_connection()
        except Exception:
            pass

        data = request.get_json(silent=True) or {}
        product = data.get("product", "unknown")
        amount = data.get("amount", 0)

        # 1. Проверяем payment-service
        try:
            pay = requests.post(
                f"{PAYMENT_SERVICE}/pay",
                json={"amount": amount},
                timeout=5,
            )
            if pay.status_code != 200:
                REQUEST_COUNT.labels("/orders", 502).inc()
                return jsonify({"error": "payment failed"}), 502
        except Exception:
            REQUEST_COUNT.labels("/orders", 502).inc()
            return jsonify({"error": "payment-service unavailable"}), 502

        # 2. Записываем в БД
        try:
            conn = _get_db()
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO orders (product, amount, status) VALUES (%s, %s, 'paid') RETURNING id",
                (product, amount),
            )
            order_id = cur.fetchone()[0]
            conn.commit()
            cur.close()
            conn.close()
        except Exception as e:
            REQUEST_COUNT.labels("/orders", 500).inc()
            return jsonify({"error": f"db error: {e}"}), 500

    REQUEST_COUNT.labels("/orders", 201).inc()
    return jsonify({"order_id": order_id, "status": "paid"}), 201


@app.route("/orders", methods=["GET"])
def list_orders():
    with REQUEST_LATENCY.labels(endpoint="/orders_list").time():
        try:
            _maybe_leak_connection()
            conn = _get_db()
            cur = conn.cursor()
            cur.execute("SELECT id, product, amount, status FROM orders ORDER BY id DESC LIMIT 20")
            rows = cur.fetchall()
            cur.close()
            conn.close()
            orders = [
                {"id": r[0], "product": r[1], "amount": float(r[2]), "status": r[3]}
                for r in rows
            ]
        except Exception as e:
            REQUEST_COUNT.labels("/orders_list", 500).inc()
            return jsonify({"error": f"db error: {e}"}), 500
    REQUEST_COUNT.labels("/orders_list", 200).inc()
    return jsonify(orders)


@app.route("/health")
def health():
    db_ok = _check_db()
    status = "ok" if db_ok else "degraded"
    code = 200 if db_ok else 503
    return jsonify({"status": status, "service": "order-service", "db": db_ok}), code


@app.route("/health/db")
def health_db():
    start = time.monotonic()
    conn = None
    try:
        conn = _get_db()
        cur = conn.cursor()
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


@app.route("/inject/connection_leak", methods=["POST"])
def inject_connection_leak():
    global _connection_leak_active, _injected_at
    with _fault_lock:
        _connection_leak_active = True
        _injected_at = _utc_now()
    return jsonify({"injected": "connection_leak", "leaked_connections": len(_leaked_connections)})


@app.route("/inject/disk_fill", methods=["POST"])
def inject_disk_fill():
    global _disk_fill_mb, _injected_at
    try:
        size_mb = _parse_float_arg("size_mb", 400.0, 1.0)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    target_mb = int(size_mb)
    conn = None
    try:
        conn = _get_db()
        cur = conn.cursor()
        _ensure_junk_table(cur)
        remaining_mb = target_mb
        while remaining_mb > 0:
            chunk_mb = min(remaining_mb, 10)
            rows = chunk_mb * 1024
            cur.execute(
                "INSERT INTO junk_data(payload) "
                "SELECT repeat('x', 1024) FROM generate_series(1, %s)",
                (rows,),
            )
            conn.commit()
            remaining_mb -= chunk_mb
        cur.close()
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        return jsonify({"error": f"disk fill failed: {exc}"}), 500
    finally:
        if conn is not None:
            conn.close()

    with _fault_lock:
        _disk_fill_mb += target_mb
        _injected_at = _utc_now()
        DISK_FILL_MB.set(_disk_fill_mb)
    return jsonify({"injected": "disk_fill", "size_mb": target_mb, "total_mb": _disk_fill_mb})


@app.route("/inject/db_lock", methods=["POST"])
def inject_db_lock():
    global _db_lock_active, _injected_at

    with _fault_lock:
        if _db_lock_active:
            return jsonify({"injected": "db_lock", "already_active": True})

    blocker = None
    try:
        blocker = _get_db(application_name="order-service-db-lock-blocker")
        cur = blocker.cursor()
        _ensure_lock_table(cur)
        blocker.commit()
        cur.execute("UPDATE lock_probe SET value = value + 1, updated_at = now() WHERE id = 1")
        with _fault_lock:
            _db_lock_active = True
            _db_lock_connections.append(blocker)
            _injected_at = _utc_now()
            DB_LOCK_ACTIVE.set(1)
        waiter = threading.Thread(target=_lock_waiter, daemon=True)
        waiter.start()
        with _fault_lock:
            _db_lock_threads.append(waiter)
        time.sleep(0.2)
        print("[order-service] DB_LOCK injected: blocker holds row lock, waiter is blocked", flush=True)
        return jsonify({"injected": "db_lock", "table": "lock_probe", "row_id": 1})
    except Exception as exc:
        if blocker is not None:
            try:
                blocker.close()
            except Exception:
                pass
        with _fault_lock:
            _db_lock_active = False
            DB_LOCK_ACTIVE.set(0)
            DB_LOCK_WAITERS.set(0)
        return jsonify({"error": f"db_lock failed: {exc}"}), 500


@app.route("/inject/status")
def inject_status():
    with _fault_lock:
        return jsonify(
            {
                "service": "order-service",
                "active_faults": _active_faults_locked(),
                "injected_at": _injected_at,
                "leaked_connections": len(_leaked_connections),
                "db_lock_connections": len(_db_lock_connections),
            }
        )


@app.route("/inject/reset", methods=["POST"])
def inject_reset():
    global _connection_leak_active, _disk_fill_mb, _injected_at
    warnings = []
    with _fault_lock:
        _connection_leak_active = False
        _close_leaked_connections_locked()
        _close_db_lock_connections_locked()

    conn = None
    try:
        conn = _get_db()
        cur = conn.cursor()
        _ensure_junk_table(cur)
        cur.execute("TRUNCATE TABLE junk_data")
        conn.commit()
        cur.close()
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        warnings.append(f"junk_data cleanup failed: {exc}")
    finally:
        if conn is not None:
            conn.close()

    with _fault_lock:
        _disk_fill_mb = 0.0
        _injected_at = None
        DISK_FILL_MB.set(0)
        DB_LOCK_ACTIVE.set(0)
        DB_LOCK_WAITERS.set(0)

    payload = {"status": "faults_cleared"}
    if warnings:
        payload["warnings"] = warnings
    return jsonify(payload)


with app.app_context():
    _init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8082)
