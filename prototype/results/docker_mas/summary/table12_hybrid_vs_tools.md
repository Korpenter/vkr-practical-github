# Таблица 12: hybrid vs hybrid+tools, категория F

| Сценарий | hybrid RCA | hybrid final | hybrid+tools RCA | hybrid+tools MTTR, с | Критический инструмент |
| :--- | :---: | :--- | :---: | ---: | :--- |
| S10 | да | tool_required_unresolved | да | 9.4 | `execute_sql`, `execute_sql_write`, `docker_restart` |
| S11 | да | tool_required_unresolved | да | 11.1 | `docker_logs`, `docker_restart` |
| S12 | да | tool_required_unresolved | да | 52.8 | `docker_exec`, `docker_logs`, `docker_restart` |
