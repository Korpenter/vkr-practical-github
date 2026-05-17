# MAS Incident Response — Многоагентная система обработки инцидентов

Прототип многоагентной системы автоматизированной обработки инцидентов в распределённой микросервисной системе и стенд для экспериментальной проверки на 12 сценариях отказов.

Система решает задачу полного цикла incident response: собирает телеметрию, обнаруживает аномалии, определяет корневую причину, выбирает восстановительное действие, проверяет восстановление и сохраняет артефакты эксперимента.
В clean Docker-прогоне `full_clean_hybrid_tools_s1_s12_seed42_20260517_fixed` целевая конфигурация `hybrid+tools` показала RCA 12/12, восстановление 12/12, 0 ручных действий, медиану MTTR 11,9 с.

## Что лежит в репозитории

```text
.
├── prototype/                 # MAS, адаптеры, runners, сценарии, MCP-инструменты
│   ├── agents/                # Monitor, Diagnostics, Response, Validation, Reporting
│   ├── ai/                    # OpenAI-compatible LLM client
│   ├── environment/           # HTTP collector, MessageBus, ServiceGraph, scenario config
│   ├── scenarios/             # synthetic scenario catalog
│   ├── tools/                 # MCPToolServer: SQL, docker logs, docker exec/restart
│   └── results/docker_mas/    # сохранённые результаты Docker benchmark
├── practical-comparison/      # Docker Compose стенд Mini E-Commerce
│   ├── services/              # Flask-сервисы: gateway, user, order, payment
│   ├── monitoring/            # Prometheus, Grafana, Alertmanager, Zabbix config
│   ├── mas_adapter/           # адаптер MAS для запуска на Docker-стенде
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
        T["agent_view: health/metrics"]
        M["Метрики"]
        L["Журналы"]
        G["Граф зависимостей"]
    end

    subgraph EVAL["Evaluator-only"]
        EV["/inject/status + ground truth<br/>после действия"]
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
        DACT["Docker/SQL action"]
    end

    IN --> MON
    MON --> MB --> DIA --> MB --> RES --> MB --> VAL --> MB --> REP
    SG --> DIA
    DIA -. "неоднозначный случай" .-> AID
    REP -. "постинцидентный отчёт" .-> AIR
    AID --> LLM --> JS
    AID -. "policy-gated MCP plan" .-> MCP
    MCP -. "sanitized tool output" .-> AID
    MCP --> SQL
    MCP --> DLOG
    MCP --> DEXEC
    MCP --> DACT
    EV -. "после действия" .-> VAL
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
    [*] --> RESET_BEFORE
    RESET_BEFORE --> PREFLIGHT: reset before run
    PREFLIGHT --> WARMUP: health preflight
    WARMUP --> ADAPTER_INIT: baseline telemetry
    ADAPTER_INIT --> INJECT: describe/start_run
    INJECT --> WORKLOAD: fault injection
    WORKLOAD --> TICK_LOOP: optional workload
    TICK_LOOP --> TICK_LOOP: collect agent_view\nadapter.step()\npolicy gate/action
    TICK_LOOP --> EVALUATE: recovered / timeout / unresolved
    EVALUATE --> SAVE: adapter.end_run()\nevaluate
    SAVE --> RESET_AFTER: save artifacts
    RESET_AFTER --> [*]: reset after run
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
| S10 | Lock contention | `POST /inject/db_lock` | SQL + восстановление через MCP |
| S11 | Ошибка только в логах | `POST /inject/auth_failure` | Docker logs + восстановление через MCP |
| S12 | Ошибка конфигурации | `POST /inject/wrong_upstream` | Docker exec/logs + восстановление через MCP |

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

Полный Docker-прогон, пересборку сводок и проверки можно запустить одной командой:

```bash
OPENROUTER_API_KEY="<key>" make all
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

Быстрая проверка без LLM:

```bash
python run_benchmark.py --scenario S7 --mode rule_based --output ./benchmark_results/quick_s7_rule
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
  --seed 42 \
  --llm-provider openrouter \
  --llm-model google/gemini-3.1-flash-lite \
  --output results/docker_mas/full_clean_hybrid_tools_s1_s12_seed42_20260517_fixed
```

Контрольный прогон для категории F без инструментов:

```bash
python run_benchmark.py \
  --scenario S10,S11,S12 \
  --mode hybrid \
  --seed 42 \
  --llm-provider openrouter \
  --llm-model google/gemini-3.1-flash-lite \
  --output results/docker_mas/full_clean_hybrid_f_seed42_20260517_fixed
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

Сводки появятся в `prototype/results/docker_mas/summary/`. Чтобы не смешивать clean-прогон с пробными каталогами, пересборка зафиксированных таблиц выполняется только по итоговым batch-каталогам:

```bash
python docker_mas_summary.py \
  --root results/docker_mas \
  --batch full_clean_hybrid_tools_s1_s12_seed42_20260517_fixed \
  --batch full_clean_hybrid_f_seed42_20260517_fixed
```

Текущая копия сводок также вынесена в `benchmarks/docker_mas_summary/`, чтобы их было удобно смотреть отдельно от полного дерева результатов.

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

Каждый прогон также сохраняет:

- `agent_view.json` — только наблюдаемые метрики (health checks, Prometheus gauges, Docker stats, DB symptom counters); **не содержит** `active_faults`, `injected_at`, `ground_truth`, `scenario_id`, `requires_tools` и `/inject/status`;
- `evaluator_view.json` — полное состояние включая данные `/inject/status` (используется только оценщиком и post-action validation);
- `scenario-ground-truth.json` — evaluator-only файл в `validation/`, не вход агента;
- `recovery-checks.json` — сценарно-специфичные проверки восстановления;
- `tool_calls.json` — реальные вызовы MCP-инструментов.

Такое разделение гарантирует, что обнаружение, диагностика и выбор действия выполняются по реалистичной телеметрии, а не по маркерам инжекции. Служебный `/inject/status` допускается только после действия — для проверки восстановления и формирования evaluator-артефактов.

## Зафиксированные результаты Docker-прогона

Итоговый прогон выполнен на модели `google/gemini-3.1-flash-lite`. Диагностика и выбор действия работают только по наблюдаемым Prometheus-метрикам и HTTP health checks, без доступа к `/inject/status`; `/inject/status` используется только после действия для валидации восстановления.

| Показатель | Значение |
| :--- | :--- |
| `hybrid+tools` RCA S1-S12 | 12/12 (все уникальные сценарии) |
| `hybrid+tools` recovery S1-S12 | 12/12 |
| Batch | `full_clean_hybrid_tools_s1_s12_seed42_20260517_fixed` |
| `hybrid` control batch | `full_clean_hybrid_f_seed42_20260517_fixed` |
| Медиана MTTD | 11,9 с |
| Медиана MTTR | 11,9 с |
| Медиана `compute_cost_ms` | 4 638 |
| Медиана `token_cost` | 930,5 |
| Ручные действия | 0 |
| Recovery checks (`hybrid+tools`) | 62/62 passed |
| Recovery checks (оба итоговых batch) | 75/77 passed |
| Oracle audit | 0 нарушений |

Эти числа относятся к зафиксированному benchmark artifact. При свежем запуске на той же машине времена могут отличаться из-за прогрева Docker-контейнеров, Prometheus scrape interval и задержек LLM API. Время обнаружения в `hybrid+tools` варьируется от 9,4 с (S10) до 52,8 с (S12 — обнаружение через workload-пробы).

Известное ограничение: в сценарии S6 (составной отказ: утечка памяти + медленная БД) система определила одну из двух корневых причин (полнота RCA = 0,5), что указывает на необходимость дальнейшего развития диагностики составных инцидентов.

Для S10-S12 важно различие между режимами:

| Сценарий | `hybrid` | `hybrid+tools` |
| :--- | :--- | :--- |
| S10 | RCA найден, `tool_required_unresolved` | RCA + recovery через MCP (`execute_sql`, `execute_sql_write`, `docker_restart`) |
| S11 | RCA найден, `tool_required_unresolved` | RCA + recovery через MCP (`docker_logs`, `docker_restart`) |
| S12 | RCA найден, `tool_required_unresolved` | RCA + recovery через MCP (`docker_exec`, `docker_logs`, `docker_restart`) |

Реальные tool calls сохранены в `benchmarks/docker_mas_summary/tool_calls_audit.md`.

## Сравнение с существующими инструментами

| Критерий | Zabbix + Actions | Prometheus + оператор | MAS `hybrid+tools` |
| :--- | :--- | :--- | :--- |
| RCA (из 12) | 1 из 12 автоматически (только S7) | 9 вручную | **12** |
| Восстановление (из 12) | 3 частичных | 9 вручную | **12** |
| Медиана MTTR | >90 с | ~240 с | **11,9 с** |
| Ручных действий | 0 | 4–9 на инцидент | **0** |
| Рецидивы | 3 из 12 | возможны | **0** |
| Покрытие ЖЦ инцидента | 3/6 этапов | 2/6 автоматически | **6/6** |

Zabbix и Prometheus закрывают мониторинг и оповещение, но не выполняют цикл обработки инцидента автоматически.
MAS закрывает полный цикл: обнаруживает проблему, строит RCA, выбирает действие, при необходимости вызывает инструмент, проверяет восстановление и сохраняет проверяемый результат.

Особенно видно на сценариях категории F:
- S10 требует SQL-запроса, завершения блокирующей транзакции и `docker_restart` через MCP;
- S11 требует чтения логов контейнера и `docker_restart` через MCP;
- S12 требует проверки конфигурации через `docker exec` и `docker_restart` через MCP.

## Ключевая оптимизация: confidence-gated hybrid

В режиме `hybrid` LLM вызывается **не на каждый алерт**, а только при низкой уверенности алгоритмического анализа (<0.7), множественных кандидатах или подозрении на составной инцидент. Это даёт:

- **экономию токенов в 2,4×** по сравнению с `ai_augmented` (4 550 vs 11 004);
- **100% точность RCA** (9/9 для A–E сценариев);
- **0 токенов** для однозначных инцидентов — LLM-вызов пропускается полностью.

Логика принятия решения о вызове LLM описана в `prototype/agents/ai_diagnostics.py`.
