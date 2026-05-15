"""
Агент мониторинга.

Выполняет непрерывный анализ телеметрии сервисов,
обнаруживает аномалии с помощью метода Z-score и пороговых значений.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from typing import Any

from agents.base import Agent, AgentRole
from environment.message_bus import Message, MessageBus, MessageType

logger = logging.getLogger(__name__)

# Пороги для обнаружения аномалий
THRESHOLDS = {
    "cpu_usage": 85.0,
    "memory_usage": 90.0,
    "error_rate": 0.05,
    "latency_ms": 500.0,
}

Z_SCORE_THRESHOLD = 2.5
HISTORY_WINDOW = 30  # количество исторических точек для Z-score


class MonitorAgent(Agent):
    """
    Агент мониторинга — первый рубеж обнаружения аномалий.

    Использует два метода:
    1. Статические пороги — немедленная реакция на критические значения
    2. Z-score — обнаружение аномальных отклонений от нормы
    """

    def __init__(self, bus: MessageBus):
        super().__init__("monitor-agent-01", AgentRole.MONITOR, bus)
        self._history: dict[str, deque[float]] = {}
        self._incident_counter = 0

    def analyze_telemetry(self, telemetry: list[dict[str, Any]]) -> None:
        """
        Основной метод: анализ телеметрии по всем сервисам.
        Генерирует ANOMALY_DETECTED при обнаружении аномалий.
        """
        for service_data in telemetry:
            service_name = service_data["service"]
            anomalies = self._detect_anomalies(service_name, service_data)

            if anomalies:
                self._incident_counter += 1
                incident_id = f"INC-{self._incident_counter:04d}"

                logger.warning(
                    f"[{self.agent_id}] Обнаружены аномалии в {service_name}: "
                    f"{', '.join(a['metric'] for a in anomalies)}"
                )

                message = Message(
                    msg_type=MessageType.ANOMALY_DETECTED,
                    sender_id=self.agent_id,
                    target_role=AgentRole.DIAGNOSTICS,
                    incident_id=incident_id,
                    payload={
                        "service": service_name,
                        "anomalies": anomalies,
                        "telemetry_snapshot": service_data,
                        "severity": self._compute_severity(anomalies),
                    },
                )
                self.send(message)

    def _detect_anomalies(self, service: str, data: dict) -> list[dict]:
        """Обнаружение аномалий по порогам и Z-score."""
        anomalies = []

        for metric, threshold in THRESHOLDS.items():
            value = data.get(metric)
            if value is None:
                continue

            # Обновление истории
            history_key = f"{service}.{metric}"
            if history_key not in self._history:
                self._history[history_key] = deque(maxlen=HISTORY_WINDOW)
            self._history[history_key].append(value)

            # Проверка статического порога
            threshold_exceeded = False
            if metric == "error_rate":
                threshold_exceeded = value > threshold
            elif metric in ("cpu_usage", "memory_usage", "latency_ms"):
                threshold_exceeded = value > threshold

            # Проверка Z-score
            z_score = self._compute_z_score(history_key, value)
            z_anomaly = abs(z_score) > Z_SCORE_THRESHOLD if z_score is not None else False

            if threshold_exceeded or z_anomaly:
                anomalies.append({
                    "metric": metric,
                    "value": value,
                    "threshold": threshold,
                    "z_score": round(z_score, 2) if z_score else None,
                    "method": "threshold" if threshold_exceeded else "z_score",
                })

        return anomalies

    def _compute_z_score(self, key: str, value: float) -> float | None:
        """Вычисление Z-score относительно исторических данных."""
        history = self._history.get(key)
        if not history or len(history) < 5:
            return None

        mean = sum(history) / len(history)
        variance = sum((x - mean) ** 2 for x in history) / len(history)
        std = math.sqrt(variance) if variance > 0 else 0.001

        return (value - mean) / std

    @staticmethod
    def _compute_severity(anomalies: list[dict]) -> str:
        """Вычисление уровня критичности на основе аномалий."""
        if any(a["metric"] == "error_rate" and a["value"] > 0.5 for a in anomalies):
            return "critical"
        if any(a["metric"] in ("cpu_usage", "memory_usage") and a["value"] > 95 for a in anomalies):
            return "critical"
        if len(anomalies) >= 3:
            return "high"
        if len(anomalies) >= 2:
            return "medium"
        return "low"

    def process(self, message: Message) -> None:
        """Обработка входящих сообщений (например, запрос телеметрии)."""
        if message.msg_type == MessageType.TELEMETRY_DATA:
            self.analyze_telemetry(message.payload.get("telemetry", []))
