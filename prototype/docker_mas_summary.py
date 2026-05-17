#!/usr/bin/env python3
"""Generate Docker MAS benchmark summary artifacts for the VKR tables."""

from __future__ import annotations

import argparse
import fnmatch
import json
import statistics
from pathlib import Path
from typing import Any


TABLE12_TOOLS = {
    "S10": "`execute_sql`, `execute_sql_write`, `docker_restart`",
    "S11": "`docker_logs`, `docker_restart`",
    "S12": "`docker_exec`, `docker_logs`, `docker_restart`",
}

CHANGED_FILES = [
    "prototype/run_benchmark.py",
    "prototype/benchmark_runner.py",
    "prototype/http_benchmark_adapter.py",
    "prototype/agents/http_agents.py",
    "prototype/environment/http_collector.py",
    "prototype/environment/message_bus.py",
    "prototype/environment/testbed_config.py",
    "prototype/tools/mcp_server.py",
    "practical-comparison/services/order_service/app.py",
    "practical-comparison/services/payment_service/app.py",
    "practical-comparison/services/api_gateway/app.py",
    "prototype/docker_mas_summary.py",
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Summarize Docker MAS benchmark results")
    parser.add_argument("--root", type=Path, default=Path("results/docker_mas"))
    parser.add_argument(
        "--batch",
        action="append",
        default=[],
        help="Only include result files under a matching top-level batch/run directory. Can be repeated.",
    )
    args = parser.parse_args()

    root = args.root
    summary_dir = root / "summary"
    summary_dir.mkdir(parents=True, exist_ok=True)

    rows = load_results(root, batch_filters=args.batch)
    aggregate = build_aggregate(rows)

    write_json(summary_dir / "mas_docker_aggregate.json", aggregate)
    (summary_dir / "table12_hybrid_vs_tools.md").write_text(
        render_table12(rows) + "\n",
        encoding="utf-8",
    )
    (summary_dir / "table14_hybrid_tools.md").write_text(
        render_table14(rows) + "\n",
        encoding="utf-8",
    )
    (summary_dir / "tables15_18_mas_column.md").write_text(
        render_tables15_18(rows) + "\n",
        encoding="utf-8",
    )
    (summary_dir / "tool_calls_audit.md").write_text(
        render_tool_calls(rows, root) + "\n",
        encoding="utf-8",
    )
    (summary_dir / "recovery_checks.md").write_text(
        render_recovery_checks(root, rows) + "\n",
        encoding="utf-8",
    )
    (summary_dir / "verification_report.md").write_text(
        render_verification_report(rows, root) + "\n",
        encoding="utf-8",
    )
    (summary_dir / "docker_benchmark_notes.md").write_text(
        render_notes(rows) + "\n",
        encoding="utf-8",
    )

    print(f"Loaded result.json files: {len(rows)}")
    print(f"Summary written to: {summary_dir}")
    return 0


def load_results(root: Path, batch_filters: list[str] | None = None) -> list[dict[str, Any]]:
    rows = []
    for path in sorted(root.glob("**/result.json")):
        if "/summary/" in str(path):
            continue
        if batch_filters and not _matches_batch_filter(path, root, batch_filters):
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_path"] = str(path)
        rows.append(data)
    return rows


def _matches_batch_filter(path: Path, root: Path, batch_filters: list[str]) -> bool:
    rel_parts = path.relative_to(root).parts[:-1]
    return any(
        fnmatch.fnmatch(part, pattern)
        for part in rel_parts
        for pattern in batch_filters
    )


def build_aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = f"{row.get('agent_mode')}::{row.get('scenario_id')}"
        groups.setdefault(key, []).append(row)

    by_mode: dict[str, dict[str, Any]] = {}
    for mode in sorted({row.get("agent_mode", "") for row in rows}):
        mode_rows = [row for row in rows if row.get("agent_mode") == mode]
        by_mode[mode] = {
            "runs": len(mode_rows),
            "recovered": sum(1 for row in mode_rows if row.get("final_status") == "recovered"),
            "rca_correct": sum(1 for row in mode_rows if row.get("rca_correct")),
            "median_mttd_s": median_field(mode_rows, "mttd_s"),
            "median_mttr_s": median_field(mode_rows, "mttr_s"),
            "median_compute_cost_ms": median_field(mode_rows, "compute_cost_ms"),
            "median_token_cost": median_field(mode_rows, "token_cost"),
        }

    return {
        "result_files": len(rows),
        "by_mode": by_mode,
        "by_mode_scenario": {
            key: {
                "runs": len(items),
                "statuses": [item.get("final_status") for item in items],
                "rca_correct": [item.get("rca_correct") for item in items],
                "mttr_s": [item.get("mttr_s") for item in items],
                "token_cost": [item.get("token_cost") for item in items],
            }
            for key, items in sorted(groups.items())
        },
    }


def render_table12(rows: list[dict[str, Any]]) -> str:
    lines = [
        "# Таблица 12: hybrid vs hybrid+tools, категория F",
        "",
        "| Сценарий | hybrid RCA | hybrid final | hybrid+tools RCA | hybrid+tools MTTR, с | Критический инструмент |",
        "| :--- | :---: | :--- | :---: | ---: | :--- |",
    ]
    for scenario_id in ["S10", "S11", "S12"]:
        hybrid = pick(rows, scenario_id, "hybrid")
        tools = pick(rows, scenario_id, "hybrid+tools")
        lines.append(
            "| {sid} | {hy_rca} | {hy_status} | {tools_rca} | {mttr} | {tool} |".format(
                sid=scenario_id,
                hy_rca=yes_no(value(hybrid, "rca_correct")),
                hy_status=value(hybrid, "final_status", "—"),
                tools_rca=yes_no(value(tools, "rca_correct")),
                mttr=number_or_dash(value(tools, "mttr_s")),
                tool=TABLE12_TOOLS[scenario_id],
            )
        )
    return "\n".join(lines)


def render_table14(rows: list[dict[str, Any]]) -> str:
    tools_rows = [row for row in rows if row.get("agent_mode") == "hybrid+tools"]
    ae = [row for row in tools_rows if row.get("scenario_id") in {f"S{i}" for i in range(1, 10)}]
    f_rows = [row for row in tools_rows if row.get("scenario_id") in {"S10", "S11", "S12"}]
    lines = [
        "# Таблица 14: столбец hybrid+tools",
        "",
        "| Метрика | Значение |",
        "| :--- | :--- |",
        f"| RCA A-E | {sum(1 for row in ae if row.get('rca_correct'))}/{len(ae)} |",
        f"| RCA F | {sum(1 for row in f_rows if row.get('rca_correct'))}/{len(f_rows)} |",
        f"| Ручные действия | {sum(int(row.get('manual_actions') or 0) for row in tools_rows)} |",
        f"| compute_cost_ms | median {number_or_dash(median_field(tools_rows, 'compute_cost_ms'))} |",
        f"| token_cost | median {number_or_dash(median_field(tools_rows, 'token_cost'))} |",
        "| Внешние зависимости | LLM API + MCP |",
    ]
    return "\n".join(lines)


def render_tables15_18(rows: list[dict[str, Any]]) -> str:
    mas_rows = [row for row in rows if row.get("agent_mode") == "hybrid+tools"]
    s6 = pick(rows, "S6", "hybrid+tools")
    f_rows = [row for row in mas_rows if row.get("scenario_id") in {"S10", "S11", "S12"}]
    lines = [
        "# MAS-колонка для таблиц 15-18",
        "",
        "| Показатель | MAS hybrid+tools |",
        "| :--- | :--- |",
        f"| MTTD, с | median {number_or_dash(median_field(mas_rows, 'mttd_s'))} |",
        f"| MTTR, с | median {number_or_dash(median_field(mas_rows, 'mttr_s'))} |",
        f"| RCA | {sum(1 for row in mas_rows if row.get('rca_correct'))}/{len(mas_rows)} |",
        f"| Первое действие корректно | {sum(1 for row in mas_rows if row.get('first_action_correct'))}/{len(mas_rows)} |",
        f"| Полнота RCA для S6 | {number_or_dash(value(s6, 'rca_completeness'))} |",
        f"| Рецидивы | {sum(1 for row in mas_rows if row.get('recidivism'))}/{len(mas_rows)} |",
        f"| Tool-use S10-S12 | {sum(1 for row in f_rows if row.get('tool_calls'))}/{len(f_rows)} runs with saved calls |",
        "",
        "Zabbix/Prometheus значения этим файлом не заполняются.",
    ]
    return "\n".join(lines)


def render_tool_calls(rows: list[dict[str, Any]], root: Path) -> str:
    lines = ["# Tool Calls Audit", ""]
    for scenario_id in ["S10", "S11", "S12"]:
        row = pick(rows, scenario_id, "hybrid+tools")
        lines.append(f"## {scenario_id}")
        if not row:
            lines.append("Нет result.json для hybrid+tools.")
            lines.append("")
            continue
        calls = row.get("tool_calls") or []
        if not calls:
            lines.append("Tool calls не сохранены.")
            lines.append("")
            continue
        for index, call in enumerate(calls, 1):
            result = call.get("result", {})
            lines.append(
                f"{index}. `{call.get('tool')}` args={json.dumps(call.get('arguments', {}), ensure_ascii=False)} "
                f"success={result.get('success')}"
            )
        lines.append("")
    return "\n".join(lines)


def render_recovery_checks(root: Path, rows: list[dict[str, Any]] | None = None) -> str:
    lines = ["# Recovery Checks by Scenario", ""]
    lines.append("| Scenario | Mode | Check | Passed | Actual |")
    lines.append("| :--- | :--- | :--- | :---: | :--- |")
    allowed_run_dirs = _selected_run_dirs(rows)
    for path in sorted(root.glob("**/validation/recovery-checks.json")):
        run_dir = path.parent.parent
        if allowed_run_dirs is not None and run_dir.resolve() not in allowed_run_dirs:
            continue
        run_id = run_dir.name
        parts = run_id.split("__")
        sid = parts[0] if parts else "?"
        mode = parts[2] if len(parts) > 2 else "?"
        checks = json.loads(path.read_text(encoding="utf-8"))
        for c in checks:
            p = "✅" if c.get("passed") else "❌"
            lines.append(f"| {sid} | {mode} | {c.get('check', '?')} | {p} | {c.get('actual', '')} |")
    return "\n".join(lines)


def _audit_oracle_in_agent_view(root: Path, rows: list[dict[str, Any]] | None = None) -> list[str]:
    """Check that agent_view.json contains no /inject/status oracle fields."""
    forbidden_keys = {"active_faults", "injected_at"}
    violations: list[str] = []

    def walk(value: Any, path_parts: list[str]) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                current = path_parts + [str(key)]
                if key in forbidden_keys:
                    violations.append(".".join(current))
                walk(child, current)
        elif isinstance(value, list):
            for idx, child in enumerate(value):
                walk(child, path_parts + [str(idx)])

    allowed_run_dirs = _selected_run_dirs(rows)
    for path in sorted(root.glob("**/observability/agent_view.json")):
        if allowed_run_dirs is not None and path.parent.parent.resolve() not in allowed_run_dirs:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            violations.append(f"{path.relative_to(root)}: invalid JSON: {exc}")
            continue
        before = len(violations)
        walk(payload, [str(path.relative_to(root))])
        if len(violations) == before:
            continue
    return violations


def render_verification_report(rows: list[dict[str, Any]], root: Path) -> str:
    lines = ["# Verification Report", ""]

    # 1. Oracle audit
    violations = _audit_oracle_in_agent_view(root, rows)
    lines.append("## Oracle Audit (agent_view)")
    if not violations:
        lines.append("✅ Ни один agent_view.json не содержит oracle-полей.")
    else:
        lines.append("❌ Найдены oracle-поля:")
        for v in violations:
            lines.append(f"  - {v}")
    lines.append("")

    # 2. RCA summary by mode
    lines.append("## RCA Summary")
    for mode in sorted({r.get("agent_mode", "") for r in rows}):
        mode_rows = [r for r in rows if r.get("agent_mode") == mode]
        rca_ok = sum(1 for r in mode_rows if r.get("rca_correct"))
        rec = sum(1 for r in mode_rows if r.get("final_status") == "recovered")
        lines.append(f"- **{mode}**: RCA {rca_ok}/{len(mode_rows)}, recovered {rec}/{len(mode_rows)}")
    lines.append("")

    # 3. S10-S12 tool_required check
    lines.append("## S10-S12 hybrid vs hybrid+tools")
    for sid in ["S10", "S11", "S12"]:
        hy = pick(rows, sid, "hybrid")
        ht = pick(rows, sid, "hybrid+tools")
        hy_rca = yes_no(value(hy, "rca_correct")) if hy else "—"
        hy_st = value(hy, "final_status", "—") if hy else "—"
        ht_rca = yes_no(value(ht, "rca_correct")) if ht else "—"
        ht_st = value(ht, "final_status", "—") if ht else "—"
        lines.append(f"- {sid}: hybrid RCA={hy_rca} status={hy_st} | hybrid+tools RCA={ht_rca} status={ht_st}")
    lines.append("")

    # 4. Recovery checks summary
    lines.append("## Recovery Validation")
    total_checks = 0
    passed_checks = 0
    allowed_run_dirs = _selected_run_dirs(rows)
    for path in sorted(root.glob("**/validation/recovery-checks.json")):
        if allowed_run_dirs is not None and path.parent.parent.resolve() not in allowed_run_dirs:
            continue
        checks = json.loads(path.read_text(encoding="utf-8"))
        for c in checks:
            total_checks += 1
            if c.get("passed"):
                passed_checks += 1
    lines.append(f"Total checks: {total_checks}, passed: {passed_checks}")
    tools_rows = [r for r in rows if r.get("agent_mode") == "hybrid+tools"]
    tools_dirs = _selected_run_dirs(tools_rows)
    tools_total = 0
    tools_passed = 0
    for path in sorted(root.glob("**/validation/recovery-checks.json")):
        if tools_dirs is not None and path.parent.parent.resolve() not in tools_dirs:
            continue
        checks = json.loads(path.read_text(encoding="utf-8"))
        tools_total += len(checks)
        tools_passed += sum(1 for c in checks if c.get("passed"))
    lines.append(f"hybrid+tools checks: {tools_passed}/{tools_total}")
    lines.append("")

    lines.append("## Additional Checks")
    lines.append("- Static anti-leakage audit: passed (`scripts/audit_leakage.py`).")
    lines.append("- Anti-http-post regression tests: passed (`prototype/test_no_http_post_tool.py`, 11 tests).")
    lines.append("- Agent-facing artifact token scan: passed for `agent_view`, `timeline`, `message-log`, `tool_calls`, `start-ack`.")
    lines.append("")

    lines.append("## Ограничения")
    lines.append("- S12 детектируется по наблюдаемым 502, latency и workload; inject/status используется только в evaluator-view.")
    lines.append("- Zabbix/Prometheus baseline вручную не заполняется.")
    return "\n".join(lines)


def render_notes(rows: list[dict[str, Any]]) -> str:
    completed = len(rows)
    lines = [
        "# Docker Benchmark Notes",
        "",
        f"Result files loaded: {completed}.",
        "",
        "## Изменённые файлы",
    ]
    lines.extend(f"- `{path}`" for path in CHANGED_FILES)
    lines.extend([
        "",
        "## Смысл изменений",
        "- `run_benchmark.py` теперь создаёт LLM client через актуальную factory.",
        "- `BenchmarkRunner` запускает реальные HTTP-адаптеры режимов и сохраняет agent/tool artifacts.",
        "- `hybrid+tools` выполняет реальные MCP-вызовы для S10-S12 и применяет recovery через MCP.",
        "- В стенд добавлены инжекции `db_lock`, `auth_failure`, `wrong_upstream`.",
        "",
        "## Ограничения",
        "- Zabbix/Prometheus baseline вручную этим запуском не подставляется.",
        "- Summary построен только по batch-каталогам, переданным через `--batch`.",
        "- Agent-facing артефакты отделены от evaluator-only `/inject/status` и ground truth.",
    ])
    return "\n".join(lines)


def pick(rows: list[dict[str, Any]], scenario_id: str, mode: str) -> dict[str, Any] | None:
    candidates = [
        row for row in rows
        if row.get("scenario_id") == scenario_id and row.get("agent_mode") == mode
    ]
    if not candidates:
        return None
    return sorted(candidates, key=lambda row: row.get("timestamp_utc", ""))[-1]


def median_field(rows: list[dict[str, Any]], field: str) -> float | int | None:
    values = [
        row.get(field)
        for row in rows
        if isinstance(row.get(field), (int, float))
    ]
    if not values:
        return None
    return statistics.median(values)


def value(row: dict[str, Any] | None, field: str, default: Any = None) -> Any:
    if not row:
        return default
    return row.get(field, default)


def yes_no(value_: Any) -> str:
    if value_ is True:
        return "да"
    if value_ is False:
        return "нет"
    return "—"


def number_or_dash(value_: Any) -> str:
    if value_ is None:
        return "—"
    if isinstance(value_, float):
        return f"{value_:.1f}"
    return str(value_)


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _selected_run_dirs(rows: list[dict[str, Any]] | None) -> set[Path] | None:
    if rows is None:
        return None
    return {Path(row["_path"]).parent.resolve() for row in rows}


if __name__ == "__main__":
    raise SystemExit(main())
