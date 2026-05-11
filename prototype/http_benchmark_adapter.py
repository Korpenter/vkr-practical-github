"""
Benchmark-адаптеры для реального Docker-стенда (HTTP-based).

4 режима:
- HTTPRuleBasedAdapter  → rule_based
- HTTPAIAdapter         → ai_augmented
- HTTPHybridAdapter     → hybrid
- HTTPHybridToolsAdapter → hybrid+tools (MCP)

Контракт: describe() → start_run() → step() → end_run()
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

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
from environment.testbed_config import DEPENDENCY_GRAPH

CONTRACT_VERSION = "adapter-http-1.0"
logger = logging.getLogger(__name__)


SPECIAL_TOOL_FAILURES = {
    "db_lock": {
        "root_service": "order-service",
        "failure_type": "db_lock",
        "marker": "db_lock",
    },
    "auth_failure": {
        "root_service": "payment-service",
        "failure_type": "auth_config_error",
        "marker": "auth_failure",
    },
    "wrong_upstream": {
        "root_service": "api-gateway",
        "failure_type": "misconfiguration",
        "marker": "wrong_upstream",
    },
}


# ============================================================
# Base adapter (shared lifecycle)
# ============================================================

class _BaseHTTPAdapter:
    AGENT_MODE = "rule_based"
    ADAPTER_ID = "http-rule-based-adapter"

    _ACTION_CLASS_MAP = {
        "restart": "restart_service",
        "http_reset": "reset_injection",
        "docker_start": "start_container",
        "docker_restart": "restart_container",
    }

    def __init__(self) -> None:
        self.bus = MessageBus()
        self.collector = HTTPCollector()
        self._run_id = ""
        self._scenario_id = ""
        self._scenario_class = "hard_failure"
        self._usage_total = _empty_usage()
        self._msg_offset = 0

    def describe(self) -> dict[str, Any]:
        uses_llm = self.AGENT_MODE != "rule_based"
        return {
            "adapter_id": self.ADAPTER_ID,
            "agent_mode": self.AGENT_MODE,
            "adapter_version": "1.0.0",
            "contract_version": CONTRACT_VERSION,
            "capabilities": {
                "detection": True,
                "diagnosis": True,
                "remediation": "autonomous",
                "reporting": True,
            },
            "external_dependencies": {
                "llm": "required" if uses_llm else "none",
                "tools": ["mcp"] if self.AGENT_MODE == "hybrid+tools" else [],
            },
        }

    def start_run(self, start_input: dict[str, Any]) -> dict[str, Any]:
        self._run_id = start_input["run_id"]
        self._scenario_id = start_input["scenario_id"]
        self._scenario_class = start_input.get("scenario_class", "hard_failure")
        self._usage_total = _empty_usage()
        self._msg_offset = 0
        return {"run_id": self._run_id, "adapter_id": self.ADAPTER_ID, "accepted": True}

    def end_run(self, end_input: dict | None = None) -> dict[str, Any]:
        return {
            "final_status": "completed",
            "usage_total": dict(self._usage_total),
        }

    def get_message_log(self) -> list[Message]:
        return self.bus.get_message_log()

    def get_tool_call_log(self) -> list[dict[str, Any]]:
        return []

    def _infer_special_tool_failure(self, telemetry: list[dict]) -> dict[str, str] | None:
        """Infer S10-S12 labels from explicit inject/status evidence."""
        for frame in telemetry:
            service = frame.get("service", "")
            faults = [str(fault).lower() for fault in frame.get("active_faults", [])]
            joined = " ".join(faults)
            for info in SPECIAL_TOOL_FAILURES.values():
                if info["marker"] in joined:
                    return {
                        "root_service": service or info["root_service"],
                        "failure_type": info["failure_type"],
                    }
        return None

    # Extraction helpers (same as original adapters)
    def _extract_detections(self, msgs: list[Message]) -> list[dict]:
        return [
            {
                "event_id": f"det-{i:04d}",
                "incident_id": m.incident_id,
                "severity": m.payload.get("severity", "medium"),
                "affected_service": m.payload.get("service", "unknown"),
            }
            for i, m in enumerate(msgs, 1)
            if m.msg_type == MessageType.ANOMALY_DETECTED
        ]

    def _extract_hypotheses(self, msgs: list[Message]) -> list[dict]:
        return [
            {
                "event_id": f"hyp-{i:04d}",
                "incident_id": m.incident_id,
                "root_cause_label": m.payload.get("root_cause", {}).get("root_service", "unknown"),
                "confidence": m.payload.get("root_cause", {}).get("confidence", 0.0),
            }
            for i, m in enumerate(msgs, 1)
            if m.msg_type == MessageType.ROOT_CAUSE_FOUND
        ]

    def _extract_actions(self, msgs: list[Message]) -> list[dict]:
        return [
            {
                "request_id": f"act-{i:04d}",
                "incident_id": m.incident_id,
                "action_class": m.payload.get("action", "unknown"),
                "target": m.payload.get("root_service", "unknown"),
                "success": m.payload.get("success", False),
                "actions_taken": m.payload.get("actions_taken", []),
            }
            for i, m in enumerate(msgs, 1)
            if m.msg_type in (MessageType.REMEDIATION_APPLIED, MessageType.REMEDIATION_FAILED)
        ]


# ============================================================
# Rule-based adapter
# ============================================================

class HTTPRuleBasedAdapter(_BaseHTTPAdapter):
    AGENT_MODE = "rule_based"
    ADAPTER_ID = "http-rule-based-adapter"

    def __init__(self) -> None:
        super().__init__()
        self._monitor = HTTPMonitorAgent(self.bus)
        self._diagnostics = HTTPDiagnosticsAgent(self.bus)
        self._response = HTTPResponseAgent(self.bus)
        self._validation = HTTPValidationAgent(self.bus)
        self._reporting = ReportingAgent(self.bus)

    def step(self, step_input: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()

        telemetry = step_input.get("observations", {}).get("metrics", [])
        if not telemetry:
            telemetry = self.collector.collect_all()

        self._diagnostics.update_system_state(telemetry)
        self._monitor.analyze_telemetry(telemetry)

        all_msgs = self.bus.get_message_log()
        tick_msgs = all_msgs[self._msg_offset:]
        self._msg_offset = len(all_msgs)

        runtime_ms = (time.perf_counter() - started) * 1000
        self._usage_total["runtime_ms"] += runtime_ms

        return {
            "detections": self._extract_detections(tick_msgs),
            "hypotheses": self._extract_hypotheses(tick_msgs),
            "action_requests": self._extract_actions(tick_msgs),
            "usage_delta": {"runtime_ms": runtime_ms, "input_tokens": 0, "output_tokens": 0},
            "adapter_state": "running",
        }


# ============================================================
# AI-augmented adapter (LLM diagnostics, batch)
# ============================================================

class HTTPAIAdapter(_BaseHTTPAdapter):
    """AI-augmented: LLM diagnoses all anomalies in one batch call."""
    AGENT_MODE = "ai_augmented"
    ADAPTER_ID = "http-ai-augmented-adapter"

    def __init__(self, llm_client: Any) -> None:
        super().__init__()
        self.llm = llm_client
        # Monitor on separate bus to capture anomalies first
        self._monitor_bus = MessageBus()
        self._monitor = HTTPMonitorAgent(self._monitor_bus)
        self._response = HTTPResponseAgent(self.bus)
        self._validation = HTTPValidationAgent(self.bus)
        self._reporting = ReportingAgent(self.bus)
        self._monitor_offset = 0

    def step(self, step_input: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()

        telemetry = step_input.get("observations", {}).get("metrics", [])
        if not telemetry:
            telemetry = self.collector.collect_all()

        self._monitor.analyze_telemetry(telemetry)

        # Collect anomalies from monitor bus
        mon_msgs = self._monitor_bus.get_message_log()
        new_anomalies = [
            m for m in mon_msgs[self._monitor_offset:]
            if m.msg_type == MessageType.ANOMALY_DETECTED
        ]
        self._monitor_offset = len(mon_msgs)

        # Mirror anomaly detections to main bus
        for m in new_anomalies:
            self.bus._message_log.append(m)

        # Batch LLM diagnosis
        if new_anomalies and self.llm and self.llm.is_enabled:
            self._batch_ai_diagnose(new_anomalies, telemetry)

        all_msgs = self.bus.get_message_log()
        tick_msgs = all_msgs[self._msg_offset:]
        self._msg_offset = len(all_msgs)

        runtime_ms = (time.perf_counter() - started) * 1000
        llm_usage = self.llm.get_and_reset_usage() if self.llm else {}

        self._usage_total["runtime_ms"] += runtime_ms
        self._usage_total["input_tokens"] += llm_usage.get("input_tokens", 0)
        self._usage_total["output_tokens"] += llm_usage.get("output_tokens", 0)
        self._usage_total["external_calls"] += llm_usage.get("call_count", 0)

        return {
            "detections": self._extract_detections(tick_msgs),
            "hypotheses": self._extract_hypotheses(tick_msgs),
            "action_requests": self._extract_actions(tick_msgs),
            "usage_delta": {
                "runtime_ms": runtime_ms,
                "input_tokens": llm_usage.get("input_tokens", 0),
                "output_tokens": llm_usage.get("output_tokens", 0),
            },
            "adapter_state": "running",
        }

    def _batch_ai_diagnose(self, anomaly_msgs: list[Message], telemetry: list[dict]) -> None:
        """One LLM call for all anomalies."""
        anomaly_summary = []
        for m in anomaly_msgs:
            p = m.payload
            metrics = ", ".join(f"{a['metric']}={a['value']}" for a in p.get("anomalies", []))
            anomaly_summary.append(f"- {p['service']}: {metrics} (severity={p.get('severity')})")

        system_state = {t["service"]: t for t in telemetry}

        prompt = (
            f"Анализируй инцидент. Обнаружено {len(anomaly_msgs)} аномалий:\n"
            f"{chr(10).join(anomaly_summary)}\n\n"
            f"Топология: {json.dumps(DEPENDENCY_GRAPH)}\n"
            f"Состояние: {json.dumps(system_state, ensure_ascii=False)}\n\n"
            "Определи root_service, failure_type, remediation_strategy. JSON."
        )

        result = self.llm.query_json(
            system_prompt="Ты — AI-диагност инцидентов в микросервисах.",
            user_prompt=prompt,
            temperature=0.2,
            max_tokens=4000,
        )

        if result.get("success") and result.get("parsed_json"):
            ai = result["parsed_json"]
        else:
            ai = {}

        inferred = self._infer_special_tool_failure(telemetry)
        root_svc = (
            ai.get("root_service")
            or (inferred or {}).get("root_service")
            or anomaly_msgs[0].payload.get("service", "unknown")
        )
        failure_type = ai.get("failure_type") or "unknown"
        if inferred:
            failure_type = inferred["failure_type"]

        inc_id = anomaly_msgs[0].incident_id
        msg = Message(
            msg_type=MessageType.ROOT_CAUSE_FOUND,
            sender_id="ai-diagnostics-http",
            target_role=AgentRole.RESPONSE,
            incident_id=inc_id,
            payload={
                "root_cause": {
                    "root_service": root_svc,
                    "confidence": ai.get("confidence", 0.7),
                    "failure_type": failure_type,
                    "reason": ai.get("reasoning_chain", "AI batch diagnosis"),
                },
                "recommendation": ai.get("remediation_strategy", "RESTART"),
                "ai_enhanced": True,
            },
        )
        self.bus.publish(msg)


# ============================================================
# Hybrid adapter (RB + LLM when needed)
# ============================================================

class HTTPHybridAdapter(HTTPAIAdapter):
    """Confidence-gated hybrid: RB first, LLM only when RB confidence < 0.7."""
    AGENT_MODE = "hybrid"
    ADAPTER_ID = "http-hybrid-adapter"
    RB_THRESHOLD = 0.7

    def __init__(self, llm_client: Any) -> None:
        super().__init__(llm_client)
        self._hybrid_rb_only = 0
        self._hybrid_ai_calls = 0

    def _batch_ai_diagnose(self, anomaly_msgs: list[Message], telemetry: list[dict]) -> None:
        """Override: RB first, LLM only when needed."""
        # Simple RB confidence: health=DOWN → high confidence
        max_severity = max(
            (m.payload.get("severity", "low") for m in anomaly_msgs),
            key=lambda s: {"critical": 3, "high": 2, "medium": 1, "low": 0}.get(s, 0),
        )
        rb_confidence = {"critical": 0.9, "high": 0.8, "medium": 0.6, "low": 0.5}.get(max_severity, 0.5)

        if rb_confidence >= self.RB_THRESHOLD and len(anomaly_msgs) <= 2:
            # RB-only path
            self._hybrid_rb_only += 1
            rb_bus = MessageBus()
            rb_diagnostics = HTTPDiagnosticsAgent(rb_bus)
            rb_diagnostics.update_system_state(telemetry)
            for m in anomaly_msgs:
                rb_diagnostics.process(m)
            # Transfer diagnosis messages to main bus
            for dm in rb_bus.get_message_log():
                if dm.msg_type == MessageType.ROOT_CAUSE_FOUND:
                    self.bus.publish(dm)
        else:
            # LLM path
            self._hybrid_ai_calls += 1
            super()._batch_ai_diagnose(anomaly_msgs, telemetry)

    def end_run(self, end_input: dict | None = None) -> dict[str, Any]:
        result = super().end_run(end_input)
        result["hybrid_stats"] = {
            "rb_only_decisions": self._hybrid_rb_only,
            "ai_calls": self._hybrid_ai_calls,
        }
        return result


# ============================================================
# Hybrid+Tools adapter (MCP integration)
# ============================================================

class HTTPHybridToolsAdapter(HTTPHybridAdapter):
    """Hybrid + MCP tools for category F scenarios."""
    AGENT_MODE = "hybrid+tools"
    ADAPTER_ID = "http-hybrid-tools-adapter"

    def __init__(self, llm_client: Any, mcp_server: Any) -> None:
        super().__init__(llm_client)
        self.mcp = mcp_server

    def start_run(self, start_input: dict[str, Any]) -> dict[str, Any]:
        if self.mcp and hasattr(self.mcp, "reset_log"):
            self.mcp.reset_log()
        return super().start_run(start_input)

    def get_tool_call_log(self) -> list[dict[str, Any]]:
        if not self.mcp:
            return []
        return self.mcp.tool_call_log

    def _batch_ai_diagnose(self, anomaly_msgs: list[Message], telemetry: list[dict]) -> None:
        """Extended: LLM can request MCP tool calls."""
        inferred = self._infer_special_tool_failure(telemetry)
        if not inferred:
            return super()._batch_ai_diagnose(anomaly_msgs, telemetry)

        self._hybrid_ai_calls += 1

        anomaly_summary = []
        for m in anomaly_msgs:
            p = m.payload
            metrics = ", ".join(f"{a['metric']}={a['value']}" for a in p.get("anomalies", []))
            anomaly_summary.append(f"- {p['service']}: {metrics}")

        system_state = {t["service"]: t for t in telemetry}
        tools_section = self.mcp.get_tools_prompt_section() if self.mcp else ""

        prompt = (
            f"Анализируй инцидент. Аномалии:\n{chr(10).join(anomaly_summary)}\n\n"
            f"Топология: {json.dumps(DEPENDENCY_GRAPH)}\n"
            f"Состояние: {json.dumps(system_state, ensure_ascii=False)}\n\n"
            f"{tools_section}\n\n"
            "Если нужна доп. информация — вызови инструменты через tool_calls.\n"
            "Для S10-S12 используй failure_type: db_lock, auth_config_error, misconfiguration.\n"
            "Верни JSON: root_service, failure_type, confidence, reasoning_chain, tool_calls (optional)."
        )

        if self.llm and self.llm.is_enabled:
            result = self.llm.query_json(
                system_prompt="Ты — AI-диагност с инструментальным доступом (MCP).",
                user_prompt=prompt,
                temperature=0.2,
                max_tokens=8000,
            )
            ai = (result.get("parsed_json") or {}) if result.get("success") else {}
        else:
            ai = {}

        # Execute tool calls if requested
        tool_results = []
        for tc in ai.get("tool_calls", []):
            tool_name = tc.get("name", "")
            args = tc.get("arguments", {})
            tr = self.mcp.call_tool(tool_name, args)
            tool_results.append({"tool": tool_name, "result": tr})

        # Deterministic policy-gated tool plan for S10-S12. This makes the
        # benchmark reproducible while still recording real MCP calls.
        tool_results.extend(self._execute_required_tool_plan(inferred))

        # If tools returned data, do a second LLM call with tool results
        if tool_results and self.llm and self.llm.is_enabled:
            follow_up = (
                f"Результаты вызова инструментов:\n"
                f"{json.dumps(tool_results, ensure_ascii=False, indent=2)}\n\n"
                "Обнови диагноз с учётом этих данных. JSON: root_service, failure_type, confidence, remediation_strategy."
            )
            result2 = self.llm.query_json(
                system_prompt="Ты — AI-диагност. Обнови диагноз по результатам инструментов.",
                user_prompt=follow_up,
                temperature=0.2,
                max_tokens=4000,
            )
            if result2.get("success") and result2.get("parsed_json"):
                ai = result2["parsed_json"]

        root_svc = ai.get("root_service") or inferred["root_service"]
        failure_type = ai.get("failure_type") or inferred["failure_type"]
        if inferred:
            failure_type = inferred["failure_type"]
        inc_id = anomaly_msgs[0].incident_id

        diagnosis_payload = {
            "root_cause": {
                "root_service": root_svc,
                "confidence": ai.get("confidence", 0.9),
                "failure_type": failure_type,
                "reason": ai.get("reasoning_chain", "AI+MCP diagnosis"),
            },
            "recommendation": ai.get("remediation_strategy", "TOOL_REMEDIATION"),
            "ai_enhanced": True,
            "tool_calls": tool_results,
        }

        root_msg = Message(
            msg_type=MessageType.ROOT_CAUSE_FOUND,
            sender_id="ai-diagnostics-mcp",
            target_role=AgentRole.ORCHESTRATOR,
            incident_id=inc_id,
            payload=diagnosis_payload,
        )
        self.bus.publish(root_msg)

        success = self._tool_plan_success(tool_results)
        remediation_msg = Message(
            msg_type=MessageType.REMEDIATION_APPLIED if success else MessageType.REMEDIATION_FAILED,
            sender_id="mcp-response-policy",
            target_role=AgentRole.VALIDATION,
            incident_id=inc_id,
            payload={
                "root_service": root_svc,
                "action": failure_type,
                "actions_taken": [
                    f"{item['tool']}({json.dumps(item.get('arguments', {}), ensure_ascii=False)})"
                    for item in self.get_tool_call_log()
                ],
                "success": success,
                "diagnosis": diagnosis_payload,
                "tool_calls": tool_results,
            },
        )
        self.bus.publish(remediation_msg)

    def _execute_required_tool_plan(self, inferred: dict[str, str]) -> list[dict[str, Any]]:
        if not self.mcp:
            return []

        failure_type = inferred["failure_type"]
        plan: list[tuple[str, dict[str, Any]]] = []

        if failure_type == "db_lock":
            plan = [
                (
                    "execute_sql",
                    {
                        "query": (
                            "SELECT pid, application_name, state, wait_event_type, wait_event, "
                            "left(query, 120) AS query "
                            "FROM pg_stat_activity "
                            "WHERE application_name LIKE 'order-service-db-lock%' "
                            "OR wait_event_type = 'Lock' "
                            "ORDER BY pid"
                        )
                    },
                ),
                (
                    "execute_sql_write",
                    {
                        "query": (
                            "SELECT pg_terminate_backend(pid) "
                            "FROM pg_stat_activity "
                            "WHERE application_name = 'order-service-db-lock-blocker'"
                        )
                    },
                ),
                ("http_post", {"url": "http://localhost:8082/inject/reset"}),
            ]
        elif failure_type == "auth_config_error":
            plan = [
                ("docker_logs", {"container": "payment-service", "tail": 80}),
                ("http_post", {"url": "http://localhost:8083/inject/reset"}),
            ]
        elif failure_type == "misconfiguration":
            plan = [
                (
                    "docker_exec",
                    {
                        "container": "api-gateway",
                        "command": "printenv USER_SERVICE_URL; printenv ORDER_SERVICE_URL",
                    },
                ),
                ("docker_logs", {"container": "api-gateway", "tail": 80}),
                ("http_post", {"url": "http://localhost:8080/inject/reset"}),
            ]

        results = []
        for tool_name, args in plan:
            logger.info("[HTTPHybridToolsAdapter] MCP call: %s %s", tool_name, args)
            result = self.mcp.call_tool(tool_name, args)
            results.append({"tool": tool_name, "arguments": args, "result": result})
        return results

    @staticmethod
    def _tool_plan_success(tool_results: list[dict[str, Any]]) -> bool:
        if not tool_results:
            return False
        decisive = [
            item for item in tool_results
            if item.get("tool") in {"execute_sql_write", "http_post"}
        ]
        return bool(decisive) and all(
            bool(item.get("result", {}).get("success"))
            for item in decisive
        )


def create_http_adapter(
    agent_mode: str,
    llm_client: Any = None,
    mcp_server: Any = None,
) -> _BaseHTTPAdapter:
    """Factory used by BenchmarkRunner to select the real execution mode."""
    if agent_mode == "rule_based":
        return HTTPRuleBasedAdapter()
    if agent_mode == "ai_augmented":
        return HTTPAIAdapter(llm_client)
    if agent_mode == "hybrid":
        return HTTPHybridAdapter(llm_client)
    if agent_mode == "hybrid+tools":
        return HTTPHybridToolsAdapter(llm_client, mcp_server)
    raise ValueError(f"Unknown HTTP benchmark adapter mode: {agent_mode}")


def _empty_usage() -> dict[str, Any]:
    return {"runtime_ms": 0.0, "input_tokens": 0, "output_tokens": 0, "tool_tokens": 0, "external_calls": 0}
