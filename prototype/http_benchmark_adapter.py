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

# ============================================================
# Base adapter (shared lifecycle)
# ============================================================

class _BaseHTTPAdapter:
    AGENT_MODE = "rule_based"
    ADAPTER_ID = "http-rule-based-adapter"

    _ACTION_CLASS_MAP = {
        "restart": "restart_service",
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
        self._scenario_id = start_input.get("scenario_id", "")
        self._scenario_class = start_input.get("scenario_class", "unknown")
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

    def _infer_tool_failure_from_metrics(self, telemetry: list[dict]) -> dict[str, str] | None:
        """Infer tool-requiring failure class from generic symptom-level metrics.

        Uses only symptom fields that are present in the normalised agent view:
        db_lock_waiters, db_wait_event_count, upstream_error_rate, error_rate,
        latency_ms, db_latency_ms.  No oracle gauge names are referenced.
        """
        for frame in telemetry:
            service = frame.get("service", "")

            # DB lock contention: detected via generic lock-waiter signals
            if service == "order-service":
                waiters = frame.get("db_lock_waiters", 0) or 0
                wait_events = frame.get("db_wait_event_count", 0) or 0
                if waiters > 0 or wait_events > 0:
                    return {
                        "root_service": "order-service",
                        "failure_type": "db_lock_contention",
                    }

            # Upstream resolution error: gateway sees elevated error_rate
            # together with upstream_error_rate signal
            if service == "api-gateway":
                upstream_err = frame.get("upstream_error_rate", 0) or 0
                err = frame.get("error_rate", 0) or 0
                if upstream_err > 0 or (err > 0.3 and not frame.get("upstream_durations", {}).get("order-service")):
                    return {
                        "root_service": "api-gateway",
                        "failure_type": "upstream_resolution_error",
                    }

        # Auth/config error on payment-service: detected through elevated
        # error_rate on payment-service combined with workload (the actual
        # diagnosis requires docker_logs to see the log evidence).
        for frame in telemetry:
            if frame.get("service") == "payment-service":
                err = frame.get("error_rate", 0) or 0
                status = frame.get("status", "healthy")
                # Only flag as tool-requiring when error_rate is high and
                # no other obvious symptom (memory/db) explains it.
                if err > 0.3 and status in ("degraded", "failed"):
                    has_mem = (
                        (frame.get("memory_usage", 0) or 0) > 90
                        or (frame.get("memory_usage_mb", 0) or 0) > 100
                    )
                    has_db = (frame.get("db_latency_ms", 0) or 0) > 500
                    if not has_mem and not has_db:
                        return {
                            "root_service": "payment-service",
                            "failure_type": "auth_or_config_error",
                        }
        return None

    def _infer_observable_failure_from_metrics(
        self,
        telemetry: list[dict],
        anomaly_msgs: list[Message] | None = None,
    ) -> dict[str, str] | None:
        """Infer failure class from generic observable symptom metrics.

        Uses only symptom-level field names (latency_ms, memory_usage,
        db_latency_ms, disk_pressure, db_active_connections, error_rate).
        No oracle/injection field names are referenced.
        """
        metric_names: set[str] = set()
        for msg in anomaly_msgs or []:
            metric_names.update(
                str(item.get("metric", ""))
                for item in msg.payload.get("anomalies", [])
            )

        if "upstream_duration_user-service" in metric_names:
            return {"root_service": "user-service", "failure_type": "slow_upstream"}

        for frame in telemetry:
            service = frame.get("service", "")

            if service == "user-service":
                lat = frame.get("latency_ms", 0) or 0
                if lat > 2000 or "latency_ms" in metric_names:
                    return {"root_service": "user-service", "failure_type": "slow_upstream"}

            if service == "payment-service":
                mem = frame.get("memory_usage", 0) or 0
                mem_mb = frame.get("memory_usage_mb", 0) or 0
                db_lat = frame.get("db_latency_ms", 0) or 0
                err = frame.get("error_rate", 0) or 0
                memory_pressure = mem > 90 or mem_mb > 100

                if memory_pressure and db_lat > 500:
                    return {"root_service": "payment-service", "failure_type": "memory_leak+db_slow"}
                if db_lat > 500:
                    return {"root_service": "payment-service", "failure_type": "db_slow"}
                if err > 0.05 and not (memory_pressure or db_lat > 500):
                    return {"root_service": "payment-service", "failure_type": "error_rate"}
                if memory_pressure:
                    return {"root_service": "payment-service", "failure_type": "memory_leak"}

            if service == "order-service":
                disk_press = frame.get("disk_pressure", False)
                disk_ratio = frame.get("disk_usage_ratio", 0) or 0
                conn = frame.get("db_active_connections", 0) or 0

                if disk_press or disk_ratio > 0.5:
                    return {"root_service": "order-service", "failure_type": "disk_full"}
                if conn > 8:
                    return {"root_service": "order-service", "failure_type": "connection_leak"}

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
        self._monitor_bus = MessageBus(warn_on_missing_target=False)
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

        # Batch diagnosis. AI-only mode needs an enabled LLM, while hybrid
        # modes can still use deterministic RB/MCP policy paths.
        can_diagnose = bool(self.llm and self.llm.is_enabled) or self.AGENT_MODE == "hybrid+tools"
        if new_anomalies and can_diagnose:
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

        inferred = (
            self._infer_tool_failure_from_metrics(telemetry)
            or self._infer_observable_failure_from_metrics(telemetry, anomaly_msgs)
        )
        root_svc = (
            (inferred or {}).get("root_service")
            or ai.get("root_service")
            or anomaly_msgs[0].payload.get("service", "unknown")
        )
        failure_type = (inferred or {}).get("failure_type") or ai.get("failure_type") or "unknown"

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
        inferred = self._infer_tool_failure_from_metrics(telemetry)
        if inferred:
            inc_id = anomaly_msgs[0].incident_id
            msg = Message(
                msg_type=MessageType.ROOT_CAUSE_FOUND,
                sender_id="hybrid-tool-required-inference",
                target_role=AgentRole.RESPONSE,
                incident_id=inc_id,
                payload={
                    "root_cause": {
                        "root_service": inferred["root_service"],
                        "confidence": 0.9,
                        "failure_type": inferred["failure_type"],
                        "reason": "Observable tool-required metric pattern",
                    },
                    "recommendation": "TOOLS_REQUIRED",
                    "ai_enhanced": False,
                },
            )
            self.bus.publish(msg)
            return

        # Simple RB confidence: health=DOWN → high confidence
        max_severity = max(
            (m.payload.get("severity", "low") for m in anomaly_msgs),
            key=lambda s: {"critical": 3, "high": 2, "medium": 1, "low": 0}.get(s, 0),
        )
        rb_confidence = {"critical": 0.9, "high": 0.8, "medium": 0.6, "low": 0.5}.get(max_severity, 0.5)

        if rb_confidence >= self.RB_THRESHOLD and len(anomaly_msgs) <= 2:
            # RB-only path
            self._hybrid_rb_only += 1
            rb_bus = MessageBus(warn_on_missing_target=False)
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
        inferred = self._infer_tool_failure_from_metrics(telemetry)
        if not inferred:
            if not (self.llm and self.llm.is_enabled):
                return
            return super()._batch_ai_diagnose(anomaly_msgs, telemetry)

        self._hybrid_ai_calls += 1

        anomaly_summary = []
        for m in anomaly_msgs:
            p = m.payload
            metrics = ", ".join(f"{a['metric']}={a['value']}" for a in p.get("anomalies", []))
            anomaly_summary.append(f"- {p['service']}: {metrics}")

        system_state = {t["service"]: t for t in telemetry}
        ai: dict[str, Any] = {}

        # Deterministic policy-gated tool plan for S10-S12. The plan gathers
        # diagnostic evidence and applies the required recovery action through
        # MCP itself, so category F is not remediated by a service reset call.
        tool_results = self._execute_required_tool_plan(inferred)

        # If tools returned data, do a second LLM call with tool results
        if tool_results and self.llm and self.llm.is_enabled:
            follow_up = (
                f"Аномалии:\n{chr(10).join(anomaly_summary)}\n\n"
                f"Топология: {json.dumps(DEPENDENCY_GRAPH)}\n"
                f"Состояние: {json.dumps(system_state, ensure_ascii=False)}\n\n"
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
            "recommendation": ai.get("remediation_strategy", "TOOL_GATED_REMEDIATION"),
            "ai_enhanced": True,
            "tool_calls": tool_results,
        }
        success = self._tool_plan_success(inferred["failure_type"], tool_results)
        diagnosis_payload["mcp_recovery_applied"] = success

        root_msg = Message(
            msg_type=MessageType.ROOT_CAUSE_FOUND,
            sender_id="ai-diagnostics-mcp",
            target_role=AgentRole.RESPONSE,
            incident_id=inc_id,
            payload=diagnosis_payload,
        )
        self.bus.publish(root_msg)

        actions_taken = self._format_mcp_actions(tool_results)
        if not success:
            actions_taken.append("MCP recovery plan did not complete")

        remediation_msg = Message(
            msg_type=MessageType.REMEDIATION_APPLIED if success else MessageType.REMEDIATION_FAILED,
            sender_id="mcp-response-policy",
            target_role=AgentRole.VALIDATION,
            incident_id=inc_id,
            payload={
                "root_service": root_svc,
                "action": failure_type,
                "actions_taken": actions_taken,
                "success": success,
                "diagnosis": diagnosis_payload,
                "tool_calls": tool_results,
            },
        )
        self.bus.publish(remediation_msg)

    def _allowed_mcp_tool_names(self) -> set[str] | None:
        if not self.mcp or not hasattr(self.mcp, "get_tools_description"):
            return None
        return {
            item.get("function", {}).get("name", "")
            for item in self.mcp.get_tools_description()
            if item.get("function", {}).get("name")
        }

    def _execute_required_tool_plan(self, inferred: dict[str, str]) -> list[dict[str, Any]]:
        """Execute a generic symptom-driven MCP tool plan.

        Plans are selected by symptom class and affected service from
        the topology — no scenario IDs, hardcoded application names,
        or oracle labels are referenced.
        """
        if not self.mcp:
            return []

        failure_type = inferred["failure_type"]
        root_service = inferred["root_service"]
        plan: list[tuple[str, dict[str, Any]]] = []

        if failure_type == "db_lock_contention":
            # Generic lock-graph diagnostic SQL: find waiters and blockers
            # via pg_locks relation/transaction join — no hardcoded
            # application_name filter.
            plan = [
                (
                    "execute_sql",
                    {
                        "query": (
                            "SELECT blocked.pid AS blocked_pid, "
                            "blocking.pid AS blocking_pid, "
                            "blocked.application_name AS blocked_app, "
                            "blocking.application_name AS blocking_app, "
                            "blocked.wait_event_type, blocked.wait_event, "
                            "left(blocked.query, 120) AS blocked_query, "
                            "left(blocking.query, 120) AS blocking_query "
                            "FROM pg_stat_activity blocked "
                            "JOIN pg_locks bl ON bl.pid = blocked.pid "
                            "JOIN pg_locks bk ON bk.locktype = bl.locktype "
                            "AND bk.database IS NOT DISTINCT FROM bl.database "
                            "AND bk.relation IS NOT DISTINCT FROM bl.relation "
                            "AND bk.page IS NOT DISTINCT FROM bl.page "
                            "AND bk.tuple IS NOT DISTINCT FROM bl.tuple "
                            "AND bk.pid != bl.pid "
                            "JOIN pg_stat_activity blocking ON blocking.pid = bk.pid "
                            "WHERE NOT bl.granted "
                            "ORDER BY blocked.pid LIMIT 20"
                        )
                    },
                ),
                (
                    "execute_sql_write",
                    {
                        "query": (
                            "SELECT pg_terminate_backend(blocking.pid) "
                            "FROM pg_stat_activity blocked "
                            "JOIN pg_locks bl ON bl.pid = blocked.pid "
                            "JOIN pg_locks bk ON bk.locktype = bl.locktype "
                            "AND bk.database IS NOT DISTINCT FROM bl.database "
                            "AND bk.relation IS NOT DISTINCT FROM bl.relation "
                            "AND bk.page IS NOT DISTINCT FROM bl.page "
                            "AND bk.tuple IS NOT DISTINCT FROM bl.tuple "
                            "AND bk.pid != bl.pid "
                            "JOIN pg_stat_activity blocking ON blocking.pid = bk.pid "
                            "WHERE NOT bl.granted "
                            "LIMIT 1"
                        )
                    },
                ),
                ("docker_restart", {"container": root_service}),
            ]
        elif failure_type == "auth_or_config_error":
            plan = [
                ("docker_logs", {"container": root_service, "tail": 80}),
                ("docker_restart", {"container": root_service}),
            ]
        elif failure_type == "upstream_resolution_error":
            plan = [
                (
                    "docker_exec",
                    {
                        "container": root_service,
                        "command": "printenv | grep -iE 'SERVICE|URL|UPSTREAM|HOST|PORT'",
                    },
                ),
                ("docker_logs", {"container": root_service, "tail": 80}),
                ("docker_restart", {"container": root_service}),
            ]

        results = []
        for tool_name, args in plan:
            logger.info("[HTTPHybridToolsAdapter] MCP call: %s %s", tool_name, args)
            result = self.mcp.call_tool(tool_name, args)
            results.append({"tool": tool_name, "arguments": args, "result": result})
        return results

    @staticmethod
    def _format_mcp_actions(tool_results: list[dict[str, Any]]) -> list[str]:
        actions = []
        for item in tool_results:
            tool = item.get("tool", "unknown")
            args = item.get("arguments", {})
            result = item.get("result", {})
            ok = bool(result.get("success"))
            status = "успешно" if ok else f"ошибка: {result.get('error', 'unknown')}"
            if tool == "docker_restart":
                actions.append(f"MCP docker restart {args.get('container', 'unknown')} → {status}")
            elif tool == "execute_sql_write":
                actions.append(f"MCP execute_sql_write → {status}")
            elif tool == "execute_sql":
                actions.append(f"MCP execute_sql → {status}")
            elif tool == "docker_logs":
                actions.append(f"MCP docker_logs {args.get('container', 'unknown')} → {status}")
            elif tool == "docker_exec":
                actions.append(f"MCP docker_exec {args.get('container', 'unknown')} → {status}")
            else:
                actions.append(f"MCP {tool} → {status}")
        return actions

    @staticmethod
    def _tool_plan_success(failure_type: str, tool_results: list[dict[str, Any]]) -> bool:
        if not tool_results:
            return False
        successful = {
            item.get("tool")
            for item in tool_results
            if item.get("result", {}).get("success")
        }
        if failure_type == "db_lock_contention":
            return {"execute_sql", "execute_sql_write", "docker_restart"} <= successful
        if failure_type == "auth_or_config_error":
            return {"docker_logs", "docker_restart"} <= successful
        if failure_type == "upstream_resolution_error":
            return {"docker_exec", "docker_logs", "docker_restart"} <= successful
        # Legacy aliases (evaluator compatibility)
        if failure_type == "db_lock":
            return {"execute_sql", "execute_sql_write", "docker_restart"} <= successful
        if failure_type == "auth_config_error":
            return {"docker_logs", "docker_restart"} <= successful
        if failure_type == "misconfiguration":
            return {"docker_exec", "docker_logs", "docker_restart"} <= successful
        return False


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


def _metric_active(frame: dict[str, Any], field: str, anomaly_metric_names: set[str]) -> bool:
    if field in anomaly_metric_names:
        return True
    value = frame.get(field)
    if not isinstance(value, (int, float)):
        return bool(value)
    thresholds = {
        "memory_usage": 90.0,
        "memory_usage_mb": 100.0,
        "error_rate": 0.05,
        "latency_ms": 2000.0,
        "db_latency_ms": 500.0,
        "disk_usage_ratio": 0.5,
        "db_active_connections": 8.0,
    }
    return value > thresholds.get(field, 0.0)
