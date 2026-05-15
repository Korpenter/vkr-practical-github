"""
Граф зависимостей микросервисов.

Моделирует топологию распределённой системы для
симуляции каскадных отказов и анализа корневых причин.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum

logger = logging.getLogger(__name__)


class ServiceStatus(Enum):
    """Состояния сервиса."""
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    DEGRADED_SEMANTIC = "degraded_semantic"
    FAILED = "failed"
    RECOVERING = "recovering"


@dataclass
class ServiceNode:
    """Узел графа — отдельный микросервис."""
    name: str
    status: ServiceStatus = ServiceStatus.HEALTHY
    cpu_usage: float = 0.0      # 0..100
    memory_usage: float = 0.0   # 0..100
    error_rate: float = 0.0     # 0..1
    latency_ms: float = 10.0    # среднее время отклика
    dependencies: list[str] = field(default_factory=list)

    def get_telemetry(self) -> dict:
        """Снимок телеметрии сервиса."""
        return {
            "service": self.name,
            "status": self.status.value,
            "cpu_usage": round(self.cpu_usage, 1),
            "memory_usage": round(self.memory_usage, 1),
            "error_rate": round(self.error_rate, 4),
            "latency_ms": round(self.latency_ms, 1),
        }


class ServiceGraph:
    """
    Граф зависимостей микросервисов.

    Позволяет:
    - моделировать топологию сервисов
    - инжектировать отказы
    - распространять каскадные сбои по зависимостям
    - восстанавливать сервисы
    """

    def __init__(self):
        self._services: dict[str, ServiceNode] = {}

    def add_service(self, name: str, dependencies: list[str] | None = None) -> ServiceNode:
        """Добавление сервиса в граф."""
        node = ServiceNode(name=name, dependencies=dependencies or [])
        self._services[name] = node
        return node

    def get_service(self, name: str) -> ServiceNode | None:
        return self._services.get(name)

    def get_all_services(self) -> list[ServiceNode]:
        return list(self._services.values())

    def inject_failure(self, service_name: str, failure_type: str = "crash") -> list[str]:
        """
        Инжекция отказа в сервис с каскадным распространением.

        Возвращает список всех затронутых сервисов.
        """
        service = self._services.get(service_name)
        if not service:
            return []

        affected = [service_name]
        if failure_type == "crash":
            service.status = ServiceStatus.FAILED
            service.error_rate = 1.0
            service.latency_ms = 0.0
        elif failure_type == "cpu_spike":
            service.status = ServiceStatus.DEGRADED
            service.cpu_usage = 95.0
            service.latency_ms *= 5
            service.error_rate = 0.15
        elif failure_type == "memory_leak":
            service.status = ServiceStatus.DEGRADED
            service.memory_usage = 98.0
            service.latency_ms *= 3
            service.error_rate = 0.08
        elif failure_type == "network_partition":
            service.status = ServiceStatus.FAILED
            service.error_rate = 0.9
            service.latency_ms = 30000.0

        # Каскадное распространение по зависимостям
        cascade = self._propagate_failure(service_name)
        affected.extend(cascade)

        logger.info(f"[ServiceGraph] Инжекция отказа '{failure_type}' в {service_name}, "
                     f"затронуто сервисов: {len(affected)}")
        return affected

    def _propagate_failure(self, failed_service: str) -> list[str]:
        """Распространение отказа на зависимые сервисы."""
        affected = []
        for svc in self._services.values():
            if failed_service in svc.dependencies and svc.status == ServiceStatus.HEALTHY:
                svc.status = ServiceStatus.DEGRADED
                svc.error_rate = min(svc.error_rate + 0.3, 1.0)
                svc.latency_ms *= 2.5
                affected.append(svc.name)
                # Рекурсивно распространяем
                affected.extend(self._propagate_failure(svc.name))
        return affected

    def recover_service(self, service_name: str) -> bool:
        """Восстановление сервиса до нормального состояния."""
        service = self._services.get(service_name)
        if not service:
            return False
        service.status = ServiceStatus.HEALTHY
        service.cpu_usage = max(service.cpu_usage * 0.3, 5.0)
        service.memory_usage = max(service.memory_usage * 0.3, 10.0)
        service.error_rate = 0.001
        service.latency_ms = 15.0
        logger.info(f"[ServiceGraph] Сервис {service_name} восстановлен")
        return True

    def get_dependents(self, service_name: str) -> list[str]:
        """Какие сервисы зависят от данного."""
        return [s.name for s in self._services.values()
                if service_name in s.dependencies]

    def get_topology(self) -> dict[str, list[str]]:
        """Топология графа: сервис → список зависимостей."""
        return {name: node.dependencies for name, node in self._services.items()}

    def collect_telemetry(self) -> list[dict]:
        """Сбор телеметрии со всех сервисов."""
        return [svc.get_telemetry() for svc in self._services.values()]


def create_sample_microservice_graph() -> ServiceGraph:
    """
    Создание типового графа микросервисов для e-commerce приложения.

    Топология:
        api-gateway → [user-service, order-service, product-service]
        order-service → [payment-service, inventory-service, notification-service]
        payment-service → [database-primary]
        inventory-service → [database-primary, cache-redis]
        user-service → [database-primary, cache-redis]
        product-service → [database-primary, cache-redis, search-elastic]
    """
    graph = ServiceGraph()

    # Уровень инфраструктуры
    graph.add_service("database-primary")
    graph.add_service("cache-redis")
    graph.add_service("search-elastic")

    # Уровень бизнес-логики
    graph.add_service("payment-service", ["database-primary"])
    graph.add_service("notification-service")
    graph.add_service("inventory-service", ["database-primary", "cache-redis"])
    graph.add_service("user-service", ["database-primary", "cache-redis"])
    graph.add_service("product-service", ["database-primary", "cache-redis", "search-elastic"])
    graph.add_service("order-service", ["payment-service", "inventory-service", "notification-service"])

    # Уровень API
    graph.add_service("api-gateway", ["user-service", "order-service", "product-service"])

    return graph
