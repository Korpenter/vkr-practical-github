"""
Benchmark adapter for the rule-based prototype.

The adapter exposes the existing multi-agent runtime through the draft
benchmark lifecycle without changing the incident handling logic itself.
"""

from __future__ import annotations

import time
from typing import Any

from agents.diagnostics import DiagnosticsAgent
from agents.monitor import MonitorAgent
from agents.reporting import ReportingAgent
from agents.response import ResponseAgent
from agents.validation import ValidationAgent
from environment.message_bus import Message, MessageBus, MessageType
from environment.service_graph import ServiceGraph


CONTRACT_VERSION = "adapter-draft-0.1"


class RuleBasedSimulationAdapter:
    """
    Thin AgentAdapter wrapper around the existing rule-based prototype.

    The current prototype executes remediation inside ResponseAgent. The
    benchmark runner therefore records action effects as exported artifacts
    instead of moving execution into a separate policy gate.
    """

    def __init__(self, service_graph: ServiceGraph):
        self.service_graph = service_graph
        self.bus = MessageBus()
        self.monitor = MonitorAgent(self.bus)
        self.diagnostics = DiagnosticsAgent(self.bus, self.service_graph)
        self.response = ResponseAgent(self.bus, self.service_graph)
        self.validation = ValidationAgent(self.bus, self.service_graph)
        self.reporting = ReportingAgent(self.bus)
        self._run_id = ""
        self._scenario_id = ""
        self._scenario_class = "hard_failure"
        self._bindings: dict[str, str] = {}
        self._concrete_to_role: dict[str, str] = {}
        self._usage_total = {
            "runtime_ms": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
            "tool_tokens": 0,
            "external_calls": 0,
        }
        self._msg_offset = 0  # tracks message bus position between ticks

    def describe(self) -> dict[str, Any]:
        return {
            "adapter_id": "prototype-rule-based-adapter",
            "agent_mode": "rule_based",
            "adapter_version": "0.1.0",
            "contract_version": CONTRACT_VERSION,
            "capabilities": {
                "detection": True,
                "diagnosis": True,
                "remediation": "autonomous",
                "reporting": True,
            },
            "inputs_supported": ["metrics", "events", "action_feedback"],
            "external_dependencies": {
                "llm": "none",
                "tools": [],
            },
            "usage_accounting": {
                "tokens_available": True,
                "runtime_available": True,
            },
            "determinism_scope": "seeded",
        }

    def start_run(self, start_input: dict[str, Any]) -> dict[str, Any]:
        self._run_id = start_input["run_id"]
        self._scenario_id = start_input["scenario_id"]
        self._scenario_class = start_input.get("scenario_class", "hard_failure")
        self._bindings = dict(start_input.get("bindings", {}))
        self._concrete_to_role = {
            entity: role
            for role, entity in self._bindings.items()
            if "->" not in entity
        }
        self._usage_total = {
            "runtime_ms": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
            "tool_tokens": 0,
            "external_calls": 0,
        }
        self._msg_offset = 0
        return {
            "run_id": self._run_id,
            "adapter_id": self.describe()["adapter_id"],
            "accepted": True,
        }

    def step(self, step_input: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        telemetry = step_input.get("observations", {}).get("metrics", [])
        self.monitor.analyze_telemetry(telemetry)
        runtime_ms = (time.perf_counter() - started) * 1000
        self._usage_total["runtime_ms"] += runtime_ms

        # Extract only messages generated during this tick
        all_messages = self.bus.get_message_log()
        tick_messages = all_messages[self._msg_offset:]
        self._msg_offset = len(all_messages)

        return {
            "detections": self._extract_detections(tick_messages),
            "hypotheses": self._extract_hypotheses(tick_messages),
            "action_requests": self._extract_actions(tick_messages),
            "report_fragments": self._extract_report_fragments(tick_messages),
            "usage_delta": {
                "runtime_ms": runtime_ms,
                "input_tokens": 0,
                "output_tokens": 0,
                "tool_tokens": 0,
                "external_calls": 0,
            },
            "adapter_state": "running",
            "errors": [],
        }

    def end_run(self, end_input: dict[str, Any] | None = None) -> dict[str, Any]:
        artifact_refs = [
            "agent/decision-log.ndjson",
            "agent/action-requests.ndjson",
            "agent/reasoning.txt",
            "agent/final-report.json",
        ]
        return {
            "final_status": "completed",
            "usage_total": dict(self._usage_total),
            "artifact_refs": artifact_refs,
            "final_report_ref": "agent/final-report.json",
        }

    def get_message_log(self) -> list[Message]:
        return self.bus.get_message_log()

    def get_audit_trail(self) -> list[dict[str, Any]]:
        trail = []
        for agent in [
            self.monitor,
            self.diagnostics,
            self.response,
            self.validation,
            self.reporting,
        ]:
            trail.extend(agent.get_audit_trail())
        return trail

    def get_final_report(self) -> dict[str, Any] | None:
        reports = self.get_closed_reports()
        return reports[-1] if reports else None

    def get_primary_report(self) -> dict[str, Any] | None:
        reports = self.get_closed_reports()
        return reports[0] if reports else None

    def get_closed_reports(self) -> list[dict[str, Any]]:
        reports = []
        for message in reversed(self.bus.get_message_log()):
            if message.msg_type == MessageType.INCIDENT_CLOSED:
                report = message.payload.get("report")
                if report:
                    reports.append(report)
        return list(reversed(reports))

    def _to_role(self, service_name: str) -> str:
        return self._concrete_to_role.get(service_name, service_name)

    def _extract_detections(self, messages: list[Message]) -> list[dict[str, Any]]:
        detections = []
        for index, message in enumerate(messages, 1):
            if message.msg_type != MessageType.ANOMALY_DETECTED:
                continue
            payload = message.payload
            service = payload.get("service", "unknown")
            detections.append({
                "event_id": f"det-{index:04d}",
                "incident_id": message.incident_id,
                "incident_class": self._scenario_class,
                "severity": payload.get("severity", "medium"),
                "affected_roles": [self._to_role(service)],
                "confidence": 0.8,
                "evidence_refs": ["observability/metrics/telemetry.json"],
            })
        return detections

    def _extract_hypotheses(self, messages: list[Message]) -> list[dict[str, Any]]:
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
                "root_cause_label": self._to_role(root_service),
                "confidence": root_cause.get("confidence", 0.0),
                "affected_roles": [
                    self._to_role(service)
                    for service in message.payload.get("impacted_services", [])
                ],
                "evidence_refs": ["agent/decision-log.ndjson"],
            })
        return hypotheses

    # Map prototype action names → canonical benchmark action classes
    _ACTION_CLASS_MAP: dict[str, str] = {
        "restart": "restart_service",
        "scale": "scale_service",
        "isolate": "isolate_service",
        "rollback": "rollback_config",
        "investigate": "request_human",
    }

    def _extract_actions(self, messages: list[Message]) -> list[dict[str, Any]]:
        actions = []
        for index, message in enumerate(messages, 1):
            if message.msg_type not in (
                MessageType.REMEDIATION_APPLIED,
                MessageType.REMEDIATION_FAILED,
            ):
                continue
            payload = message.payload
            raw_action = payload.get("action", "unknown").lower()
            canonical_action = self._ACTION_CLASS_MAP.get(raw_action, raw_action)
            actions.append({
                "request_id": f"act-{index:04d}",
                "incident_id": message.incident_id,
                "action_class": canonical_action,
                "target_role": self._to_role(payload.get("root_service", "unknown")),
                "parameters": {
                    "actions_taken": payload.get("actions_taken", []),
                    "prototype_executed_inline": True,
                },
                "justification": "Exported from existing ResponseAgent behavior",
                "confidence": 1.0 if payload.get("success") else 0.0,
            })
        return actions

    @staticmethod
    def _extract_report_fragments(messages: list[Message]) -> list[dict[str, Any]]:
        fragments = []
        for index, message in enumerate(messages, 1):
            if message.msg_type != MessageType.INCIDENT_CLOSED:
                continue
            report = message.payload.get("report", {})
            fragments.append({
                "event_id": f"rep-{index:04d}",
                "incident_id": message.incident_id,
                "summary": report.get("status", "UNKNOWN"),
                "structured_fields": report,
                "explanation_ref": "agent/reasoning.txt",
            })
        return fragments
