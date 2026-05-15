"""
Агент валидации.

Проверяет результаты ремедиации: анализирует
текущее состояние сервисов после действий агента реагирования.
"""

from __future__ import annotations

import logging

from agents.base import Agent, AgentRole
from environment.message_bus import Message, MessageBus, MessageType
from environment.service_graph import ServiceGraph, ServiceStatus

logger = logging.getLogger(__name__)


class ValidationAgent(Agent):
    """
    Агент валидации — проверка корректности ремедиации.

    Критерии успеха:
    - Корневой сервис восстановлен (HEALTHY)
    - Все затронутые сервисы восстановлены
    - Ключевые метрики в пределах нормы
    """

    def __init__(self, bus: MessageBus, service_graph: ServiceGraph):
        super().__init__("validation-agent-01", AgentRole.VALIDATION, bus)
        self.service_graph = service_graph

    def process(self, message: Message) -> None:
        """Валидация результатов ремедиации."""
        if message.msg_type not in (MessageType.REMEDIATION_APPLIED, MessageType.REMEDIATION_FAILED):
            return

        incident_id = message.incident_id
        payload = message.payload
        root_service = payload.get("root_service", "")

        if message.msg_type == MessageType.REMEDIATION_FAILED:
            logger.error(f"[{self.agent_id}] Ремедиация провалена для {incident_id}")
            self._send_result(incident_id, False, payload, "Ремедиация завершилась ошибкой")
            return

        logger.info(f"[{self.agent_id}] Начинаю валидацию ремедиации для {incident_id}")
        checks = self._run_checks(root_service, payload)

        all_passed = all(c["passed"] for c in checks)
        status_text = "PASSED" if all_passed else "FAILED"
        logger.info(f"[{self.agent_id}] Валидация {incident_id}: {status_text}")

        self._send_result(incident_id, all_passed, payload, checks=checks)

    def _run_checks(self, root_service: str, payload: dict) -> list[dict]:
        """Выполнение набора проверок."""
        checks = []

        # Проверка 1: статус корневого сервиса
        svc = self.service_graph.get_service(root_service)
        if svc:
            is_healthy = svc.status in (ServiceStatus.HEALTHY, ServiceStatus.RECOVERING)
            checks.append({
                "check": f"Статус {root_service}",
                "expected": "HEALTHY/RECOVERING",
                "actual": svc.status.value,
                "passed": is_healthy,
            })

            # Проверка 2: error_rate
            checks.append({
                "check": f"Error rate {root_service}",
                "expected": "< 0.05",
                "actual": f"{svc.error_rate:.4f}",
                "passed": svc.error_rate < 0.05,
            })

            # Проверка 3: CPU
            checks.append({
                "check": f"CPU usage {root_service}",
                "expected": "< 85%",
                "actual": f"{svc.cpu_usage:.1f}%",
                "passed": svc.cpu_usage < 85.0,
            })
        else:
            checks.append({
                "check": f"Существование {root_service}",
                "expected": "exists",
                "actual": "not found",
                "passed": False,
            })

        # Проверка 4: состояние зависимых сервисов
        diagnosis = payload.get("diagnosis", {})
        impacted = diagnosis.get("impacted_services", [])
        failed_deps = []
        for dep_name in impacted:
            dep = self.service_graph.get_service(dep_name)
            if dep and dep.status == ServiceStatus.FAILED:
                failed_deps.append(dep_name)

        checks.append({
            "check": "Зависимые сервисы восстановлены",
            "expected": "Нет FAILED-сервисов",
            "actual": f"FAILED: {failed_deps}" if failed_deps else "Все восстановлены",
            "passed": len(failed_deps) == 0,
        })

        return checks

    def _send_result(
        self,
        incident_id: str,
        passed: bool,
        payload: dict,
        error: str = "",
        checks: list | None = None,
    ) -> None:
        """Отправка результата валидации."""
        msg_type = MessageType.VALIDATION_PASSED if passed else MessageType.VALIDATION_FAILED
        target = AgentRole.REPORTING if passed else AgentRole.RESPONSE

        result_msg = Message(
            msg_type=msg_type,
            sender_id=self.agent_id,
            target_role=target,
            incident_id=incident_id,
            payload={
                "validation_passed": passed,
                "checks": checks or [],
                "error": error,
                "remediation_data": payload,
            },
        )
        self.send(result_msg)
