#!/usr/bin/env python3
"""
Stage 2: AI-усиленная демонстрация многоагентной системы.

Использует реальную интеграцию с LLM (Gemini 3 Flash через OpenRouter)
для интеллектуальной диагностики и генерации отчётов.

Запуск:
    python main_ai.py                        # все сценарии
    python main_ai.py --scenario 1           # один сценарий
    python main_ai.py --scenario 1 --verbose # подробный вывод
"""

import argparse
import logging
import sys
from typing import Any

from ai.llm_client import LLMClient
from agents.monitor import MonitorAgent
from agents.ai_diagnostics import AIDiagnosticsAgent
from agents.response import ResponseAgent
from agents.validation import ValidationAgent
from agents.ai_reporting import AIReportingAgent
from environment.message_bus import MessageBus
from environment.service_graph import ServiceGraph, create_sample_microservice_graph
from scenarios.test_scenarios import ALL_SCENARIOS


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s [%(levelname)-7s] %(message)s"
    logging.basicConfig(level=level, format=fmt, datefmt="%H:%M:%S",
                        stream=sys.stdout)


class AISimulationEnvironment:
    """
    Stage 2: AI-усиленная среда симуляции.

    Отличия от Stage 1:
    - DiagnosticsAgent заменён на AIDiagnosticsAgent (гибрид алгоритм + LLM)
    - ReportingAgent заменён на AIReportingAgent (генерация нарративных отчётов)
    - Добавлен LLMClient для взаимодействия с OpenRouter API
    """

    def __init__(self, llm: LLMClient, service_graph: ServiceGraph | None = None):
        self.service_graph = service_graph or create_sample_microservice_graph()
        self.bus = MessageBus()
        self.llm = llm

        # Агенты: Stage 1 (правила) + Stage 2 (AI)
        self.monitor = MonitorAgent(self.bus)
        self.diagnostics = AIDiagnosticsAgent(self.bus, self.service_graph, self.llm)
        self.response = ResponseAgent(self.bus, self.service_graph)
        self.validation = ValidationAgent(self.bus, self.service_graph)
        self.reporting = AIReportingAgent(self.bus, self.llm)

    def run_scenario(self, scenario: dict[str, Any]) -> dict[str, Any]:
        name = scenario.get("name", "unnamed")
        target = scenario.get("target_service", "")
        failure_type = scenario.get("failure_type", "crash")

        print(f"\n{'━' * 70}")
        print(f"  🤖 AI-СЦЕНАРИЙ: {name}")
        print(f"  {scenario.get('description', '')}")
        print(f"  Целевой сервис: {target} | Тип: {failure_type}")
        print(f"{'━' * 70}")

        # Инжекция отказа
        print(f"\n▸ Шаг 1: Инжекция отказа")
        affected = self.service_graph.inject_failure(target, failure_type)
        print(f"  Затронуто: {', '.join(affected)}")

        # Мониторинг → AI-диагностика → Ремедиация → Валидация → AI-отчёт
        print(f"\n▸ Шаг 2: Мониторинг и AI-обработка инцидента...")
        telemetry = self.service_graph.collect_telemetry()
        self.monitor.analyze_telemetry(telemetry)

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
            "ai_enhanced": report.get("ai_enhanced", False) if report else False,
        }

        status = "✓ УСПЕШНО" if result["success"] else "✗ ПРОВАЛЕНО"
        ai_tag = " [AI]" if result["ai_enhanced"] else ""
        print(f"\n▸ Результат: {status}{ai_tag}")
        return result

    def print_topology(self) -> None:
        print("\n┌─ ТОПОЛОГИЯ МИКРОСЕРВИСОВ ─────────────────────┐")
        for service, deps in sorted(self.service_graph.get_topology().items()):
            dep_str = ", ".join(deps) if deps else "(нет)"
            print(f"│  {service} → [{dep_str}]")
        print("└───────────────────────────────────────────────┘\n")

    def print_system_state(self) -> None:
        print("\n┌─ СОСТОЯНИЕ СИСТЕМЫ ───────────────────────────┐")
        for svc in self.service_graph.get_all_services():
            t = svc.get_telemetry()
            icon = {"healthy": "🟢", "degraded": "🟡", "failed": "🔴",
                    "recovering": "🔵"}.get(t["status"], "⚪")
            print(f"│  {icon} {t['service']:25s} CPU:{t['cpu_usage']:5.1f}%  "
                  f"MEM:{t['memory_usage']:5.1f}%  ERR:{t['error_rate']:.3f}  "
                  f"LAT:{t['latency_ms']:7.1f}ms")
        print("└───────────────────────────────────────────────┘\n")


def print_summary(results: list[dict]) -> None:
    print(f"\n{'=' * 70}")
    print(f"  ИТОГОВАЯ СВОДКА AI-ТЕСТИРОВАНИЯ")
    print(f"{'=' * 70}")
    print(f"  {'№':<4} {'Сценарий':<40} {'AI':<5} {'Результат':<10}")
    print(f"  {'─' * 4} {'─' * 40} {'─' * 5} {'─' * 10}")

    passed = 0
    for i, r in enumerate(results, 1):
        status = "✓ OK" if r["success"] else "✗ FAIL"
        ai = "🤖" if r["ai_enhanced"] else "—"
        if r["success"]:
            passed += 1
        print(f"  {i:<4} {r['scenario']:<40} {ai:<5} {status:<10}")

    print(f"\n  Пройдено: {passed}/{len(results)}")
    print(f"{'=' * 70}\n")


def main():
    parser = argparse.ArgumentParser(
        description="Stage 2: AI-усиленная система обработки инцидентов"
    )
    parser.add_argument("--scenario", "-s", type=int, default=0,
                        help="Номер сценария (1-5). 0 = все.")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--api-key", type=str,
                        default="sk-or-v1-***",
                        help="OpenRouter API key")
    parser.add_argument("--model", type=str,
                        default="google/gemini-3-flash-preview",
                        help="Модель для AI-агентов")
    args = parser.parse_args()

    setup_logging(args.verbose)

    print("\n╔══════════════════════════════════════════════════════════════════╗")
    print("║  🤖 МНОГОАГЕНТНАЯ СИСТЕМА ОБРАБОТКИ ИНЦИДЕНТОВ — Stage 2      ║")
    print("║  AI-усиленный прототип (LLM: Gemini 3 Flash via OpenRouter)   ║")
    print("╚══════════════════════════════════════════════════════════════════╝")

    # Инициализация LLM
    llm = LLMClient(api_key=args.api_key, model=args.model)

    if args.scenario == 0:
        results = []
        for i, scenario in enumerate(ALL_SCENARIOS, 1):
            print(f"\n{'#' * 70}")
            print(f"#  ТЕСТОВЫЙ СЦЕНАРИЙ {i}/{len(ALL_SCENARIOS)}")
            print(f"{'#' * 70}")

            env = AISimulationEnvironment(llm)
            env.print_topology()
            result = env.run_scenario(scenario)
            results.append(result)
            env.print_system_state()

        print_summary(results)
    else:
        if args.scenario < 1 or args.scenario > len(ALL_SCENARIOS):
            print(f"Ошибка: номер сценария 1–{len(ALL_SCENARIOS)}")
            sys.exit(1)
        env = AISimulationEnvironment(llm)
        env.print_topology()
        env.run_scenario(ALL_SCENARIOS[args.scenario - 1])
        env.print_system_state()


if __name__ == "__main__":
    main()
