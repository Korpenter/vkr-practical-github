"""
Симуляция распределённой среды.

Координирует агентов, управляет жизненным циклом инцидентов,
генерирует телеметрию и запускает тестовые сценарии.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from agents.monitor import MonitorAgent
from agents.diagnostics import DiagnosticsAgent
from agents.response import ResponseAgent
from agents.validation import ValidationAgent
from agents.reporting import ReportingAgent
from environment.message_bus import MessageBus
from environment.service_graph import ServiceGraph, create_sample_microservice_graph

logger = logging.getLogger(__name__)


class SimulationEnvironment:
    """
    Среда симуляции многоагентной обработки инцидентов.

    Связывает все компоненты: граф сервисов, шину сообщений,
    агентов — и предоставляет интерфейс для запуска сценариев.
    """

    def __init__(self, service_graph: ServiceGraph | None = None):
        # Инфраструктура
        self.service_graph = service_graph or create_sample_microservice_graph()
        self.bus = MessageBus()

        # Инициализация агентов
        self.monitor = MonitorAgent(self.bus)
        self.diagnostics = DiagnosticsAgent(self.bus, self.service_graph)
        self.response = ResponseAgent(self.bus, self.service_graph)
        self.validation = ValidationAgent(self.bus, self.service_graph)
        self.reporting = ReportingAgent(self.bus)

        logger.info("[Simulation] Среда инициализирована, все агенты готовы")

    def run_scenario(self, scenario: dict[str, Any]) -> dict[str, Any]:
        """
        Запуск сценария инцидента.

        Параметры сценария:
        - name: имя сценария
        - description: описание
        - target_service: сервис, в который инжектируется отказ
        - failure_type: тип отказа
        """
        name = scenario.get("name", "unnamed")
        target = scenario.get("target_service", "")
        failure_type = scenario.get("failure_type", "crash")

        print(f"\n{'━' * 70}")
        print(f"  СЦЕНАРИЙ: {name}")
        print(f"  {scenario.get('description', '')}")
        print(f"  Целевой сервис: {target}")
        print(f"  Тип отказа: {failure_type}")
        print(f"{'━' * 70}")

        # Шаг 1: Инжекция отказа
        print(f"\n▸ Шаг 1: Инжекция отказа '{failure_type}' в {target}")
        affected = self.service_graph.inject_failure(target, failure_type)
        print(f"  Затронутые сервисы: {', '.join(affected)}")

        # Шаг 2: Сбор телеметрии и обнаружение
        print(f"\n▸ Шаг 2: Агент мониторинга анализирует телеметрию")
        telemetry = self.service_graph.collect_telemetry()
        self.monitor.analyze_telemetry(telemetry)

        # Шаг 3–5 происходят автоматически через шину сообщений:
        # MonitorAgent → DiagnosticsAgent → ResponseAgent → ValidationAgent → ReportingAgent

        # Сбор результатов
        messages = self.bus.get_message_log()
        report = None
        for msg in reversed(messages):
            if msg.msg_type.value == "incident_closed":
                report = msg.payload.get("report", {})
                break

        result = {
            "scenario": name,
            "affected_services": affected,
            "total_messages": len(messages),
            "report": report,
            "success": report is not None and report.get("status") == "RESOLVED",
        }

        status = "✓ УСПЕШНО" if result["success"] else "✗ ПРОВАЛЕНО"
        print(f"\n▸ Результат сценария: {status}")
        print(f"  Сообщений обработано: {len(messages)}")

        return result

    def print_topology(self) -> None:
        """Вывод топологии графа сервисов."""
        print("\n┌─ ТОПОЛОГИЯ МИКРОСЕРВИСОВ ─────────────────────┐")
        topo = self.service_graph.get_topology()
        for service, deps in sorted(topo.items()):
            dep_str = ", ".join(deps) if deps else "(нет зависимостей)"
            print(f"│  {service} → [{dep_str}]")
        print("└───────────────────────────────────────────────┘\n")

    def print_system_state(self) -> None:
        """Вывод текущего состояния всех сервисов."""
        print("\n┌─ СОСТОЯНИЕ СИСТЕМЫ ───────────────────────────┐")
        for svc in self.service_graph.get_all_services():
            t = svc.get_telemetry()
            status_icon = {"healthy": "🟢", "degraded": "🟡", "failed": "🔴", "recovering": "🔵"}
            icon = status_icon.get(t["status"], "⚪")
            print(f"│  {icon} {t['service']:25s} CPU:{t['cpu_usage']:5.1f}%  "
                  f"MEM:{t['memory_usage']:5.1f}%  ERR:{t['error_rate']:.3f}  "
                  f"LAT:{t['latency_ms']:7.1f}ms")
        print("└───────────────────────────────────────────────┘\n")

    def get_audit_trail(self) -> list[dict]:
        """Полный аудит-трейл по всем агентам."""
        trail = []
        for agent in [self.monitor, self.diagnostics, self.response,
                      self.validation, self.reporting]:
            trail.extend(agent.get_audit_trail())
        return trail
