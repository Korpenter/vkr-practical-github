"""
AI-усиленный агент отчётности.

Использует LLM для генерации детальных Post-Incident Reports
на естественном языке с анализом и рекомендациями.
"""

from __future__ import annotations

import logging
from typing import Any

from agents.base import Agent, AgentRole
from environment.message_bus import Message, MessageBus, MessageType
from ai.llm_client import LLMClient

logger = logging.getLogger(__name__)

REPORTING_SYSTEM_PROMPT = """Ты — AI-агент, генерирующий Post-Incident Reports для команды SRE.
Пиши на русском языке. Формат отчёта:

# Отчёт об инциденте [ID]

## Резюме
Краткое описание (2-3 предложения).

## Хронология
Последовательность событий с описанием.

## Корневая причина
Детальное объяснение первопричины.

## Влияние
Какие сервисы затронуты и как.

## Выполненные действия
Что было сделано для устранения.

## Результаты валидации
Проверки после ремедиации.

## Рекомендации по предотвращению
Как избежать повторения в будущем (2-3 пункта).

Будь конкретен, используй данные из телеметрии. Не добавляй вымышленные метрики."""


class AIReportingAgent(Agent):
    """
    AI-усиленный агент отчётности.

    Генерирует отчёты двумя способами:
    - Структурированный отчёт (Stage 1 — алгоритмический)
    - Развёрнутый отчёт на естественном языке (Stage 2 — через LLM)
    """

    def __init__(self, bus: MessageBus, llm: LLMClient):
        super().__init__("ai-reporting-agent-01", AgentRole.REPORTING, bus)
        self.llm = llm
        self.reports: dict[str, dict[str, Any]] = {}

    def process(self, message: Message) -> None:
        incident_id = message.incident_id

        if message.msg_type == MessageType.VALIDATION_PASSED:
            self._generate_report(incident_id, message.payload)
        elif message.msg_type == MessageType.ESCALATION:
            self._generate_escalation_report(incident_id, message.payload)

    def _generate_report(self, incident_id: str, payload: dict) -> None:
        """Генерация полного отчёта."""
        remediation_data = payload.get("remediation_data", {})
        diagnosis = remediation_data.get("diagnosis", {})
        root_cause = diagnosis.get("root_cause", {})
        checks = payload.get("checks", [])

        # Stage 1: структурированный отчёт
        structured_report = {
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
            "validation": {"passed": True, "checks": checks},
            "ai_enhanced": diagnosis.get("ai_enhanced", False),
            "risk_assessment": diagnosis.get("risk_assessment", "N/A"),
        }

        # Stage 2: AI-генерация отчёта на естественном языке
        ai_report_text = self._generate_ai_report(structured_report, diagnosis)

        structured_report["ai_narrative"] = ai_report_text
        self.reports[incident_id] = structured_report

        logger.info(f"[{self.agent_id}] Отчёт сформирован для {incident_id}")
        self._print_report(structured_report)

        # Закрытие инцидента
        close_msg = Message(
            msg_type=MessageType.INCIDENT_CLOSED,
            sender_id=self.agent_id,
            target_role=None,
            incident_id=incident_id,
            payload={"report": structured_report},
        )
        self.send(close_msg)

    def _generate_ai_report(self, report: dict, diagnosis: dict) -> str:
        """Генерация развёрнутого отчёта через LLM."""
        if not self.llm.is_enabled:
            return ""

        import json

        user_prompt = f"""Сгенерируй Post-Incident Report на основе данных:

Инцидент: {report['incident_id']}
Корневой сервис: {report['root_cause']['service']}
Уверенность: {report['root_cause']['confidence']:.0%}
Описание причины: {report['root_cause']['description']}
Путь распространения: {' → '.join(report['root_cause']['propagation_path'])}
Затронутые сервисы: {', '.join(report['impact']['affected_services'])}
Действия: {json.dumps(report['remediation']['steps'], ensure_ascii=False)}
Валидация: {json.dumps(report['validation']['checks'], indent=2, ensure_ascii=False)}

AI-диагностика использована: {'Да' if report.get('ai_enhanced') else 'Нет'}
Оценка риска: {report.get('risk_assessment', 'N/A')}
AI-рассуждения диагностики: {diagnosis.get('ai_reasoning', 'Нет данных')[:500]}"""

        result = self.llm.query(
            system_prompt=REPORTING_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.4,
            max_tokens=2000,
            reasoning_effort="low",
        )

        if result["success"]:
            return result["content"]
        else:
            logger.warning(f"[{self.agent_id}] AI-генерация отчёта не удалась")
            return ""

    def _generate_escalation_report(self, incident_id: str, payload: dict) -> None:
        report = {
            "incident_id": incident_id,
            "status": "ESCALATED",
            "reason": payload.get("reason", ""),
            "details": payload.get("original_data", {}),
            "ai_narrative": "",
        }
        self.reports[incident_id] = report
        self._print_report(report)

    @staticmethod
    def _print_report(report: dict) -> None:
        """Вывод отчёта в консоль."""
        print("\n" + "=" * 70)
        print(f"  ОТЧЁТ ОБ ИНЦИДЕНТЕ: {report['incident_id']}")
        print(f"  Статус: {report['status']}")
        if report.get("ai_enhanced"):
            print(f"  🤖 AI-усиленная диагностика | Риск: {report.get('risk_assessment', 'N/A')}")
        print("=" * 70)

        if report["status"] == "RESOLVED":
            rc = report["root_cause"]
            print(f"\n  Корневая причина:")
            print(f"    Сервис: {rc['service']}")
            print(f"    Уверенность: {rc['confidence']:.0%}")
            print(f"    Описание: {rc['description']}")
            if rc["propagation_path"]:
                print(f"    Путь: {' → '.join(rc['propagation_path'])}")

            impact = report["impact"]
            print(f"\n  Влияние ({impact['count']} сервисов):")
            print(f"    {', '.join(impact['affected_services'])}")

            rem = report["remediation"]
            print(f"\n  Ремедиация ({rem['action']}):")
            for step in rem["steps"]:
                print(f"    • {step}")

            val = report["validation"]
            print(f"\n  Валидация: {'✓ ПРОЙДЕНА' if val['passed'] else '✗ ПРОВАЛЕНА'}")
            for check in val["checks"]:
                icon = "✓" if check["passed"] else "✗"
                print(f"    {icon} {check['check']}: {check['actual']}")

            # AI-генерированный нарративный отчёт
            if report.get("ai_narrative"):
                print(f"\n{'─' * 70}")
                print(f"  🤖 AI-НАРРАТИВНЫЙ ОТЧЁТ")
                print(f"{'─' * 70}")
                print(report["ai_narrative"])
        else:
            print(f"\n  Причина эскалации: {report.get('reason', 'N/A')}")

        print("=" * 70 + "\n")

    def get_report(self, incident_id: str) -> dict | None:
        return self.reports.get(incident_id)
