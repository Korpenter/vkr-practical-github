#!/usr/bin/env python3
"""Generate Docker MAS benchmark summary artifacts for the VKR tables."""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path
from typing import Any


TABLE12_TOOLS = {
    "S10": "`execute_sql`, `execute_sql_write`, `http_post`",
    "S11": "`docker_logs`, `http_post`",
    "S12": "`docker_exec`, `docker_logs`, `http_post`",
}

CHANGED_FILES = [
    "prototype/run_benchmark.py",
    "prototype/benchmark_runner.py",
    "prototype/http_benchmark_adapter.py",
    "prototype/agents/http_agents.py",
    "prototype/tools/mcp_server.py",
    "practical-comparison/services/order_service/app.py",
    "practical-comparison/services/payment_service/app.py",
    "practical-comparison/services/api_gateway/app.py",
    "prototype/docker_mas_summary.py",
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Summarize Docker MAS benchmark results")
    parser.add_argument("--root", type=Path, default=Path("results/docker_mas"))
    args = parser.parse_args()

    root = args.root
    summary_dir = root / "summary"
    summary_dir.mkdir(parents=True, exist_ok=True)

    rows = load_results(root)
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
        render_tool_calls(rows) + "\n",
        encoding="utf-8",
    )
    (summary_dir / "docker_benchmark_notes.md").write_text(
        render_notes(rows) + "\n",
        encoding="utf-8",
    )

    print(f"Loaded result.json files: {len(rows)}")
    print(f"Summary written to: {summary_dir}")
    return 0


def load_results(root: Path) -> list[dict[str, Any]]:
    rows = []
    for path in sorted(root.glob("**/result.json")):
        if "/summary/" in str(path):
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_path"] = str(path)
        rows.append(data)
    return rows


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


def render_tool_calls(rows: list[dict[str, Any]]) -> str:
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
        "- `hybrid+tools` выполняет реальные MCP-вызовы для S10-S12 и policy-gated remediation.",
        "- В стенд добавлены инжекции `db_lock`, `auth_failure`, `wrong_upstream`.",
        "",
        "## Ограничения",
        "- Zabbix/Prometheus baseline вручную этим запуском не подставляется.",
        "- Таблицы ВКР не редактировались; значения сохранены только в summary artifacts.",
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


if __name__ == "__main__":
    raise SystemExit(main())
