"""
HTTP-коллектор телеметрии для реального Docker-стенда.

Собирает данные из:
- GET /health — статус сервиса (UP/DOWN)
- GET /health/db — состояние подключения к БД
- GET /metrics — Prometheus text format метрики
- Prometheus API — агрегированные метрики через PromQL

Два режима сбора:
- agent_view: только наблюдаемые метрики (без oracle-подсказок)
- evaluator_view: полные данные включая /inject/status (для оценки)

Формирует унифицированный observation frame для агентов.
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
from typing import Any

import requests

from environment.testbed_config import (
    DEPENDENCY_GRAPH,
    PROMETHEUS_URL,
    SERVICES,
    ServiceEndpoint,
    get_http_services,
)

logger = logging.getLogger(__name__)

# Таймауты для HTTP-запросов
HEALTH_TIMEOUT = 3.0
METRICS_TIMEOUT = 5.0
PROMETHEUS_TIMEOUT = 5.0


def _docker_stat_percent(container: str, fmt: str) -> float | None:
    """Read an observable Docker stats percentage without using inject gauges."""
    try:
        result = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", fmt, container],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.strip().splitlines()
    if not raw:
        return None
    value = raw[0].strip().rstrip("%")
    try:
        return float(value)
    except ValueError:
        return None


def _to_mib(value: float, unit: str) -> float:
    unit = unit.lower()
    if unit in {"b", "byte", "bytes"}:
        return value / (1024 * 1024)
    if unit in {"kib", "kb"}:
        return value / 1024
    if unit in {"mib", "mb"}:
        return value
    if unit in {"gib", "gb"}:
        return value * 1024
    return value


def _docker_memory_usage_mb(container: str) -> float | None:
    """Read current Docker memory usage in MiB from ordinary stats output."""
    try:
        result = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", container],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.strip().splitlines()
    if not raw:
        return None
    match = re.match(r"([0-9.]+)\s*([A-Za-z]+)", raw[0])
    if not match:
        return None
    try:
        return round(_to_mib(float(match.group(1)), match.group(2)), 2)
    except ValueError:
        return None


def _parse_prometheus_labels(raw: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    for part in re.finditer(r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"', raw):
        labels[part.group(1)] = part.group(2)
    return labels


class HTTPCollector:
    """
    Коллектор телеметрии через HTTP-эндпоинты реальных сервисов.

    Формирует observation frame, совместимый с интерфейсом MonitorAgent:
    список словарей с метриками каждого сервиса.

    Два режима:
    - agent_view (default): данные, доступные агенту. НЕ содержит
      active_faults, injected_at, прямые имена инжекций.
    - evaluator_view: служебные данные для оценки и reset.
    """

    def __init__(self) -> None:
        self._services = get_http_services()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def collect_agent_view(self) -> list[dict[str, Any]]:
        """
        Сбор телеметрии для агента — без oracle-подсказок.

        Агент видит: health, health/db, Prometheus metrics,
        latency, error_rate, CPU, memory, connections, disk.
        Агент НЕ видит: active_faults, injected_at.
        """
        telemetry: list[dict[str, Any]] = []
        for name, endpoint in self._services.items():
            frame = self._collect_service_agent(name, endpoint)
            telemetry.append(frame)
        return telemetry

    def collect_evaluator_view(self) -> list[dict[str, Any]]:
        """
        Сбор полных данных для evaluator — включая inject/status.

        Используется ТОЛЬКО для:
        - ground truth evaluation
        - reset verification
        - post-scenario validation
        """
        telemetry: list[dict[str, Any]] = []
        for name, endpoint in self._services.items():
            frame = self._collect_service_evaluator(name, endpoint)
            telemetry.append(frame)
        return telemetry

    def collect_all(self) -> list[dict[str, Any]]:
        """
        Обратная совместимость — возвращает agent_view.
        """
        return self.collect_agent_view()

    # ------------------------------------------------------------------
    # Agent view (no oracle hints)
    # ------------------------------------------------------------------

    def _collect_service_agent(self, name: str, endpoint: ServiceEndpoint) -> dict[str, Any]:
        """Сбор телеметрии одного сервиса для агента (без active_faults)."""
        frame: dict[str, Any] = {
            "service": name,
            "status": "unknown",
            "cpu_usage": 0.0,
            "memory_usage": 0.0,
            "memory_usage_mb": 0.0,
            "error_rate": 0.0,
            "latency_ms": 0.0,
            "health_ok": False,
            "db_ok": None,
            "upstream_durations": {},
        }

        # 1. Health check
        health = self._check_health(endpoint)
        frame["health_ok"] = health.get("ok", False)
        frame["status"] = "healthy" if health.get("ok") else "failed"

        # 2. DB health (если доступен)
        if endpoint.health_db_url:
            db_health = self._check_health_db(endpoint)
            frame["db_ok"] = db_health.get("db_up", False)
            if db_health.get("active_connections") is not None:
                frame["db_active_connections"] = db_health["active_connections"]
                frame["db_max_connections"] = db_health.get("max_connections", 50)
            db_latency = db_health.get("latency_ms")
            if db_latency is not None:
                frame["db_latency_ms"] = db_latency
            if not db_health.get("db_up", True):
                frame["status"] = "degraded"

        # 3. Prometheus metrics (observable, not oracle)
        prom_metrics = self._collect_prometheus_metrics(name)
        frame.update(prom_metrics)

        # Обновляем статус на основе метрик
        if frame.get("error_rate", 0) > 0.1:
            frame["status"] = "degraded"
        if frame.get("latency_ms", 0) > 2000:
            frame["status"] = "degraded"
        if frame.get("cpu_usage", 0) > 85:
            frame["status"] = "degraded"
        if frame.get("memory_usage", 0) > 90 or frame.get("memory_usage_mb", 0) > 100:
            frame["status"] = "degraded"

        return frame

    # ------------------------------------------------------------------
    # Evaluator view (full data with inject/status)
    # ------------------------------------------------------------------

    def _collect_service_evaluator(self, name: str, endpoint: ServiceEndpoint) -> dict[str, Any]:
        """Сбор полной телеметрии для evaluator (включая active_faults)."""
        frame = self._collect_service_agent(name, endpoint)

        # Добавляем inject/status — ТОЛЬКО для evaluator
        inject_status = self._check_inject_status(endpoint)
        frame["active_faults"] = inject_status.get("active_faults", [])
        frame["injected_at"] = inject_status.get("injected_at")

        return frame

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _check_health(self, endpoint: ServiceEndpoint) -> dict[str, Any]:
        """GET /health — статус сервиса."""
        try:
            resp = requests.get(endpoint.health_url, timeout=HEALTH_TIMEOUT)
            data = resp.json()
            return {
                "ok": resp.status_code == 200,
                "status_code": resp.status_code,
                "data": data,
            }
        except requests.RequestException as exc:
            logger.debug(f"[HTTPCollector] Health check failed for {endpoint.name}: {exc}")
            return {"ok": False, "error": str(exc)}

    def _check_health_db(self, endpoint: ServiceEndpoint) -> dict[str, Any]:
        """GET /health/db — состояние подключения к БД."""
        if not endpoint.health_db_url:
            return {}
        try:
            resp = requests.get(endpoint.health_db_url, timeout=HEALTH_TIMEOUT)
            return resp.json()
        except requests.RequestException as exc:
            logger.debug(f"[HTTPCollector] DB health check failed for {endpoint.name}: {exc}")
            return {"db_up": False, "error": str(exc)}

    def _check_inject_status(self, endpoint: ServiceEndpoint) -> dict[str, Any]:
        """GET /inject/status — активные инжекции (ТОЛЬКО для evaluator)."""
        try:
            url = f"{endpoint.base_url}/inject/status"
            resp = requests.get(url, timeout=HEALTH_TIMEOUT)
            return resp.json()
        except requests.RequestException:
            return {"active_faults": []}

    def _collect_prometheus_metrics(self, service_name: str) -> dict[str, Any]:
        """Сбор метрик через Prometheus API."""
        metrics: dict[str, Any] = {}

        # Маппинг service_name → prometheus prefix
        prefix_map = {
            "api-gateway": "gateway",
            "user-service": "user",
            "order-service": "order",
            "payment-service": "payment",
        }
        prefix = prefix_map.get(service_name, service_name)

        # Запрос error_rate через Prometheus
        error_rate = self._prom_query(
            f'sum(rate({prefix}_requests_total{{status=~"5.."}}[1m])) / '
            f'sum(rate({prefix}_requests_total[1m]))'
        )
        if error_rate is None:
            error_rate = self._direct_error_rate(service_name, f"{prefix}_requests_total")
        if error_rate is not None:
            metrics["error_rate"] = error_rate

        # Запрос latency p99
        latency = self._prom_query(
            f'histogram_quantile(0.99, sum(rate({prefix}_request_duration_seconds_bucket[1m])) by (le)) * 1000'
        )
        if latency is not None:
            metrics["latency_ms"] = latency

        # CPU и memory через специфичные метрики (если экспортируются)
        if service_name == "api-gateway":
            cpu_usage = self._docker_cpu_percent("api-gateway")
            if cpu_usage is not None and cpu_usage > 0:
                metrics["cpu_usage"] = cpu_usage

            # Upstream metrics are ordinary request/latency observations from
            # the gateway, not injection-control gauges.
            for target in ("user-service", "order-service"):
                upstream_latency = self._prom_query(
                    f'histogram_quantile(0.99, sum(rate(gateway_upstream_duration_seconds_bucket{{target="{target}"}}[1m])) by (le)) * 1000'
                )
                if upstream_latency is not None:
                    metrics.setdefault("upstream_durations", {})[target] = upstream_latency
            order_error_rate = self._gateway_endpoint_error_rate("/api/orders")
            if order_error_rate is None:
                order_error_rate = self._direct_error_rate(
                    "api-gateway",
                    "gateway_requests_total",
                    endpoint="/api/orders",
                )
            if order_error_rate is not None and order_error_rate > 0:
                metrics["upstream_error_rate"] = order_error_rate

            if not any([
                metrics.get("cpu_usage", 0) > 0,
                metrics.get("upstream_error_rate", 0) > 0,
                metrics.get("upstream_durations"),
            ]):
                metrics.pop("latency_ms", None)
                metrics.pop("error_rate", None)

        if service_name == "payment-service":
            memory_usage = self._docker_memory_percent("payment-service")
            if memory_usage is not None and memory_usage > 0:
                metrics["memory_usage"] = memory_usage
            memory_usage_mb = self._docker_memory_mb("payment-service")
            if memory_usage_mb is not None and memory_usage_mb > 0:
                metrics["memory_usage_mb"] = memory_usage_mb

            if not any([
                metrics.get("memory_usage", 0) > 0,
                metrics.get("memory_usage_mb", 0) > 0,
                metrics.get("db_latency_ms", 0) > 500,
                metrics.get("error_rate", 0) > 0,
            ]):
                metrics.pop("latency_ms", None)
                metrics.pop("error_rate", None)

        if service_name == "user-service":
            if metrics.get("latency_ms", 0) <= 0:
                metrics.pop("latency_ms", None)
                metrics.pop("error_rate", None)

        if service_name == "order-service":
            # Expose generic symptom-level fields only. These are derived from
            # DB health and PostgreSQL state, not from injection-control gauges.
            db_size_mb = self._db_table_size_mb("junk_data")
            if db_size_mb is not None and db_size_mb > 100:
                metrics["disk_pressure"] = True
                metrics["disk_usage_ratio"] = min(db_size_mb / 500.0, 1.0)

            db_lock_waiters = self._db_lock_waiter_count()
            if db_lock_waiters is not None:
                metrics["db_lock_waiters"] = db_lock_waiters

            if not any([
                metrics.get("db_active_connections", 0) > 0,
                metrics.get("disk_pressure"),
                metrics.get("db_lock_waiters", 0) > 0,
            ]):
                metrics.pop("latency_ms", None)
                metrics.pop("error_rate", None)

        return metrics

    def _gateway_endpoint_error_rate(self, endpoint: str) -> float | None:
        """Observed 5xx ratio for a gateway endpoint."""
        return self._prom_query(
            f'sum(rate(gateway_requests_total{{endpoint="{endpoint}",status=~"5.."}}[1m])) / '
            f'sum(rate(gateway_requests_total{{endpoint="{endpoint}"}}[1m]))'
        )

    def _direct_error_rate(
        self,
        service_name: str,
        metric_name: str,
        endpoint: str | None = None,
    ) -> float | None:
        """Compute observed cumulative 5xx ratio from a service /metrics page."""
        endpoint_cfg = SERVICES.get(service_name)
        if endpoint_cfg is None:
            return None
        try:
            resp = requests.get(f"{endpoint_cfg.base_url}/metrics", timeout=METRICS_TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException:
            return None

        total = 0.0
        errors = 0.0
        metric_re = re.compile(rf"^{re.escape(metric_name)}(?:\{{([^}}]*)\}})?\s+([0-9.eE+-]+)")
        for line in resp.text.splitlines():
            match = metric_re.match(line.strip())
            if not match:
                continue
            labels = _parse_prometheus_labels(match.group(1) or "")
            if endpoint is not None and labels.get("endpoint") != endpoint:
                continue
            try:
                value = float(match.group(2))
            except ValueError:
                continue
            total += value
            if labels.get("status", "").startswith("5"):
                errors += value

        if total <= 0:
            return None
        return errors / total

    @staticmethod
    def _docker_cpu_percent(container: str) -> float | None:
        return _docker_stat_percent(container, "{{.CPUPerc}}")

    @staticmethod
    def _docker_memory_percent(container: str) -> float | None:
        return _docker_stat_percent(container, "{{.MemPerc}}")

    @staticmethod
    def _docker_memory_mb(container: str) -> float | None:
        return _docker_memory_usage_mb(container)

    @staticmethod
    def _db_lock_waiter_count() -> int | None:
        try:
            db = DBCollector()
            return db.get_lock_waiter_count()
        except Exception:
            return None

    @staticmethod
    def _db_table_size_mb(table_name: str) -> float | None:
        try:
            db = DBCollector()
            return db.get_table_size_mb(table_name)
        except Exception:
            return None

    def _direct_metric(self, service_name: str, metric_name: str) -> float | None:
        """Read a current unlabeled gauge from a service /metrics endpoint."""
        endpoint = SERVICES.get(service_name)
        if endpoint is None:
            return None
        try:
            resp = requests.get(f"{endpoint.base_url}/metrics", timeout=METRICS_TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as exc:
            logger.debug(
                "[HTTPCollector] Direct metric read failed for %s/%s: %s",
                service_name,
                metric_name,
                exc,
            )
            return None

        for line in resp.text.splitlines():
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2 or parts[0] != metric_name:
                continue
            try:
                return float(parts[1])
            except ValueError:
                return None
        return None

    def _prom_query(self, query: str) -> float | None:
        """Выполнение PromQL-запроса к Prometheus API."""
        try:
            resp = requests.get(
                f"{PROMETHEUS_URL}/api/v1/query",
                params={"query": query},
                timeout=PROMETHEUS_TIMEOUT,
            )
            data = resp.json()
            if data.get("status") == "success":
                results = data.get("data", {}).get("result", [])
                if results:
                    value = results[0].get("value", [None, None])
                    if len(value) >= 2 and value[1] not in ("NaN", "Inf", "+Inf", "-Inf"):
                        return float(value[1])
        except (requests.RequestException, ValueError, IndexError) as exc:
            logger.debug(f"[HTTPCollector] Prometheus query failed: {query[:50]}... : {exc}")
        return None

    def check_all_healthy(self) -> bool:
        """Проверка: все сервисы healthy."""
        for name, endpoint in self._services.items():
            health = self._check_health(endpoint)
            if not health.get("ok"):
                return False
        return True

    def wait_for_healthy(self, timeout: float = 60.0, interval: float = 3.0) -> bool:
        """Ожидание восстановления всех сервисов."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.check_all_healthy():
                return True
            time.sleep(interval)
        return False

    # ------------------------------------------------------------------
    # Workload generation helpers
    # ------------------------------------------------------------------

    def send_workload(self, scenario_id: str, count: int = 5) -> list[dict[str, Any]]:
        """
        Отправка проверочного workload для сценариев,
        где отказ проявляется только под нагрузкой.

        Returns:
            Список результатов запросов (status_code, latency_ms, error).
        """
        workload_map: dict[str, list[dict[str, Any]]] = {
            "S3": [{"method": "POST", "url": "http://localhost:8083/pay",
                     "json": {"amount": 100}}] * count,
            "S4": [{"method": "GET", "url": "http://localhost:8080/api/users"}] * count,
            "S9": [{"method": "POST", "url": "http://localhost:8082/orders",
                     "json": {"product": "test", "amount": 10}}] * count,
            "S11": [{"method": "POST", "url": "http://localhost:8083/pay",
                      "json": {"amount": 50}}] * count,
            "S12": [{"method": "POST", "url": "http://localhost:8080/api/orders",
                      "json": {"product": "test", "amount": 10}}] * count,
        }

        requests_spec = workload_map.get(scenario_id, [])
        results: list[dict[str, Any]] = []

        for spec in requests_spec:
            start = time.monotonic()
            try:
                if spec["method"] == "GET":
                    resp = requests.get(spec["url"], timeout=10)
                else:
                    resp = requests.post(spec["url"], json=spec.get("json"), timeout=10)
                elapsed_ms = (time.monotonic() - start) * 1000
                results.append({
                    "url": spec["url"],
                    "status_code": resp.status_code,
                    "latency_ms": round(elapsed_ms, 1),
                    "error": None if resp.status_code < 500 else resp.text[:200],
                })
            except requests.RequestException as exc:
                elapsed_ms = (time.monotonic() - start) * 1000
                results.append({
                    "url": spec["url"],
                    "status_code": 0,
                    "latency_ms": round(elapsed_ms, 1),
                    "error": str(exc),
                })

        return results


class DBCollector:
    """
    Прямой сбор метрик из PostgreSQL (для сценариев, где сервис не отвечает).
    """

    def __init__(
        self,
        host: str = "localhost",
        port: int = 5432,
        dbname: str = "appdb",
        user: str = "appuser",
        password: str = "apppass",
    ) -> None:
        self.dsn = f"host={host} port={port} dbname={dbname} user={user} password={password}"

    def is_alive(self) -> bool:
        """Проверка доступности PostgreSQL."""
        try:
            import psycopg2
            conn = psycopg2.connect(self.dsn, connect_timeout=2)
            conn.close()
            return True
        except Exception:
            return False

    def get_active_connections(self) -> int | None:
        """Количество активных соединений."""
        try:
            import psycopg2
            conn = psycopg2.connect(self.dsn, connect_timeout=2)
            cur = conn.cursor()
            cur.execute("SELECT count(*) FROM pg_stat_activity")
            count = int(cur.fetchone()[0])
            cur.close()
            conn.close()
            return count
        except Exception:
            return None

    def get_lock_info(self) -> list[dict[str, Any]]:
        """Информация о блокировках (для S10)."""
        try:
            import psycopg2
            conn = psycopg2.connect(self.dsn, connect_timeout=2)
            cur = conn.cursor()
            cur.execute("""
                SELECT
                    blocked.pid AS blocked_pid,
                    blocking.pid AS blocking_pid,
                    blocked.query AS blocked_query,
                    blocking.query AS blocking_query
                FROM pg_stat_activity blocked
                JOIN pg_locks bl ON bl.pid = blocked.pid
                JOIN pg_locks bk ON bk.locktype = bl.locktype
                    AND bk.database = bl.database
                    AND bk.relation = bl.relation
                    AND bk.page = bl.page
                    AND bk.tuple = bl.tuple
                    AND bk.pid != bl.pid
                JOIN pg_stat_activity blocking ON blocking.pid = bk.pid
                WHERE NOT bl.granted
                LIMIT 10
            """)
            rows = cur.fetchall()
            cur.close()
            conn.close()
            return [
                {
                    "blocked_pid": r[0],
                    "blocking_pid": r[1],
                    "blocked_query": r[2][:100] if r[2] else "",
                    "blocking_query": r[3][:100] if r[3] else "",
                }
                for r in rows
            ]
        except Exception:
            return []

    def get_lock_waiter_count(self) -> int | None:
        """Count currently waiting PostgreSQL lock requests."""
        try:
            import psycopg2
            conn = psycopg2.connect(self.dsn, connect_timeout=2)
            cur = conn.cursor()
            cur.execute("SELECT count(*) FROM pg_locks WHERE NOT granted")
            count = int(cur.fetchone()[0])
            cur.close()
            conn.close()
            return count
        except Exception:
            return None

    def get_table_size_mb(self, table_name: str) -> float | None:
        """Return table+index size in MB for a known application table."""
        if table_name not in {"junk_data", "lock_probe"}:
            return None
        try:
            import psycopg2
            conn = psycopg2.connect(self.dsn, connect_timeout=2)
            cur = conn.cursor()
            cur.execute("SELECT pg_total_relation_size(%s::regclass)", (table_name,))
            bytes_size = int(cur.fetchone()[0])
            cur.close()
            conn.close()
            return bytes_size / (1024 * 1024)
        except Exception:
            return None
