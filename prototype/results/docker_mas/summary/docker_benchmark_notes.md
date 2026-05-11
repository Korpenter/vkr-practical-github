# Docker Benchmark Notes

Result files loaded: 34.

## Изменённые файлы
- `prototype/run_benchmark.py`
- `prototype/benchmark_runner.py`
- `prototype/http_benchmark_adapter.py`
- `prototype/agents/http_agents.py`
- `prototype/tools/mcp_server.py`
- `practical-comparison/services/order_service/app.py`
- `practical-comparison/services/payment_service/app.py`
- `practical-comparison/services/api_gateway/app.py`
- `prototype/docker_mas_summary.py`

## Смысл изменений
- `run_benchmark.py` теперь создаёт LLM client через актуальную factory.
- `BenchmarkRunner` запускает реальные HTTP-адаптеры режимов и сохраняет agent/tool artifacts.
- `hybrid+tools` выполняет реальные MCP-вызовы для S10-S12 и policy-gated remediation.
- В стенд добавлены инжекции `db_lock`, `auth_failure`, `wrong_upstream`.

## Ограничения
- Zabbix/Prometheus baseline вручную этим запуском не подставляется.
- Таблицы ВКР не редактировались; значения сохранены только в summary artifacts.
