"""
Adapters for the synthetic benchmark runner.

The classes in this module expose a small common contract over the existing
agents. They keep all simulation in memory and account for runtime/tokens per
tick so the evaluator can compute M1-M10.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from agents.ai_reporting import AIReportingAgent
from agents.base import Agent, AgentRole
from agents.diagnostics import DiagnosticsAgent
from agents.monitor import MonitorAgent
from agents.reporting import ReportingAgent
from agents.response import ResponseAgent
from agents.validation import ValidationAgent
from ai_benchmark_adapter import AIBenchmarkAdapter, HybridBenchmarkAdapter
from ai_unoptimized_benchmark_adapter import HybridUnoptimizedBenchmarkAdapter
from environment.message_bus import Message, MessageBus, MessageType
from environment.service_graph import ServiceGraph, ServiceStatus


@dataclass
class UsageDelta:
    """Per-step resource usage."""

    runtime_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    tool_tokens: int = 0
    external_calls: int = 0

    @property
    def token_cost(self) -> int:
        return self.input_tokens + self.output_tokens + self.tool_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "runtime_ms": round(self.runtime_ms, 3),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "tool_tokens": self.tool_tokens,
            "external_calls": self.external_calls,
        }


@dataclass
class StepResult:
    """Common result produced by one synthetic adapter tick."""

    detections: list[dict[str, Any]]
    hypotheses: list[dict[str, Any]]
    actions: list[dict[str, Any]]
    recovered: bool
    usage: UsageDelta
    reports: list[dict[str, Any]] | None = None
    errors: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "detections": self.detections,
            "hypotheses": self.hypotheses,
            "actions": self.actions,
            "recovered": self.recovered,
            "usage": self.usage.to_dict(),
            "reports": self.reports or [],
            "errors": self.errors or [],
        }


class SyntheticAdapter(ABC):
    """Unified contract for synthetic benchmark adapters."""

    agent_mode: str

    @abstractmethod
    def describe(self) -> dict[str, Any]:
        ...

    @abstractmethod
    def start_run(self, config: dict[str, Any]) -> dict[str, Any]:
        ...

    @abstractmethod
    def step(self, telemetry: list[dict[str, Any]]) -> StepResult:
        ...

    @abstractmethod
    def end_run(self) -> dict[str, Any]:
        ...

    def get_audit_trail(self) -> list[dict[str, Any]]:
        return []

    def get_message_log(self) -> list[Message]:
        return []


class RuleBasedSyntheticAdapter(SyntheticAdapter):
    """
    Graph + threshold agents, no LLM.

    Monitor runs on an isolated bus first, which lets us export all detections
    from a telemetry frame while routing a single representative anomaly into
    the synchronous remediation chain. That avoids diagnosing stale anomalies
    after ResponseAgent has already mutated the graph inside the same frame.
    """

    agent_mode = "rule_based"

    def __init__(self, service_graph: ServiceGraph) -> None:
        self.service_graph = service_graph
        self.monitor_bus = MessageBus()
        self.bus = MessageBus()
        self.monitor = MonitorAgent(self.monitor_bus)
        self._monitor_sink = _SinkAgent("synthetic-monitor-sink", AgentRole.DIAGNOSTICS, self.monitor_bus)
        self.diagnostics = DiagnosticsAgent(self.bus, self.service_graph)
        self.response = ResponseAgent(self.bus, self.service_graph)
        self.validation = ValidationAgent(self.bus, self.service_graph)
        self.reporting = _QuietReportingAgent(self.bus)
        self._run_id = ""
        self._scenario_id = ""
        self._monitor_offset = 0
        self._bus_offset = 0
        self._usage_total = UsageDelta()

    def describe(self) -> dict[str, Any]:
        return {
            "adapter_id": "synthetic-rule-based-adapter",
            "agent_mode": self.agent_mode,
            "adapter_version": "1.0.0",
            "capabilities": {
                "detection": True,
                "diagnosis": True,
                "remediation": "autonomous",
                "reporting": True,
            },
            "external_dependencies": {"llm": "none", "tools": []},
            "determinism_scope": "seeded",
        }

    def start_run(self, config: dict[str, Any]) -> dict[str, Any]:
        self._run_id = config.get("run_id", "")
        self._scenario_id = config.get("scenario_id", "")
        self._monitor_offset = len(self.monitor_bus.get_message_log())
        self._bus_offset = len(self.bus.get_message_log())
        self._usage_total = UsageDelta()
        return {"accepted": True, "run_id": self._run_id, "adapter_id": self.describe()["adapter_id"]}

    def step(self, telemetry: list[dict[str, Any]]) -> StepResult:
        started = time.perf_counter()
        self.monitor.analyze_telemetry(telemetry)

        monitor_messages = self.monitor_bus.get_message_log()
        tick_monitor_messages = monitor_messages[self._monitor_offset:]
        self._monitor_offset = len(monitor_messages)

        detections = self._extract_detections(tick_monitor_messages)
        selected = self._select_representative_anomaly(tick_monitor_messages)
        if selected is not None:
            self.bus.publish(selected)

        bus_messages = self.bus.get_message_log()
        tick_bus_messages = bus_messages[self._bus_offset:]
        self._bus_offset = len(bus_messages)

        runtime_ms = (time.perf_counter() - started) * 1000
        usage = UsageDelta(runtime_ms=runtime_ms)
        self._usage_total.runtime_ms += runtime_ms

        return StepResult(
            detections=detections,
            hypotheses=self._extract_hypotheses(tick_bus_messages),
            actions=self._extract_actions(tick_bus_messages),
            reports=self._extract_reports(tick_bus_messages),
            recovered=_all_services_healthy(self.service_graph),
            usage=usage,
            errors=[],
        )

    def end_run(self) -> dict[str, Any]:
        return {
            "final_status": "completed",
            "usage_total": self._usage_total.to_dict(),
            "artifact_refs": [
                "agent/decision-log.ndjson",
                "agent/action-requests.ndjson",
                "agent/final-report.json",
            ],
        }

    def get_audit_trail(self) -> list[dict[str, Any]]:
        trail = []
        for agent in [self.monitor, self.diagnostics, self.response, self.validation, self.reporting]:
            trail.extend(agent.get_audit_trail())
        return trail

    def get_message_log(self) -> list[Message]:
        return self.bus.get_message_log()

    def get_closed_reports(self) -> list[dict[str, Any]]:
        return [
            msg.payload.get("report", {})
            for msg in self.bus.get_message_log()
            if msg.msg_type == MessageType.INCIDENT_CLOSED and msg.payload.get("report")
        ]

    def _select_representative_anomaly(self, messages: list[Message]) -> Message | None:
        anomalies = [msg for msg in messages if msg.msg_type == MessageType.ANOMALY_DETECTED]
        if not anomalies:
            return None

        services = {svc.name: index for index, svc in enumerate(self.service_graph.get_all_services())}
        return min(
            anomalies,
            key=lambda msg: services.get(msg.payload.get("service", ""), len(services)),
        )

    @staticmethod
    def _extract_detections(messages: list[Message]) -> list[dict[str, Any]]:
        detections = []
        for index, message in enumerate(messages, 1):
            if message.msg_type != MessageType.ANOMALY_DETECTED:
                continue
            payload = message.payload
            detections.append({
                "event_id": f"det-{index:04d}",
                "incident_id": message.incident_id,
                "service": payload.get("service", "unknown"),
                "affected_roles": [payload.get("service", "unknown")],
                "severity": payload.get("severity", "medium"),
                "confidence": 0.8,
                "anomalies": payload.get("anomalies", []),
            })
        return detections

    @staticmethod
    def _extract_hypotheses(messages: list[Message]) -> list[dict[str, Any]]:
        hypotheses = []
        for index, message in enumerate(messages, 1):
            if message.msg_type != MessageType.ROOT_CAUSE_FOUND:
                continue
            root_cause = message.payload.get("root_cause", {})
            root_service = root_cause.get("root_service", "unknown")
            hypotheses.append({
                "event_id": f"hyp-{index:04d}",
                "incident_id": message.incident_id,
                "rank": 1,
                "root_cause_label": root_service,
                "root_service": root_service,
                "confidence": root_cause.get("confidence", 0.0),
                "affected_roles": message.payload.get("impacted_services", []),
                "reason": root_cause.get("reason", ""),
            })
        return hypotheses

    @staticmethod
    def _extract_actions(messages: list[Message]) -> list[dict[str, Any]]:
        actions = []
        for index, message in enumerate(messages, 1):
            if message.msg_type not in (MessageType.REMEDIATION_APPLIED, MessageType.REMEDIATION_FAILED):
                continue
            payload = message.payload
            action = str(payload.get("action", "unknown")).lower()
            root_service = payload.get("root_service", "unknown")
            actions.append({
                "request_id": f"act-{index:04d}",
                "incident_id": message.incident_id,
                "action": action,
                "action_class": _canonical_action(action),
                "target_service": root_service,
                "target_role": root_service,
                "success": payload.get("success", False),
                "actions_taken": payload.get("actions_taken", []),
            })
        return actions

    @staticmethod
    def _extract_reports(messages: list[Message]) -> list[dict[str, Any]]:
        return [
            msg.payload.get("report", {})
            for msg in messages
            if msg.msg_type == MessageType.INCIDENT_CLOSED and msg.payload.get("report")
        ]


class _DelegatingSyntheticAdapter(SyntheticAdapter):
    """Wrapper over the existing AI benchmark adapters."""

    delegate_cls: type[Any]
    agent_mode = "ai_augmented"
    use_ai_reporting = True

    def __init__(self, service_graph: ServiceGraph, llm_client: Any) -> None:
        self.service_graph = service_graph
        self.llm_client = llm_client
        self.delegate = self.delegate_cls(service_graph, llm_client)

        # The bus stores one subscriber per role, so this cleanly replaces
        # ReportingAgent while preserving the delegate's downstream chain.
        if self.use_ai_reporting:
            self.delegate._reporting = _QuietAIReportingAgent(self.delegate.bus, llm_client)
        else:
            self.delegate._reporting = _QuietReportingAgent(self.delegate.bus)
        self._main_offset = 0
        self._usage_total = UsageDelta()

    def describe(self) -> dict[str, Any]:
        return self.delegate.describe()

    def start_run(self, config: dict[str, Any]) -> dict[str, Any]:
        self._main_offset = len(self.delegate.bus.get_message_log())
        self._usage_total = UsageDelta()
        return self.delegate.start_run(config)

    def step(self, telemetry: list[dict[str, Any]]) -> StepResult:
        raw = self.delegate.step({
            "observations": {"metrics": telemetry, "events": []},
            "action_feedback": [],
        })

        usage_delta = raw.get("usage_delta", {})
        usage = UsageDelta(
            runtime_ms=float(usage_delta.get("runtime_ms", 0.0)),
            input_tokens=int(usage_delta.get("input_tokens", 0)),
            output_tokens=int(usage_delta.get("output_tokens", 0)),
            tool_tokens=int(usage_delta.get("tool_tokens", 0)),
            external_calls=int(usage_delta.get("external_calls", 0)),
        )
        self._usage_total.runtime_ms += usage.runtime_ms
        self._usage_total.input_tokens += usage.input_tokens
        self._usage_total.output_tokens += usage.output_tokens
        self._usage_total.tool_tokens += usage.tool_tokens
        self._usage_total.external_calls += usage.external_calls

        actions = [_normalize_delegate_action(action) for action in raw.get("action_requests", [])]
        hypotheses = [_normalize_delegate_hypothesis(hyp) for hyp in raw.get("hypotheses", [])]
        detections = [_normalize_delegate_detection(det) for det in raw.get("detections", [])]

        return StepResult(
            detections=detections,
            hypotheses=hypotheses,
            actions=actions,
            reports=raw.get("report_fragments", []),
            recovered=_all_services_healthy(self.service_graph),
            usage=usage,
            errors=raw.get("errors", []),
        )

    def end_run(self) -> dict[str, Any]:
        result = self.delegate.end_run({})
        result["usage_total"] = self._usage_total.to_dict()
        return result

    def get_audit_trail(self) -> list[dict[str, Any]]:
        return self.delegate.get_audit_trail()

    def get_message_log(self) -> list[Message]:
        return self.delegate.get_message_log()

    def get_closed_reports(self) -> list[dict[str, Any]]:
        return self.delegate.get_closed_reports()


class AIAugmentedSyntheticAdapter(_DelegatingSyntheticAdapter):
    """Batch LLM diagnostics without a rule-based diagnosis baseline."""

    agent_mode = "ai_augmented"
    delegate_cls = AIBenchmarkAdapter


class HybridSyntheticAdapter(_DelegatingSyntheticAdapter):
    """Confidence-gated adapter: rule-based first, LLM below threshold."""

    agent_mode = "hybrid"
    delegate_cls = HybridBenchmarkAdapter


class HybridUnoptimizedSyntheticAdapter(_DelegatingSyntheticAdapter):
    """Minimal LLM baseline: per-anomaly calls, full context, no schema enforcement."""

    agent_mode = "hybrid_unoptimized"
    delegate_cls = HybridUnoptimizedBenchmarkAdapter
    use_ai_reporting = False


def create_synthetic_adapter(
    agent_mode: str,
    service_graph: ServiceGraph,
    llm_client: Any = None,
) -> SyntheticAdapter:
    """Factory for the supported synthetic modes."""
    if agent_mode == "rule_based":
        return RuleBasedSyntheticAdapter(service_graph)
    if agent_mode == "ai_augmented":
        if llm_client is None:
            raise ValueError("llm_client is required for ai_augmented mode")
        return AIAugmentedSyntheticAdapter(service_graph, llm_client)
    if agent_mode == "hybrid":
        if llm_client is None:
            raise ValueError("llm_client is required for hybrid mode")
        return HybridSyntheticAdapter(service_graph, llm_client)
    if agent_mode == "hybrid_unoptimized":
        if llm_client is None:
            raise ValueError("llm_client is required for hybrid_unoptimized mode")
        return HybridUnoptimizedSyntheticAdapter(service_graph, llm_client)
    raise ValueError(f"Unsupported synthetic adapter mode: {agent_mode}")


class _SinkAgent(Agent):
    """No-op subscriber used to silence isolated monitor bus warnings."""

    def process(self, message: Message) -> None:
        return None


class _QuietReportingAgent(ReportingAgent):
    """ReportingAgent variant that keeps artifacts but skips console printing."""

    @staticmethod
    def _print_report(report: dict) -> None:
        return None


class _QuietAIReportingAgent(AIReportingAgent):
    """AIReportingAgent variant that keeps artifacts but skips console printing."""

    @staticmethod
    def _print_report(report: dict) -> None:
        return None


def _all_services_healthy(graph: ServiceGraph) -> bool:
    return all(svc.status == ServiceStatus.HEALTHY for svc in graph.get_all_services())


def _canonical_action(action: str) -> str:
    return {
        "restart": "restart_service",
        "scale": "scale_service",
        "isolate": "isolate_service",
        "rollback": "rollback_config",
        "investigate": "request_human",
    }.get(action.lower(), action.lower())


def _normalize_delegate_detection(detection: dict[str, Any]) -> dict[str, Any]:
    roles = detection.get("affected_roles", [])
    service = roles[0] if roles else detection.get("service", "unknown")
    return {
        **detection,
        "service": service,
        "affected_roles": roles or [service],
    }


def _normalize_delegate_hypothesis(hypothesis: dict[str, Any]) -> dict[str, Any]:
    label = hypothesis.get("root_cause_label", hypothesis.get("root_service", "unknown"))
    return {
        **hypothesis,
        "root_cause_label": label,
        "root_service": label,
    }


def _normalize_delegate_action(action: dict[str, Any]) -> dict[str, Any]:
    target = action.get("target_service") or action.get("target_role", "unknown")
    action_class = action.get("action_class", "unknown")
    return {
        **action,
        "action": _action_from_class(action_class),
        "target_service": target,
        "target_role": target,
        "success": action.get("confidence", 0.0) > 0,
    }


def _action_from_class(action_class: str) -> str:
    return {
        "restart_service": "restart",
        "scale_service": "scale",
        "isolate_service": "isolate",
        "rollback_config": "rollback",
        "request_human": "investigate",
    }.get(action_class, action_class)
