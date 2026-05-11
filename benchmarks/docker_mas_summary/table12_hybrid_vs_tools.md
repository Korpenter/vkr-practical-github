# Таблица 12: hybrid vs hybrid+tools, категория F

| Сценарий | hybrid RCA | hybrid final | hybrid+tools RCA | hybrid+tools MTTR, с | Критический инструмент |
| :--- | :---: | :--- | :---: | ---: | :--- |
| S10 | да | tool_required_unresolved | да | 4.7 | `execute_sql`, `execute_sql_write`, `http_post` |
| S11 | да | tool_required_unresolved | да | 3.6 | `docker_logs`, `http_post` |
| S12 | да | tool_required_unresolved | да | 4.8 | `docker_exec`, `docker_logs`, `http_post` |
