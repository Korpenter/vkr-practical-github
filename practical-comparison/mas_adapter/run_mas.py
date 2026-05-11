#!/usr/bin/env python3
"""Collect live telemetry for the future MAS adapter.

This module intentionally does not implement the MAS agent itself. It prepares
the contract between the real Docker Compose stand and the future agent:

* fetch /health and /metrics from each microservice;
* parse Prometheus text metrics;
* build an observation frame compatible with the prototype fields;
* save reproducible artifacts under results/mas_resolution.

When --run-agent is passed, the script fails with a clear message because the
MAS decision layer is outside the scope of this preparation step.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "results" / "mas_resolution"


@dataclass(frozen=True)
class ServiceEndpoint:
    name: str
    base_url: str
    container: str
    dependencies: tuple[str, ...] = ()


@dataclass(frozen=True)
class HttpResult:
    ok: bool
    status_code: int | None
    body: str
    error: str = ""


Fetch = Callable[[str, float], HttpResult]


DEFAULT_SERVICES: tuple[ServiceEndpoint, ...] = (
    ServiceEndpoint(
        name="api-gateway",
        base_url="http://localhost:8080",
        container="api-gateway",
        dependencies=("user-service", "order-service"),
    ),
    ServiceEndpoint(
        name="user-service",
        base_url="http://localhost:8081",
        container="user-service",
    ),
    ServiceEndpoint(
        name="order-service",
        base_url="http://localhost:8082",
        container="order-service",
        dependencies=("payment-service", "db-primary"),
    ),
    ServiceEndpoint(
        name="payment-service",
        base_url="http://localhost:8083",
        container="payment-service",
        dependencies=("db-primary",),
    ),
)


class MASNotImplemented(RuntimeError):
    """Raised when a caller asks this preparation script to run the MAS agent."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def fetch_url(url: str, timeout: float) -> HttpResult:
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return HttpResult(True, response.status, body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return HttpResult(True, exc.code, body)
    except Exception as exc:
        return HttpResult(False, None, "", str(exc))


def parse_prometheus_text(text: str) -> dict[str, list[float]]:
    """Parse Prometheus text exposition into metric-name -> observed values."""
    metrics: dict[str, list[float]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue

        metric_with_labels, raw_value = parts[0], parts[1]
        metric_name = metric_with_labels.split("{", 1)[0]
        try:
            value = float(raw_value)
        except ValueError:
            continue

        metrics.setdefault(metric_name, []).append(value)

    return metrics


def metric_sum(metrics: dict[str, list[float]], name: str, default: float = 0.0) -> float:
    values = metrics.get(name)
    return sum(values) if values else default


def metric_last(metrics: dict[str, list[float]], name: str, default: float = 0.0) -> float:
    values = metrics.get(name)
    return values[-1] if values else default


def average_latency_ms(metrics: dict[str, list[float]], prefix: str) -> float:
    count = metric_sum(metrics, f"{prefix}_count")
    total_seconds = metric_sum(metrics, f"{prefix}_sum")
    if count <= 0:
        return 15.0
    return round((total_seconds / count) * 1000.0, 1)


def decode_health(result: HttpResult) -> tuple[str, dict]:
    if not result.ok:
        return "failed", {"error": result.error}

    try:
        payload = json.loads(result.body) if result.body else {}
    except json.JSONDecodeError:
        payload = {"raw": result.body}

    if result.status_code is not None and result.status_code >= 500:
        return "degraded", payload
    if payload.get("status") in {"degraded", "failed"}:
        return str(payload["status"]), payload
    return "healthy", payload


def decode_json_payload(result: HttpResult | None) -> dict:
    if result is None:
        return {}
    if not result.ok:
        return {"error": result.error}
    try:
        return json.loads(result.body) if result.body else {}
    except json.JSONDecodeError:
        return {"raw": result.body}


def build_service_observation(
    endpoint: ServiceEndpoint,
    health: HttpResult,
    metrics_text: str,
    inject_status: HttpResult | None = None,
    db_health: HttpResult | None = None,
) -> dict:
    status, health_payload = decode_health(health)
    metrics = parse_prometheus_text(metrics_text)
    inject_payload = decode_json_payload(inject_status)
    db_health_payload = decode_json_payload(db_health)

    cpu_usage = 15.0
    memory_usage = 25.0
    latency_ms = 15.0
    error_rate = 0.0
    signals: dict[str, float | int | str] = {}

    if endpoint.name == "api-gateway":
        cpu_spike = metric_last(metrics, "gateway_cpu_spike_active")
        cpu_usage = 95.0 if cpu_spike >= 1 else 15.0
        latency_ms = average_latency_ms(metrics, "gateway_request_duration_seconds")
        error_rate = 0.6 if status != "healthy" else 0.0
        signals["gateway_cpu_spike_active"] = cpu_spike
        signals["gateway_upstream_timeout_seconds"] = metric_last(
            metrics, "gateway_upstream_timeout_seconds", 5.0
        )
        signals["gateway_upstream_latency_ms"] = average_latency_ms(
            metrics, "gateway_upstream_duration_seconds"
        )
    elif endpoint.name == "payment-service":
        leaked_mb = metric_last(metrics, "payment_memory_leak_mb")
        memory_usage = min(99.0, 20.0 + leaked_mb)
        latency_ms = average_latency_ms(metrics, "payment_request_duration_seconds")
        error_rate = 0.6 if status != "healthy" else 0.0
        signals["payment_memory_leak_mb"] = leaked_mb
        signals["payment_error_rate_injection"] = metric_last(metrics, "payment_error_rate_injection")
        signals["payment_db_slow_delay_seconds"] = metric_last(metrics, "payment_db_slow_delay_seconds")
        signals["payment_db_up"] = metric_last(metrics, "payment_db_up", 1.0)
    elif endpoint.name == "order-service":
        latency_ms = average_latency_ms(metrics, "order_request_duration_seconds")
        error_rate = 0.6 if status != "healthy" else 0.0
        signals["order_db_up"] = metric_last(metrics, "order_db_up", 1.0)
        signals["order_leaked_connections"] = metric_last(metrics, "order_leaked_connections")
        signals["order_disk_fill_mb"] = metric_last(metrics, "order_disk_fill_mb")
    elif endpoint.name == "user-service":
        slow = metric_last(metrics, "user_slow_injection_active")
        latency_ms = average_latency_ms(metrics, "user_request_duration_seconds")
        signals["user_slow_injection_active"] = slow
        signals["user_slow_injection_delay_seconds"] = metric_last(
            metrics, "user_slow_injection_delay_seconds"
        )

    observation = {
        "service": endpoint.name,
        "container": endpoint.container,
        "dependencies": list(endpoint.dependencies),
        "status": status,
        "health": {
            "http_status": health.status_code,
            "payload": health_payload,
        },
        "faults": {
            "http_status": inject_status.status_code if inject_status is not None else None,
            "payload": inject_payload,
            "active_faults": inject_payload.get("active_faults", []),
        },
        "cpu_usage": round(cpu_usage, 1),
        "memory_usage": round(memory_usage, 1),
        "error_rate": round(error_rate, 4),
        "latency_ms": round(latency_ms, 1),
        "signals": signals,
    }
    if db_health is not None:
        observation["db_health"] = {
            "http_status": db_health.status_code,
            "payload": db_health_payload,
        }
    return observation


def collect_observation_frame(
    services: Iterable[ServiceEndpoint] = DEFAULT_SERVICES,
    timeout: float = 2.0,
    fetch: Fetch = fetch_url,
    collected_at: str | None = None,
) -> dict:
    observations = []
    for endpoint in services:
        health = fetch(f"{endpoint.base_url}/health", timeout)
        metrics = fetch(f"{endpoint.base_url}/metrics", timeout)
        inject_status = fetch(f"{endpoint.base_url}/inject/status", timeout)
        db_health = (
            fetch(f"{endpoint.base_url}/health/db", timeout)
            if "db-primary" in endpoint.dependencies
            else None
        )
        observations.append(
            build_service_observation(
                endpoint=endpoint,
                health=health,
                metrics_text=metrics.body if metrics.ok else "",
                inject_status=inject_status,
                db_health=db_health,
            )
        )

    return {
        "schema_version": "mas-observation-frame/v1",
        "collected_at": collected_at or utc_now(),
        "source": "practical-comparison/docker-compose",
        "services": observations,
    }


def write_artifacts(frame: dict, output_dir: Path, collected_at: str | None = None) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = (collected_at or frame.get("collected_at") or utc_now()).replace(":", "-")

    latest_path = output_dir / "latest_observation.json"
    timestamped_path = output_dir / f"observation_{timestamp}.json"
    timeline_path = output_dir / "latest_timeline.json"

    timeline = {
        "schema_version": "mas-timeline/v1",
        "created_at": frame.get("collected_at"),
        "events": [
            {
                "type": "telemetry_collected",
                "service_count": len(frame.get("services", [])),
                "source": frame.get("source"),
            }
        ],
        "note": "MAS agent execution is intentionally not implemented in this preparation step.",
    }

    for path, payload in (
        (latest_path, frame),
        (timestamped_path, frame),
        (timeline_path, timeline),
    ):
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return {
        "latest_observation": str(latest_path),
        "timestamped_observation": str(timestamped_path),
        "latest_timeline": str(timeline_path),
    }


def run_future_agent(_: dict) -> None:
    raise MASNotImplemented(
        "MAS agent implementation is not connected yet. "
        "This script only prepares telemetry artifacts and the adapter contract."
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Prepare live telemetry for the future MAS adapter")
    parser.add_argument("--timeout", type=float, default=2.0, help="HTTP timeout per endpoint")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory for observation artifacts",
    )
    parser.add_argument(
        "--run-agent",
        action="store_true",
        help="Fail explicitly until the MAS agent implementation is available",
    )
    parser.add_argument("--print-json", action="store_true", help="Print the observation frame")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    started = time.monotonic()
    frame = collect_observation_frame(timeout=args.timeout)
    artifacts = write_artifacts(frame, args.output_dir)

    summary = {
        "status": "telemetry_prepared",
        "duration_s": round(time.monotonic() - started, 3),
        "artifacts": artifacts,
        "service_count": len(frame["services"]),
    }

    if args.print_json:
        print(json.dumps(frame, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(summary, indent=2, ensure_ascii=False))

    if args.run_agent:
        try:
            run_future_agent(frame)
        except MASNotImplemented as exc:
            print(str(exc), file=sys.stderr)
            return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
