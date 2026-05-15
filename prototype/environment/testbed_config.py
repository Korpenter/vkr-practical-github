"""
Конфигурация реального тестового стенда (Docker Compose).

Определяет:
- Статический граф зависимостей микросервисов
- Конфигурацию HTTP-эндпоинтов для каждого сервиса
- Маршрутизацию ремедиаций для реального стенда
- Каталог сценариев S1–S12 с ground truth
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ServiceEndpoint:
    """Конфигурация HTTP-эндпоинтов сервиса."""
    name: str
    host: str
    port: int
    container_name: str
    health_path: str = "/health"
    health_db_path: str | None = None
    metrics_path: str = "/metrics"
    inject_reset_path: str = "/inject/reset"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def health_url(self) -> str:
        return f"{self.base_url}{self.health_path}"

    @property
    def health_db_url(self) -> str | None:
        if self.health_db_path:
            return f"{self.base_url}{self.health_db_path}"
        return None

    @property
    def metrics_url(self) -> str:
        return f"{self.base_url}{self.metrics_path}"

    @property
    def inject_reset_url(self) -> str:
        return f"{self.base_url}{self.inject_reset_path}"


@dataclass
class RemediationAction:
    """Описание ремедиационного действия."""
    action_type: str  # "http_reset", "docker_restart", "docker_start", "sql", "tools_required"
    target_service: str
    url: str | None = None
    command: str | None = None
    description: str = ""
    requires_tools: bool = False


@dataclass
class ScenarioConfig:
    """Конфигурация тестового сценария."""
    scenario_id: str
    name: str
    category: str
    injection: dict[str, Any]  # {"service": ..., "endpoint": ..., "params": ...}
    ground_truth: list[str]  # Accepted root cause labels
    recovery_criterion: str  # Описание критерия восстановления
    timeout_seconds: int = 300
    requires_load_generator: bool = False
    requires_tools: bool = False


# ============================================================
# Конфигурация стенда
# ============================================================

SERVICES: dict[str, ServiceEndpoint] = {
    "api-gateway": ServiceEndpoint(
        name="api-gateway",
        host="localhost",
        port=8080,
        container_name="api-gateway",
    ),
    "user-service": ServiceEndpoint(
        name="user-service",
        host="localhost",
        port=8081,
        container_name="user-service",
    ),
    "order-service": ServiceEndpoint(
        name="order-service",
        host="localhost",
        port=8082,
        container_name="order-service",
        health_db_path="/health/db",
    ),
    "payment-service": ServiceEndpoint(
        name="payment-service",
        host="localhost",
        port=8083,
        container_name="payment-service",
        health_db_path="/health/db",
    ),
    "db-primary": ServiceEndpoint(
        name="db-primary",
        host="localhost",
        port=5432,
        container_name="db-primary",
        health_path="/health",  # не используется напрямую для PostgreSQL
        metrics_path="/metrics",
    ),
}

# Статический граф зависимостей (сервис → список зависимостей)
DEPENDENCY_GRAPH: dict[str, list[str]] = {
    "api-gateway": ["user-service", "order-service"],
    "user-service": [],
    "order-service": ["payment-service", "db-primary"],
    "payment-service": ["db-primary"],
    "db-primary": [],
}

PROMETHEUS_URL = "http://localhost:9090"

# ============================================================
# Таблица маршрутизации ремедиаций
# ============================================================

REMEDIATION_MAP: dict[str, RemediationAction] = {
    "db_crash": RemediationAction(
        action_type="docker_start",
        target_service="db-primary",
        command="docker start db-primary",
        description="Запуск остановленного контейнера БД",
    ),
    "db_slow": RemediationAction(
        action_type="http_reset",
        target_service="payment-service",
        url="http://localhost:8083/inject/reset",
        description="Сброс инжекции db_slow на payment-service",
    ),
    "error_rate": RemediationAction(
        action_type="http_reset",
        target_service="payment-service",
        url="http://localhost:8083/inject/reset",
        description="Сброс инжекции error_rate на payment-service",
    ),
    "slow_upstream": RemediationAction(
        action_type="http_reset",
        target_service="user-service",
        url="http://localhost:8081/inject/reset",
        description="Сброс инжекции slow на user-service",
    ),
    "memory_leak": RemediationAction(
        action_type="http_reset",
        target_service="payment-service",
        url="http://localhost:8083/inject/reset",
        description="Сброс инжекции memory_leak на payment-service",
    ),
    "cpu_spike": RemediationAction(
        action_type="http_reset",
        target_service="api-gateway",
        url="http://localhost:8080/inject/reset",
        description="Сброс инжекции cpu_spike на api-gateway",
    ),
    "disk_full": RemediationAction(
        action_type="http_reset",
        target_service="order-service",
        url="http://localhost:8082/inject/reset",
        description="Сброс инжекции disk_fill (TRUNCATE junk_data) на order-service",
    ),
    "connection_leak": RemediationAction(
        action_type="http_reset",
        target_service="order-service",
        url="http://localhost:8082/inject/reset",
        description="Сброс инжекции connection_leak на order-service",
    ),
    "db_lock": RemediationAction(
        action_type="tools_required",
        target_service="db-primary",
        command="SELECT pg_terminate_backend(blocking_pid) FROM pg_locks ...",
        description="Устранение lock contention через pg_terminate_backend",
        requires_tools=True,
    ),
    "auth_config_error": RemediationAction(
        action_type="tools_required",
        target_service="payment-service",
        command="docker logs payment-service → найти auth error → fix config",
        description="Исправление ошибки конфигурации аутентификации",
        requires_tools=True,
    ),
    "misconfiguration": RemediationAction(
        action_type="tools_required",
        target_service="api-gateway",
        command="docker exec api-gateway env | grep UPSTREAM → fix env → restart",
        description="Исправление неверного UPSTREAM_URL",
        requires_tools=True,
    ),
}

# ============================================================
# Каталог сценариев S1–S12
# ============================================================

SCENARIO_CATALOG: dict[str, ScenarioConfig] = {
    "S1": ScenarioConfig(
        scenario_id="S1",
        name="Каскадный отказ БД",
        category="A",
        injection={
            "type": "docker_stop",
            "target": "db-primary",
            "command": "docker stop db-primary",
        },
        ground_truth=["db_primary.crash", "db-primary.crash", "db_crash"],
        recovery_criterion="Все /health = 200, /health/db.db_up = true",
    ),
    "S2": ScenarioConfig(
        scenario_id="S2",
        name="Медленная БД",
        category="A",
        injection={
            "type": "http_inject",
            "target": "payment-service",
            "endpoint": "http://localhost:8083/inject/db_slow",
            "params": {"delay": 3},
        },
        ground_truth=["payment.db_slow", "payment-service.db_slow", "db_slow"],
        recovery_criterion="latency вернулась в норму, /health = 200",
    ),
    "S3": ScenarioConfig(
        scenario_id="S3",
        name="Intermittent 500",
        category="A",
        injection={
            "type": "http_inject",
            "target": "payment-service",
            "endpoint": "http://localhost:8083/inject/error_rate",
            "params": {"rate": 0.5},
        },
        ground_truth=["payment.error_injection", "payment-service.error_rate", "error_rate"],
        recovery_criterion="error_rate = 0, /health = 200",
    ),
    "S4": ScenarioConfig(
        scenario_id="S4",
        name="Ложный след",
        category="B",
        injection={
            "type": "http_inject",
            "target": "user-service",
            "endpoint": "http://localhost:8081/inject/slow",
            "params": {"delay": 5},
        },
        ground_truth=["user.slow_response", "user-service.slow", "slow_upstream"],
        recovery_criterion="gateway upstream_duration в норме, /health = 200",
        requires_load_generator=True,
    ),
    "S5": ScenarioConfig(
        scenario_id="S5",
        name="Утечка памяти",
        category="D",
        injection={
            "type": "http_inject",
            "target": "payment-service",
            "endpoint": "http://localhost:8083/inject/memory_leak",
        },
        ground_truth=["payment.memory_leak", "payment-service.memory_leak", "memory_leak"],
        recovery_criterion="memory_usage в норме, /health = 200",
    ),
    "S6": ScenarioConfig(
        scenario_id="S6",
        name="Составной отказ",
        category="C",
        injection={
            "type": "multi_inject",
            "injections": [
                {
                    "target": "payment-service",
                    "endpoint": "http://localhost:8083/inject/memory_leak",
                },
                {
                    "target": "payment-service",
                    "endpoint": "http://localhost:8083/inject/db_slow",
                    "params": {"delay": 3},
                },
            ],
        },
        ground_truth=[
            "payment.memory_leak",
            "payment.db_slow",
            "payment-service.memory_leak",
            "payment-service.db_slow",
        ],
        recovery_criterion="memory в норме, latency в норме, /health = 200",
    ),
    "S7": ScenarioConfig(
        scenario_id="S7",
        name="CPU spike",
        category="Ctrl",
        injection={
            "type": "http_inject",
            "target": "api-gateway",
            "endpoint": "http://localhost:8080/inject/cpu_spike",
        },
        ground_truth=["gateway.cpu_spike", "api-gateway.cpu_spike", "cpu_spike"],
        recovery_criterion="cpu_spike_active = 0, /health = 200",
    ),
    "S8": ScenarioConfig(
        scenario_id="S8",
        name="Заполнение диска БД",
        category="E",
        injection={
            "type": "http_inject",
            "target": "order-service",
            "endpoint": "http://localhost:8082/inject/disk_fill",
            "params": {"size_mb": 400},
        },
        ground_truth=["db.disk_full", "order-service.disk_fill", "disk_full"],
        recovery_criterion="disk_fill очищен, /health/db = ok",
    ),
    "S9": ScenarioConfig(
        scenario_id="S9",
        name="Исчерпание пула соединений",
        category="E",
        injection={
            "type": "http_inject",
            "target": "order-service",
            "endpoint": "http://localhost:8082/inject/connection_leak",
        },
        ground_truth=["order.connection_leak", "order-service.connection_leak", "connection_leak"],
        recovery_criterion="leaked_connections = 0, /health/db.active_connections в норме",
    ),
    "S10": ScenarioConfig(
        scenario_id="S10",
        name="Lock contention в БД",
        category="F",
        injection={
            "type": "http_inject",
            "target": "order-service",
            "endpoint": "http://localhost:8082/inject/db_lock",
        },
        ground_truth=["db.lock_contention", "order-service.db_lock", "db_lock"],
        recovery_criterion="pg_locks разрешены, /health = 200",
        requires_tools=True,
    ),
    "S11": ScenarioConfig(
        scenario_id="S11",
        name="Ошибка видна только в логах",
        category="F",
        injection={
            "type": "http_inject",
            "target": "payment-service",
            "endpoint": "http://localhost:8083/inject/auth_failure",
        },
        ground_truth=["payment.auth_config_error", "payment-service.auth_failure", "auth_config_error"],
        recovery_criterion="auth ошибки устранены, /health = 200",
        requires_tools=True,
    ),
    "S12": ScenarioConfig(
        scenario_id="S12",
        name="Ошибка конфигурации",
        category="F",
        injection={
            "type": "http_inject",
            "target": "api-gateway",
            "endpoint": "http://localhost:8080/inject/wrong_upstream",
        },
        ground_truth=["gateway.misconfiguration", "api-gateway.wrong_upstream", "misconfiguration"],
        recovery_criterion="Корректный UPSTREAM_URL, /health = 200",
        requires_tools=True,
    ),
}


def get_dependents(service_name: str) -> list[str]:
    """Получить список сервисов, которые зависят от данного."""
    return [
        svc for svc, deps in DEPENDENCY_GRAPH.items()
        if service_name in deps
    ]


def get_all_service_names() -> list[str]:
    """Получить имена всех сервисов стенда (кроме db-primary для HTTP)."""
    return ["api-gateway", "user-service", "order-service", "payment-service"]


def get_http_services() -> dict[str, ServiceEndpoint]:
    """Получить только HTTP-сервисы (исключая db-primary)."""
    return {
        name: svc for name, svc in SERVICES.items()
        if name != "db-primary"
    }
