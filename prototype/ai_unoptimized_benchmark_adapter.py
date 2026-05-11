from __future__ import annotations

import json
import time
from typing import Any

from ai_benchmark_adapter import _BaseBenchmarkAdapter, _extract_llm_usage
from agents.base import AgentRole
from agents.monitor import MonitorAgent
from agents.response import ResponseAgent
from agents.validation import ValidationAgent
from agents.reporting import ReportingAgent
from ai.llm_client import LLMClient
from environment.message_bus import MessageBus, Message, MessageType
from environment.service_graph import ServiceGraph, ServiceStatus

UNOPTIMIZED_DIAGNOSTICS_SYSTEM_PROMPT = """Ты анализируешь один инцидент в микросервисной системе.

Используй только переданные данные. Не применяй заранее заданные правила классификации.
Определи наиболее вероятный сервис-первопричину и кратко объясни выбор.

Верни только JSON:
{
  "root_service": "service_name",
  "confidence": 0.0,
  "explanation": "short explanation",
  "remediation_strategy": "RESTART|SCALE|ISOLATE|ROLLBACK|INVESTIGATE"
}"""

class HybridUnoptimizedBenchmarkAdapter(_BaseBenchmarkAdapter):
    AGENT_MODE = "hybrid_unoptimized"
    ADAPTER_ID = "prototype-hybrid-unoptimized-adapter"

    def __init__(self, service_graph: ServiceGraph, llm: LLMClient) -> None:
        super().__init__(service_graph)
        self.llm = llm
        self._monitor_bus = MessageBus()
        self._monitor = MonitorAgent(self._monitor_bus)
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
        started = time.perf_counter()
        telemetry = step_input.get("observations", {}).get("metrics", [])
        
        self._monitor.analyze_telemetry(telemetry)
        
        monitor_messages = self._monitor_bus.get_message_log()
        tick_anomaly_messages = monitor_messages[self._msg_offset:]
        
        anomalies_batch = []
        anomaly_incident_ids = []
        for msg in tick_anomaly_messages:
            if msg.msg_type == MessageType.ANOMALY_DETECTED:
                anomalies_batch.append({
                    "service": msg.payload.get("service", "unknown"),
                    "anomalies": msg.payload.get("anomalies", []),
                    "severity": msg.payload.get("severity", "low"),
                    "incident_id": msg.incident_id,
                })
                anomaly_incident_ids.append(msg.incident_id)
                self.bus._message_log.append(msg)
                
        self._msg_offset = len(monitor_messages)
        
        # UNOPTIMIZED:
        # 1. No batching (one call per anomaly)
        # 2. No Rule-based hint
        # 3. No JSON schema enforcement (free text)
        # 4. No pre-filtering of system state (send entire graph state)
        if anomalies_batch:
            for i, anomaly in enumerate(anomalies_batch):
                diagnosis = self._unoptimized_diagnosis(anomaly)
                # Inject each one
                self._inject_single_diagnosis(diagnosis, anomaly_incident_ids[i])
                
        runtime_ms = (time.perf_counter() - started) * 1000
        tick_messages = self.bus.get_message_log()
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

    def _unoptimized_diagnosis(self, anomaly: dict[str, Any]) -> dict[str, Any]:
        if not self.llm.is_enabled:
            return self._fallback_diagnosis([anomaly])
            
        # 4. No pre-filtering - send entire system state
        system_state = {
            svc.name: svc.get_telemetry()
            for svc in self.service_graph.get_all_services()
        }
        topology = self.service_graph.get_topology()
        
        metrics = ", ".join(f"{a['metric']}={a['value']}" for a in anomaly["anomalies"])
        
        user_prompt = f"""Данные для анализа:

Сервис с аномалией:
{anomaly['service']} (severity={anomaly['severity']})
Метрики: {metrics}

Топология сервисов:
{json.dumps(topology, indent=2, ensure_ascii=False)}

Текущее состояние всех сервисов:
{json.dumps(system_state, indent=2, ensure_ascii=False)}
"""

        # 3. No JSON schema enforcement (use query_json without schema to let it parse markdown block)
        result = self.llm.query_json(
            system_prompt=UNOPTIMIZED_DIAGNOSTICS_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            json_schema=None, # UNOPTIMIZED: strict schema disabled
            temperature=0.2,
            max_tokens=1500,
            reasoning_effort="low",
        )
        
        if result["success"] and result.get("parsed_json"):
            ai_data = result["parsed_json"]
            ai_data["ai_available"] = True
            ai_data["ai_reasoning_raw"] = result.get("reasoning", "")
            return ai_data
        else:
            return self._fallback_diagnosis([anomaly])

    def _fallback_diagnosis(self, anomalies_batch: list[dict]) -> dict[str, Any]:
        item = anomalies_batch[0]
        return {
            "root_service": item["service"],
            "confidence": 0.5,
            "explanation": "LLM unavailable; using the reported anomalous service as the root candidate",
            "cascade_path": [item["service"]],
            "failure_type": "unknown",
            "remediation_strategy": "RESTART",
            "remediation_details": f"Перезапустить {item['service']}",
            "risk_assessment": "medium",
            "ai_available": False,
        }

    def _inject_single_diagnosis(self, diagnosis: dict[str, Any], incident_id: str) -> None:
        root_service = diagnosis.get("root_service", "unknown")
        explanation = (
            diagnosis.get("explanation")
            or diagnosis.get("reasoning_chain")
            or diagnosis.get("reason")
            or ""
        )
        cascade_path = diagnosis.get("cascade_path") or [root_service]
        impacted = [
            svc.name for svc in self.service_graph.get_all_services()
            if svc.status in (ServiceStatus.FAILED, ServiceStatus.DEGRADED, ServiceStatus.DEGRADED_SEMANTIC)
        ]
        
        rec_strategy = diagnosis.get("remediation_strategy", "RESTART")
        if rec_strategy == "INVESTIGATE":
            svc = self.service_graph.get_service(root_service)
            if svc and svc.status in (ServiceStatus.FAILED, ServiceStatus.DEGRADED, ServiceStatus.DEGRADED_SEMANTIC):
                rec_strategy = "RESTART"
                
        payload = {
            "incident_id": incident_id,
            "reported_service": root_service,
            "root_cause": {
                "root_service": root_service,
                "confidence": diagnosis.get("confidence", 0.7),
                "path": cascade_path,
                "reason": explanation,
            },
            "anomalies": [],
            "impacted_services": impacted,
            "impacted_count": len(impacted),
            "recommendation": f"{rec_strategy}: {diagnosis.get('remediation_details') or explanation}",
            "ai_enhanced": diagnosis.get("ai_available", False),
            "ai_reasoning": diagnosis.get("ai_reasoning_raw", ""),
            "risk_assessment": diagnosis.get("risk_assessment", "medium"),
        }
        msg = Message(
            msg_type=MessageType.ROOT_CAUSE_FOUND,
            sender_id="ai-diagnostics-unoptimized",
            target_role=AgentRole.RESPONSE,
            incident_id=incident_id,
            payload=payload,
        )
        self.bus.publish(msg)

    def _collect_llm_usage_delta(self) -> dict[str, int]:
        return _extract_llm_usage(self.llm)
