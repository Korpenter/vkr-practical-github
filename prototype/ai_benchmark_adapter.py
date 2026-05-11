"""
Benchmark adapters for AI-augmented and Hybrid agent modes.

OPTIMIZED: Batch LLM calls — one diagnostic LLM call per tick
(all anomalies batched into a single prompt) instead of N separate calls.
This reduces AI run time from ~5min to ~30s for complex scenarios.

AIBenchmarkAdapter:
  - Monitor (rule-based) → Batch AIDiagnostics (1 LLM call) → Response → Validation → Reporting (rule-based)

HybridBenchmarkAdapter:
  - Monitor (rule-based) → Batch AIDiagnostics (1 LLM call) → Response → Validation → AIReporting (1 LLM call)
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from agents.ai_diagnostics import AIDiagnosticsAgent
from agents.ai_reporting import AIReportingAgent
from agents.base import Agent, AgentRole
from agents.diagnostics import DiagnosticsAgent
from agents.monitor import MonitorAgent
from agents.reporting import ReportingAgent
from agents.response import ResponseAgent
from agents.validation import ValidationAgent
from ai.llm_client import LLMClient
from environment.message_bus import Message, MessageBus, MessageType
from environment.service_graph import ServiceGraph, ServiceStatus


CONTRACT_VERSION = "adapter-draft-0.1"

# --- Batch diagnostics system prompt (v2 — Phase 4 optimized) ---
BATCH_DIAGNOSTICS_SYSTEM_PROMPT = """Ты — AI-агент диагностики инцидентов в распределённой микросервисной системе.
Тебе предоставлены ВСЕ аномалии, обнаруженные за один цикл мониторинга.

## Инструкция по диагностике (chain-of-thought)

Рассуждай пошагово:

Шаг 1. КЛАССИФИКАЦИЯ АНОМАЛИЙ
- Для каждого аномального сервиса определи тип отказа по метрикам:
  • crash: error_rate≈1.0, latency=0 или очень низкая
  • cpu_overload: cpu_usage>90%, latency сильно выросла
  • memory_leak: memory_usage>95%, latency умеренно выросла
  • network_partition: error_rate>0.8, latency>10000ms
  • queue_overload: latency выросла в 8-12x, error_rate 0.25-0.45, cpu и memory тоже повышены
  • dependency_misconfig: error_rate умеренно повышен (0.15-0.35), метрики в остальном НОРМАЛЬНЫЕ, cpu/memory в норме — это конфигурационная проблема, НЕ ресурсная
  • semantic_failure: сервис HEALTHY по статусу, но error_rate слегка повышен (0.03-0.10), метрики почти нормальные — сервис выдаёт неверные данные

Шаг 2. АНАЛИЗ ЗАВИСИМОСТЕЙ
- Посмотри на топологию: какой сервис является upstream (от которого зависят другие)?
- Если несколько сервисов деградированы, проверь: есть ли общий upstream?
- ВАЖНО: сервис с НАИБОЛЕЕ МЯГКИМИ аномалиями может быть первопричиной (dependency_misconfig, semantic_failure), а сервисы с яркими аномалиями — следствие каскада.

Шаг 3. ПРОВЕРКА НЕСКОЛЬКИХ КОРНЕВЫХ ПРИЧИН
- Если аномальные сервисы НЕ связаны через общий dependency path — рассмотри НЕСКОЛЬКО НЕЗАВИСИМЫХ инцидентов.
- Если >3 аномальных сервисов в разных поддеревьях графа → вероятно multi-incident.

Шаг 4. ФОРМИРОВАНИЕ ДИАГНОЗА

## Правила
- Используй ТОЛЬКО данные из предоставленной телеметрии и топологии.
- НЕ придумывай сервисы, которых нет в данных.
- root_service ДОЛЖЕН быть одним из имён сервисов из телеметрии.

## Формат ответа (строго JSON)
{
    "root_services": [
        {
            "root_service": "имя сервиса-первопричины",
            "confidence": 0.0-1.0,
            "failure_type": "crash|memory_leak|cpu_overload|network_partition|queue_overload|dependency_misconfig|semantic_failure|unknown",
            "reasoning": "почему именно этот сервис является первопричиной"
        }
    ],
    "root_service": "имя основного сервиса-первопричины (первый из root_services)",
    "confidence": 0.0-1.0,
    "reasoning_chain": "полное пошаговое объяснение диагностики по шагам 1-4",
    "cascade_path": ["сервис1", "сервис2", "..."],
    "failure_type": "тип отказа основной первопричины",
    "remediation_strategy": "RESTART|SCALE|ISOLATE|ROLLBACK|INVESTIGATE",
    "remediation_details": "подробное описание рекомендуемых действий",
    "risk_assessment": "low|medium|high|critical",
    "multi_incident": false
}

Если обнаружено НЕСКОЛЬКО независимых корневых причин, установи multi_incident=true и включи все в root_services."""


class _BaseBenchmarkAdapter:
    """
    Shared logic for all benchmark adapters.

    Subclasses set up specific agent pipelines but share the same
    describe/start_run/step/end_run lifecycle and extraction methods.
    """

    # Agent mode string — overridden by subclasses
    AGENT_MODE: str = "rule_based"
    ADAPTER_ID: str = "prototype-rule-based-adapter"

    # Map prototype action names → canonical benchmark action classes
    _ACTION_CLASS_MAP: dict[str, str] = {
        "restart": "restart_service",
        "scale": "scale_service",
        "isolate": "isolate_service",
        "rollback": "rollback_config",
        "investigate": "request_human",
    }

    def __init__(self, service_graph: ServiceGraph) -> None:
        self.service_graph = service_graph
        self.bus = MessageBus()
        self._run_id = ""
        self._scenario_id = ""
        self._scenario_class = "hard_failure"
        self._bindings: dict[str, str] = {}
        self._concrete_to_role: dict[str, str] = {}
        self._usage_total = _empty_usage()
        self._msg_offset = 0

    # --- Agents (set by subclasses) ---
    @property
    def monitor(self) -> MonitorAgent:
        raise NotImplementedError

    @property
    def _all_agents(self) -> list:
        raise NotImplementedError

    # --- Lifecycle ---

    def describe(self) -> dict[str, Any]:
        uses_llm = self.AGENT_MODE != "rule_based"
        return {
            "adapter_id": self.ADAPTER_ID,
            "agent_mode": self.AGENT_MODE,
            "adapter_version": "0.3.0",
            "contract_version": CONTRACT_VERSION,
            "capabilities": {
                "detection": True,
                "diagnosis": True,
                "remediation": "autonomous",
                "reporting": True,
            },
            "inputs_supported": ["metrics", "events", "action_feedback"],
            "external_dependencies": {
                "llm": "required" if uses_llm else "none",
                "tools": [],
            },
            "usage_accounting": {
                "tokens_available": True,
                "runtime_available": True,
            },
            "determinism_scope": "seeded" if not uses_llm else "llm_dependent",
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
        self._usage_total = _empty_usage()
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

        # Extract only messages generated during this tick
        all_messages = self.bus.get_message_log()
        tick_messages = all_messages[self._msg_offset:]
        self._msg_offset = len(all_messages)

        # Collect LLM usage from this tick (if any)
        llm_usage = self._collect_llm_usage_delta()

        self._usage_total["runtime_ms"] += runtime_ms
        self._usage_total["input_tokens"] += llm_usage["input_tokens"]
        self._usage_total["output_tokens"] += llm_usage["output_tokens"]
        self._usage_total["tool_tokens"] += llm_usage["tool_tokens"]
        self._usage_total["external_calls"] += llm_usage["external_calls"]

        return {
            "detections": self._extract_detections(tick_messages),
            "hypotheses": self._extract_hypotheses(tick_messages),
            "action_requests": self._extract_actions(tick_messages),
            "report_fragments": self._extract_report_fragments(tick_messages),
            "usage_delta": {
                "runtime_ms": runtime_ms,
                **llm_usage,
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
        for agent in self._all_agents:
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

    # --- LLM usage tracking (override in subclasses) ---

    def _collect_llm_usage_delta(self) -> dict[str, int]:
        """Collect LLM usage delta since last call. Subclasses override."""
        return {"input_tokens": 0, "output_tokens": 0, "tool_tokens": 0, "external_calls": 0}

    # --- Extraction helpers ---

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


# ---------------------------------------------------------------------------
# AIBenchmarkAdapter — ai_augmented mode (BATCH optimized)
# ---------------------------------------------------------------------------

class AIBenchmarkAdapter(_BaseBenchmarkAdapter):
    """
    AI-augmented benchmark adapter with BATCH LLM calls.

    Pipeline per tick:
      1. Monitor detects anomalies (rule-based, no LLM)
      2. All anomalies batched into ONE LLM diagnostic call
      3. Single diagnosis → Response → Validation → Reporting (rule-based)

    This reduces LLM calls from N-per-tick to 1-per-tick.
    """

    AGENT_MODE = "ai_augmented"
    ADAPTER_ID = "prototype-ai-augmented-adapter"

    def __init__(self, service_graph: ServiceGraph, llm: LLMClient) -> None:
        super().__init__(service_graph)
        self.llm = llm

        # Monitor — detects anomalies. We use a SEPARATE bus to capture
        # anomalies without triggering the downstream agent chain.
        self._monitor_bus = MessageBus()
        self._monitor = MonitorAgent(self._monitor_bus)

        # Downstream agents share the main bus for normal message flow
        self._response = ResponseAgent(self.bus, self.service_graph)
        self._validation = ValidationAgent(self.bus, self.service_graph)
        self._reporting = ReportingAgent(self.bus)

    @property
    def monitor(self) -> MonitorAgent:
        return self._monitor

    @property
    def _all_agents(self) -> list:
        return [self._monitor, self._response, self._validation, self._reporting]

    def step(self, step_input: dict[str, Any]) -> dict[str, Any]:
        """
        Batch-optimized step:
        1. Run monitor on separate bus → collect anomalies
        2. If anomalies: ONE batch LLM call for diagnosis
        3. Inject synthetic ROOT_CAUSE_FOUND into main bus → triggers Response chain
        """
        started = time.perf_counter()
        telemetry = step_input.get("observations", {}).get("metrics", [])

        # Step 1: Detect anomalies on separate bus (no cascading LLM calls)
        self._monitor.analyze_telemetry(telemetry)

        # Collect anomaly messages from monitor bus
        monitor_messages = self._monitor_bus.get_message_log()
        tick_anomaly_messages = monitor_messages[self._msg_offset:]

        anomalies_batch: list[dict[str, Any]] = []
        anomaly_incident_ids: list[str] = []
        for msg in tick_anomaly_messages:
            if msg.msg_type == MessageType.ANOMALY_DETECTED:
                anomalies_batch.append({
                    "service": msg.payload.get("service", "unknown"),
                    "anomalies": msg.payload.get("anomalies", []),
                    "severity": msg.payload.get("severity", "low"),
                    "incident_id": msg.incident_id,
                })
                anomaly_incident_ids.append(msg.incident_id)

        # Also mirror anomaly detections to main bus for extraction
        for msg in tick_anomaly_messages:
            if msg.msg_type == MessageType.ANOMALY_DETECTED:
                self.bus._message_log.append(msg)

        self._msg_offset = len(monitor_messages)

        # Step 2: Batch LLM diagnostic (one call for ALL anomalies)
        if anomalies_batch:
            batch_diagnosis = self._batch_ai_diagnosis(anomalies_batch)
            # Step 3: Inject single ROOT_CAUSE_FOUND → triggers Response → Validation → Reporting
            self._inject_diagnosis(batch_diagnosis, anomaly_incident_ids)

        runtime_ms = (time.perf_counter() - started) * 1000

        # Extract messages from main bus for this tick
        all_main_messages = self.bus.get_message_log()
        # We need to find the new messages added during this step
        # The anomaly messages were mirrored + diagnosis chain messages
        tick_messages = all_main_messages

        llm_usage = self._collect_llm_usage_delta()

        self._usage_total["runtime_ms"] += runtime_ms
        self._usage_total["input_tokens"] += llm_usage["input_tokens"]
        self._usage_total["output_tokens"] += llm_usage["output_tokens"]
        self._usage_total["tool_tokens"] += llm_usage["tool_tokens"]
        self._usage_total["external_calls"] += llm_usage["external_calls"]

        return {
            "detections": self._extract_detections(tick_messages),
            "hypotheses": self._extract_hypotheses(tick_messages),
            "action_requests": self._extract_actions(tick_messages),
            "report_fragments": self._extract_report_fragments(tick_messages),
            "usage_delta": {
                "runtime_ms": runtime_ms,
                **llm_usage,
            },
            "adapter_state": "running",
            "errors": [],
        }

    # JSON Schema for OpenRouter structured outputs
    _DIAGNOSIS_SCHEMA = {
        "name": "diagnosis",
        "schema": {
            "type": "object",
            "properties": {
                "root_services": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "root_service": {"type": "string"},
                            "confidence": {"type": "number"},
                            "failure_type": {"type": "string"},
                            "reasoning": {"type": "string"},
                        },
                        "required": ["root_service", "confidence", "failure_type", "reasoning"],
                        "additionalProperties": False,
                    },
                },
                "root_service": {"type": "string"},
                "confidence": {"type": "number"},
                "reasoning_chain": {"type": "string"},
                "cascade_path": {"type": "array", "items": {"type": "string"}},
                "failure_type": {"type": "string"},
                "remediation_strategy": {"type": "string"},
                "remediation_details": {"type": "string"},
                "risk_assessment": {"type": "string"},
                "multi_incident": {"type": "boolean"},
            },
            "required": [
                "root_services", "root_service", "confidence",
                "reasoning_chain", "cascade_path", "failure_type",
                "remediation_strategy", "remediation_details",
                "risk_assessment", "multi_incident",
            ],
            "additionalProperties": False,
        },
    }

    def _rule_based_preanalysis(self, anomalies_batch: list[dict]) -> list[dict[str, Any]]:
        """Run rule-based backward walk on anomalies to produce RCA candidates.

        This restores the hybrid approach from Practice 1 (ai_diagnostics.py)
        where the LLM receives algorithmic pre-analysis as a hint.
        """
        system_state = {
            svc.name: svc.get_telemetry()
            for svc in self.service_graph.get_all_services()
        }
        candidates: list[dict[str, Any]] = []
        seen_roots: set[str] = set()

        for item in anomalies_batch:
            svc_name = item["service"]
            # Backward walk from anomalous service
            visited: set[str] = set()
            walk_candidates: list[dict[str, Any]] = []
            self._backward_walk(svc_name, visited, walk_candidates, system_state, depth=0)

            if walk_candidates:
                status_score = {"failed": 2, "degraded": 1, "degraded_semantic": 1}
                walk_candidates.sort(
                    key=lambda c: (status_score.get(c["status"], 0), c["depth"]),
                    reverse=True,
                )
                root = walk_candidates[0]
            else:
                root = {
                    "service": svc_name,
                    "status": system_state.get(svc_name, {}).get("status", "unknown"),
                    "depth": 0,
                    "path": [svc_name],
                }

            if root["service"] not in seen_roots:
                seen_roots.add(root["service"])
                # Confidence: leaf (depth=0) with clear anomaly = 0.8
                # Deeper walk = higher confidence (traced through cascade)
                depth = root.get("depth", 0)
                status = root.get("status", "unknown")
                if depth == 0 and status in ("failed", "degraded", "degraded_semantic"):
                    confidence = 0.8  # Anomaly localized, dependencies healthy
                else:
                    confidence = min(0.7 + depth * 0.1, 0.95)
                candidates.append({
                    "service": root["service"],
                    "confidence": confidence,
                    "path": root.get("path", [root["service"]]),
                    "status": root.get("status", "unknown"),
                    "reported_by": svc_name,
                })

        return candidates or [{
            "service": anomalies_batch[0]["service"] if anomalies_batch else "unknown",
            "confidence": 0.5,
            "path": [],
            "status": "unknown",
            "reported_by": "fallback",
        }]

    def _backward_walk(
        self,
        service_name: str,
        visited: set[str],
        candidates: list[dict[str, Any]],
        system_state: dict[str, dict],
        depth: int,
        path: list[str] | None = None,
    ) -> None:
        """Recursive backward walk through dependency graph (mirrors DiagnosticsAgent)."""
        if service_name in visited:
            return
        visited.add(service_name)
        current_path = (path or []) + [service_name]
        service = self.service_graph.get_service(service_name)
        if not service:
            return
        svc_state = system_state.get(service_name, {})
        status = svc_state.get("status", "healthy")
        if status in ("failed", "degraded", "degraded_semantic"):
            candidates.append({
                "service": service_name,
                "status": status,
                "depth": depth,
                "path": current_path,
            })
        for dep in service.dependencies:
            self._backward_walk(dep, visited, candidates, system_state, depth + 1, current_path)

    def _batch_ai_diagnosis(self, anomalies_batch: list[dict]) -> dict[str, Any]:
        """One LLM call for all anomalies in a tick, with structured output.

        Improvements over Phase 4:
        - Strategy 1: RB pre-analysis hint in prompt (from Practice 1)
        - Strategy 2: Pre-filtered input (only relevant services)
        """
        if not self.llm.is_enabled:
            return self._fallback_diagnosis(anomalies_batch)

        topology = self.service_graph.get_topology()

        # --- Strategy 1: Rule-based pre-analysis ---
        rb_candidates = self._rule_based_preanalysis(anomalies_batch)

        # --- Strategy 2: Pre-filter system state (remove healthy noise) ---
        anomaly_services = {item["service"] for item in anomalies_batch}
        relevant_services: set[str] = set(anomaly_services)
        # Add direct dependencies and dependents of anomalous services
        for svc_name in list(anomaly_services):
            relevant_services.update(topology.get(svc_name, []))  # deps
            # Also add services that depend on anomalous ones (reverse deps)
            for other_svc, other_deps in topology.items():
                if svc_name in other_deps:
                    relevant_services.add(other_svc)
        # Always include RB candidates
        for cand in rb_candidates:
            relevant_services.add(cand["service"])
            relevant_services.update(cand.get("path", []))

        system_state = {
            svc.name: svc.get_telemetry()
            for svc in self.service_graph.get_all_services()
            if svc.name in relevant_services
        }

        # Build batch prompt
        anomaly_summary = []
        for item in anomalies_batch:
            metrics = ", ".join(
                f"{a['metric']}={a['value']}" for a in item["anomalies"]
            )
            anomaly_summary.append(f"  - {item['service']}: {metrics} (severity={item['severity']})")

        # Format RB candidates for prompt
        rb_hint_lines = []
        for idx, cand in enumerate(rb_candidates, 1):
            path_str = " → ".join(cand.get("path", []))
            rb_hint_lines.append(
                f"  {idx}. Сервис: {cand['service']} | "
                f"Уверенность: {cand['confidence']:.0%} | "
                f"Статус: {cand.get('status', '?')} | "
                f"Путь: {path_str}"
            )

        user_prompt = f"""Анализируй инцидент в микросервисной системе.
Обнаружено {len(anomalies_batch)} аномальных сервисов за один цикл мониторинга:

{chr(10).join(anomaly_summary)}

## Топология сервисов (сервис → зависимости)
{json.dumps(topology, indent=2)}

## Текущее состояние релевантных сервисов
{json.dumps(system_state, indent=2, ensure_ascii=False)}

## Предварительный алгоритмический анализ (rule-based backward walk)
Алгоритм обратного обхода графа зависимостей нашёл следующих кандидатов:
{chr(10).join(rb_hint_lines)}

ПРОВЕРЬ этот результат. Если алгоритмический анализ верен — подтверди его.
Если видишь другую первопричину — обоснуй, почему алгоритм ошибся.

Определи корневую причину (или несколько, если инциденты независимы). Рассуждай пошагово."""

        result = self.llm.query_json(
            system_prompt=BATCH_DIAGNOSTICS_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            json_schema=self._DIAGNOSIS_SCHEMA,
            temperature=0.2,
            max_tokens=16000,
            reasoning_effort="low",
        )

        if result["success"] and result.get("parsed_json"):
            ai_data = result["parsed_json"]
            ai_data["ai_available"] = True
            ai_data["ai_reasoning_raw"] = result.get("reasoning", "")
            ai_data["rb_preanalysis"] = rb_candidates
            return ai_data
        else:
            return self._fallback_diagnosis(anomalies_batch)

    def _fallback_diagnosis(self, anomalies_batch: list[dict]) -> dict[str, Any]:
        """Fallback when LLM is unavailable — use topology-aware algorithmic RCA."""
        if not anomalies_batch:
            return {
                "root_service": "unknown",
                "root_services": [{"root_service": "unknown", "confidence": 0.3,
                                   "failure_type": "unknown", "reasoning": "no anomalies"}],
                "confidence": 0.3,
                "reasoning_chain": "No anomalies in batch",
                "cascade_path": [],
                "failure_type": "unknown",
                "remediation_strategy": "INVESTIGATE",
                "remediation_details": "No anomalies detected",
                "risk_assessment": "low",
                "multi_incident": False,
                "ai_available": False,
            }

        anomaly_services = {item["service"] for item in anomalies_batch}
        topology = self.service_graph.get_topology()

        # Prefer upstream services: a service that has dependents among
        # the anomaly set is more likely the root cause than a leaf.
        best = anomalies_batch[0]
        best_score = -1
        for item in anomalies_batch:
            svc_name = item["service"]
            # Count how many anomalous services depend on this one
            dependents_in_anomaly = sum(
                1 for dep_svc, deps in topology.items()
                if dep_svc in anomaly_services and svc_name in deps
            )
            sev_score = {"critical": 3, "high": 2, "medium": 1, "low": 0}.get(item["severity"], 0)
            # Upstream bonus outweighs severity
            score = dependents_in_anomaly * 10 + sev_score
            if score > best_score:
                best_score = score
                best = item

        return {
            "root_service": best["service"],
            "root_services": [{"root_service": best["service"], "confidence": 0.6,
                               "failure_type": "unknown", "reasoning": "topology-aware fallback"}],
            "confidence": 0.6,
            "reasoning_chain": "Topology-aware algorithmic fallback — LLM unavailable",
            "cascade_path": [item["service"] for item in anomalies_batch],
            "failure_type": "unknown",
            "remediation_strategy": "RESTART",
            "remediation_details": f"Перезапустить {best['service']}",
            "risk_assessment": "medium",
            "multi_incident": False,
            "ai_available": False,
        }

    def _inject_diagnosis(
        self,
        diagnosis: dict[str, Any],
        incident_ids: list[str],
    ) -> None:
        """Inject ROOT_CAUSE_FOUND into the main bus.

        For multi-incident diagnoses, injects one message per root cause
        so the evaluator can match all of them.
        """
        root_services_list = diagnosis.get("root_services", [])
        is_multi = diagnosis.get("multi_incident", False) and len(root_services_list) > 1

        impacted = [
            svc.name for svc in self.service_graph.get_all_services()
            if svc.status in (ServiceStatus.FAILED, ServiceStatus.DEGRADED, ServiceStatus.DEGRADED_SEMANTIC)
        ]

        if is_multi:
            # Multi-incident: inject one ROOT_CAUSE_FOUND per root cause
            for idx, rs in enumerate(root_services_list):
                root_svc = rs.get("root_service", "unknown")
                inc_id = incident_ids[idx] if idx < len(incident_ids) else incident_ids[0] if incident_ids else "INC-BATCH"
                rec_strategy = diagnosis.get("remediation_strategy", "RESTART")
                # Override INVESTIGATE → RESTART for degraded/failed services
                if rec_strategy == "INVESTIGATE":
                    svc = self.service_graph.get_service(root_svc)
                    if svc and svc.status in (
                        ServiceStatus.FAILED,
                        ServiceStatus.DEGRADED,
                        ServiceStatus.DEGRADED_SEMANTIC,
                    ):
                        rec_strategy = "RESTART"
                rec = f"{rec_strategy}: {root_svc}"
                payload = {
                    "incident_id": inc_id,
                    "reported_service": root_svc,
                    "root_cause": {
                        "root_service": root_svc,
                        "confidence": rs.get("confidence", 0.7),
                        "path": diagnosis.get("cascade_path", []),
                        "reason": rs.get("reasoning", ""),
                    },
                    "anomalies": [],
                    "impacted_services": impacted,
                    "impacted_count": len(impacted),
                    "recommendation": rec,
                    "ai_enhanced": diagnosis.get("ai_available", False),
                    "ai_reasoning": diagnosis.get("ai_reasoning_raw", ""),
                    "risk_assessment": diagnosis.get("risk_assessment", "medium"),
                }
                msg = Message(
                    msg_type=MessageType.ROOT_CAUSE_FOUND,
                    sender_id="ai-diagnostics-batch",
                    target_role=AgentRole.RESPONSE,
                    incident_id=inc_id,
                    payload=payload,
                )
                self.bus.publish(msg)
        else:
            # Single root cause (original behavior)
            root_service = diagnosis.get("root_service", "unknown")
            cascade_path = diagnosis.get("cascade_path", [])
            rec_strategy = diagnosis.get("remediation_strategy", "RESTART")
            rec_details = diagnosis.get("remediation_details", "")

            # If AI suggests INVESTIGATE but the root service is clearly
            # degraded/failed, override to RESTART so the ResponseAgent
            # actually fixes the issue instead of just escalating.
            if rec_strategy == "INVESTIGATE":
                svc = self.service_graph.get_service(root_service)
                if svc and svc.status in (
                    ServiceStatus.FAILED,
                    ServiceStatus.DEGRADED,
                    ServiceStatus.DEGRADED_SEMANTIC,
                ):
                    rec_strategy = "RESTART"

            recommendation = f"{rec_strategy}: {rec_details}"
            primary_incident_id = incident_ids[0] if incident_ids else "INC-BATCH"

            payload = {
                "incident_id": primary_incident_id,
                "reported_service": root_service,
                "root_cause": {
                    "root_service": root_service,
                    "confidence": diagnosis.get("confidence", 0.7),
                    "path": cascade_path,
                    "reason": diagnosis.get("reasoning_chain", ""),
                },
                "anomalies": [],
                "impacted_services": impacted,
                "impacted_count": len(impacted),
                "recommendation": recommendation,
                "ai_enhanced": diagnosis.get("ai_available", False),
                "ai_reasoning": diagnosis.get("ai_reasoning_raw", ""),
                "risk_assessment": diagnosis.get("risk_assessment", "medium"),
            }
            msg = Message(
                msg_type=MessageType.ROOT_CAUSE_FOUND,
                sender_id="ai-diagnostics-batch",
                target_role=AgentRole.RESPONSE,
                incident_id=primary_incident_id,
                payload=payload,
            )
            self.bus.publish(msg)

    def _collect_llm_usage_delta(self) -> dict[str, int]:
        return _extract_llm_usage(self.llm)


# ---------------------------------------------------------------------------
# HybridBenchmarkAdapter — TRUE confidence-gated hybrid mode (Phase 5)
# ---------------------------------------------------------------------------

class HybridBenchmarkAdapter(_BaseBenchmarkAdapter):
    """
    True confidence-gated hybrid adapter (Phase 5).

    Pipeline per tick:
      1. Monitor detects anomalies (rule-based, no LLM)
      2. Rule-based backward walk produces RCA candidates with confidence
      3. DECISION GATE:
         - If RB confidence ≥ 0.7 AND single candidate → use RB result (0 tokens!)
         - If RB confidence < 0.7 OR multiple candidates OR multi-incident suspect
           → call LLM with RB hint as "second opinion"
      4. Diagnosis → Response → Validation → Reporting

    Expected behavior:
      - BM-01..BM-04: RB handles alone (0 tokens)
      - BM-05/BM-06: RB confidence high → LLM confirms with hint
      - BM-09: RB sees only 1/2 incidents → low confidence → LLM finds second
    """

    AGENT_MODE = "hybrid"
    ADAPTER_ID = "prototype-hybrid-adapter"

    # Confidence threshold for RB-only path
    RB_CONFIDENCE_THRESHOLD = 0.7

    def __init__(self, service_graph: ServiceGraph, llm: LLMClient) -> None:
        super().__init__(service_graph)
        self.llm = llm

        # Monitor on separate bus (same as AIBenchmarkAdapter)
        self._monitor_bus = MessageBus()
        self._monitor = MonitorAgent(self._monitor_bus)

        # Downstream agents on main bus
        self._response = ResponseAgent(self.bus, self.service_graph)
        self._validation = ValidationAgent(self.bus, self.service_graph)
        self._reporting = ReportingAgent(self.bus)

        # Hybrid decision tracking
        self._hybrid_rb_only_count = 0
        self._hybrid_ai_calls = 0

    @property
    def monitor(self) -> MonitorAgent:
        return self._monitor

    @property
    def _all_agents(self) -> list:
        return [self._monitor, self._response, self._validation, self._reporting]

    def step(self, step_input: dict[str, Any]) -> dict[str, Any]:
        """Confidence-gated hybrid step."""
        started = time.perf_counter()
        telemetry = step_input.get("observations", {}).get("metrics", [])

        # Step 1: Detect anomalies on separate bus
        self._monitor.analyze_telemetry(telemetry)

        monitor_messages = self._monitor_bus.get_message_log()
        tick_anomaly_messages = monitor_messages[self._msg_offset:]

        anomalies_batch: list[dict[str, Any]] = []
        anomaly_incident_ids: list[str] = []
        for msg in tick_anomaly_messages:
            if msg.msg_type == MessageType.ANOMALY_DETECTED:
                anomalies_batch.append({
                    "service": msg.payload.get("service", "unknown"),
                    "anomalies": msg.payload.get("anomalies", []),
                    "severity": msg.payload.get("severity", "low"),
                    "incident_id": msg.incident_id,
                })
                anomaly_incident_ids.append(msg.incident_id)

        # Mirror anomaly detections to main bus
        for msg in tick_anomaly_messages:
            if msg.msg_type == MessageType.ANOMALY_DETECTED:
                self.bus._message_log.append(msg)

        self._msg_offset = len(monitor_messages)

        # Step 2: Confidence-gated diagnosis
        if anomalies_batch:
            batch_diagnosis = self._hybrid_diagnosis(anomalies_batch)
            self._inject_diagnosis(batch_diagnosis, anomaly_incident_ids)

        runtime_ms = (time.perf_counter() - started) * 1000

        all_main_messages = self.bus.get_message_log()
        tick_messages = all_main_messages

        llm_usage = self._collect_llm_usage_delta()

        self._usage_total["runtime_ms"] += runtime_ms
        self._usage_total["input_tokens"] += llm_usage["input_tokens"]
        self._usage_total["output_tokens"] += llm_usage["output_tokens"]
        self._usage_total["tool_tokens"] += llm_usage["tool_tokens"]
        self._usage_total["external_calls"] += llm_usage["external_calls"]

        return {
            "detections": self._extract_detections(tick_messages),
            "hypotheses": self._extract_hypotheses(tick_messages),
            "action_requests": self._extract_actions(tick_messages),
            "report_fragments": self._extract_report_fragments(tick_messages),
            "usage_delta": {
                "runtime_ms": runtime_ms,
                **llm_usage,
            },
            "adapter_state": "running",
            "errors": [],
        }

    def _hybrid_diagnosis(self, anomalies_batch: list[dict]) -> dict[str, Any]:
        """Confidence-gated hybrid: RB first, LLM only when needed.

        Decision logic:
        - RB confidence ≥ threshold AND single candidate → RB-only (0 tokens)
        - Otherwise → LLM with RB hint as second opinion
        """
        # Step 1: Rule-based pre-analysis (always runs, 0 tokens)
        rb_candidates = self._rule_based_preanalysis(anomalies_batch)

        # Step 2: Decision gate — does RB need AI backup?
        top_confidence = rb_candidates[0]["confidence"] if rb_candidates else 0.0
        unique_roots = {c["service"] for c in rb_candidates}
        multi_incident_suspect = len(unique_roots) > 1 and len(anomalies_batch) > 3

        needs_ai = (
            top_confidence < self.RB_CONFIDENCE_THRESHOLD
            or len(unique_roots) > 1
            or multi_incident_suspect
            or not self.llm.is_enabled  # fallback to RB if LLM unavailable
        )

        if not needs_ai or not self.llm.is_enabled:
            # RB-only path: 0 tokens!
            self._hybrid_rb_only_count += 1
            top = rb_candidates[0]
            return {
                "root_service": top["service"],
                "root_services": [{
                    "root_service": top["service"],
                    "confidence": top["confidence"],
                    "failure_type": "unknown",
                    "reasoning": f"Rule-based backward walk (confidence={top['confidence']:.0%})",
                }],
                "confidence": top["confidence"],
                "reasoning_chain": (
                    f"Hybrid decision: RB confidence {top['confidence']:.0%} ≥ threshold "
                    f"{self.RB_CONFIDENCE_THRESHOLD:.0%} → using RB result without LLM. "
                    f"Path: {' → '.join(top.get('path', []))}"
                ),
                "cascade_path": top.get("path", []),
                "failure_type": "unknown",
                "remediation_strategy": "RESTART",
                "remediation_details": f"Перезапустить {top['service']}",
                "risk_assessment": "medium",
                "multi_incident": False,
                "ai_available": False,
                "hybrid_rb_only": True,
            }

        # Step 3: LLM as "second opinion" with RB hint
        self._hybrid_ai_calls += 1
        result = self._batch_ai_diagnosis(anomalies_batch)
        result["hybrid_rb_only"] = False
        return result

    # Reuse backward walk and batch methods from AIBenchmarkAdapter
    _DIAGNOSIS_SCHEMA = AIBenchmarkAdapter._DIAGNOSIS_SCHEMA
    _rule_based_preanalysis = AIBenchmarkAdapter._rule_based_preanalysis
    _backward_walk = AIBenchmarkAdapter._backward_walk
    _batch_ai_diagnosis = AIBenchmarkAdapter._batch_ai_diagnosis
    _fallback_diagnosis = AIBenchmarkAdapter._fallback_diagnosis
    _inject_diagnosis = AIBenchmarkAdapter._inject_diagnosis

    def _collect_llm_usage_delta(self) -> dict[str, int]:
        return _extract_llm_usage(self.llm)

    def end_run(self, end_input: dict[str, Any] | None = None) -> dict[str, Any]:
        result = super().end_run(end_input)
        result["hybrid_stats"] = {
            "rb_only_decisions": self._hybrid_rb_only_count,
            "ai_calls": self._hybrid_ai_calls,
            "ai_call_rate": (
                self._hybrid_ai_calls / max(1, self._hybrid_rb_only_count + self._hybrid_ai_calls)
            ),
        }
        return result


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _empty_usage() -> dict[str, Any]:
    return {
        "runtime_ms": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
        "tool_tokens": 0,
        "external_calls": 0,
    }


def _extract_llm_usage(llm: LLMClient) -> dict[str, int]:
    """
    Extract and reset LLM usage counters for the current tick.

    The LLMClient tracks cumulative usage; we compute the delta
    since the last extraction.
    """
    usage = llm.get_and_reset_usage()
    return {
        "input_tokens": usage.get("input_tokens", 0),
        "output_tokens": usage.get("output_tokens", 0),
        "tool_tokens": 0,  # No tool use in current prototype
        "external_calls": usage.get("call_count", 0),
    }
