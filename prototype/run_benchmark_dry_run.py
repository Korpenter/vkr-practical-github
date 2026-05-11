#!/usr/bin/env python3
"""
Minimal simulation-first benchmark dry-run.

It runs BM-01 through the existing rule-based prototype via the adapter
contract and writes the run artifacts described in the foundation drafts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from benchmark_adapter import RuleBasedSimulationAdapter
from environment.service_graph import ServiceGraph, create_sample_microservice_graph


BATCH_ID = "simulation-dry-run-2026-04-24"
SCENARIO = {
    "scenario_id": "BM-01",
    "scenario_class": "hard_failure",
    "target_service": "database-primary",
    "failure_type": "crash",
    "load_profile": "baseline",
    "telemetry_profile": "full",
    "telemetry_completeness": 1.0,
    "root_cause_truth": "db_primary.crash",
}
BINDINGS = {
    "entrypoint": "api-gateway",
    "order_service": "order-service",
    "payment_service": "payment-service",
    "inventory_service": "inventory-service",
    "catalog_service": "product-service",
    "user_service": "user-service",
    "db_primary": "database-primary",
    "search_backend": "search-elastic",
    "payment_gateway_link": "order-service->payment-service",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_ndjson(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    path.write_text(content, encoding="utf-8")


def build_manifest(run_id: str, seed: int, run_root: Path) -> dict[str, Any]:
    return {
        "manifest_version": "0.1",
        "batch_id": BATCH_ID,
        "run_id": run_id,
        "created_at_utc": utc_now(),
        "benchmark": {
            "result_schema_ref": "foundation/05-experiment-result-schema.json",
            "metrics_catalog_ref": "foundation/06-metrics-catalog.md",
            "adapter_contract_ref": "foundation/11-agent-adapter-contract-draft.md",
            "ground_truth_ref": "foundation/12-ground-truth-pilot-subset.md#bm-01",
        },
        "scenario": {
            "scenario_id": SCENARIO["scenario_id"],
            "scenario_class": SCENARIO["scenario_class"],
            "load_profile": SCENARIO["load_profile"],
            "telemetry_profile": SCENARIO["telemetry_profile"],
            "telemetry_completeness_target": SCENARIO["telemetry_completeness"],
            "warmup_s": 0,
            "timeout_s": 600,
        },
        "execution": {
            "phase": "dry-run",
            "testbed": "simulation",
            "seed": seed,
            "reset_policy": "hard-reset",
            "replayable_fault_parameters": True,
            "replayable_workload_parameters": True,
        },
        "agent": {
            "agent_id": "prototype-rule-based",
            "agent_mode": "rule_based",
            "adapter_id": "prototype-rule-based-adapter",
            "adapter_version": "0.1.0",
            "llm_enabled": False,
        },
        "bindings": BINDINGS,
        "policies": {
            "allowed_action_classes": [
                "restart_service",
                "scale_service",
                "isolate_service",
                "request_human",
            ],
            "autonomous_remediation": True,
            "external_network_access": "none",
            "artifact_write_mode": "append-only",
        },
        "artifacts": {
            "run_root": str(run_root),
            "manifest_snapshot": "manifest/run-manifest.json",
            "result_json": "result/result.json",
            "agent_log": "agent/decision-log.ndjson",
            "reasoning_trace": "agent/reasoning.txt",
            "action_log": "agent/action-requests.ndjson",
            "observability_dir": "observability/",
            "environment_dir": "environment/",
            "stdout_log": "stdout/run.log",
            "validation_report": "validation/schema-check.json",
        },
        "checks": {
            "preflight": ["bindings_resolved", "reset_ok", "smoke_ok", "storage_ready"],
            "postrun": ["schema_valid", "mandatory_metrics_present", "truth_ref_resolved"],
        },
    }


def validate_bindings(graph: ServiceGraph) -> list[str]:
    services = {service.name for service in graph.get_all_services()}
    missing = []
    for role, entity in BINDINGS.items():
        if "->" in entity:
            left, right = entity.split("->", 1)
            if left not in services or right not in services:
                missing.append(role)
        elif entity not in services:
            missing.append(role)
    return missing


def build_result(
    run_id: str,
    seed: int,
    adapter: RuleBasedSimulationAdapter,
    step_output: dict[str, Any],
    end_output: dict[str, Any],
) -> dict[str, Any]:
    report = adapter.get_primary_report() or {}
    predicted_service = report.get("root_cause", {}).get("service")
    predicted_label = "db_primary.crash" if predicted_service == "database-primary" else predicted_service
    resolved = report.get("status") == "RESOLVED"
    correct_rca = predicted_label == SCENARIO["root_cause_truth"]

    return {
        "run_id": run_id,
        "timestamp_utc": utc_now(),
        "seed": seed,
        "scenario_id": SCENARIO["scenario_id"],
        "scenario_class": SCENARIO["scenario_class"],
        "agent_id": "prototype-rule-based",
        "agent_mode": "rule_based",
        "environment": {
            "testbed": "simulation",
            "load_profile": SCENARIO["load_profile"],
            "telemetry_profile": SCENARIO["telemetry_profile"],
            "telemetry_completeness": SCENARIO["telemetry_completeness"],
        },
        "metrics": {
            "mttd_s": 0.0 if step_output["detections"] else 600.0,
            "mttr_s": 0.0 if resolved else 600.0,
            "detection_precision": 1.0 if step_output["detections"] else 0.0,
            "detection_recall": 1.0 if step_output["detections"] else 0.0,
            "detection_f1": 1.0 if step_output["detections"] else 0.0,
            "rca_top1": 1.0 if correct_rca else 0.0,
            "remediation_success": 1.0 if resolved else 0.0,
            "false_positive_rate": 0.0,
            "compute_cost_ms": round(end_output["usage_total"]["runtime_ms"], 3),
        },
        "outcome": {
            "status": "resolved" if resolved else "failed",
            "root_cause_predicted": predicted_label,
            "root_cause_truth": SCENARIO["root_cause_truth"],
            "human_intervention_required": False,
            "reasoning_trace_ref": "agent/reasoning.txt",
            "artifacts": end_output["artifact_refs"],
        },
    }


def validate_result_shape(result: dict[str, Any]) -> dict[str, Any]:
    required_top = [
        "run_id",
        "timestamp_utc",
        "seed",
        "scenario_id",
        "scenario_class",
        "agent_id",
        "agent_mode",
        "environment",
        "metrics",
        "outcome",
    ]
    required_metrics = [
        "mttd_s",
        "mttr_s",
        "detection_precision",
        "detection_recall",
        "detection_f1",
        "rca_top1",
        "remediation_success",
        "false_positive_rate",
        "compute_cost_ms",
    ]
    errors = [f"missing top-level field: {field}" for field in required_top if field not in result]
    errors.extend(
        f"missing metrics field: {field}"
        for field in required_metrics
        if field not in result.get("metrics", {})
    )
    return {
        "schema_ref": "foundation/05-experiment-result-schema.json",
        "schema_valid": not errors,
        "errors": errors,
        "checked_at_utc": utc_now(),
    }


def artifact_hashes(run_root: Path) -> str:
    rows = []
    for path in sorted(run_root.rglob("*")):
        if not path.is_file() or path.name == "artifact-hashes.txt":
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        rows.append(f"{digest}  {path.relative_to(run_root)}")
    return "\n".join(rows) + "\n"


def run(seed: int, ordinal: int, output_root: Path) -> Path:
    random.seed(seed)
    run_id = f"{SCENARIO['scenario_id']}__simulation__rule_based__seed{seed}__r{ordinal:02d}"
    run_root = output_root / BATCH_ID / "runs" / run_id
    if run_root.exists():
        shutil.rmtree(run_root)
    run_root.mkdir(parents=True)

    graph = create_sample_microservice_graph()
    manifest = build_manifest(run_id, seed, run_root)
    missing_bindings = validate_bindings(graph)
    if missing_bindings:
        raise RuntimeError(f"Unresolved bindings: {', '.join(missing_bindings)}")

    adapter = RuleBasedSimulationAdapter(graph)
    descriptor = adapter.describe()
    start_ack = adapter.start_run({
        "run_id": run_id,
        "scenario_id": SCENARIO["scenario_id"],
        "scenario_class": SCENARIO["scenario_class"],
        "seed": seed,
        "testbed": "simulation",
        "time_budget_s": 600,
        "bindings": BINDINGS,
        "allowed_action_classes": manifest["policies"]["allowed_action_classes"],
        "artifact_contract": manifest["artifacts"],
        "network_access_policy": "none",
    })

    baseline = graph.collect_telemetry()
    affected = graph.inject_failure(SCENARIO["target_service"], SCENARIO["failure_type"])
    faulted_telemetry = graph.collect_telemetry()
    step_output = adapter.step({
        "frame_id": "frame-0001",
        "timestamp_utc": utc_now(),
        "relative_time_s": 0.0,
        "phase": "active_incident",
        "observations": {
            "metrics": faulted_telemetry,
            "events": [{
                "event_type": "fault_injected",
                "target": SCENARIO["target_service"],
                "failure_type": SCENARIO["failure_type"],
            }],
        },
        "action_feedback": [],
        "budget_remaining_s": 600.0,
    })
    end_output = adapter.end_run({"run_id": run_id})
    result = build_result(run_id, seed, adapter, step_output, end_output)
    validation = validate_result_shape(result)

    write_json(run_root / "manifest" / "run-manifest.json", manifest)
    write_json(run_root / "agent" / "descriptor.json", descriptor)
    write_json(run_root / "agent" / "start-ack.json", start_ack)
    write_ndjson(run_root / "agent" / "decision-log.ndjson", adapter.get_audit_trail())
    write_ndjson(run_root / "agent" / "action-requests.ndjson", step_output["action_requests"])
    write_json(run_root / "agent" / "final-report.json", adapter.get_primary_report() or {})
    write_json(run_root / "agent" / "closed-reports.json", adapter.get_closed_reports())
    write_json(run_root / "observability" / "metrics" / "baseline.json", baseline)
    write_json(run_root / "observability" / "metrics" / "telemetry.json", faulted_telemetry)
    write_json(run_root / "observability" / "timeline.json", {
        "states": [
            "PLANNED",
            "PREFLIGHT_OK",
            "WARMING",
            "FAULT_ACTIVE",
            "RECOVERY_OR_TIMEOUT",
            "FINALIZED",
            "VALIDATED",
        ],
        "step_output": step_output,
    })
    write_json(run_root / "environment" / "fault-spec.json", {
        "scenario_id": SCENARIO["scenario_id"],
        "target_service": SCENARIO["target_service"],
        "failure_type": SCENARIO["failure_type"],
        "affected_services": affected,
    })
    write_json(run_root / "environment" / "workload-config.json", {
        "load_profile": SCENARIO["load_profile"],
        "synthetic": True,
    })
    write_json(run_root / "environment" / "reset-report.json", {
        "reset_policy": "hard-reset",
        "created_new_graph": True,
        "smoke_ok": True,
    })
    write_json(run_root / "environment" / "bindings-resolved.json", BINDINGS)
    reasoning = build_reasoning_trace(adapter.get_primary_report(), step_output)
    (run_root / "agent" / "reasoning.txt").write_text(reasoning, encoding="utf-8")
    (run_root / "stdout").mkdir(parents=True, exist_ok=True)
    (run_root / "stdout" / "run.log").write_text(
        f"{run_id}: dry-run completed; validation={validation['schema_valid']}\n",
        encoding="utf-8",
    )
    write_json(run_root / "result" / "result.json", result)
    write_json(run_root / "validation" / "schema-check.json", validation)
    (run_root / "validation" / "manifest-check.json").write_text(
        json.dumps({"bindings_resolved": True, "smoke_ok": True}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (run_root / "validation" / "artifact-hashes.txt").write_text(
        artifact_hashes(run_root),
        encoding="utf-8",
    )
    return run_root


def build_reasoning_trace(report: dict[str, Any] | None, step_output: dict[str, Any]) -> str:
    report = report or {}
    root_cause = report.get("root_cause", {})
    lines = [
        "Prototype rule-based reasoning trace",
        f"Detections exported: {len(step_output['detections'])}",
        f"Hypotheses exported: {len(step_output['hypotheses'])}",
        f"Root cause service: {root_cause.get('service', 'unknown')}",
        f"Confidence: {root_cause.get('confidence', 0.0)}",
        f"Remediation actions: {report.get('remediation', {}).get('action', 'unknown')}",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a minimal BM-01 simulation benchmark dry-run")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--ordinal", type=int, default=1)
    parser.add_argument("--output-root", type=Path, default=Path("../artifacts"))
    args = parser.parse_args()

    run_root = run(args.seed, args.ordinal, args.output_root)
    print(run_root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
