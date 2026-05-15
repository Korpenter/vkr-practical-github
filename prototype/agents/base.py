"""
Базовый класс агента для многоагентной системы обработки инцидентов.

Определяет общий интерфейс взаимодействия агентов: получение сообщений,
обработка и отправка результатов через событийную шину.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from environment.message_bus import Message, MessageBus

logger = logging.getLogger(__name__)


class AgentRole(Enum):
    """Роли агентов в системе."""
    MONITOR = "monitor"
    DIAGNOSTICS = "diagnostics"
    RESPONSE = "response"
    VALIDATION = "validation"
    REPORTING = "reporting"
    ORCHESTRATOR = "orchestrator"


class AgentState(Enum):
    """Состояния жизненного цикла агента."""
    IDLE = "idle"
    PROCESSING = "processing"
    WAITING = "waiting"
    ERROR = "error"


class Agent(ABC):
    """
    Базовый класс агента.

    Каждый агент:
    - имеет уникальный идентификатор и роль
    - подключается к шине сообщений
    - обрабатывает входящие сообщения через метод process()
    - публикует результаты обратно в шину
    - ведёт лог своих действий для аудита
    """

    def __init__(self, agent_id: str, role: AgentRole, bus: MessageBus):
        self.agent_id = agent_id
        self.role = role
        self.bus = bus
        self.state = AgentState.IDLE
        self.action_log: list[dict[str, Any]] = []

        # Регистрация агента в шине
        self.bus.register(self)
        logger.info(f"[{self.agent_id}] Агент инициализирован (роль: {self.role.value})")

    @abstractmethod
    def process(self, message: Message) -> None:
        """Обработка входящего сообщения. Реализуется в подклассах."""
        ...

    def receive(self, message: Message) -> None:
        """Получение сообщения из шины и передача на обработку."""
        self.state = AgentState.PROCESSING
        self._log_action("receive", {"message_type": message.msg_type.value,
                                      "from": message.sender_id})
        try:
            self.process(message)
        except Exception as exc:
            self.state = AgentState.ERROR
            logger.error(f"[{self.agent_id}] Ошибка обработки: {exc}")
            self._log_action("error", {"error": str(exc)})
        finally:
            if self.state == AgentState.PROCESSING:
                self.state = AgentState.IDLE

    def send(self, message: Message) -> None:
        """Отправка сообщения в шину."""
        self._log_action("send", {"message_type": message.msg_type.value,
                                   "to": message.target_role.value if message.target_role else "broadcast"})
        self.bus.publish(message)

    def _log_action(self, action: str, details: dict[str, Any]) -> None:
        """Запись действия в лог аудита."""
        entry = {
            "agent_id": self.agent_id,
            "role": self.role.value,
            "action": action,
            **details,
        }
        self.action_log.append(entry)

    def get_audit_trail(self) -> list[dict[str, Any]]:
        """Получение полного лога действий агента."""
        return list(self.action_log)

    def __repr__(self) -> str:
        return f"Agent({self.agent_id}, role={self.role.value}, state={self.state.value})"
