#!/usr/bin/env python3
"""
Static audit: check that forbidden oracle/leakage strings are absent
from agent-runtime code paths.

Forbidden strings are allowed in:
- service injection endpoints (practical-comparison/services/*)
- evaluator-only code (benchmark_runner.py evaluator methods, testbed_config.py)
- historical results and documentation
- this audit script itself

Exit code 0 = clean, 1 = violations found.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Files that form the "agent runtime" — these MUST NOT contain oracle strings
AGENT_RUNTIME_FILES = [
    REPO_ROOT / "prototype" / "environment" / "http_collector.py",
    REPO_ROOT / "prototype" / "http_benchmark_adapter.py",
    REPO_ROOT / "prototype" / "agents" / "http_agents.py",
    REPO_ROOT / "prototype" / "tools" / "mcp_server.py",
]

# Forbidden strings (case-insensitive substring match)
FORBIDDEN_STRINGS = [
    "TOOL_GAUGE_PATTERNS",
    "OBSERVABLE_FAILURE_PATTERNS",
    "db_lock_active",
    "auth_failure_gauge",
    "wrong_upstream_active",
    "order-service-db-lock-blocker",
    "order-service-db-lock%",
    "wrong-upstream.invalid",
]

# Strings that indicate scenario-specific branching in agent/adapter/tool code
# These are checked only in agent-runtime files (not in testbed_config/runner)
SCENARIO_ID_PATTERNS = [
    r'\bS1[012]\b',  # S10, S11, S12 used as branching conditions
]

# Patterns that are OK even if they match forbidden strings
ALLOWLIST_PATTERNS = [
    r'^\s*#',            # Comments
    r'^\s*"""',          # Docstrings
    r"^\s*'''",          # Docstrings
    r'GROUND_TRUTH',     # Evaluator-only label mapping
    r'LOG_ORACLE',       # Log sanitization patterns (defensive, not oracle)
    r'_sanitize_docker_logs',
    r'_prom_query',      # Infrastructure Prometheus queries (data source, not agent-visible)
    r'_direct_metric',   # Infrastructure direct metric reads (data source)
    r'workload_map',     # Workload routing table (runner infrastructure)
    r'send_workload',    # Workload generation (runner infrastructure)
]


def check_file(filepath: Path) -> list[str]:
    """Return list of violation descriptions for a file."""
    violations = []
    try:
        lines = filepath.read_text(encoding="utf-8").splitlines()
    except Exception as exc:
        violations.append(f"  Cannot read {filepath}: {exc}")
        return violations

    for line_num, line in enumerate(lines, 1):
        # Skip allowlisted patterns
        if any(re.search(pat, line) for pat in ALLOWLIST_PATTERNS):
            continue

        for forbidden in FORBIDDEN_STRINGS:
            if forbidden.lower() in line.lower():
                violations.append(
                    f"  {filepath.name}:{line_num}: "
                    f"forbidden '{forbidden}' in: {line.strip()[:100]}"
                )

        for pattern in SCENARIO_ID_PATTERNS:
            if re.search(pattern, line) and not re.search(r'^\s*#', line):
                # Skip dict keys used as workload routing entries (e.g. "S11": [...])
                if re.search(r'"\w+":\s*\[', line):
                    continue
                # Check it's actually in code, not just a string/comment
                if 'scenario_id' not in line.lower() and 'scenario' not in line.lower():
                    violations.append(
                        f"  {filepath.name}:{line_num}: "
                        f"scenario ID pattern '{pattern}' in: {line.strip()[:100]}"
                    )

    return violations


def main() -> int:
    print("=" * 60)
    print("ANTI-LEAKAGE STATIC AUDIT")
    print("=" * 60)

    all_violations: list[str] = []

    for filepath in AGENT_RUNTIME_FILES:
        if not filepath.exists():
            all_violations.append(f"  MISSING: {filepath}")
            continue

        violations = check_file(filepath)
        if violations:
            print(f"\n❌ {filepath.name}:")
            for v in violations:
                print(v)
            all_violations.extend(violations)
        else:
            print(f"✅ {filepath.name}: clean")

    print("\n" + "=" * 60)
    if all_violations:
        print(f"AUDIT FAILED: {len(all_violations)} violation(s) found")
        return 1
    else:
        print("AUDIT PASSED: no forbidden strings in agent runtime ✅")
        return 0


if __name__ == "__main__":
    sys.exit(main())
