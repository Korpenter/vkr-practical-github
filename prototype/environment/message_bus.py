"""
Событийная шина для коммуникации между агентами.

Реализует паттерн publish-subscribe с маршрутизацией
сообщений по ролям агентов.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agents.base import Agent, AgentRole

logger = logging.getLogger(__name__)


class MessageType(Enum):
    """Типы сообщений в системе."""
    # Мониторинг → Диагностика
    ANOMALY_DETECTED = "anomaly_detected"
    TELEMETRY_DATA = "telemetry_data"

    # Диагностика → Реагирование
    ROOT_CAUSE_FOUND = "root_cause_found"
    DIAGNOSIS_FAILED = "diagnosis_failed"

    # Реагирование → Валидация
    REMEDIATION_APPLIED = "remediation_applied"
    REMEDIATION_FAILED = "remediation_failed"

    # Валидация → Отчётность / Реагирование
    VALIDATION_PASSED = "validation_passed"
    VALIDATION_FAILED = "validation_failed"

    # Отчётность
    INCIDENT_REPORT = "incident_report"

    # Управление
    INCIDENT_OPENED = "incident_opened"
    INCIDENT_CLOSED = "incident_closed"
    ESCALATION = "escalation"


@dataclass
class Message:
    """Сообщение, передаваемое через шину."""
    msg_type: MessageType
    sender_id: str
    target_role: AgentRole | None  # None = broadcast
    payload: dict[str, Any] = field(default_factory=dict)
    incident_id: str = ""
    correlation_id: str = ""

    def __repr__(self) -> str:
        target = self.target_role.value if self.target_role else "ALL"
        return (f"Message({self.msg_type.value}, "
                f"from={self.sender_id}, to={target}, "
                f"incident={self.incident_id})")


class MessageBus:
    """
    Центральная шина сообщений.

    Маршрутизирует сообщения от отправителей к получателям
    на основе роли агента-получателя. Ведёт полный журнал
    всех сообщений для аудита и отладки.
    """

    def __init__(self, warn_on_missing_target: bool = True):
        self._subscribers: dict[str, Agent] = {}  # role.value -> Agent
        self._message_log: list[Message] = []
        self._warn_on_missing_target = warn_on_missing_target

    def register(self, agent: Agent) -> None:
        """Регистрация агента в шине по его роли."""
        role_key = agent.role.value
        self._subscribers[role_key] = agent
        logger.debug(f"[MessageBus] Зарегистрирован: {agent.agent_id} ({role_key})")

    def publish(self, message: Message) -> None:
        """
        Публикация сообщения.
        Если target_role задан — доставка конкретному агенту.
        Иначе — broadcast всем зарегистрированным агентам.
        """
        self._message_log.append(message)
        logger.info(f"[MessageBus] {message}")

        if message.target_role is not None:
            target_key = message.target_role.value
            agent = self._subscribers.get(target_key)
            if agent:
                agent.receive(message)
            elif self._warn_on_missing_target:
                logger.warning(f"[MessageBus] Агент с ролью {target_key} не найден")
        else:
            for agent in self._subscribers.values():
                if agent.agent_id != message.sender_id:
                    agent.receive(message)

    def get_message_log(self) -> list[Message]:
        """Полный журнал сообщений."""
        return list(self._message_log)

    def get_messages_for_incident(self, incident_id: str) -> list[Message]:
        """Извлечение сообщений, связанных с конкретным инцидентом."""
        return [m for m in self._message_log if m.incident_id == incident_id]
