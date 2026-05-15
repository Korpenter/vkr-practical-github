"""
HTTP-коллектор телеметрии для реального Docker-стенда.

Собирает данные из:
- GET /health — статус сервиса (UP/DOWN)
- GET /health/db — состояние подключения к БД
- GET /metrics — Prometheus text format метрики
- Prometheus API — агрегированные метрики через PromQL

Формирует унифицированный observation frame для агентов.
"""

from __future__ import annotations

import logging
import re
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


class HTTPCollector:
    """
    Коллектор телеметрии через HTTP-эндпоинты реальных сервисов.

    Формирует observation frame, совместимый с интерфейсом MonitorAgent:
    список словарей с метриками каждого сервиса.
    """

    def __init__(self) -> None:
        self._services = get_http_services()

    def collect_all(self) -> list[dict[str, Any]]:
        """
        Сбор полной телеметрии по всем HTTP-сервисам.

        Returns:
            Список observation frames (один на сервис), совместимый
            с MonitorAgent.analyze_telemetry().
        """
        telemetry: list[dict[str, Any]] = []
        for name, endpoint in self._services.items():
            frame = self._collect_service(name, endpoint)
            telemetry.append(frame)
        return telemetry

    def _collect_service(self, name: str, endpoint: ServiceEndpoint) -> dict[str, Any]:
        """Сбор телеметрии одного сервиса."""
        frame: dict[str, Any] = {
            "service": name,
            "status": "unknown",
            "cpu_usage": 0.0,
            "memory_usage": 0.0,
            "error_rate": 0.0,
            "latency_ms": 0.0,
            "health_ok": False,
            "db_ok": None,
            "active_faults": [],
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
            if not db_health.get("db_up", True):
                frame["status"] = "degraded"

        # 3. Inject status
        inject_status = self._check_inject_status(endpoint)
        frame["active_faults"] = inject_status.get("active_faults", [])

        # 4. Prometheus metrics
        prom_metrics = self._collect_prometheus_metrics(name)
        frame.update(prom_metrics)

        # Обновляем статус на основе метрик
        if frame.get("error_rate", 0) > 0.1:
            frame["status"] = "degraded"
        if frame.get("latency_ms", 0) > 2000:
            frame["status"] = "degraded"
        if frame.get("cpu_usage", 0) > 85:
            frame["status"] = "degraded"
        if frame.get("memory_usage", 0) > 90:
            frame["status"] = "degraded"

        return frame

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
        """GET /inject/status — активные инжекции."""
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
            f'rate({prefix}_requests_total{{status=~"5.."}}[1m]) / '
            f'rate({prefix}_requests_total[1m])'
        )
        if error_rate is not None:
            metrics["error_rate"] = error_rate

        # Запрос latency p99
        latency = self._prom_query(
            f'histogram_quantile(0.99, rate({prefix}_request_duration_seconds_bucket[1m])) * 1000'
        )
        if latency is not None:
            metrics["latency_ms"] = latency

        # Upstream duration (только для gateway)
        if service_name == "api-gateway":
            for target in ["user-service", "order-service"]:
                upstream_latency = self._prom_query(
                    f'histogram_quantile(0.99, rate(gateway_upstream_duration_seconds_bucket{{target="{target}"}}[1m])) * 1000'
                )
                if upstream_latency is not None:
                    metrics.setdefault("upstream_durations", {})[target] = upstream_latency

        # CPU и memory через специфичные метрики (если экспортируются)
        # В текущем стенде сервисы не экспортируют CPU/memory — используем inject gauge
        if service_name == "api-gateway":
            cpu_spike = self._prom_query('gateway_cpu_spike_active')
            if cpu_spike is not None and cpu_spike > 0:
                metrics["cpu_usage"] = 95.0  # CPU spike active

        if service_name == "payment-service":
            mem_leak = self._prom_query('payment_memory_leak_mb')
            if mem_leak is not None and mem_leak > 0:
                metrics["memory_usage"] = min(50.0 + mem_leak * 2, 99.0)

            db_slow = self._prom_query('payment_db_slow_delay_seconds')
            if db_slow is not None and db_slow > 0:
                metrics["db_slow_delay"] = db_slow

            err_inject = self._prom_query('payment_error_rate_injection')
            if err_inject is not None and err_inject > 0:
                metrics["error_rate"] = max(metrics.get("error_rate", 0), err_inject)

        if service_name == "user-service":
            slow_active = self._prom_query('user_slow_injection_active')
            if slow_active is not None and slow_active > 0:
                slow_delay = self._prom_query('user_slow_injection_delay_seconds')
                if slow_delay is not None:
                    metrics["latency_ms"] = max(metrics.get("latency_ms", 0), slow_delay * 1000)

        if service_name == "order-service":
            leaked = self._prom_query('order_leaked_connections')
            if leaked is not None:
                metrics["leaked_connections"] = leaked

            disk_fill = self._prom_query('order_disk_fill_mb')
            if disk_fill is not None:
                metrics["disk_fill_mb"] = disk_fill

        return metrics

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
