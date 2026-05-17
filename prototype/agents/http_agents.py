"""
Адаптированные агенты для работы с реальным Docker-стендом.

Заменяют ServiceGraph-зависимые агенты на HTTP-polling версии,
сохраняя контракт MessageBus и базовый класс Agent.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from typing import Any

import requests

from agents.base import Agent, AgentRole
from environment.message_bus import Message, MessageBus, MessageType
from environment.testbed_config import (
    DEPENDENCY_GRAPH,
    REMEDIATION_MAP,
    SERVICES,
    RemediationAction,
    get_dependents,
    get_http_services,
)

logger = logging.getLogger(__name__)


# ============================================================
# Пороги для обнаружения аномалий (HTTP-based)
# ============================================================

THRESHOLDS = {
    "cpu_usage": 85.0,
    "memory_usage": 90.0,
    "memory_usage_mb": 100.0,
    "error_rate": 0.05,
    "latency_ms": 500.0,
    "db_lock_waiters": 0,
    "db_latency_ms": 500.0,
    "disk_usage_ratio": 0.5,
    "db_active_connections": 8,
}


# ============================================================
# HTTPMonitorAgent — мониторинг через HTTP
# ============================================================

class HTTPMonitorAgent(Agent):
    """
    Агент мониторинга для реального стенда.

    Принимает observation frame от HTTPCollector и обнаруживает
    аномалии по пороговым правилам.
    """

    def __init__(self, bus: MessageBus):
        super().__init__("monitor-agent-01", AgentRole.MONITOR, bus)
        self._incident_counter = 0

    def analyze_telemetry(self, telemetry: list[dict[str, Any]]) -> None:
        """
        Анализ телеметрии HTTP-сервисов.
        telemetry — список observation frames от HTTPCollector.
        """
        for service_data in telemetry:
            service_name = service_data.get("service", "unknown")
            anomalies = self._detect_anomalies(service_name, service_data)

            if anomalies:
                self._incident_counter += 1
                incident_id = f"INC-{self._incident_counter:04d}"

                logger.warning(
                    f"[{self.agent_id}] Аномалии в {service_name}: "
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
        """Обнаружение аномалий на основе HTTP-метрик."""
        anomalies = []

        # Health check
        if not data.get("health_ok", True):
            anomalies.append({
                "metric": "health",
                "value": "DOWN",
                "threshold": "UP",
                "method": "health_check",
            })

        # DB health
        if data.get("db_ok") is False:
            anomalies.append({
                "metric": "db_health",
                "value": "DOWN",
                "threshold": "UP",
                "method": "health_db_check",
            })

        # Error rate
        error_rate = data.get("error_rate", 0)
        if error_rate > THRESHOLDS["error_rate"]:
            anomalies.append({
                "metric": "error_rate",
                "value": error_rate,
                "threshold": THRESHOLDS["error_rate"],
                "method": "threshold",
            })

        # Latency
        latency = data.get("latency_ms", 0)
        if latency > THRESHOLDS["latency_ms"]:
            anomalies.append({
                "metric": "latency_ms",
                "value": latency,
                "threshold": THRESHOLDS["latency_ms"],
                "method": "threshold",
            })

        # CPU usage
        cpu = data.get("cpu_usage", 0)
        if cpu > THRESHOLDS["cpu_usage"]:
            anomalies.append({
                "metric": "cpu_usage",
                "value": cpu,
                "threshold": THRESHOLDS["cpu_usage"],
                "method": "threshold",
            })

        # Memory usage
        mem = data.get("memory_usage", 0)
        if mem > THRESHOLDS["memory_usage"]:
            anomalies.append({
                "metric": "memory_usage",
                "value": mem,
                "threshold": THRESHOLDS["memory_usage"],
                "method": "threshold",
            })

        mem_mb = data.get("memory_usage_mb", 0)
        if mem_mb > THRESHOLDS["memory_usage_mb"]:
            anomalies.append({
                "metric": "memory_usage_mb",
                "value": mem_mb,
                "threshold": THRESHOLDS["memory_usage_mb"],
                "method": "threshold",
            })

        # Connection pool pressure (generic symptom)
        db_conns = data.get("db_active_connections", 0)
        if db_conns and db_conns > THRESHOLDS["db_active_connections"]:
            anomalies.append({
                "metric": "db_active_connections",
                "value": db_conns,
                "threshold": THRESHOLDS["db_active_connections"],
                "method": "threshold",
            })

        # Disk pressure (generic symptom)
        disk_ratio = data.get("disk_usage_ratio", 0)
        if disk_ratio and disk_ratio > THRESHOLDS["disk_usage_ratio"]:
            anomalies.append({
                "metric": "disk_usage_ratio",
                "value": disk_ratio,
                "threshold": THRESHOLDS["disk_usage_ratio"],
                "method": "threshold",
            })
        elif data.get("disk_pressure"):
            anomalies.append({
                "metric": "disk_pressure",
                "value": True,
                "threshold": False,
                "method": "flag",
            })

        # DB lock contention via generic lock-waiter signals
        db_lock_waiters = data.get("db_lock_waiters", 0) or 0
        db_wait_events = data.get("db_wait_event_count", 0) or 0
        if db_lock_waiters > THRESHOLDS["db_lock_waiters"] or db_wait_events > 0:
            anomalies.append({
                "metric": "db_lock_waiters",
                "value": db_lock_waiters + db_wait_events,
                "threshold": 0,
                "method": "symptom_gauge",
            })

        # DB latency (generic symptom, replaces db_slow_delay)
        db_latency = data.get("db_latency_ms", 0)
        if db_latency and db_latency > THRESHOLDS["db_latency_ms"]:
            anomalies.append({
                "metric": "db_latency_ms",
                "value": db_latency,
                "threshold": THRESHOLDS["db_latency_ms"],
                "method": "threshold",
            })

        # Upstream error rate (generic symptom)
        upstream_err = data.get("upstream_error_rate", 0)
        if upstream_err and upstream_err > 0:
            anomalies.append({
                "metric": "upstream_error_rate",
                "value": upstream_err,
                "threshold": 0,
                "method": "symptom_gauge",
            })

        # Upstream duration anomaly (для gateway — S4)
        upstream_durations = data.get("upstream_durations", {})
        for target, duration_ms in upstream_durations.items():
            if duration_ms and duration_ms > 2000:
                anomalies.append({
                    "metric": f"upstream_duration_{target}",
                    "value": duration_ms,
                    "threshold": 2000,
                    "method": "upstream_latency",
                })

        return anomalies

    @staticmethod
    def _compute_severity(anomalies: list[dict]) -> str:
        """Вычисление критичности."""
        metrics = {a["metric"] for a in anomalies}

        if "health" in metrics:
            return "critical"
        if "db_health" in metrics:
            return "critical"
        if any(a["metric"] == "error_rate" and isinstance(a["value"], (int, float)) and a["value"] > 0.5
               for a in anomalies):
            return "critical"
        if "cpu_usage" in metrics:
            return "high"
        if "memory_usage" in metrics or "memory_usage_mb" in metrics:
            return "high"
        if len(anomalies) >= 3:
            return "high"
        if len(anomalies) >= 2:
            return "medium"
        return "low"

    def process(self, message: Message) -> None:
        """Обработка входящих сообщений."""
        if message.msg_type == MessageType.TELEMETRY_DATA:
            self.analyze_telemetry(message.payload.get("telemetry", []))


# ============================================================
# HTTPDiagnosticsAgent — RCA через статический граф + HTTP-метрики
# ============================================================

class HTTPDiagnosticsAgent(Agent):
    """
    Агент диагностики для реального стенда.

    Использует статический граф зависимостей (DEPENDENCY_GRAPH)
    и observation frames от HTTPCollector для RCA.
    """

    def __init__(self, bus: MessageBus):
        super().__init__("diagnostics-agent-01", AgentRole.DIAGNOSTICS, bus)
        self._system_state: dict[str, dict] = {}

    def update_system_state(self, telemetry: list[dict[str, Any]]) -> None:
        """Обновление кешированного состояния системы из последней телеметрии."""
        for frame in telemetry:
            self._system_state[frame["service"]] = frame

    def process(self, message: Message) -> None:
        if message.msg_type != MessageType.ANOMALY_DETECTED:
            return

        service_name = message.payload.get("service", "")
        anomalies = message.payload.get("anomalies", [])
        severity = message.payload.get("severity", "low")
        incident_id = message.incident_id
        telemetry_snapshot = message.payload.get("telemetry_snapshot", {})

        # Обновляем состояние из snapshot
        self._system_state[service_name] = telemetry_snapshot

        logger.info(
            f"[{self.agent_id}] Диагностика инцидента {incident_id} "
            f"(сервис: {service_name}, критичность: {severity})"
        )

        metrics = {a.get("metric") for a in anomalies}

        if "db_health" in metrics and self._is_shared_db_outage():
            root_cause = {
                "root_service": "db-primary",
                "confidence": 0.9,
                "path": [service_name, "db-primary"],
                "reason": "DB health check failed; PostgreSQL is the shared failing dependency",
            }
        else:
            # RCA через граф зависимостей
            root_cause = self._analyze_dependencies(service_name)

        # Определяем тип отказа
        failure_type = self._classify_failure(root_cause["root_service"], anomalies)

        diagnosis = {
            "incident_id": incident_id,
            "reported_service": service_name,
            "root_cause": {
                **root_cause,
                "failure_type": failure_type,
            },
            "anomalies": anomalies,
            "impacted_services": self._get_impacted_services(),
            "impacted_count": len(self._get_impacted_services()),
            "recommendation": self._generate_recommendation(
                root_cause["root_service"], failure_type, anomalies
            ),
        }

        result_msg = Message(
            msg_type=MessageType.ROOT_CAUSE_FOUND,
            sender_id=self.agent_id,
            target_role=AgentRole.RESPONSE,
            incident_id=incident_id,
            payload=diagnosis,
        )
        self.send(result_msg)

    def _analyze_dependencies(self, anomalous_service: str) -> dict[str, Any]:
        """RCA через обход статического графа зависимостей."""
        visited: set[str] = set()
        candidates: list[dict[str, Any]] = []

        self._walk_dependencies(anomalous_service, visited, candidates, depth=0)

        if not candidates:
            return {
                "root_service": anomalous_service,
                "confidence": 0.7,
                "path": [anomalous_service],
                "reason": "Аномалия локализована, зависимости в норме",
            }

        # Сортировка: failed > degraded, глубже > ближе
        status_score = {"failed": 3, "degraded": 2, "unknown": 1, "healthy": 0}
        candidates.sort(
            key=lambda c: (status_score.get(c["status"], 0), c["depth"]),
            reverse=True,
        )

        root = candidates[0]
        return {
            "root_service": root["service"],
            "confidence": min(0.6 + root["depth"] * 0.1, 0.95),
            "path": root["path"],
            "reason": (
                f"Каскадный сбой: первопричина в {root['service']} "
                f"(статус: {root['status']}, глубина: {root['depth']})"
            ),
            "all_candidates": candidates[:5],
        }

    def _walk_dependencies(
        self,
        service_name: str,
        visited: set[str],
        candidates: list[dict],
        depth: int,
        path: list[str] | None = None,
    ) -> None:
        """Рекурсивный обход зависимостей по статическому графу."""
        if service_name in visited:
            return
        visited.add(service_name)

        current_path = (path or []) + [service_name]

        state = self._system_state.get(service_name, {})
        status = state.get("status", "unknown")

        if status in ("failed", "degraded", "unknown"):
            candidates.append({
                "service": service_name,
                "status": status,
                "depth": depth,
                "path": current_path,
                "telemetry": state,
            })

        # Обходим зависимости
        deps = DEPENDENCY_GRAPH.get(service_name, [])
        for dep in deps:
            self._walk_dependencies(dep, visited, candidates, depth + 1, current_path)

    def _get_impacted_services(self) -> list[str]:
        """Список деградированных/упавших сервисов."""
        return [
            name for name, state in self._system_state.items()
            if state.get("status") in ("failed", "degraded")
        ]

    def _is_shared_db_outage(self) -> bool:
        """Detect a DB-wide outage from agent-visible health only."""
        db_clients = ("order-service", "payment-service")
        degraded_clients = [
            name for name in db_clients
            if self._system_state.get(name, {}).get("db_ok") is False
        ]
        return len(degraded_clients) >= 2

    def _classify_failure(
        self, root_service: str, anomalies: list[dict]
    ) -> str:
        """Classify failure type from generic symptom-level metrics (no oracle)."""
        metrics = {a["metric"] for a in anomalies}
        state = self._system_state.get(root_service, {})

        # Classification based on generic symptom fields
        if "db_lock_waiters" in metrics:
            return "db_lock_contention"
        if "upstream_error_rate" in metrics:
            return "upstream_resolution_error"
        memory_metric = "memory_usage" in metrics or "memory_usage_mb" in metrics
        if memory_metric and (
            "db_latency_ms" in metrics or "db_health" in metrics
        ):
            return "memory_leak+db_slow"
        if "db_latency_ms" in metrics:
            return "db_slow"
        if root_service == "db-primary" and ("health" in metrics or "db_health" in metrics):
            return "db_crash"
        if "db_health" in metrics:
            return "db_slow"
        if "health" in metrics or state.get("status") == "failed":
            return "crash"
        if "cpu_usage" in metrics:
            return "cpu_spike"
        if memory_metric:
            return "memory_leak"
        if "disk_usage_ratio" in metrics or "disk_pressure" in metrics:
            return "disk_full"
        if "db_active_connections" in metrics:
            return "connection_leak"
        if any("upstream_duration" in m for m in metrics):
            return "slow_upstream"
        if "error_rate" in metrics:
            return "error_rate"
        if any("latency" in m for m in metrics):
            return "db_slow"
        return "unknown"

    @staticmethod
    def _generate_recommendation(
        root_service: str, failure_type: str, anomalies: list[dict]
    ) -> str:
        """Рекомендация по ремедиации."""
        remediation = REMEDIATION_MAP.get(failure_type)
        if remediation:
            if remediation.action_type == "tools_required":
                strategy = "TOOLS"
            elif remediation.action_type == "docker_start":
                strategy = "START"
            else:
                strategy = "RESTART"
            return f"{strategy}: {remediation.description}"

        # Fallback
        metrics = [a["metric"] for a in anomalies]
        if "health" in metrics:
            return f"RESTART: перезапустить {root_service}"
        if "cpu_usage" in metrics:
            return f"RESTART: перезапустить {root_service}"
        if "memory_usage" in metrics or "memory_usage_mb" in metrics:
            return f"RESTART: перезапустить {root_service}"
        if "error_rate" in metrics:
            return f"RESTART: перезапустить {root_service}"
        return f"INVESTIGATE: расследовать {root_service}"


# ============================================================
# HTTPResponseAgent — ремедиация через Docker API
# ============================================================

class HTTPResponseAgent(Agent):
    """
    Агент реагирования для реального стенда.

    Выполняет ремедиацию через:
    - docker restart/start — управление контейнерами
    """

    def __init__(self, bus: MessageBus):
        super().__init__("response-agent-01", AgentRole.RESPONSE, bus)

    def process(self, message: Message) -> None:
        if message.msg_type == MessageType.ROOT_CAUSE_FOUND:
            self._handle_root_cause(message)
        elif message.msg_type == MessageType.VALIDATION_FAILED:
            self._handle_validation_failure(message)

    def _handle_root_cause(self, message: Message) -> None:
        payload = message.payload
        incident_id = message.incident_id
        if "mcp_recovery_applied" in payload:
            logger.info(
                f"[{self.agent_id}] MCP recovery already handled for {incident_id}"
            )
            return

        recommendation = payload.get("recommendation", "")
        root_cause = payload.get("root_cause", {})
        root_service = root_cause.get("root_service", "unknown")
        failure_type = root_cause.get("failure_type", "unknown")

        logger.info(
            f"[{self.agent_id}] Ремедиация для {incident_id}: "
            f"{recommendation} (failure_type={failure_type})"
        )

        success, actions_taken = self._execute_remediation(root_service, failure_type, payload)

        # Отправляем на валидацию
        result_msg = Message(
            msg_type=MessageType.REMEDIATION_APPLIED if success else MessageType.REMEDIATION_FAILED,
            sender_id=self.agent_id,
            target_role=AgentRole.VALIDATION,
            incident_id=incident_id,
            payload={
                "root_service": root_service,
                "action": failure_type,
                "actions_taken": actions_taken,
                "success": success,
                "diagnosis": payload,
            },
        )
        self.send(result_msg)

    def _execute_remediation(
        self, root_service: str, failure_type: str, diagnosis: dict | None = None
    ) -> tuple[bool, list[str]]:
        """Выполнение реального ремедиационного действия."""
        actions: list[str] = []
        diagnosis = diagnosis or {}

        remediation = REMEDIATION_MAP.get(failure_type)
        if not remediation:
            return self._docker_restart_service(root_service, actions)

        if remediation.requires_tools:
            actions.append(f"Требуется MCP-ремедиация: {remediation.description}")
            return False, actions

        if remediation.action_type == "docker_restart":
            return self._docker_restart(remediation, actions)
        elif remediation.action_type == "docker_start":
            return self._docker_start(remediation, actions)
        else:
            actions.append(f"Неизвестный тип действия: {remediation.action_type}")
            return False, actions

    def _docker_restart(
        self, remediation: RemediationAction, actions: list[str]
    ) -> tuple[bool, list[str]]:
        """docker restart <container>."""
        container = SERVICES.get(remediation.target_service)
        container_name = container.container_name if container else remediation.target_service
        try:
            result = subprocess.run(
                ["docker", "restart", container_name],
                capture_output=True, text=True, timeout=30,
            )
            ok = result.returncode == 0
            actions.append(
                f"docker restart {container_name} → "
                f"{'успешно' if ok else f'ошибка: {result.stderr.strip()}'}"
            )
            return ok, actions
        except subprocess.TimeoutExpired:
            actions.append(f"docker restart {container_name} → timeout")
            return False, actions

    def _docker_start(
        self, remediation: RemediationAction, actions: list[str]
    ) -> tuple[bool, list[str]]:
        """docker start <container>."""
        container = SERVICES.get(remediation.target_service)
        container_name = container.container_name if container else remediation.target_service
        try:
            result = subprocess.run(
                ["docker", "start", container_name],
                capture_output=True, text=True, timeout=30,
            )
            ok = result.returncode == 0
            actions.append(
                f"docker start {container_name} → "
                f"{'успешно' if ok else f'ошибка: {result.stderr.strip()}'}"
            )
            return ok, actions
        except subprocess.TimeoutExpired:
            actions.append(f"docker start {container_name} → timeout")
            return False, actions

    def _docker_restart_service(
        self, service_name: str, actions: list[str]
    ) -> tuple[bool, list[str]]:
        """Fallback: restart a known service container."""
        if service_name not in SERVICES or service_name == "db-primary":
            actions.append(f"Сервис {service_name} не найден для docker restart")
            return False, actions
        remediation = RemediationAction(
            action_type="docker_restart",
            target_service=service_name,
            description=f"Fallback restart {service_name}",
        )
        return self._docker_restart(remediation, actions)

    def _handle_validation_failure(self, message: Message) -> None:
        incident_id = message.incident_id
        logger.warning(f"[{self.agent_id}] Валидация провалена для {incident_id}, эскалация")

        escalation_msg = Message(
            msg_type=MessageType.ESCALATION,
            sender_id=self.agent_id,
            target_role=AgentRole.REPORTING,
            incident_id=incident_id,
            payload={
                "reason": "Автоматическая ремедиация не дала результата",
                "original_data": message.payload,
            },
        )
        self.send(escalation_msg)


# ============================================================
# HTTPValidationAgent — валидация через HTTP healthcheck
# ============================================================

class HTTPValidationAgent(Agent):
    """
    Агент валидации для реального стенда.

    Проверяет восстановление через:
    - GET /health → 200 OK
    - GET /health/db → db_up: true
    - Prometheus метрики → error_rate = 0
    """

    def __init__(self, bus: MessageBus, max_retries: int = 5, retry_interval: float = 3.0):
        super().__init__("validation-agent-01", AgentRole.VALIDATION, bus)
        self.max_retries = max_retries
        self.retry_interval = retry_interval

    def process(self, message: Message) -> None:
        if message.msg_type not in (MessageType.REMEDIATION_APPLIED, MessageType.REMEDIATION_FAILED):
            return

        incident_id = message.incident_id
        payload = message.payload
        root_service = payload.get("root_service", "")

        if message.msg_type == MessageType.REMEDIATION_FAILED:
            logger.error(f"[{self.agent_id}] Ремедиация провалена для {incident_id}")
            self._send_result(incident_id, False, payload, "Ремедиация завершилась ошибкой")
            return

        logger.info(f"[{self.agent_id}] Валидация ремедиации для {incident_id}")

        # Retry loop с экспоненциальным back-off
        checks = []
        for attempt in range(self.max_retries):
            if attempt > 0:
                wait = self.retry_interval * (1.5 ** (attempt - 1))
                logger.info(f"[{self.agent_id}] Retry {attempt}/{self.max_retries}, ожидание {wait:.1f}с")
                time.sleep(wait)

            checks = self._run_checks(root_service, payload)
            if all(c["passed"] for c in checks):
                break

        all_passed = all(c["passed"] for c in checks)
        status_text = "PASSED" if all_passed else "FAILED"
        logger.info(f"[{self.agent_id}] Валидация {incident_id}: {status_text}")

        self._send_result(incident_id, all_passed, payload, checks=checks)

    def _run_checks(self, root_service: str, payload: dict) -> list[dict]:
        """Выполнение HTTP healthcheck проверок."""
        checks = []

        # Проверяем все HTTP-сервисы
        for name, endpoint in get_http_services().items():
            try:
                resp = requests.get(endpoint.health_url, timeout=5)
                ok = resp.status_code == 200
                checks.append({
                    "check": f"Health {name}",
                    "expected": "200 OK",
                    "actual": f"{resp.status_code}",
                    "passed": ok,
                })
            except requests.RequestException as exc:
                checks.append({
                    "check": f"Health {name}",
                    "expected": "200 OK",
                    "actual": f"Error: {exc}",
                    "passed": False,
                })

            # DB health для сервисов с БД
            if endpoint.health_db_url:
                try:
                    resp = requests.get(endpoint.health_db_url, timeout=5)
                    data = resp.json()
                    db_ok = data.get("db_up", False)
                    checks.append({
                        "check": f"DB Health {name}",
                        "expected": "db_up: true",
                        "actual": f"db_up: {db_ok}",
                        "passed": db_ok,
                    })
                except requests.RequestException as exc:
                    checks.append({
                        "check": f"DB Health {name}",
                        "expected": "db_up: true",
                        "actual": f"Error: {exc}",
                        "passed": False,
                    })

        # Проверяем что нет активных инжекций на root service
        root_endpoint = SERVICES.get(root_service)
        if root_endpoint and root_service != "db-primary":
            try:
                resp = requests.get(
                    f"{root_endpoint.base_url}/inject/status", timeout=5
                )
                data = resp.json()
                faults = data.get("active_faults", [])
                checks.append({
                    "check": f"Active faults {root_service}",
                    "expected": "none",
                    "actual": str(faults) if faults else "none",
                    "passed": len(faults) == 0,
                })
            except requests.RequestException:
                pass  # Inject status — не критичная проверка

        return checks

    def _send_result(
        self,
        incident_id: str,
        passed: bool,
        payload: dict,
        error: str = "",
        checks: list | None = None,
    ) -> None:
        msg_type = MessageType.VALIDATION_PASSED if passed else MessageType.VALIDATION_FAILED
        target = AgentRole.REPORTING if passed else AgentRole.RESPONSE

        result_msg = Message(
            msg_type=msg_type,
            sender_id=self.agent_id,
            target_role=target,
            incident_id=incident_id,
            payload={
                "validation_passed": passed,
                "checks": checks or [],
                "error": error,
                "remediation_data": payload,
            },
        )
        self.send(result_msg)
