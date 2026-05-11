"""Main in-memory synthetic benchmark runner."""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from environment.service_graph import (
    ServiceGraph,
    ServiceStatus,
    create_sample_microservice_graph,
)
from scenarios.synthetic_catalog import (
    SyntheticScenario,
    get_synthetic_scenario,
    list_synthetic_scenarios,
)
from synthetic_adapters import StepResult, create_synthetic_adapter
from synthetic_evaluator import SyntheticEvaluator, validate_result_shape


@dataclass
class SyntheticRunResult:
    """Full result for one synthetic benchmark run."""

    run_id: str
    scenario_id: str
    scenario_name: str
    category: str
    agent_mode: str
    seed: int
    llm_model: str | None = None
    run_ordinal: int = 1
    final_status: str = "pending"
    affected_services: list[str] = field(default_factory=list)
    ticks: int = 0
    ticks_to_detection: int | None = None
    ticks_to_recovery: int | None = None
    detections: list[dict[str, Any]] = field(default_factory=list)
    hypotheses: list[dict[str, Any]] = field(default_factory=list)
    actions_taken: list[dict[str, Any]] = field(default_factory=list)
    usage_total: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    recidivism: bool = False
    run_dir: str = ""

    def to_result_json(self, scenario: SyntheticScenario) -> dict[str, Any]:
        detected_root = ""
        if self.hypotheses:
            detected_root = (
                self.hypotheses[0].get("root_cause_label")
                or self.hypotheses[0].get("root_service")
                or ""
            )

        return {
            "run_id": self.run_id,
            "timestamp_utc": utc_now(),
            "scenario_id": self.scenario_id,
            "scenario_name": self.scenario_name,
            "category": self.category,
            "agent_mode": self.agent_mode,
            "llm_model": self.llm_model,
            "seed": self.seed,
            "metrics": self.metrics,
            "details": {
                "detected_root_cause": detected_root,
                "ground_truth": scenario.ground_truth_label,
                "ground_truth_aliases": scenario.all_ground_truth_aliases,
                "affected_services": self.affected_services,
                "expected_impacted": scenario.expected_impacted,
                "total_ticks": self.ticks,
                "ticks_to_detection": self.ticks_to_detection,
                "ticks_to_recovery": self.ticks_to_recovery,
                "hypotheses": self.hypotheses,
                "detections": self.detections,
                "actions_taken": self.actions_taken,
                "usage_total": self.usage_total,
                "final_status": self.final_status,
                "errors": self.errors,
            },
        }


class SyntheticBenchmarkRunner:
    """Run synthetic scenarios S1-S9 against the in-memory prototype."""

    def __init__(
        self,
        agent_mode: str = "rule_based",
        llm_client: Any = None,
        output_dir: str | Path = "./synthetic_benchmark_results",
        seed: int = 42,
    ) -> None:
        if agent_mode not in ("rule_based", "ai_augmented", "hybrid", "hybrid_unoptimized"):
            raise ValueError("agent_mode must be rule_based, ai_augmented, hybrid, or hybrid_unoptimized")
        self.agent_mode = agent_mode
        self.llm_client = llm_client
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.seed = seed
        self.evaluator = SyntheticEvaluator()

    def run_scenario(
        self,
        scenario_id: str,
        seed: int | None = None,
        run_ordinal: int = 1,
    ) -> SyntheticRunResult:
        """Execute one scenario and save its result.json plus artifacts."""
        scenario = get_synthetic_scenario(scenario_id)
        run_seed = self.seed if seed is None else seed
        random.seed(run_seed)

        graph = create_sample_microservice_graph()
        llm_model = getattr(self.llm_client, "model", None) if self.llm_client else None
        run_id = self._build_run_id(scenario_id, run_seed, run_ordinal, llm_model)
        run_dir = self.output_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        result = SyntheticRunResult(
            run_id=run_id,
            scenario_id=scenario.scenario_id,
            scenario_name=scenario.name,
            category=scenario.category,
            agent_mode=self.agent_mode,
            llm_model=llm_model,
            seed=run_seed,
            run_ordinal=run_ordinal,
            run_dir=str(run_dir),
            usage_total=_empty_usage(),
        )

        timeline: list[dict[str, Any]] = []
        baseline = graph.collect_telemetry()
        adapter = create_synthetic_adapter(self.agent_mode, graph, self.llm_client)
        descriptor = adapter.describe()
        start_ack = adapter.start_run({
            "run_id": run_id,
            "scenario_id": scenario.scenario_id,
            "scenario_class": scenario.category,
            "seed": run_seed,
            "testbed": "synthetic",
            "bindings": {},
            "allowed_action_classes": [
                "restart_service",
                "scale_service",
                "isolate_service",
                "rollback_config",
                "request_human",
            ],
        })

        try:
            affected = self._inject_scenario(graph, scenario)
            result.affected_services = sorted(set(affected), key=affected.index)

            for tick in range(1, scenario.max_ticks + 1):
                # Passive stabilization: services whose upstreams are all
                # healthy recover one level per tick.  Runs before telemetry
                # so that agents see the updated state, but recovery from
                # the previous tick's action only propagates one level.
                if tick > 1:
                    self._passive_stabilization(graph)
                telemetry = graph.collect_telemetry()
                step = adapter.step(telemetry)
                self._apply_synthetic_recovery_effects(graph, step)
                result.ticks = tick
                self._merge_step_result(result, step)

                if step.detections and result.ticks_to_detection is None:
                    result.ticks_to_detection = tick

                timeline.append({
                    "tick": tick,
                    "telemetry": telemetry,
                    "step": step.to_dict(),
                    "service_status": {
                        svc.name: svc.status.value
                        for svc in graph.get_all_services()
                    },
                })

                if self._all_healthy(graph):
                    result.ticks_to_recovery = tick
                    result.final_status = "recovered"
                    break

            if result.final_status == "pending":
                result.final_status = "timeout"

            end_output = adapter.end_run()
            if "usage_total" in end_output:
                # Adapter usage_total already includes the same per-step deltas;
                # replace instead of adding to avoid double-counting LLM usage.
                result.usage_total = _merge_usage(_empty_usage(), end_output["usage_total"])

        except Exception as exc:
            result.final_status = "error"
            result.errors.append(str(exc))

        evaluation = self.evaluator.evaluate(scenario, result)
        result.metrics = evaluation.metrics
        self._save_run_artifacts(
            run_dir=run_dir,
            scenario=scenario,
            result=result,
            baseline=baseline,
            timeline=timeline,
            adapter_descriptor=descriptor,
            start_ack=start_ack,
            adapter=adapter,
        )
        return result

    def run_batch(
        self,
        scenario_ids: list[str] | None = None,
        seeds: list[int] | None = None,
        repeats: int = 1,
    ) -> list[SyntheticRunResult]:
        """Execute a batch of scenarios."""
        scenario_ids = scenario_ids or list_synthetic_scenarios()
        seeds = seeds or [self.seed]
        results: list[SyntheticRunResult] = []
        for scenario_id in scenario_ids:
            for seed in seeds:
                for ordinal in range(1, repeats + 1):
                    results.append(self.run_scenario(scenario_id, seed=seed, run_ordinal=ordinal))
        self._save_batch_summary(results)
        return results

    def _build_run_id(
        self,
        scenario_id: str,
        seed: int,
        run_ordinal: int,
        llm_model: str | None,
    ) -> str:
        model_part = f"__{_safe_id(llm_model)}" if llm_model else ""
        return (
            f"{scenario_id}__synthetic__{self.agent_mode}"
            f"{model_part}__seed{seed}__r{run_ordinal:02d}"
        )

    def _inject_scenario(self, graph: ServiceGraph, scenario: SyntheticScenario) -> list[str]:
        affected: list[str] = []
        injections = scenario.multi_inject or [{
            "target_service": scenario.target_service,
            "failure_type": scenario.failure_type,
            "severity": scenario.severity,
        }]

        for injection in injections:
            target = injection.get("target_service", scenario.target_service)
            failure_type = injection.get("failure_type", scenario.failure_type)
            severity = float(injection.get("severity", scenario.severity))
            affected.extend(self._inject_fault(graph, target, failure_type, severity))
        return sorted(set(affected), key=affected.index)

    def _inject_fault(
        self,
        graph: ServiceGraph,
        target_service: str,
        failure_type: str,
        severity: float,
    ) -> list[str]:
        if failure_type == "resource_degradation":
            return self._inject_resource_degradation(graph, target_service, severity)
        if failure_type == "network_fault":
            return graph.inject_failure(target_service, "network_partition")
        return graph.inject_failure(target_service, failure_type)

    def _inject_resource_degradation(
        self,
        graph: ServiceGraph,
        target_service: str,
        severity: float,
    ) -> list[str]:
        service = graph.get_service(target_service)
        if service is None:
            return []

        severity = max(0.0, min(1.0, severity))
        service.status = ServiceStatus.DEGRADED
        service.cpu_usage = max(service.cpu_usage, 35.0 + severity * 45.0)
        service.memory_usage = max(service.memory_usage, 30.0 + severity * 40.0)
        service.error_rate = max(service.error_rate, min(0.95, severity + 0.1))
        service.latency_ms = max(service.latency_ms, 250.0 + severity * 700.0)

        affected = [target_service]
        affected.extend(self._propagate_degradation(graph, target_service, severity, set()))
        return sorted(set(affected), key=affected.index)

    def _propagate_degradation(
        self,
        graph: ServiceGraph,
        source: str,
        severity: float,
        visited: set[str],
    ) -> list[str]:
        if source in visited:
            return []
        visited.add(source)
        affected: list[str] = []
        for dependent_name in graph.get_dependents(source):
            dependent = graph.get_service(dependent_name)
            if dependent is None:
                continue
            if dependent.status == ServiceStatus.HEALTHY:
                dependent.status = ServiceStatus.DEGRADED
                dependent.error_rate = max(dependent.error_rate, min(0.45, 0.12 + severity * 0.25))
                dependent.latency_ms = max(dependent.latency_ms, 120.0 + severity * 350.0)
                affected.append(dependent_name)
                affected.extend(self._propagate_degradation(graph, dependent_name, severity, visited))
        return affected

    @staticmethod
    def _all_healthy(graph: ServiceGraph) -> bool:
        return all(service.status == ServiceStatus.HEALTHY for service in graph.get_all_services())

    def _merge_step_result(self, result: SyntheticRunResult, step: StepResult) -> None:
        result.detections.extend(step.detections)
        result.hypotheses.extend(step.hypotheses)
        result.actions_taken.extend(step.actions)
        result.errors.extend(step.errors or [])
        result.usage_total = _merge_usage(result.usage_total, step.usage.to_dict())

    def _apply_synthetic_recovery_effects(self, graph: ServiceGraph, step: StepResult) -> None:
        """
        Settle synthetic dependency effects after a successful action.

        ResponseAgent already recovers the root service and its impacted
        services.  This helper stabilizes only *direct* dependents whose
        upstream dependencies are ALL healthy again.  Transitive propagation
        happens naturally over subsequent ticks, giving realistic multi-tick
        MTTR for deep cascades instead of instant full-system recovery.
        """
        for action in step.actions:
            if not action.get("success", True):
                continue
            action_name = str(action.get("action") or action.get("action_class") or "").lower()
            if action_name in ("investigate", "request_human"):
                continue
            target = action.get("target_service") or action.get("target_role")
            if not target or graph.get_service(target) is None:
                continue
            # Stabilize only direct dependents whose ALL upstreams are healthy
            for dependent_name in graph.get_dependents(target):
                dependent = graph.get_service(dependent_name)
                if dependent is None:
                    continue
                if dependent.status == ServiceStatus.HEALTHY:
                    continue
                # Check all dependencies of this dependent — only recover if
                # every upstream is healthy (natural stabilization)
                all_upstreams_healthy = all(
                    (graph.get_service(dep) is None or graph.get_service(dep).status == ServiceStatus.HEALTHY)
                    for dep in dependent.dependencies
                )
                if all_upstreams_healthy:
                    graph.recover_service(dependent_name)

    def _passive_stabilization(self, graph: ServiceGraph) -> None:
        """Propagate natural recovery one level per tick.

        After the root cause is fixed, downstream services whose ALL
        upstream dependencies are healthy should recover — but only one
        dependency level per tick.  This means deep cascades
        (e.g. database → payment → order → api-gateway) take multiple
        ticks to fully stabilize, giving realistic MTTR differentiation.
        """
        for svc in graph.get_all_services():
            if svc.status == ServiceStatus.HEALTHY:
                continue
            if not svc.dependencies:
                continue
            all_deps_healthy = all(
                (graph.get_service(dep) is None or
                 graph.get_service(dep).status == ServiceStatus.HEALTHY)
                for dep in svc.dependencies
            )
            if all_deps_healthy:
                graph.recover_service(svc.name)

    def _save_run_artifacts(
        self,
        run_dir: Path,
        scenario: SyntheticScenario,
        result: SyntheticRunResult,
        baseline: list[dict[str, Any]],
        timeline: list[dict[str, Any]],
        adapter_descriptor: dict[str, Any],
        start_ack: dict[str, Any],
        adapter: Any,
    ) -> None:
        result_json = result.to_result_json(scenario)
        validation = validate_result_shape(result_json)
        self._write_json(run_dir / "result.json", result_json)
        self._write_json(run_dir / "validation.json", validation)
        self._write_json(run_dir / "scenario.json", {
            "scenario_id": scenario.scenario_id,
            "name": scenario.name,
            "category": scenario.category,
            "target_service": scenario.target_service,
            "failure_type": scenario.failure_type,
            "severity": scenario.severity,
            "ground_truth_label": scenario.ground_truth_label,
            "ground_truth_aliases": scenario.ground_truth_aliases,
            "multi_inject": scenario.multi_inject,
            "expected_impacted": scenario.expected_impacted,
            "max_ticks": scenario.max_ticks,
        })
        self._write_json(run_dir / "observability" / "baseline.json", baseline)
        self._write_json(run_dir / "observability" / "timeline.json", timeline)
        self._write_json(run_dir / "agent" / "descriptor.json", adapter_descriptor)
        self._write_json(run_dir / "agent" / "start-ack.json", start_ack)
        self._write_json(run_dir / "agent" / "audit-trail.json", adapter.get_audit_trail())
        closed_reports = []
        if hasattr(adapter, "get_closed_reports"):
            closed_reports = adapter.get_closed_reports()
        self._write_json(run_dir / "agent" / "closed-reports.json", closed_reports)
        self._write_json(run_dir / "agent" / "action-requests.json", result.actions_taken)

    def _save_batch_summary(self, results: list[SyntheticRunResult]) -> None:
        rows = []
        for result in results:
            rows.append({
                "run_id": result.run_id,
                "scenario_id": result.scenario_id,
                "agent_mode": result.agent_mode,
                "llm_model": result.llm_model,
                "seed": result.seed,
                "final_status": result.final_status,
                "metrics": result.metrics,
            })
        self._write_json(self.output_dir / "batch_summary.json", {
            "created_at_utc": utc_now(),
            "agent_mode": self.agent_mode,
            "total_runs": len(results),
            "recovered": sum(1 for item in results if item.final_status == "recovered"),
            "timeout": sum(1 for item in results if item.final_status == "timeout"),
            "errors": sum(1 for item in results if item.final_status == "error"),
            "runs": rows,
        })

    @staticmethod
    def _write_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _empty_usage() -> dict[str, Any]:
    return {
        "runtime_ms": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
        "tool_tokens": 0,
        "external_calls": 0,
    }


def _merge_usage(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    merged = _empty_usage()
    for key in merged:
        merged[key] = left.get(key, 0) + right.get(key, 0)
    merged["runtime_ms"] = round(float(merged["runtime_ms"]), 3)
    for key in ("input_tokens", "output_tokens", "tool_tokens", "external_calls"):
        merged[key] = int(merged[key])
    return merged


def _safe_id(value: str | None) -> str:
    if not value:
        return ""
    safe = []
    for char in value.lower():
        if char.isalnum():
            safe.append(char)
        elif char in ("-", "_", ".", ":"):
            safe.append("-")
    compact = "".join(safe).strip("-")
    while "--" in compact:
        compact = compact.replace("--", "-")
    return compact[:80] or "model"
