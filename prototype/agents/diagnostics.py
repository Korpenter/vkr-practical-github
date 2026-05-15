"""
Агент диагностики корневых причин (Root Cause Analysis).

Анализирует граф зависимостей сервисов, выполняет обход
графа влияния и ранжирует подозрительные компоненты для
локализации первопричины инцидента.
"""

from __future__ import annotations

import logging
from typing import Any

from agents.base import Agent, AgentRole
from environment.message_bus import Message, MessageBus, MessageType
from environment.service_graph import ServiceGraph, ServiceStatus

logger = logging.getLogger(__name__)


class DiagnosticsAgent(Agent):
    """
    Агент диагностики — поиск корневой причины инцидента.

    Алгоритм:
    1. Получает информацию об аномалии от MonitorAgent
    2. Анализирует граф зависимостей для нахождения «источника» каскада
    3. Строит ранжированный список подозрительных сервисов
    4. Формирует гипотезу о корневой причине
    5. Передаёт результат ResponseAgent
    """

    def __init__(self, bus: MessageBus, service_graph: ServiceGraph):
        super().__init__("diagnostics-agent-01", AgentRole.DIAGNOSTICS, bus)
        self.service_graph = service_graph

    def process(self, message: Message) -> None:
        """Обработка сообщения об аномалии."""
        if message.msg_type != MessageType.ANOMALY_DETECTED:
            return

        service_name = message.payload.get("service", "")
        anomalies = message.payload.get("anomalies", [])
        severity = message.payload.get("severity", "low")
        incident_id = message.incident_id

        logger.info(
            f"[{self.agent_id}] Начинаю диагностику инцидента {incident_id} "
            f"(сервис: {service_name}, критичность: {severity})"
        )

        # Шаг 1: Собрать полную картину состояния системы
        system_state = self._collect_system_state()

        # Шаг 2: Анализ графа зависимостей
        root_cause = self._analyze_dependency_graph(service_name, system_state)

        # Шаг 3: Сформировать диагноз
        diagnosis = self._build_diagnosis(
            incident_id, service_name, anomalies, root_cause, system_state
        )

        # Шаг 4: Отправить результат агенту реагирования
        result_msg = Message(
            msg_type=MessageType.ROOT_CAUSE_FOUND,
            sender_id=self.agent_id,
            target_role=AgentRole.RESPONSE,
            incident_id=incident_id,
            payload=diagnosis,
        )
        self.send(result_msg)

    def _collect_system_state(self) -> dict[str, dict]:
        """Сбор текущего состояния всех сервисов."""
        state = {}
        for svc in self.service_graph.get_all_services():
            state[svc.name] = svc.get_telemetry()
        return state

    def _analyze_dependency_graph(
        self, anomalous_service: str, system_state: dict[str, dict]
    ) -> dict[str, Any]:
        """
        Анализ графа зависимостей для нахождения корневой причины.

        Алгоритм «обратного обхода» (backward walk):
        - от сервиса с аномалией идём по его зависимостям вниз
        - ищем самый «глубокий» сервис в состоянии FAILED или DEGRADED
        - он и является наиболее вероятной корневой причиной
        """
        service = self.service_graph.get_service(anomalous_service)
        if not service:
            return {"root_service": anomalous_service, "confidence": 0.5, "path": []}

        visited = set()
        candidates: list[dict[str, Any]] = []

        self._walk_dependencies(anomalous_service, visited, candidates, system_state, depth=0)

        if not candidates:
            return {
                "root_service": anomalous_service,
                "confidence": 0.7,
                "path": [anomalous_service],
                "reason": "Аномалия локализована в сервисе, зависимости в норме",
            }

        # Сортируем по глубине (чем глубже — тем вероятнее корневая причина)
        # и по severity (failed > degraded)
        status_score = {"failed": 2, "degraded": 1, "healthy": 0}
        candidates.sort(
            key=lambda c: (status_score.get(c["status"], 0), c["depth"]),
            reverse=True,
        )

        root = candidates[0]
        return {
            "root_service": root["service"],
            "confidence": min(0.6 + root["depth"] * 0.1, 0.95),
            "path": root["path"],
            "reason": (
                f"Каскадный сбой: первопричина в {root['service']} "
                f"(статус: {root['status']}, глубина: {root['depth']})"
            ),
            "all_candidates": candidates[:5],
        }

    def _walk_dependencies(
        self,
        service_name: str,
        visited: set,
        candidates: list,
        system_state: dict,
        depth: int,
        path: list | None = None,
    ) -> None:
        """Рекурсивный обход зависимостей вглубь."""
        if service_name in visited:
            return
        visited.add(service_name)

        current_path = (path or []) + [service_name]
        service = self.service_graph.get_service(service_name)
        if not service:
            return

        svc_state = system_state.get(service_name, {})
        status = svc_state.get("status", "healthy")

        if status in ("failed", "degraded", "degraded_semantic"):
            candidates.append({
                "service": service_name,
                "status": status,
                "depth": depth,
                "path": current_path,
                "telemetry": svc_state,
            })

        # Рекурсивно обходим зависимости
        for dep in service.dependencies:
            self._walk_dependencies(dep, visited, candidates, system_state, depth + 1, current_path)

    def _build_diagnosis(
        self,
        incident_id: str,
        reported_service: str,
        anomalies: list[dict],
        root_cause: dict,
        system_state: dict,
    ) -> dict[str, Any]:
        """Формирование полного диагноза инцидента."""
        # Подсчёт затронутых сервисов
        impacted = [
            name for name, state in system_state.items()
            if state.get("status") in ("failed", "degraded", "degraded_semantic")
        ]

        return {
            "incident_id": incident_id,
            "reported_service": reported_service,
            "root_cause": root_cause,
            "anomalies": anomalies,
            "impacted_services": impacted,
            "impacted_count": len(impacted),
            "recommendation": self._generate_recommendation(root_cause, anomalies),
        }

    @staticmethod
    def _generate_recommendation(root_cause: dict, anomalies: list[dict]) -> str:
        """Рекомендация по ремедиации на основе типа аномалии."""
        root_service = root_cause.get("root_service", "unknown")
        metrics = [a["metric"] for a in anomalies]

        if "error_rate" in metrics and any(a["value"] > 0.5 for a in anomalies if a["metric"] == "error_rate"):
            return f"RESTART: перезапустить сервис {root_service} (критическая ошибка)"
        if "cpu_usage" in metrics:
            return f"SCALE: горизонтальное масштабирование {root_service} (превышение CPU)"
        if "memory_usage" in metrics:
            return f"RESTART: перезапустить {root_service} (утечка памяти)"
        if "latency_ms" in metrics:
            return f"ISOLATE: изолировать {root_service} и перенаправить трафик"
        return f"INVESTIGATE: требуется ручное расследование {root_service}"
