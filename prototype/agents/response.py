"""
Агент реагирования.

Выполняет ремедиационные действия на основе диагноза:
перезапуск сервисов, масштабирование, изоляция,
перенаправление трафика.
"""

from __future__ import annotations

import logging
from typing import Any

from agents.base import Agent, AgentRole
from environment.message_bus import Message, MessageBus, MessageType
from environment.service_graph import ServiceGraph

logger = logging.getLogger(__name__)


class ResponseAgent(Agent):
    """
    Агент реагирования — выполняет ремедиационные действия.

    Поддерживает стратегии:
    - RESTART: перезапуск сервиса
    - SCALE: горизонтальное масштабирование
    - ISOLATE: изоляция и переключение трафика
    - ROLLBACK: откат к предыдущей версии
    """

    def __init__(self, bus: MessageBus, service_graph: ServiceGraph):
        super().__init__("response-agent-01", AgentRole.RESPONSE, bus)
        self.service_graph = service_graph

    def process(self, message: Message) -> None:
        """Обработка диагноза и выполнение ремедиации."""
        if message.msg_type == MessageType.ROOT_CAUSE_FOUND:
            self._handle_root_cause(message)
        elif message.msg_type == MessageType.VALIDATION_FAILED:
            self._handle_validation_failure(message)

    def _handle_root_cause(self, message: Message) -> None:
        """Реагирование на найденную корневую причину."""
        payload = message.payload
        incident_id = message.incident_id
        recommendation = payload.get("recommendation", "")
        root_cause = payload.get("root_cause", {})
        root_service = root_cause.get("root_service", "unknown")
        impacted = payload.get("impacted_services", [])

        logger.info(
            f"[{self.agent_id}] Выполняю ремедиацию для {incident_id}: "
            f"{recommendation}"
        )

        # Определяем стратегию по рекомендации
        action = recommendation.split(":")[0].strip() if ":" in recommendation else "INVESTIGATE"
        success = False
        actions_taken = []

        if action == "RESTART":
            success, actions_taken = self._execute_restart(root_service, impacted)
        elif action == "SCALE":
            success, actions_taken = self._execute_scale(root_service)
        elif action == "ISOLATE":
            success, actions_taken = self._execute_isolate(root_service, impacted)
        else:
            actions_taken = [f"Эскалация: {recommendation}"]
            success = True  # Эскалация как действие тоже «успех»

        # Отправляем результат на валидацию
        result_msg = Message(
            msg_type=MessageType.REMEDIATION_APPLIED if success else MessageType.REMEDIATION_FAILED,
            sender_id=self.agent_id,
            target_role=AgentRole.VALIDATION,
            incident_id=incident_id,
            payload={
                "root_service": root_service,
                "action": action,
                "actions_taken": actions_taken,
                "success": success,
                "diagnosis": payload,
            },
        )
        self.send(result_msg)

    def _execute_restart(self, service: str, impacted: list[str]) -> tuple[bool, list[str]]:
        """Симуляция перезапуска сервиса.

        Only the root service is recovered immediately.  Dependent services
        stabilize naturally over subsequent simulation ticks once their
        upstream dependencies become healthy.
        """
        actions = []
        ok = self.service_graph.recover_service(service)
        actions.append(f"Перезапуск {service}: {'успешно' if ok else 'ошибка'}")
        if impacted:
            actions.append(
                f"Затронуто {len(impacted)} сервисов; "
                "восстановление зависимых произойдёт по мере стабилизации"
            )
        return ok, actions

    def _execute_scale(self, service: str) -> tuple[bool, list[str]]:
        """Симуляция горизонтального масштабирования."""
        actions = []
        svc = self.service_graph.get_service(service)
        if svc:
            svc.cpu_usage = max(svc.cpu_usage * 0.4, 10.0)
            svc.latency_ms = max(svc.latency_ms * 0.3, 15.0)
            svc.error_rate = max(svc.error_rate * 0.1, 0.001)
            from environment.service_graph import ServiceStatus
            svc.status = ServiceStatus.HEALTHY
            actions.append(f"Масштабирование {service}: +2 реплики")
            actions.append(f"CPU снижен до {svc.cpu_usage:.1f}%")
            return True, actions
        return False, [f"Сервис {service} не найден"]

    def _execute_isolate(self, service: str, impacted: list[str]) -> tuple[bool, list[str]]:
        """Симуляция изоляции сервиса.

        Isolates the faulty service by marking it as RECOVERING and
        zeroing its error rate.  Dependent services stabilize naturally
        over subsequent simulation ticks.
        """
        actions = []
        svc = self.service_graph.get_service(service)
        if svc:
            from environment.service_graph import ServiceStatus
            svc.status = ServiceStatus.RECOVERING
            svc.error_rate = 0.0
            actions.append(f"Изоляция {service}: трафик перенаправлен")
            if impacted:
                actions.append(
                    f"Затронуто {len(impacted)} сервисов; "
                    "восстановление зависимых произойдёт по мере стабилизации"
                )
            return True, actions
        return False, [f"Сервис {service} не найден"]

    def _handle_validation_failure(self, message: Message) -> None:
        """Повторная ремедиация при провале валидации."""
        incident_id = message.incident_id
        logger.warning(f"[{self.agent_id}] Валидация провалена для {incident_id}, эскалация")

        escalation_msg = Message(
            msg_type=MessageType.ESCALATION,
            sender_id=self.agent_id,
            target_role=AgentRole.REPORTING,
            incident_id=incident_id,
            payload={
                "reason": "Автоматическая ремедиация не дала результата",
                "original_data": message.payload,
            },
        )
        self.send(escalation_msg)
