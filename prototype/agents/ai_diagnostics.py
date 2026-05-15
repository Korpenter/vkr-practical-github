"""
AI-усиленный агент диагностики корневых причин.

Расширяет базовый DiagnosticsAgent использованием LLM
для интеллектуального анализа телеметрии, формулирования
гипотез и генерации рекомендаций на естественном языке.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from agents.base import Agent, AgentRole
from environment.message_bus import Message, MessageBus, MessageType
from environment.service_graph import ServiceGraph, ServiceStatus
from ai.llm_client import LLMClient

logger = logging.getLogger(__name__)

DIAGNOSTICS_SYSTEM_PROMPT = """Ты — AI-агент диагностики инцидентов в распределённой микросервисной системе.
Твоя задача — проанализировать телеметрию, граф зависимостей и аномалии, затем:
1. Определить корневую причину инцидента
2. Объяснить цепочку каскадного распространения сбоя
3. Рекомендовать стратегию ремедиации

Отвечай строго в формате JSON:
{
    "root_service": "имя сервиса-первопричины",
    "confidence": 0.0-1.0,
    "reasoning_chain": "пошаговое объяснение диагностики",
    "cascade_path": ["сервис1", "сервис2", "..."],
    "failure_type": "тип отказа (crash/memory_leak/cpu_overload/network_partition/unknown)",
    "remediation_strategy": "RESTART|SCALE|ISOLATE|ROLLBACK|INVESTIGATE",
    "remediation_details": "подробное описание рекомендуемых действий",
    "risk_assessment": "low|medium|high|critical"
}"""


class AIDiagnosticsAgent(Agent):
    """
    AI-усиленный агент диагностики.

    Комбинирует:
    - Алгоритмический обход графа зависимостей (Stage 1)
    - LLM-анализ для глубокой диагностики и объяснений (Stage 2)
    """

    def __init__(self, bus: MessageBus, service_graph: ServiceGraph, llm: LLMClient):
        super().__init__("ai-diagnostics-agent-01", AgentRole.DIAGNOSTICS, bus)
        self.service_graph = service_graph
        self.llm = llm

    def process(self, message: Message) -> None:
        if message.msg_type != MessageType.ANOMALY_DETECTED:
            return

        service_name = message.payload.get("service", "")
        anomalies = message.payload.get("anomalies", [])
        severity = message.payload.get("severity", "low")
        incident_id = message.incident_id

        logger.info(
            f"[{self.agent_id}] AI-диагностика инцидента {incident_id} "
            f"(сервис: {service_name}, критичность: {severity})"
        )

        # Шаг 1: Алгоритмический анализ графа (быстрый, детерминированный)
        system_state = self._collect_system_state()
        algo_result = self._algorithmic_rca(service_name, system_state)

        # Шаг 2: AI-анализ (глубокий, с рассуждениями)
        ai_result = self._ai_rca(service_name, anomalies, system_state, algo_result)

        # Шаг 3: Синтез результатов
        diagnosis = self._synthesize(incident_id, service_name, anomalies,
                                      algo_result, ai_result, system_state)

        result_msg = Message(
            msg_type=MessageType.ROOT_CAUSE_FOUND,
            sender_id=self.agent_id,
            target_role=AgentRole.RESPONSE,
            incident_id=incident_id,
            payload=diagnosis,
        )
        self.send(result_msg)

    def _collect_system_state(self) -> dict[str, dict]:
        state = {}
        for svc in self.service_graph.get_all_services():
            state[svc.name] = svc.get_telemetry()
        return state

    def _algorithmic_rca(self, service: str, state: dict) -> dict:
        """Алгоритмический RCA через обход графа (Stage 1 логика)."""
        visited = set()
        candidates = []
        self._walk_deps(service, visited, candidates, state, 0)

        if not candidates:
            return {
                "root_service": service,
                "confidence": 0.7,
                "path": [service],
            }

        status_score = {"failed": 2, "degraded": 1}
        candidates.sort(
            key=lambda c: (status_score.get(c["status"], 0), c["depth"]),
            reverse=True,
        )
        root = candidates[0]
        return {
            "root_service": root["service"],
            "confidence": min(0.6 + root["depth"] * 0.1, 0.95),
            "path": root["path"],
            "all_candidates": candidates[:5],
        }

    def _walk_deps(self, svc_name, visited, candidates, state, depth, path=None):
        if svc_name in visited:
            return
        visited.add(svc_name)
        current_path = (path or []) + [svc_name]
        svc = self.service_graph.get_service(svc_name)
        if not svc:
            return
        svc_state = state.get(svc_name, {})
        status = svc_state.get("status", "healthy")
        if status in ("failed", "degraded"):
            candidates.append({
                "service": svc_name, "status": status,
                "depth": depth, "path": current_path,
                "telemetry": svc_state,
            })
        for dep in svc.dependencies:
            self._walk_deps(dep, visited, candidates, state, depth + 1, current_path)

    def _ai_rca(
        self,
        service: str,
        anomalies: list[dict],
        system_state: dict,
        algo_result: dict,
    ) -> dict[str, Any]:
        """AI-усиленный анализ через LLM."""
        if not self.llm.is_enabled:
            return {"ai_available": False}

        topology = self.service_graph.get_topology()

        user_prompt = f"""Анализируй инцидент в микросервисной системе:

## Сервис с аномалией
{service}

## Обнаруженные аномалии
{json.dumps(anomalies, indent=2, ensure_ascii=False)}

## Топология сервисов (сервис → зависимости)
{json.dumps(topology, indent=2)}

## Текущее состояние всех сервисов
{json.dumps(system_state, indent=2, ensure_ascii=False)}

## Предварительный алгоритмический анализ
Подозреваемый корень: {algo_result.get('root_service')}
Уверенность: {algo_result.get('confidence', 0):.0%}
Путь: {' → '.join(algo_result.get('path', []))}

Дай AI-диагноз в JSON-формате."""

        result = self.llm.query_json(
            system_prompt=DIAGNOSTICS_SYSTEM_PROMPT,
            user_prompt=user_prompt,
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
            logger.warning(f"[{self.agent_id}] AI-анализ не удался: {result.get('error')}")
            return {
                "ai_available": False,
                "ai_raw_content": result.get("content", ""),
                "error": result.get("error"),
            }

    def _synthesize(
        self, incident_id, service, anomalies, algo, ai, state
    ) -> dict[str, Any]:
        """Объединение алгоритмического и AI-анализа."""
        impacted = [n for n, s in state.items() if s.get("status") in ("failed", "degraded")]

        # Если AI доступен, используем его данные с приоритетом
        if ai.get("ai_available"):
            root_service = ai.get("root_service", algo["root_service"])
            confidence = ai.get("confidence", algo["confidence"])
            reasoning = ai.get("reasoning_chain", "")
            cascade = ai.get("cascade_path", algo.get("path", []))
            rec_strategy = ai.get("remediation_strategy", "INVESTIGATE")
            rec_details = ai.get("remediation_details", "")
            risk = ai.get("risk_assessment", "medium")

            recommendation = f"{rec_strategy}: {rec_details}"
        else:
            root_service = algo["root_service"]
            confidence = algo["confidence"]
            reasoning = "Алгоритмический анализ графа зависимостей"
            cascade = algo.get("path", [])
            rec_strategy = "RESTART"
            recommendation = self._fallback_recommendation(anomalies, root_service)
            risk = "medium"

        return {
            "incident_id": incident_id,
            "reported_service": service,
            "root_cause": {
                "root_service": root_service,
                "confidence": confidence,
                "path": cascade,
                "reason": reasoning,
            },
            "anomalies": anomalies,
            "impacted_services": impacted,
            "impacted_count": len(impacted),
            "recommendation": recommendation,
            "ai_enhanced": ai.get("ai_available", False),
            "ai_reasoning": ai.get("ai_reasoning_raw", ""),
            "risk_assessment": risk,
        }

    @staticmethod
    def _fallback_recommendation(anomalies, root_service):
        metrics = [a["metric"] for a in anomalies]
        if "error_rate" in metrics:
            return f"RESTART: перезапустить {root_service}"
        if "cpu_usage" in metrics:
            return f"SCALE: масштабировать {root_service}"
        if "memory_usage" in metrics:
            return f"RESTART: перезапустить {root_service} (утечка памяти)"
        return f"INVESTIGATE: расследовать {root_service}"
