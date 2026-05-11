"""
BenchmarkRunner — оркестратор сценариев на реальном Docker-стенде.

Заменяет SimulationEnvironment:
- tick loop: collect → detect → diagnose → remediate → validate → report
- 12 сценариев S1–S12 через HTTP injection
- 4 режима: rule_based, ai_augmented, hybrid, hybrid+tools
- Результаты: MTTD, MTTR, RCA корректность, токены, compute cost
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from agents.base import AgentRole
from agents.http_agents import (
    HTTPDiagnosticsAgent,
    HTTPMonitorAgent,
    HTTPResponseAgent,
    HTTPValidationAgent,
)
from agents.reporting import ReportingAgent
from environment.http_collector import HTTPCollector
from environment.message_bus import Message, MessageBus, MessageType
from environment.testbed_config import (
    DEPENDENCY_GRAPH,
    SCENARIO_CATALOG,
    SERVICES,
    ScenarioConfig,
    get_http_services,
)
from http_benchmark_adapter import create_http_adapter

logger = logging.getLogger(__name__)


@dataclass
class RunResult:
    """Результат одного benchmark run."""
    run_id: str
    scenario_id: str
    agent_mode: str
    seed: int = 0
    llm_model: str | None = None

    # Timing
    t_injection: float = 0.0  # Время инжекции
    t_detection: float | None = None  # Время обнаружения
    t_remediation: float | None = None  # Время начала ремедиации
    t_recovery: float | None = None  # Время восстановления

    # Metrics
    mttd_s: float | None = None  # M1
    mttr_s: float | None = None  # M2
    manual_actions: int = 0  # M3 (всегда 0 для MAS)
    rca_correct: bool = False  # M4
    false_hypotheses: int = 0  # M5
    first_action_correct: bool = False  # M6
    rca_completeness: float = 0.0  # M7
    recidivism: bool = False  # M8
    compute_cost_ms: float = 0.0  # M9
    token_cost: int = 0  # M10

    # Details
    detected_root_cause: str = ""
    ground_truth: list[str] = field(default_factory=list)
    actions_taken: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    detections: list[dict[str, Any]] = field(default_factory=list)
    hypotheses: list[dict[str, Any]] = field(default_factory=list)
    action_requests: list[dict[str, Any]] = field(default_factory=list)
    usage_total: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    ticks: int = 0
    final_status: str = "pending"

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "timestamp_utc": _utc_now(),
            "scenario_id": self.scenario_id,
            "agent_mode": self.agent_mode,
            "seed": self.seed,
            "llm_model": self.llm_model,
            "mttd_s": self.mttd_s,
            "mttr_s": self.mttr_s,
            "manual_actions": self.manual_actions,
            "rca_correct": self.rca_correct,
            "false_hypotheses": self.false_hypotheses,
            "first_action_correct": self.first_action_correct,
            "rca_completeness": self.rca_completeness,
            "recidivism": self.recidivism,
            "compute_cost_ms": self.compute_cost_ms,
            "token_cost": self.token_cost,
            "detected_root_cause": self.detected_root_cause,
            "ground_truth": self.ground_truth,
            "actions_taken": self.actions_taken,
            "errors": self.errors,
            "detections": self.detections,
            "hypotheses": self.hypotheses,
            "action_requests": self.action_requests,
            "usage_total": self.usage_total,
            "tool_calls": self.tool_calls,
            "ticks": self.ticks,
            "final_status": self.final_status,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class BenchmarkRunner:
    """
    Оркестратор benchmark runs на реальном Docker-стенде.

    Lifecycle:
    1. PREFLIGHT: smoke check стенда
    2. WARM: baseline телеметрия
    3. INJECT: инжекция отказа
    4. TICK LOOP: collect → agents → check recovery
    5. FINALIZE: результаты и метрики
    """

    # Tick interval
    TICK_INTERVAL = 5.0  # секунды между тиками
    MAX_WARM_TICKS = 3
    MAX_FAULT_TICKS = 60  # до 5 минут

    def __init__(
        self,
        agent_mode: str = "rule_based",
        llm_client: Any = None,
        mcp_server: Any = None,
        output_dir: str | Path = "./benchmark_results",
    ) -> None:
        self.agent_mode = agent_mode
        self.llm_client = llm_client
        self.mcp_server = mcp_server
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self.collector = HTTPCollector()

    def run_scenario(
        self,
        scenario_id: str,
        seed: int = 0,
        run_ordinal: int = 1,
    ) -> RunResult:
        """
        Выполнение одного сценария.

        Args:
            scenario_id: ID сценария (S1–S12)
            seed: seed для воспроизводимости
            run_ordinal: порядковый номер запуска

        Returns:
            RunResult с метриками
        """
        scenario = SCENARIO_CATALOG.get(scenario_id)
        if not scenario:
            raise ValueError(f"Сценарий {scenario_id} не найден в каталоге")

        run_id = (
            f"{scenario_id}__docker__"
            f"{self.agent_mode}__seed{seed}__r{run_ordinal}"
        )

        result = RunResult(
            run_id=run_id,
            scenario_id=scenario_id,
            agent_mode=self.agent_mode,
            seed=seed,
            llm_model=getattr(self.llm_client, "model", None),
            ground_truth=scenario.ground_truth,
        )
        adapter = None
        descriptor: dict[str, Any] = {}
        start_ack: dict[str, Any] = {}
        baseline: list[dict[str, Any]] = []
        timeline: list[dict[str, Any]] = []
        messages: list[Message] = []

        logger.info(f"{'=' * 60}")
        logger.info(f"[BenchmarkRunner] START: {run_id}")
        logger.info(f"  Сценарий: {scenario.name} (кат. {scenario.category})")
        logger.info(f"  Режим: {self.agent_mode}")
        logger.info(f"{'=' * 60}")

        try:
            # Phase 1: Preflight
            self._reset_all()
            if not self._preflight_check():
                result.errors.append("Preflight check failed: сервисы не доступны")
                result.final_status = "preflight_failed"
                return result

            # Phase 2: Warm-up
            baseline = self._warm_up()

            # Phase 3: Initialize agents
            adapter = self._create_adapter()
            descriptor = adapter.describe()
            start_ack = adapter.start_run({
                "run_id": run_id,
                "scenario_id": scenario_id,
                "scenario_class": scenario.category,
                "seed": seed,
                "testbed": "docker",
                "agent_mode": self.agent_mode,
            })

            # Phase 4: Inject fault
            result.t_injection = time.monotonic()
            if not self._inject_fault(scenario):
                result.errors.append("Fault injection failed")
                result.final_status = "injection_failed"
                return result

            logger.info(f"[BenchmarkRunner] Отказ инжектирован в t={result.t_injection:.1f}")

            # Phase 5: Tick loop
            started = time.perf_counter()
            self._tick_loop(
                scenario, adapter, result, timeline,
                timeout=scenario.timeout_seconds,
            )
            wall_runtime_ms = (time.perf_counter() - started) * 1000

            # Phase 6: Finalize adapter usage and evaluate
            end_output = adapter.end_run({"run_id": run_id})
            self._merge_adapter_usage(result, end_output, wall_runtime_ms)
            messages = adapter.get_message_log()
            result.tool_calls = adapter.get_tool_call_log()
            self._evaluate_result(scenario, messages, result)

            # Phase 7: Reset
            self._reset_all()

        except Exception as exc:
            logger.exception(f"[BenchmarkRunner] Error in {run_id}")
            result.errors.append(str(exc))
            result.final_status = "error"
            self._reset_all()
            if adapter is not None:
                try:
                    messages = adapter.get_message_log()
                    result.tool_calls = adapter.get_tool_call_log()
                except Exception:
                    pass

        # Save result
        self._save_result(
            result,
            descriptor=descriptor,
            start_ack=start_ack,
            baseline=baseline,
            timeline=timeline,
            messages=messages,
        )

        logger.info(f"[BenchmarkRunner] END: {run_id} → {result.final_status}")
        logger.info(
            f"  MTTD={result.mttd_s}s, MTTR={result.mttr_s}s, "
            f"RCA={'✅' if result.rca_correct else '❌'}, "
            f"tokens={result.token_cost}"
        )

        return result

    def run_batch(
        self,
        scenario_ids: list[str] | None = None,
        seeds: list[int] | None = None,
        repeats: int = 1,
    ) -> list[RunResult]:
        """Запуск пакета сценариев."""
        if scenario_ids is None:
            scenario_ids = list(SCENARIO_CATALOG.keys())
        if seeds is None:
            seeds = [42]

        results: list[RunResult] = []
        total = len(scenario_ids) * len(seeds) * repeats
        current = 0

        for scenario_id in scenario_ids:
            for seed in seeds:
                for r in range(1, repeats + 1):
                    current += 1
                    logger.info(f"\n{'#' * 60}")
                    logger.info(f"# Run {current}/{total}: {scenario_id} seed={seed} r={r}")
                    logger.info(f"{'#' * 60}\n")

                    result = self.run_scenario(scenario_id, seed=seed, run_ordinal=r)
                    results.append(result)

                    # Пауза между runs для стабилизации стенда
                    time.sleep(5)

        # Сводка
        self._save_batch_summary(results)
        return results

    # ------------------------------------------------------------------
    # Internal methods
    # ------------------------------------------------------------------

    def _preflight_check(self) -> bool:
        """Проверка доступности стенда."""
        logger.info("[BenchmarkRunner] Preflight check...")

        for name, endpoint in get_http_services().items():
            try:
                resp = requests.get(endpoint.health_url, timeout=5)
                if resp.status_code != 200:
                    logger.error(f"  {name}: HTTP {resp.status_code}")
                    return False
                logger.info(f"  {name}: OK")
            except requests.RequestException as exc:
                logger.error(f"  {name}: UNREACHABLE ({exc})")
                return False

        logger.info("[BenchmarkRunner] Preflight: все сервисы доступны ✅")
        return True

    def _warm_up(self) -> list[dict[str, Any]]:
        """Baseline телеметрия."""
        logger.info("[BenchmarkRunner] Warm-up: сбор baseline...")
        baseline: list[dict[str, Any]] = []
        for tick in range(1, self.MAX_WARM_TICKS + 1):
            telemetry = self.collector.collect_all()
            baseline.append({"tick": tick, "telemetry": telemetry})
            time.sleep(self.TICK_INTERVAL)
        return baseline

    def _create_adapter(self) -> Any:
        """Создание HTTP benchmark adapter для выбранного режима."""
        return create_http_adapter(
            self.agent_mode,
            llm_client=self.llm_client,
            mcp_server=self.mcp_server,
        )

    def _create_agents(self) -> tuple[MessageBus, dict[str, Any]]:
        """Создание агентов в зависимости от режима."""
        bus = MessageBus()

        agents = {
            "monitor": HTTPMonitorAgent(bus),
            "diagnostics": HTTPDiagnosticsAgent(bus),
            "response": HTTPResponseAgent(bus),
            "validation": HTTPValidationAgent(bus, max_retries=3, retry_interval=3.0),
            "reporting": ReportingAgent(bus),
        }

        # Для AI-режимов — добавляем AIDiagnostics
        # (интеграция с существующими ai_diagnostics/ai_reporting)
        if self.agent_mode in ("ai_augmented", "hybrid", "hybrid+tools"):
            # AI agents будут использоваться через адаптер
            pass

        return bus, agents

    def _inject_fault(self, scenario: ScenarioConfig) -> bool:
        """Инжекция отказа по конфигурации сценария."""
        injection = scenario.injection

        injection_type = injection.get("type", "")

        if injection_type == "docker_stop":
            return self._inject_docker_stop(injection.get("target", ""))

        elif injection_type == "http_inject":
            return self._inject_http(
                injection.get("endpoint", ""),
                injection.get("params", {}),
            )

        elif injection_type == "multi_inject":
            for inj in injection.get("injections", []):
                ok = self._inject_http(
                    inj.get("endpoint", ""),
                    inj.get("params", {}),
                )
                if not ok:
                    return False
            return True

        else:
            logger.error(f"Неизвестный тип инжекции: {injection_type}")
            return False

    def _inject_docker_stop(self, target: str) -> bool:
        """docker stop <container>."""
        container = SERVICES.get(target)
        container_name = container.container_name if container else target
        try:
            result = subprocess.run(
                ["docker", "stop", container_name],
                capture_output=True, text=True, timeout=30,
            )
            ok = result.returncode == 0
            logger.info(f"[BenchmarkRunner] docker stop {container_name}: {'OK' if ok else 'FAIL'}")
            return ok
        except Exception as exc:
            logger.error(f"docker stop failed: {exc}")
            return False

    def _inject_http(self, endpoint: str, params: dict) -> bool:
        """POST <endpoint> с параметрами."""
        try:
            if params:
                # Params as query string
                resp = requests.post(endpoint, params=params, timeout=10)
            else:
                resp = requests.post(endpoint, timeout=10)
            ok = resp.status_code == 200
            logger.info(
                f"[BenchmarkRunner] POST {endpoint} "
                f"params={params}: {resp.status_code} {'OK' if ok else 'FAIL'}"
            )
            return ok
        except requests.RequestException as exc:
            logger.error(f"HTTP injection failed: {exc}")
            return False

    def _tick_loop(
        self,
        scenario: ScenarioConfig,
        adapter: Any,
        result: RunResult,
        timeline: list[dict[str, Any]],
        timeout: int = 300,
    ) -> None:
        """
        Основной цикл: collect → detect → diagnose → remediate → validate.
        """
        deadline = time.monotonic() + timeout
        tick = 0
        detected = False
        remediation_started = False

        while time.monotonic() < deadline and tick < self.MAX_FAULT_TICKS:
            tick += 1
            result.ticks = tick
            logger.info(f"\n--- Tick {tick} ---")

            # 1. Collect telemetry
            telemetry = self.collector.collect_all()

            # 2. Adapter step: detect → diagnose → remediate → validate.
            step_output = adapter.step({
                "frame_id": f"{result.run_id}__tick{tick:03d}",
                "relative_time_s": time.monotonic() - result.t_injection,
                "phase": "active_incident",
                "scenario_id": scenario.scenario_id,
                "observations": {"metrics": telemetry},
            })
            result.detections.extend(step_output.get("detections", []))
            result.hypotheses.extend(step_output.get("hypotheses", []))
            result.action_requests.extend(step_output.get("action_requests", []))
            if step_output.get("errors"):
                result.errors.extend(step_output["errors"])
            timeline.append({
                "tick": tick,
                "relative_time_s": time.monotonic() - result.t_injection,
                "telemetry": telemetry,
                "step_output": step_output,
            })

            # 5. Track timing
            if not detected and step_output.get("detections"):
                result.t_detection = time.monotonic()
                result.mttd_s = result.t_detection - result.t_injection
                detected = True
                logger.info(
                    f"[BenchmarkRunner] Аномалия обнаружена! "
                    f"MTTD = {result.mttd_s:.1f}s"
                )

            if step_output.get("hypotheses") and not result.detected_root_cause:
                first_hypothesis = step_output["hypotheses"][0]
                result.detected_root_cause = first_hypothesis.get("root_cause_label", "")

            if detected and not remediation_started and step_output.get("action_requests"):
                result.t_remediation = time.monotonic()
                remediation_started = True
                result.actions_taken = self._flatten_actions(step_output["action_requests"])
                first_action = step_output["action_requests"][0]
                result.detected_root_cause = (
                    first_action.get("target")
                    or first_action.get("target_role")
                    or result.detected_root_cause
                )

                if (
                    scenario.requires_tools
                    and self.agent_mode != "hybrid+tools"
                    and not first_action.get("success", False)
                ):
                    result.final_status = "tool_required_unresolved"
                    logger.warning(
                        "[BenchmarkRunner] Сценарий требует tools; "
                        "режим %s остановлен после неуспешной ремедиации",
                        self.agent_mode,
                    )
                    break

            # 6. Check recovery
            if remediation_started and self._check_recovery(scenario):
                result.t_recovery = time.monotonic()
                result.mttr_s = result.t_recovery - result.t_injection
                result.final_status = "recovered"
                logger.info(
                    f"[BenchmarkRunner] Восстановлено! "
                    f"MTTR = {result.mttr_s:.1f}s"
                )
                break

            time.sleep(self.TICK_INTERVAL)

        if result.final_status == "pending":
            result.final_status = "timeout"
            logger.warning(f"[BenchmarkRunner] Timeout! Сценарий не завершён за {timeout}s")

    def _process_bus_messages(self, bus: MessageBus, agents: dict) -> None:
        """Обработка сообщений из шины через агентов."""
        # Простая синхронная обработка цепочки
        messages = bus.get_message_log()
        for msg in messages:
            target = msg.target_role
            if target == AgentRole.DIAGNOSTICS and msg.msg_type == MessageType.ANOMALY_DETECTED:
                agents["diagnostics"].process(msg)
            elif target == AgentRole.RESPONSE and msg.msg_type == MessageType.ROOT_CAUSE_FOUND:
                agents["response"].process(msg)
            elif target == AgentRole.VALIDATION and msg.msg_type in (
                MessageType.REMEDIATION_APPLIED, MessageType.REMEDIATION_FAILED,
            ):
                agents["validation"].process(msg)
            elif target == AgentRole.REPORTING:
                agents["reporting"].process(msg)

    @staticmethod
    def _flatten_actions(action_requests: list[dict[str, Any]]) -> list[str]:
        """Extract readable action strings from adapter action requests."""
        actions: list[str] = []
        for action in action_requests:
            params = action.get("parameters", {})
            taken = params.get("actions_taken") or action.get("actions_taken")
            if isinstance(taken, list):
                actions.extend(str(item) for item in taken)
            elif taken:
                actions.append(str(taken))
            else:
                target = action.get("target") or action.get("target_role", "unknown")
                action_class = action.get("action_class", "unknown")
                actions.append(f"{action_class}:{target}")
        return actions

    def _merge_adapter_usage(
        self,
        result: RunResult,
        end_output: dict[str, Any],
        wall_runtime_ms: float,
    ) -> None:
        usage = dict(end_output.get("usage_total", {}))
        result.usage_total = usage
        runtime_ms = float(usage.get("runtime_ms", 0.0) or 0.0)
        result.compute_cost_ms = round(runtime_ms if runtime_ms > 0 else wall_runtime_ms, 3)
        result.token_cost = int(
            (usage.get("input_tokens", 0) or 0)
            + (usage.get("output_tokens", 0) or 0)
            + (usage.get("tool_tokens", 0) or 0)
        )

    def _check_recovery(self, scenario: ScenarioConfig) -> bool:
        """Проверка критерия восстановления."""
        if not self.collector.check_all_healthy():
            return False
        return self._scenario_faults_cleared(scenario)

    def _scenario_faults_cleared(self, scenario: ScenarioConfig) -> bool:
        """Check that explicit HTTP injections for a scenario were reset."""
        targets = self._scenario_injection_targets(scenario)
        for target in targets:
            endpoint = SERVICES.get(target)
            if not endpoint or target == "db-primary":
                continue
            try:
                resp = requests.get(f"{endpoint.base_url}/inject/status", timeout=5)
                if resp.status_code != 200:
                    return False
                faults = resp.json().get("active_faults", [])
                if faults:
                    return False
            except requests.RequestException:
                return False
        return True

    @staticmethod
    def _scenario_injection_targets(scenario: ScenarioConfig) -> list[str]:
        injection = scenario.injection
        if injection.get("type") == "http_inject":
            return [injection.get("target", "")]
        if injection.get("type") == "multi_inject":
            return [item.get("target", "") for item in injection.get("injections", [])]
        return []

    def _evaluate_result(
        self,
        scenario: ScenarioConfig,
        messages: list[Message],
        result: RunResult,
    ) -> None:
        """Оценка результата: RCA корректность, ложные гипотезы и т.д."""
        # M4: RCA корректность
        ground_truth = scenario.ground_truth
        detected = result.detected_root_cause
        if not detected:
            for msg in messages:
                if msg.msg_type == MessageType.ROOT_CAUSE_FOUND:
                    detected = msg.payload.get("root_cause", {}).get("root_service", "")
                    result.detected_root_cause = detected
                    break

        # Нормализуем для сравнения
        detected_normalized = detected.replace("-", "_").lower()
        result.rca_correct = any(
            detected_normalized in gt.replace("-", "_").lower()
            or gt.replace("-", "_").lower() in detected_normalized
            for gt in ground_truth
        )

        # M5: Ложные гипотезы
        hypotheses = [
            msg for msg in messages
            if msg.msg_type == MessageType.ROOT_CAUSE_FOUND
        ]
        if hypotheses:
            # Первая гипотеза — проверяем
            first = hypotheses[0].payload.get("root_cause", {})
            first_root = first.get("root_service", "").replace("-", "_").lower()
            result.first_action_correct = any(
                first_root in gt.replace("-", "_").lower()
                or gt.replace("-", "_").lower() in first_root
                for gt in ground_truth
            )
            # Ложные = все кроме корректных
            result.false_hypotheses = sum(
                1 for h in hypotheses
                if not self._matches_ground_truth(
                    h.payload.get("root_cause", {}).get("root_service", ""),
                    ground_truth,
                )
            )

        # M7: Полнота RCA (для составных сценариев)
        unique_gt = set(gt.split(".")[0] for gt in ground_truth)
        if len(unique_gt) > 1:
            found = set()
            for h in hypotheses:
                root = h.payload.get("root_cause", {}).get("root_service", "")
                root_normalized = root.replace("-", "_").lower()
                for gt in ground_truth:
                    if root_normalized in gt.replace("-", "_").lower():
                        found.add(gt.split(".")[0])
            result.rca_completeness = len(found) / len(unique_gt)
        else:
            result.rca_completeness = 1.0 if result.rca_correct else 0.0

    @staticmethod
    def _matches_ground_truth(detected: str, ground_truth: list[str]) -> bool:
        detected_normalized = detected.replace("-", "_").lower()
        return any(
            detected_normalized in gt.replace("-", "_").lower()
            or gt.replace("-", "_").lower() in detected_normalized
            for gt in ground_truth
        )

    def _reset_all(self) -> None:
        """Сброс всех сервисов стенда."""
        logger.info("[BenchmarkRunner] Сброс стенда...")

        # Reset HTTP-инжекций
        for name, endpoint in get_http_services().items():
            try:
                requests.post(endpoint.inject_reset_url, timeout=5)
                logger.info(f"  Reset {name}: OK")
            except requests.RequestException:
                logger.warning(f"  Reset {name}: SKIP (не отвечает)")

        # Запуск остановленных контейнеров
        try:
            subprocess.run(
                ["docker", "start", "db-primary"],
                capture_output=True, text=True, timeout=10,
            )
        except Exception:
            pass

        # Ожидание восстановления
        logger.info("[BenchmarkRunner] Ожидание стабилизации...")
        self.collector.wait_for_healthy(timeout=30, interval=3)

    def _save_result(
        self,
        result: RunResult,
        descriptor: dict[str, Any] | None = None,
        start_ack: dict[str, Any] | None = None,
        baseline: list[dict[str, Any]] | None = None,
        timeline: list[dict[str, Any]] | None = None,
        messages: list[Message] | None = None,
    ) -> None:
        """Сохранение результата в файл."""
        run_dir = self.output_dir / result.run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        result_file = run_dir / "result.json"
        self._write_json(result_file, result.to_dict())
        self._write_json(run_dir / "agent" / "descriptor.json", descriptor or {})
        self._write_json(run_dir / "agent" / "start-ack.json", start_ack or {})
        self._write_json(run_dir / "agent" / "message-log.json", [
            self._message_to_dict(message) for message in (messages or [])
        ])
        self._write_json(run_dir / "agent" / "tool_calls.json", result.tool_calls)
        self._write_json(run_dir / "observability" / "baseline.json", baseline or [])
        self._write_json(run_dir / "observability" / "timeline.json", timeline or [])

        logger.info(f"[BenchmarkRunner] Результат сохранён: {result_file}")

    @staticmethod
    def _write_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    @staticmethod
    def _message_to_dict(message: Message) -> dict[str, Any]:
        return {
            "msg_type": message.msg_type.value,
            "sender_id": message.sender_id,
            "target_role": message.target_role.value if message.target_role else None,
            "incident_id": message.incident_id,
            "correlation_id": message.correlation_id,
            "payload": message.payload,
        }

    def _save_batch_summary(self, results: list[RunResult]) -> None:
        """Сводка по пакету."""
        summary = {
            "agent_mode": self.agent_mode,
            "total_runs": len(results),
            "recovered": sum(1 for r in results if r.final_status == "recovered"),
            "timeout": sum(1 for r in results if r.final_status == "timeout"),
            "errors": sum(1 for r in results if r.final_status == "error"),
            "rca_correct": sum(1 for r in results if r.rca_correct),
            "rca_accuracy": (
                sum(1 for r in results if r.rca_correct) / len(results)
                if results else 0
            ),
            "avg_mttd_s": (
                sum(r.mttd_s for r in results if r.mttd_s is not None)
                / max(1, sum(1 for r in results if r.mttd_s is not None))
            ),
            "avg_mttr_s": (
                sum(r.mttr_s for r in results if r.mttr_s is not None)
                / max(1, sum(1 for r in results if r.mttr_s is not None))
            ),
            "total_tokens": sum(r.token_cost for r in results),
            "runs": [r.to_dict() for r in results],
        }

        summary_file = self.output_dir / "batch_summary.json"
        with open(summary_file, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2, ensure_ascii=False)

        # Print summary table
        logger.info("\n" + "=" * 70)
        logger.info("BATCH SUMMARY")
        logger.info("=" * 70)
        logger.info(f"Mode: {self.agent_mode}")
        logger.info(f"Total runs: {summary['total_runs']}")
        logger.info(f"Recovered: {summary['recovered']}")
        logger.info(f"Timeout: {summary['timeout']}")
        logger.info(f"RCA accuracy: {summary['rca_accuracy']:.0%}")
        logger.info(f"Avg MTTD: {summary['avg_mttd_s']:.1f}s")
        logger.info(f"Avg MTTR: {summary['avg_mttr_s']:.1f}s")
        logger.info(f"Total tokens: {summary['total_tokens']}")
        logger.info("=" * 70)
