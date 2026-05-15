"""
Агент сопровождения (отчётность).

Генерирует структурированные отчёты об инцидентах,
включая хронологию событий, диагноз, действия и результаты.
"""

from __future__ import annotations

import logging
from typing import Any

from agents.base import Agent, AgentRole
from environment.message_bus import Message, MessageBus, MessageType

logger = logging.getLogger(__name__)


class ReportingAgent(Agent):
    """
    Агент сопровождения — документирование инцидентов.

    Генерирует структурированный Post-Incident Report на основе
    данных, переданных через шину сообщений.
    """

    def __init__(self, bus: MessageBus):
        super().__init__("reporting-agent-01", AgentRole.REPORTING, bus)
        self.reports: dict[str, dict[str, Any]] = {}

    def process(self, message: Message) -> None:
        """Обработка сообщений для формирования отчёта."""
        incident_id = message.incident_id

        if message.msg_type == MessageType.VALIDATION_PASSED:
            self._generate_report(incident_id, message.payload)
        elif message.msg_type == MessageType.ESCALATION:
            self._generate_escalation_report(incident_id, message.payload)

    def _generate_report(self, incident_id: str, payload: dict) -> None:
        """Генерация полного отчёта об инциденте."""
        remediation_data = payload.get("remediation_data", {})
        diagnosis = remediation_data.get("diagnosis", {})
        root_cause = diagnosis.get("root_cause", {})
        checks = payload.get("checks", [])

        report = {
            "incident_id": incident_id,
            "status": "RESOLVED",
            "root_cause": {
                "service": root_cause.get("root_service", "N/A"),
                "confidence": root_cause.get("confidence", 0.0),
                "description": root_cause.get("reason", ""),
                "propagation_path": root_cause.get("path", []),
            },
            "impact": {
                "affected_services": diagnosis.get("impacted_services", []),
                "count": diagnosis.get("impacted_count", 0),
            },
            "remediation": {
                "action": remediation_data.get("action", ""),
                "steps": remediation_data.get("actions_taken", []),
            },
            "validation": {
                "passed": True,
                "checks": checks,
            },
        }

        self.reports[incident_id] = report
        logger.info(f"[{self.agent_id}] Отчёт сформирован для {incident_id}")
        self._print_report(report)

        # Закрытие инцидента
        close_msg = Message(
            msg_type=MessageType.INCIDENT_CLOSED,
            sender_id=self.agent_id,
            target_role=None,  # broadcast
            incident_id=incident_id,
            payload={"report": report},
        )
        self.send(close_msg)

    def _generate_escalation_report(self, incident_id: str, payload: dict) -> None:
        """Генерация отчёта при эскалации."""
        report = {
            "incident_id": incident_id,
            "status": "ESCALATED",
            "reason": payload.get("reason", "Неизвестно"),
            "details": payload.get("original_data", {}),
        }
        self.reports[incident_id] = report
        logger.warning(f"[{self.agent_id}] Эскалация для {incident_id}: {payload.get('reason')}")
        self._print_report(report)

    @staticmethod
    def _print_report(report: dict) -> None:
        """Вывод отчёта в консоль."""
        print("\n" + "=" * 70)
        print(f"  ОТЧЁТ ОБ ИНЦИДЕНТЕ: {report['incident_id']}")
        print(f"  Статус: {report['status']}")
        print("=" * 70)

        if report["status"] == "RESOLVED":
            rc = report["root_cause"]
            print(f"\n  Корневая причина:")
            print(f"    Сервис: {rc['service']}")
            print(f"    Уверенность: {rc['confidence']:.0%}")
            print(f"    Описание: {rc['description']}")
            if rc["propagation_path"]:
                print(f"    Путь распространения: {' → '.join(rc['propagation_path'])}")

            impact = report["impact"]
            print(f"\n  Влияние:")
            print(f"    Затронутые сервисы ({impact['count']}): "
                  f"{', '.join(impact['affected_services'])}")

            rem = report["remediation"]
            print(f"\n  Ремедиация ({rem['action']}):")
            for step in rem["steps"]:
                print(f"    • {step}")

            val = report["validation"]
            print(f"\n  Валидация: {'✓ ПРОЙДЕНА' if val['passed'] else '✗ ПРОВАЛЕНА'}")
            for check in val["checks"]:
                icon = "✓" if check["passed"] else "✗"
                print(f"    {icon} {check['check']}: {check['actual']}")
        else:
            print(f"\n  Причина эскалации: {report.get('reason', 'N/A')}")

        print("=" * 70 + "\n")

    def get_report(self, incident_id: str) -> dict | None:
        """Получить отчёт по ID инцидента."""
        return self.reports.get(incident_id)
