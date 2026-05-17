# Verification Report

## Oracle Audit (agent_view)
✅ Ни один agent_view.json не содержит oracle-полей.

## RCA Summary
- **hybrid**: RCA 3/3, recovered 0/3
- **hybrid+tools**: RCA 12/12, recovered 12/12

## S10-S12 hybrid vs hybrid+tools
- S10: hybrid RCA=да status=tool_required_unresolved | hybrid+tools RCA=да status=recovered
- S11: hybrid RCA=да status=tool_required_unresolved | hybrid+tools RCA=да status=recovered
- S12: hybrid RCA=да status=tool_required_unresolved | hybrid+tools RCA=да status=recovered

## Recovery Validation
Total checks: 77, passed: 75
hybrid+tools checks: 62/62

## Additional Checks
- Static anti-leakage audit: passed (`scripts/audit_leakage.py`).
- Anti-http-post regression tests: passed (`prototype/test_no_http_post_tool.py`, 11 tests).
- Agent-facing artifact token scan: passed for `agent_view`, `timeline`, `message-log`, `tool_calls`, `start-ack`.

## Ограничения
- S12 детектируется по наблюдаемым 502, latency и workload; inject/status используется только в evaluator-view.
- Zabbix/Prometheus baseline вручную не заполняется.
