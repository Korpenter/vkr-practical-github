#!/usr/bin/env python3
"""
Главный модуль — демонстрация работы многоагентной системы
обработки инцидентов в распределённых системах.

Запуск:
    python main.py              # запуск всех сценариев
    python main.py --scenario 1 # запуск конкретного сценария (1-5)
"""

import argparse
import logging
import sys

from environment.simulation import SimulationEnvironment
from environment.service_graph import create_sample_microservice_graph
from scenarios.test_scenarios import ALL_SCENARIOS


def setup_logging(verbose: bool = False) -> None:
    """Настройка логирования."""
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s [%(levelname)-7s] %(message)s"
    logging.basicConfig(level=level, format=fmt, datefmt="%H:%M:%S",
                        stream=sys.stdout)


def run_all_scenarios() -> None:
    """Запуск всех тестовых сценариев."""
    results = []

    for i, scenario in enumerate(ALL_SCENARIOS, 1):
        print(f"\n{'#' * 70}")
        print(f"#  ТЕСТОВЫЙ СЦЕНАРИЙ {i}/{len(ALL_SCENARIOS)}")
        print(f"{'#' * 70}")

        # Каждый сценарий в чистой среде
        env = SimulationEnvironment()
        env.print_topology()
        env.print_system_state()

        result = env.run_scenario(scenario)
        results.append(result)

        print(f"\n▸ Состояние системы после ремедиации:")
        env.print_system_state()

    # Итоговая сводка
    print_summary(results)


def run_single_scenario(index: int) -> None:
    """Запуск одного сценария по номеру."""
    if index < 1 or index > len(ALL_SCENARIOS):
        print(f"Ошибка: номер сценария должен быть от 1 до {len(ALL_SCENARIOS)}")
        sys.exit(1)

    scenario = ALL_SCENARIOS[index - 1]
    env = SimulationEnvironment()
    env.print_topology()
    env.print_system_state()

    result = env.run_scenario(scenario)

    print(f"\n▸ Состояние системы после ремедиации:")
    env.print_system_state()

    # Аудит-трейл
    print("\n┌─ АУДИТ-ТРЕЙЛ ────────────────────────────────┐")
    for entry in env.get_audit_trail():
        print(f"│  [{entry['role']:>13s}] {entry['action']:>8s}: "
              f"{entry.get('message_type', entry.get('error', ''))}")
    print("└───────────────────────────────────────────────┘")


def print_summary(results: list[dict]) -> None:
    """Вывод итоговой сводки."""
    print(f"\n{'=' * 70}")
    print(f"  ИТОГОВАЯ СВОДКА ТЕСТИРОВАНИЯ")
    print(f"{'=' * 70}")
    print(f"  {'№':<4} {'Сценарий':<45} {'Результат':<10}")
    print(f"  {'─' * 4} {'─' * 45} {'─' * 10}")

    passed = 0
    for i, r in enumerate(results, 1):
        status = "✓ OK" if r["success"] else "✗ FAIL"
        if r["success"]:
            passed += 1
        print(f"  {i:<4} {r['scenario']:<45} {status:<10}")

    print(f"\n  Пройдено: {passed}/{len(results)}")
    print(f"{'=' * 70}\n")


def main():
    parser = argparse.ArgumentParser(
        description="Демонстрация многоагентной системы обработки инцидентов"
    )
    parser.add_argument(
        "--scenario", "-s", type=int, default=0,
        help="Номер сценария (1-5). 0 = запуск всех."
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="Подробный вывод (DEBUG-уровень)"
    )
    args = parser.parse_args()

    setup_logging(args.verbose)

    print("\n╔══════════════════════════════════════════════════════════════════╗")
    print("║  МНОГОАГЕНТНАЯ СИСТЕМА ОБРАБОТКИ ИНЦИДЕНТОВ                    ║")
    print("║  Прототип для практической работы                              ║")
    print("╚══════════════════════════════════════════════════════════════════╝")

    if args.scenario == 0:
        run_all_scenarios()
    else:
        run_single_scenario(args.scenario)


if __name__ == "__main__":
    main()
