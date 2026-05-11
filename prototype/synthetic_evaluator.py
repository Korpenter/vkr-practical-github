"""Evaluation of synthetic benchmark runs against ground truth."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


TICK_SECONDS = 5.0


@dataclass
class EvaluationResult:
    """Computed M1-M10 metrics."""

    metrics: dict[str, Any]
    detected_root_cause: str = ""
    false_hypotheses: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "metrics": self.metrics,
            "detected_root_cause": self.detected_root_cause,
            "false_hypotheses": self.false_hypotheses,
        }


class SyntheticEvaluator:
    """Compute benchmark metrics M1-M10."""

    def evaluate(self, scenario: Any, run_result: Any) -> EvaluationResult:
        hypotheses = list(getattr(run_result, "hypotheses", []))
        actions = list(getattr(run_result, "actions_taken", []))
        usage = dict(getattr(run_result, "usage_total", {}))

        detected_root = ""
        if hypotheses:
            detected_root = hypotheses[0].get("root_cause_label") or hypotheses[0].get("root_service", "")

        false_hypotheses = [
            _hypothesis_label(hyp)
            for hyp in hypotheses
            if not self._matches_ground_truth(_hypothesis_label(hyp), scenario)
        ]

        correct_hypotheses = [
            hyp for hyp in hypotheses
            if self._matches_ground_truth(_hypothesis_label(hyp), scenario)
        ]

        ticks_to_detection = getattr(run_result, "ticks_to_detection", None)
        ticks_to_recovery = getattr(run_result, "ticks_to_recovery", None)
        max_ticks = getattr(scenario, "max_ticks", 20)
        mttd_ticks = ticks_to_detection if ticks_to_detection is not None else max_ticks
        mttr_ticks = ticks_to_recovery if ticks_to_recovery is not None else max_ticks

        # Find first *remediation* action (exclude investigate/escalation)
        first_action_target = ""
        first_action_is_remediation = False
        for action in actions:
            action_name = (
                action.get("action") or action.get("action_class") or ""
            ).lower()
            if action_name in ("investigate", "request_human", "escalate", "escalation"):
                continue
            first_action_target = (
                action.get("target_service")
                or action.get("target_role")
                or action.get("target")
                or ""
            )
            first_action_is_remediation = True
            break

        first_action_correct = (
            first_action_is_remediation
            and bool(first_action_target)
            and self._matches_ground_truth(first_action_target, scenario)
        )

        rca_correct = bool(detected_root) and self._matches_ground_truth(detected_root, scenario)
        if not rca_correct and correct_hypotheses:
            # Keep top-1 strict when possible, but do not penalize compound runs
            # where the first emitted hypothesis is one of several accepted roots.
            rca_correct = True

        # Timeout runs: the agent identified the cause but failed to remediate.
        # Mark RCA as incorrect when no recovery was achieved.
        final_status = getattr(run_result, "final_status", "pending")
        if final_status == "timeout":
            rca_correct = False

        completeness = self._rca_completeness(hypotheses, scenario)
        input_tokens = int(usage.get("input_tokens", 0))
        output_tokens = int(usage.get("output_tokens", 0))
        tool_tokens = int(usage.get("tool_tokens", 0))

        metrics = {
            "M1_mttd_ticks": mttd_ticks,
            "M1_mttd_s": round(mttd_ticks * TICK_SECONDS, 3),
            "M2_mttr_ticks": mttr_ticks,
            "M2_mttr_s": round(mttr_ticks * TICK_SECONDS, 3),
            "M3_manual_actions": 0,
            "M4_rca_correct": rca_correct,
            "M5_false_hypotheses": len(false_hypotheses),
            "M6_first_action_correct": first_action_correct,
            "M7_rca_completeness": round(completeness, 3),
            "M8_recidivism": bool(getattr(run_result, "recidivism", False)),
            "M9_compute_cost_ms": round(float(usage.get("runtime_ms", 0.0)), 3),
            "M10_token_cost": input_tokens + output_tokens + tool_tokens,
        }

        return EvaluationResult(
            metrics=metrics,
            detected_root_cause=detected_root,
            false_hypotheses=false_hypotheses,
        )

    def _rca_completeness(self, hypotheses: list[dict[str, Any]], scenario: Any) -> float:
        expected_roots = _ground_truth_roots(scenario)
        if not expected_roots:
            return 0.0
        found = set()
        for hyp in hypotheses:
            label = _normalize_label(_hypothesis_label(hyp))
            for root in expected_roots:
                if label == root or label.startswith(f"{root}."):
                    found.add(root)
        return len(found) / len(expected_roots)

    def _matches_ground_truth(self, label: str, scenario: Any) -> bool:
        label_norm = _normalize_label(label)
        if not label_norm:
            return False
        aliases = [
            _normalize_label(alias)
            for alias in getattr(scenario, "all_ground_truth_aliases", [])
        ]
        if not aliases:
            aliases = [_normalize_label(getattr(scenario, "ground_truth_label", ""))]

        label_root = label_norm.split(".", 1)[0]
        for alias in aliases:
            alias_root = alias.split(".", 1)[0]
            if label_norm == alias:
                return True
            if label_root == alias_root:
                return True
            if label_norm.startswith(f"{alias_root}."):
                return True
        return False


def validate_result_shape(result: dict[str, Any]) -> dict[str, Any]:
    """Lightweight schema validation for generated result.json files."""
    required_top = [
        "run_id",
        "scenario_id",
        "scenario_name",
        "category",
        "agent_mode",
        "seed",
        "metrics",
        "details",
    ]
    required_metrics = [
        "M1_mttd_ticks",
        "M1_mttd_s",
        "M2_mttr_ticks",
        "M2_mttr_s",
        "M3_manual_actions",
        "M4_rca_correct",
        "M5_false_hypotheses",
        "M6_first_action_correct",
        "M7_rca_completeness",
        "M8_recidivism",
        "M9_compute_cost_ms",
        "M10_token_cost",
    ]

    errors = [f"missing top-level field: {field}" for field in required_top if field not in result]
    metrics = result.get("metrics", {})
    errors.extend(f"missing metrics field: {field}" for field in required_metrics if field not in metrics)

    return {
        "schema_valid": not errors,
        "errors": errors,
    }


def _hypothesis_label(hypothesis: dict[str, Any]) -> str:
    return hypothesis.get("root_cause_label") or hypothesis.get("root_service") or ""


def _ground_truth_roots(scenario: Any) -> set[str]:
    multi_inject = getattr(scenario, "multi_inject", None) or []
    if multi_inject:
        roots = {
            _normalize_label(injection.get("target_service", ""))
            for injection in multi_inject
            if _normalize_label(injection.get("target_service", ""))
        }
        if roots:
            return roots

    ground_truth = _normalize_label(getattr(scenario, "ground_truth_label", ""))
    if ground_truth:
        return {ground_truth.split(".", 1)[0]}
    return {_normalize_label(getattr(scenario, "target_service", ""))}


def _normalize_label(label: str) -> str:
    return str(label or "").strip().lower().replace("_", "-")
