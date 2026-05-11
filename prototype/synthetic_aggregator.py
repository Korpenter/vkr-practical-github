"""Aggregation helpers for synthetic benchmark results."""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

from scenarios.synthetic_catalog import list_synthetic_scenarios


class SyntheticAggregator:
    """Aggregate run results and render dissertation-ready tables."""

    def aggregate(self, results: list[Any]) -> dict[str, Any]:
        rows = [_as_row(result) for result in results]
        groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            groups[(row["scenario_id"], row["agent_mode"], row["llm_model"] or "none")].append(row)

        grouped = {}
        for key, group_rows in groups.items():
            scenario_id, mode, model = key
            grouped["|".join(key)] = {
                "scenario_id": scenario_id,
                "agent_mode": mode,
                "llm_model": None if model == "none" else model,
                "runs": len(group_rows),
                "recovery_rate": _mean([1.0 if row["final_status"] == "recovered" else 0.0 for row in group_rows]),
                "rca_accuracy": _mean([1.0 if row["metrics"].get("M4_rca_correct") else 0.0 for row in group_rows]),
                "mean_mttd_s": _mean_metric(group_rows, "M1_mttd_s"),
                "median_mttd_s": _median_metric(group_rows, "M1_mttd_s"),
                "mean_mttr_s": _mean_metric(group_rows, "M2_mttr_s"),
                "median_mttr_s": _median_metric(group_rows, "M2_mttr_s"),
                "median_token_cost": _median_metric(group_rows, "M10_token_cost"),
                "median_compute_cost_ms": _median_metric(group_rows, "M9_compute_cost_ms"),
                "median_external_calls": _median_usage_metric(group_rows, "external_calls"),
            }

        data = {
            "groups": grouped,
            "tables": {
                "table_11": self.table_11(rows),
                "table_13": self.table_13(rows),
                "table_13a": self.table_13a(rows),
                "table_14": self.table_14(rows),
            },
        }
        return data

    def to_markdown_table(self, data: dict[str, Any]) -> str:
        """Return all generated markdown tables."""
        tables = data.get("tables", data)
        parts = []
        if "table_11" in tables:
            parts.append("### Таблица 11. Rule-based vs Hybrid\n\n" + tables["table_11"])
        if "table_13" in tables:
            parts.append("### Таблица 13. Сравнение LLM в hybrid-режиме\n\n" + tables["table_13"])
        if "table_13a" in tables:
            parts.append("### Таблица 13а. Эффект оптимизации LLM-диагностики\n\n" + tables["table_13a"])
        if "table_14" in tables:
            parts.append("### Таблица 14. Сводное сравнение режимов\n\n" + tables["table_14"])
        return "\n\n".join(parts)

    def table_11(self, rows: list[dict[str, Any]]) -> str:
        lines = [
            "| Сценарий | RB RCA | RB MTTR | Hybrid RCA | Hybrid MTTR | Hybrid tokens |",
            "| :--- | :---: | ---: | :---: | ---: | ---: |",
        ]
        for scenario_id in list_synthetic_scenarios():
            rb = _filter(rows, scenario_id=scenario_id, mode="rule_based")
            hybrid = _filter(rows, scenario_id=scenario_id, mode="hybrid")
            lines.append(
                "| {sid} | {rb_rca} | {rb_mttr} | {hy_rca} | {hy_mttr} | {hy_tok} |".format(
                    sid=scenario_id,
                    rb_rca=_pct_or_dash(_accuracy(rb)),
                    rb_mttr=_seconds_or_dash(_median_metric(rb, "M2_mttr_s")),
                    hy_rca=_pct_or_dash(_accuracy(hybrid)),
                    hy_mttr=_seconds_or_dash(_median_metric(hybrid, "M2_mttr_s")),
                    hy_tok=_number_or_dash(_median_metric(hybrid, "M10_token_cost")),
                )
            )
        return "\n".join(lines)

    def table_13(self, rows: list[dict[str, Any]]) -> str:
        hybrid_rows = [row for row in rows if row["agent_mode"] == "hybrid"]
        models = sorted({row["llm_model"] for row in hybrid_rows if row["llm_model"]})
        if not models:
            models = ["hybrid"]

        header = "| Метрика | " + " | ".join(_model_title(model) for model in models) + " |"
        sep = "| :--- | " + " | ".join("---:" for _ in models) + " |"
        metric_rows = [
            ("RCA accuracy", lambda group: _pct_or_dash(_accuracy(group))),
            ("Recovery rate", lambda group: _pct_or_dash(_recovery_rate(group))),
            ("Median MTTD", lambda group: _seconds_or_dash(_median_metric(group, "M1_mttd_s"))),
            ("Median MTTR", lambda group: _seconds_or_dash(_median_metric(group, "M2_mttr_s"))),
            ("Median tokens", lambda group: _number_or_dash(_median_metric(group, "M10_token_cost"))),
            ("Median LLM calls", lambda group: _number_or_dash(_median_usage_metric(group, "external_calls"))),
            ("Median compute, ms", lambda group: _ms_or_dash(_median_metric(group, "M9_compute_cost_ms"))),
        ]
        lines = [header, sep]
        for label, formatter in metric_rows:
            cells = []
            for model in models:
                group = [row for row in hybrid_rows if row["llm_model"] == model]
                if model == "hybrid" and not group:
                    group = hybrid_rows
                cells.append(formatter(group))
            lines.append("| " + label + " | " + " | ".join(cells) + " |")
        return "\n".join(lines)

    def table_13a(self, rows: list[dict[str, Any]]) -> str:
        comparison_rows = [
            row for row in rows
            if row["agent_mode"] in ("hybrid", "hybrid_unoptimized") and row["llm_model"]
        ]
        models = sorted({row["llm_model"] for row in comparison_rows if row["llm_model"]})
        lines = [
            "| LLM | Hybrid RCA | Unoptimized RCA | Hybrid tokens | Unoptimized tokens | Token ratio | Hybrid calls | Unoptimized calls |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        if not models:
            lines.append("| — | — | — | — | — | — | — | — |")
            return "\n".join(lines)

        for model in models:
            hybrid = [
                row for row in comparison_rows
                if row["agent_mode"] == "hybrid" and row["llm_model"] == model
            ]
            unoptimized = [
                row for row in comparison_rows
                if row["agent_mode"] == "hybrid_unoptimized" and row["llm_model"] == model
            ]
            hybrid_tokens = _median_metric(hybrid, "M10_token_cost")
            unoptimized_tokens = _median_metric(unoptimized, "M10_token_cost")
            lines.append(
                "| {model} | {hy_rca} | {un_rca} | {hy_tok} | {un_tok} | {ratio} | {hy_calls} | {un_calls} |".format(
                    model=_model_title(model),
                    hy_rca=_pct_or_dash(_accuracy(hybrid)),
                    un_rca=_pct_or_dash(_accuracy(unoptimized)),
                    hy_tok=_number_or_dash(hybrid_tokens),
                    un_tok=_number_or_dash(unoptimized_tokens),
                    ratio=_ratio_or_dash(unoptimized_tokens, hybrid_tokens),
                    hy_calls=_number_or_dash(_median_usage_metric(hybrid, "external_calls")),
                    un_calls=_number_or_dash(_median_usage_metric(unoptimized, "external_calls")),
                )
            )
        return "\n".join(lines)

    def table_14(self, rows: list[dict[str, Any]]) -> str:
        modes = ["rule_based", "ai_augmented", "hybrid", "hybrid_unoptimized"]
        lines = [
            "| Критерий | rule_based | ai_augmented | hybrid | hybrid_unoptimized |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
        criteria = [
            ("Runs", lambda group: str(len(group)) if group else "—"),
            ("Recovery rate", lambda group: _pct_or_dash(_recovery_rate(group))),
            ("RCA accuracy", lambda group: _pct_or_dash(_accuracy(group))),
            ("Median MTTD", lambda group: _seconds_or_dash(_median_metric(group, "M1_mttd_s"))),
            ("Median MTTR", lambda group: _seconds_or_dash(_median_metric(group, "M2_mttr_s"))),
            ("Median compute, ms", lambda group: _ms_or_dash(_median_metric(group, "M9_compute_cost_ms"))),
            ("Median tokens", lambda group: _number_or_dash(_median_metric(group, "M10_token_cost"))),
            ("Median LLM calls", lambda group: _number_or_dash(_median_usage_metric(group, "external_calls"))),
        ]
        for criterion, formatter in criteria:
            cells = []
            for mode in modes:
                group = [row for row in rows if row["agent_mode"] == mode]
                cells.append(formatter(group))
            lines.append("| " + criterion + " | " + " | ".join(cells) + " |")
        return "\n".join(lines)

    @staticmethod
    def load_results(output_dir: str | Path) -> list[dict[str, Any]]:
        """Load result.json files recursively from an output directory."""
        root = Path(output_dir)
        results = []
        for path in sorted(root.rglob("result.json")):
            try:
                results.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        return results


def _as_row(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        details = result.get("details", {})
        return {
            "run_id": result.get("run_id", ""),
            "scenario_id": result.get("scenario_id", ""),
            "agent_mode": result.get("agent_mode", ""),
            "llm_model": result.get("llm_model"),
            "seed": result.get("seed"),
            "final_status": details.get("final_status", result.get("final_status", "")),
            "metrics": result.get("metrics", {}),
            "usage_total": details.get("usage_total", result.get("usage_total", {})),
        }
    return {
        "run_id": getattr(result, "run_id", ""),
        "scenario_id": getattr(result, "scenario_id", ""),
        "agent_mode": getattr(result, "agent_mode", ""),
        "llm_model": getattr(result, "llm_model", None),
        "seed": getattr(result, "seed", None),
        "final_status": getattr(result, "final_status", ""),
        "metrics": getattr(result, "metrics", {}),
        "usage_total": getattr(result, "usage_total", {}),
    }


def _filter(rows: list[dict[str, Any]], scenario_id: str, mode: str) -> list[dict[str, Any]]:
    return [row for row in rows if row["scenario_id"] == scenario_id and row["agent_mode"] == mode]


def _mean_metric(rows: list[dict[str, Any]], metric: str) -> float | None:
    return _mean([row["metrics"].get(metric) for row in rows if row["metrics"].get(metric) is not None])


def _median_metric(rows: list[dict[str, Any]], metric: str) -> float | None:
    values = [row["metrics"].get(metric) for row in rows if row["metrics"].get(metric) is not None]
    if not values:
        return None
    return float(statistics.median(values))


def _median_usage_metric(rows: list[dict[str, Any]], metric: str) -> float | None:
    values = [
        row.get("usage_total", {}).get(metric)
        for row in rows
        if row.get("usage_total", {}).get(metric) is not None
    ]
    if not values:
        return None
    return float(statistics.median(values))


def _mean(values: list[float | int | None]) -> float | None:
    clean = [float(value) for value in values if value is not None]
    if not clean:
        return None
    return sum(clean) / len(clean)


def _accuracy(rows: list[dict[str, Any]]) -> float | None:
    if not rows:
        return None
    return sum(1 for row in rows if row["metrics"].get("M4_rca_correct")) / len(rows)


def _recovery_rate(rows: list[dict[str, Any]]) -> float | None:
    if not rows:
        return None
    return sum(1 for row in rows if row["final_status"] == "recovered") / len(rows)


def _pct_or_dash(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.0f}%"


def _seconds_or_dash(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.1f} s"


def _ms_or_dash(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.1f}"


def _number_or_dash(value: float | None) -> str:
    if value is None:
        return "—"
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.1f}"


def _ratio_or_dash(numerator: float | None, denominator: float | None) -> str:
    if numerator is None or denominator is None or denominator == 0:
        return "—"
    return f"{numerator / denominator:.2f}x"


def _model_title(model: str) -> str:
    known = {
        "deepseek/deepseek-chat-v3-0324:free": "DeepSeek V3",
        "google/gemini-2.0-flash-exp:free": "Gemini 2.0 Flash",
        "qwen/qwen3-30b-a3b:free": "Qwen3 30B",
        "google/gemini-3-flash-preview": "Gemini 3 Flash",
        "google/gemini-3.1-flash-lite": "Gemini 3.1 Flash Lite",
        "mistralai/mistral-medium-3-5": "Mistral Medium 3.5",
        "ibm-granite/granite-4.1-8b": "Granite 4.1 8B",
        "qwen/qwen3.6-flash": "Qwen 3.6 Flash",
        "deepseek/deepseek-v4-flash": "DeepSeek V4 Flash",
        "google/gemma-4-31b-it": "Gemma 4 31B",
    }
    return known.get(model, model)
