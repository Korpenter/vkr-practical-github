# MAS Incident Response Prototype
прототип многоагентной системы автоматизированной обработки инцидентов в распределённой микросервисной системе и стенд для проверки на сценариях отказов.

Система решает задачу полного цикла incident response: собирает телеметрию, обнаруживает аномалии, определяет корневую причину, выбирает восстановительное действие, проверяет восстановление и сохраняет артефакты эксперимента.

## Что лежит в репозитории

```text
.
├── prototype/                 # MAS, адаптеры, runners, сценарии, MCP-инструменты
│   ├── agents/                # Monitor, Diagnostics, Response, Validation, Reporting
│   ├── ai/                    # OpenAI-compatible LLM client
│   ├── environment/           # HTTP collector, MessageBus, ServiceGraph, scenario config
│   ├── scenarios/             # synthetic scenario catalog
│   ├── tools/                 # MCPToolServer: SQL, docker logs, docker exec, HTTP actions
│   └── results/docker_mas/    # сохранённые результаты Docker benchmark
├── practical-comparison/      # Docker Compose стенд Mini E-Commerce
│   ├── services/              # Flask-сервисы: gateway, user, order, payment
│   ├── monitoring/            # Prometheus, Grafana, Alertmanager, Zabbix config
│   ├── scripts/               # observable scenario runner
│   └── fault_injection/       # удобные shell-сценарии отказов
├── benchmarks/                # краткие benchmark summaries для отчёта
├── requirements.txt           # зависимости Python-части
└── .env.example               # пример настройки LLM API
```

## Архитектура решения

Система разделена на три уровня:

- алгоритмический уровень: детерминированная обработка инцидента по телеметрии и графу зависимостей;
- AI-уровень: LLM-диагностика и отчётность через структурированные JSON-ответы;
- инструментальный уровень: MCP-инструменты для сценариев, где метрик недостаточно.

```mermaid
flowchart LR
    subgraph IN["Входные данные"]
        T["Телеметрия"]
        M["Метрики"]
        L["Журналы"]
        G["Граф зависимостей"]
    end

    subgraph L1["Уровень 1 — алгоритмический"]
        MON["MonitorAgent"]
        DIA["DiagnosticsAgent"]
        RES["ResponseAgent"]
        VAL["ValidationAgent"]
        REP["ReportingAgent"]
        MB["MessageBus"]
        SG["ServiceGraph"]
    end

    subgraph L2["Уровень 2 — AI-интеграция"]
        AID["AIDiagnosticsAgent"]
        AIR["AIReportingAgent"]
        LLM["LLM API"]
        JS["JSON Schema"]
    end

    subgraph L3["Уровень 3 — инструменты"]
        MCP["MCPToolServer"]
        SQL["SQL-запросы"]
        DLOG["Docker logs"]
        DEXEC["Docker exec"]
        HTTP["HTTP remediation"]
    end

    IN --> MON
    MON --> MB --> DIA --> MB --> RES --> MB --> VAL --> MB --> REP
    SG --> DIA
    DIA -. "неоднозначный случай" .-> AID
    REP -. "постинцидентный отчёт" .-> AIR
    AID --> LLM --> JS
    AID -. "tool request" .-> MCP
    MCP --> SQL
    MCP --> DLOG
    MCP --> DEXEC
    MCP --> HTTP
```

## Docker-стенд Mini E-Commerce

Реальный стенд поднимается через Docker Compose: четыре Flask-сервиса, PostgreSQL 16 и стек мониторинга.

```mermaid
flowchart LR
    CLIENT["Пользователь / Клиент"]

    subgraph DC["Docker Compose: Mini E-Commerce"]
        GATEWAY["api-gateway<br/>:8080"]
        USER["user-service<br/>:8081"]
        ORDER["order-service<br/>:8082"]
        PAYMENT["payment-service<br/>:8083"]
        DB[("PostgreSQL 16<br/>db-primary<br/>:5432")]
        PROM["Prometheus<br/>:9090"]
        GRAF["Grafana<br/>:3000"]
        ZBX["Zabbix Web<br/>:8088"]
    end

    CLIENT --> GATEWAY
    GATEWAY --> USER
    GATEWAY --> ORDER
    ORDER --> PAYMENT
    ORDER --> DB
    PAYMENT --> DB
    PROM -. "scrape /metrics" .-> GATEWAY
    PROM -. "scrape /metrics" .-> USER
    PROM -. "scrape /metrics" .-> ORDER
    PROM -. "scrape /metrics" .-> PAYMENT
    GRAF --> PROM
```

## Граф зависимостей микросервисов

```mermaid
flowchart LR
    CLIENT["Пользователь / клиент"]
    LOAD["Генератор нагрузки"]
    GATEWAY["api-gateway"]
    USER["user-service"]
    ORDER["order-service"]
    PAYMENT["payment-service"]
    DB[("db-primary<br/>PostgreSQL")]

    CLIENT --> GATEWAY
    LOAD --> GATEWAY
    GATEWAY --> USER
    GATEWAY --> ORDER
    ORDER --> PAYMENT
    ORDER --> DB
    PAYMENT --> DB
```

## Жизненный цикл одного benchmark run

```mermaid
stateDiagram-v2
    direction LR
    [*] --> PLANNED
    PLANNED --> PREFLIGHT_OK: manifest\nreset\nsmoke check
    PREFLIGHT_OK --> WARMING: baseline telemetry
    WARMING --> FAULT_ACTIVE: fault injection\nt_fault_start
    FAULT_ACTIVE --> FAULT_ACTIVE: collect\nadapter.step()\npolicy gate\naction
    FAULT_ACTIVE --> RECOVERY_OR_TIMEOUT: recovered\nor timeout
    RECOVERY_OR_TIMEOUT --> FINALIZED: adapter.end_run()\nresult.json
    FINALIZED --> VALIDATED: schema/artifact checks
    VALIDATED --> [*]
```

## Сценарии отказов

| ID | Название | Инжекция | Что проверяется |
| :--- | :--- | :--- | :--- |
| S1 | Каскадный отказ БД | `docker stop db-primary` | Поиск общей причины при падении зависимых сервисов |
| S2 | Медленная БД | `POST /inject/db_slow?delay=3` | Диагностика деградации без полного падения |
| S3 | Переменные 500 | `POST /inject/error_rate?rate=0.5` | Работа с шумными ошибками |
| S4 | Ложный след | `user-service slow` + нагрузка | Отличие корреляции gateway CPU от настоящей причины |
| S5 | Утечка памяти | `POST /inject/memory_leak` | Диагностика постепенной деградации |
| S6 | Составной отказ | `memory_leak` + `db_slow` | Частичная и полная RCA |
| S7 | CPU spike | `POST /inject/cpu_spike` | Контрольный сценарий |
| S8 | Заполнение диска | `POST /inject/disk_fill` | Инфраструктурная деградация |
| S9 | Утечка соединений | `POST /inject/connection_leak` | Исчерпание пула БД |
| S10 | Lock contention | `POST /inject/db_lock` | SQL/tool use через MCP |
| S11 | Ошибка только в логах | `POST /inject/auth_failure` | Чтение Docker logs |
| S12 | Ошибка конфигурации | `POST /inject/wrong_upstream` | Проверка переменных окружения контейнера |

## Установка

Требования:

- Docker и Docker Compose plugin;
- Python 3.11+;
- доступ к `docker` CLI из текущего пользователя;
- опционально: OpenRouter API key для AI-режимов.

```bash
git clone <repo-url>
cd <repo-folder>

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Для AI-режимов через OpenRouter:

```bash
export OPENROUTER_API_KEY="sk-or-..."
```

Ключ не нужен для `rule_based`. Для локальных моделей можно использовать Ollama:

```bash
python prototype/run_benchmark.py --scenario S7 --mode hybrid --llm-provider ollama --llm-model qwen3:8b
```

## Запуск Docker-стенда

```bash
cd practical-comparison
docker compose up -d --build
docker compose ps
```

Проверка сервисов:

```bash
curl http://localhost:8080/health
curl http://localhost:8081/health
curl http://localhost:8082/health
curl http://localhost:8083/health
```

Веб-интерфейсы:

- Grafana: `http://localhost:3000`, пароль по умолчанию `admin`;
- Prometheus: `http://localhost:9090`;
- Alertmanager: `http://localhost:9093`;
- Zabbix Web: `http://localhost:8088`.

Остановка:

```bash
docker compose down -v
```

## Запуск MAS benchmark на Docker-стенде

Команды выполнять из каталога `prototype`. Перед запуском Docker-стенд должен быть поднят.

```bash
cd prototype
```

Быстрый smoke-test без LLM:

```bash
python run_benchmark.py --scenario S7 --mode rule_based --output ./benchmark_results/smoke_s7
```

Один AI-сценарий:

```bash
python run_benchmark.py \
  --scenario S4 \
  --mode hybrid \
  --llm-provider openrouter \
  --llm-model google/gemini-3.1-flash-lite \
  --output ./benchmark_results/s4_hybrid
```

Инструментальный сценарий:

```bash
python run_benchmark.py \
  --scenario S10 \
  --mode hybrid+tools \
  --llm-provider openrouter \
  --llm-model google/gemini-3.1-flash-lite \
  --output ./benchmark_results/s10_tools
```

Полный прогон S1-S12:

```bash
python run_benchmark.py \
  --all \
  --mode hybrid+tools \
  --llm-provider openrouter \
  --llm-model google/gemini-3.1-flash-lite \
  --output ./benchmark_results/hybrid_tools_all
```

## Запуск synthetic benchmark

Синтетический стенд не требует Docker. Он полезен для быстрой проверки логики агентов и сравнения режимов.

```bash
cd prototype
python run_synthetic_benchmark.py --all --mode rule_based --aggregate
python run_synthetic_benchmark.py --all --mode hybrid --llm-model google/gemini-3.1-flash-lite --aggregate
```

## Пересборка сводок Docker benchmark

В репозиторий уже включены результаты в `prototype/results/docker_mas`. Сводные таблицы можно пересобрать:

```bash
cd prototype
python docker_mas_summary.py --root results/docker_mas
```

Сводки появятся в `prototype/results/docker_mas/summary/`. Текущая копия сводок также вынесена в `benchmarks/docker_mas_summary/`, чтобы их было удобно смотреть отдельно от полного дерева результатов.

## Как читать результаты

Главный файл одного прогона:

```text
prototype/results/docker_mas/<batch>/<run_id>/result.json
```

В нём важны поля:

- `mttd_s` — время до обнаружения;
- `mttr_s` — время до восстановления;
- `rca_correct` — корректность корневой причины;
- `first_action_correct` — корректность первого действия;
- `manual_actions` — число ручных действий оператора;
- `compute_cost_ms` — время вычислений агента;
- `token_cost` — затраты токенов LLM;
- `tool_calls` — реальные вызовы MCP-инструментов.

## Зафиксированные результаты Docker-прогона

Итоговый прогон был выполнен на модели `google/gemini-3.1-flash-lite`.

| Показатель | Значение |
| :--- | :--- |
| Загружено `result.json` | 34 |
| `hybrid+tools` RCA S1-S12 | 12/12 |
| `hybrid+tools` recovery S1-S12 | 12/12 |
| Медиана MTTD | 3,1 с |
| Медиана MTTR | 3,1 с |
| Медиана `compute_cost_ms` | 2279,2 |
| Медиана `token_cost` | 828,5 |
| Ручные действия | 0 |

Для S10-S12 важно различие между режимами:

| Сценарий | `hybrid` | `hybrid+tools` |
| :--- | :--- | :--- |
| S10 | RCA найден, восстановление не завершено без SQL-инструмента | RCA + recovery за 4,7 с |
| S11 | RCA найден, восстановление не завершено без логов | RCA + recovery за 3,6 с |
| S12 | RCA найден, восстановление не завершено без `docker exec` | RCA + recovery за 4,8 с |

Реальные tool calls сохранены в `benchmarks/docker_mas_summary/tool_calls_audit.md`.

## Практический смысл

Zabbix и Prometheus закрывают мониторинг и оповещение, но не выполняют цикл обработки инцидента автоматически. 
MAS уже может закрыть цикл: обнаруживает проблему, строит RCA, выбирает действие, при необходимости вызывает инструмент, проверяет восстановление и сохраняет проверяемый результат.

видно на сценариях F:
- S10 требует SQL-запроса и завершения блокирующей транзакции;
- S11 требует чтения логов контейнера;
- S12 требует проверки конфигурации через `docker exec`.
