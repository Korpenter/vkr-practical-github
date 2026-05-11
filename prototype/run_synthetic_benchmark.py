#!/usr/bin/env python3
"""CLI entry point for the synthetic benchmark runner."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from ai.llm_client import create_llm_client
from scenarios.synthetic_catalog import SYNTHETIC_SCENARIOS, list_synthetic_scenarios
from synthetic_aggregator import SyntheticAggregator
from synthetic_benchmark_runner import SyntheticBenchmarkRunner


DEFAULT_LLM_MODELS = [
    "google/gemini-3-flash-preview",
    "google/gemini-3.1-flash-lite",
    "mistralai/mistral-medium-3-5",
    "ibm-granite/granite-4.1-8b",
    "qwen/qwen3.6-flash",
    "deepseek/deepseek-v4-flash",
    "google/gemma-4-31b-it",
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Synthetic MAS benchmark runner")
    parser.add_argument("--scenario", "-s", default="S7", help="Scenario IDs, comma-separated")
    parser.add_argument("--all", action="store_true", help="Run all S1-S9 scenarios")
    parser.add_argument(
        "--mode",
        "-m",
        choices=["rule_based", "ai_augmented", "hybrid", "hybrid_unoptimized", "all"],
        default="rule_based",
        help="Agent mode",
    )
    parser.add_argument("--llm-provider", choices=["openrouter", "ollama"], default="openrouter")
    parser.add_argument("--llm-model", default=None, help="LLM model for AI modes")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--output", "-o", default="./synthetic_benchmark_results")
    parser.add_argument("--aggregate", action="store_true", help="Print and save aggregate tables")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.ERROR,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    scenario_ids = _resolve_scenarios(args)
    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    all_results = []
    modes = ["rule_based", "ai_augmented", "hybrid", "hybrid_unoptimized"] if args.mode == "all" else [args.mode]

    for mode in modes:
        models = _models_for_mode(mode, args)
        for model in models:
            llm_client = None
            if mode in ("ai_augmented", "hybrid", "hybrid_unoptimized"):
                try:
                    llm_client = create_llm_client(
                        provider=args.llm_provider,
                        model=model,
                        cache_dir=None,
                        enable_cache=False,
                    )
                except Exception as exc:
                    logging.warning(
                        "Failed to initialize LLM client for %s: %s. "
                        "Continuing with disabled LLM fallback.",
                        model,
                        exc,
                    )
                    llm_client = DisabledLLMClient(model or DEFAULT_LLM_MODELS[0], str(exc))

            runner = SyntheticBenchmarkRunner(
                agent_mode=mode,
                llm_client=llm_client,
                output_dir=output_dir,
                seed=args.seed,
            )
            mode_repeats = 1 if args.mode == "all" and mode == "rule_based" else args.repeats
            results = runner.run_batch(
                scenario_ids=scenario_ids,
                seeds=[args.seed],
                repeats=mode_repeats,
            )
            all_results.extend(results)

    _print_run_summary(all_results)

    if args.aggregate:
        aggregator = SyntheticAggregator()
        loaded = aggregator.load_results(output_dir)
        data = aggregator.aggregate(loaded)
        markdown = aggregator.to_markdown_table(data)
        print("\n" + markdown)
        (output_dir / "aggregate.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (output_dir / "aggregate.md").write_text(markdown + "\n", encoding="utf-8")

    return 0


def _resolve_scenarios(args: argparse.Namespace) -> list[str]:
    if args.all:
        return list_synthetic_scenarios()
    scenario_ids = [item.strip() for item in args.scenario.split(",") if item.strip()]
    unknown = [sid for sid in scenario_ids if sid not in SYNTHETIC_SCENARIOS]
    if unknown:
        available = ", ".join(list_synthetic_scenarios())
        raise SystemExit(f"Unknown scenario(s): {', '.join(unknown)}. Available: {available}")
    return scenario_ids


def _models_for_mode(mode: str, args: argparse.Namespace) -> list[str | None]:
    if mode == "rule_based":
        return [None]
    if args.mode == "all" and args.llm_model is None:
        return DEFAULT_LLM_MODELS
    return [args.llm_model or DEFAULT_LLM_MODELS[0]]


def _print_run_summary(results: list) -> None:
    total = len(results)
    recovered = sum(1 for result in results if result.final_status == "recovered")
    rca_correct = sum(1 for result in results if result.metrics.get("M4_rca_correct"))
    tokens = sum(result.metrics.get("M10_token_cost", 0) for result in results)
    print(f"Runs: {total}; recovered: {recovered}/{total}; RCA correct: {rca_correct}/{total}; tokens: {tokens}")
    for result in results:
        print(
            f"{result.run_id}: {result.final_status}, "
            f"MTTD={result.metrics.get('M1_mttd_s')}s, "
            f"MTTR={result.metrics.get('M2_mttr_s')}s, "
            f"RCA={result.metrics.get('M4_rca_correct')}"
        )


def _safe_id(value: str | None) -> str:
    if not value:
        return "none"
    chars = [char.lower() if char.isalnum() else "-" for char in value]
    compact = "".join(chars).strip("-")
    while "--" in compact:
        compact = compact.replace("--", "-")
    return compact[:80] or "model"


class DisabledLLMClient:
    """Minimal LLMClient-compatible fallback used when SDK/API is unavailable."""

    def __init__(self, model: str, reason: str) -> None:
        self.model = model
        self.reason = reason

    @property
    def is_enabled(self) -> bool:
        return False

    def query(self, *args, **kwargs) -> dict:
        return {"content": "", "reasoning": "", "success": False, "error": self.reason}

    def query_json(self, *args, **kwargs) -> dict:
        return {
            "content": "",
            "reasoning": "",
            "parsed_json": None,
            "success": False,
            "error": self.reason,
        }

    def get_and_reset_usage(self) -> dict:
        return {"input_tokens": 0, "output_tokens": 0, "call_count": 0}


if __name__ == "__main__":
    sys.exit(main())
