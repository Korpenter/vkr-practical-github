#!/usr/bin/env python3
"""
CLI для запуска benchmark на реальном Docker-стенде.

Примеры:
  python run_benchmark.py --scenario S7 --mode rule_based
  python run_benchmark.py --scenario S1,S2,S3 --mode hybrid
  python run_benchmark.py --all --mode hybrid+tools
  python run_benchmark.py --scenario S10 --mode hybrid+tools --llm-provider openrouter
"""

import argparse
import logging
import sys
from pathlib import Path

from benchmark_runner import BenchmarkRunner
from environment.testbed_config import SCENARIO_CATALOG


def main():
    parser = argparse.ArgumentParser(description="MAS Benchmark Runner (Docker testbed)")
    parser.add_argument(
        "--scenario", "-s",
        help="Scenario IDs, comma-separated (e.g. S1,S2,S7). Default: S7",
        default="S7",
    )
    parser.add_argument("--all", action="store_true", help="Run all 12 scenarios")
    parser.add_argument(
        "--mode", "-m",
        choices=["rule_based", "ai_augmented", "hybrid", "hybrid+tools"],
        default="rule_based",
        help="Agent mode (default: rule_based)",
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--output", "-o", default="./benchmark_results")
    parser.add_argument("--llm-provider", default="openrouter", choices=["openrouter", "ollama"])
    parser.add_argument("--llm-model", default="deepseek/deepseek-chat-v3-0324:free")
    parser.add_argument("--verbose", "-v", action="store_true")

    args = parser.parse_args()

    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    # Determine scenarios
    if args.all:
        scenario_ids = list(SCENARIO_CATALOG.keys())
    else:
        scenario_ids = [s.strip() for s in args.scenario.split(",")]
        for sid in scenario_ids:
            if sid not in SCENARIO_CATALOG:
                print(f"ERROR: Unknown scenario {sid}. Available: {list(SCENARIO_CATALOG.keys())}")
                sys.exit(1)

    # LLM client (for AI modes)
    llm_client = None
    mcp_server = None

    if args.mode in ("ai_augmented", "hybrid", "hybrid+tools"):
        try:
            from ai.llm_client import create_llm_client
            llm_client = create_llm_client(
                provider=args.llm_provider,
                model=args.llm_model,
                enable_cache=False,
            )
            if not llm_client.is_enabled:
                logging.error("LLM client disabled: set OPENROUTER_API_KEY or use a working Ollama backend")
                sys.exit(1)
            logging.info(f"LLM: {args.llm_provider}/{args.llm_model}")
        except Exception as e:
            logging.error(f"Failed to init LLM: {e}")
            sys.exit(1)

    if args.mode == "hybrid+tools":
        try:
            from tools.mcp_server import MCPToolServer
            mcp_server = MCPToolServer()
            logging.info("MCP server initialized")
        except Exception as e:
            logging.error(f"Failed to init MCP: {e}")
            sys.exit(1)

    runner = BenchmarkRunner(
        agent_mode=args.mode,
        llm_client=llm_client,
        mcp_server=mcp_server,
        output_dir=args.output,
    )

    results = runner.run_batch(
        scenario_ids=scenario_ids,
        seeds=[args.seed],
        repeats=args.repeats,
    )

    # Summary
    ok = sum(1 for r in results if r.final_status == "recovered")
    rca = sum(1 for r in results if r.rca_correct)
    print(f"\n{'='*50}")
    print(f"Results: {ok}/{len(results)} recovered, {rca}/{len(results)} RCA correct")
    print(f"{'='*50}")


if __name__ == "__main__":
    main()
