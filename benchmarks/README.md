# Benchmark Artifacts

В этой папке вынесены сводные артефакты Docker-бенчмарка, чтобы их было удобно открыть отдельно от кода.

Полные результаты также лежат в `prototype/results/docker_mas/`: там сохранены `result.json`, `batch_summary.json`, журналы сообщений агента, базовые наблюдения, timeline и tool-call логи.

## Что есть в `docker_mas_summary/`

- `docker_benchmark_notes.md` — краткое описание прогона и ограничений.
- `table12_hybrid_vs_tools.md` — сравнение `hybrid` и `hybrid+tools` для S10-S12.
- `table14_hybrid_tools.md` — сводный столбец `hybrid+tools`.
- `tables15_18_mas_column.md` — значения MAS-колонки для таблиц отчёта.
- `tool_calls_audit.md` — реальные MCP/tool вызовы для S10-S12.
- `recovery_checks.md` — детальные recovery checks по сценариям.
- `verification_report.md` — отчёт верификации: oracle audit, RCA summary, recovery validation.
- `mas_docker_aggregate.json` — машинно-читаемая агрегированная сводка.

## Ключевой результат

Docker MAS benchmark был выполнен с моделью `google/gemini-3.1-flash-lite`.

- Загружено 15 файлов `result.json` из итоговых batch-каталогов.
- `hybrid+tools` на S1-S12: RCA 12/12, recovery 12/12.
- S10-S12: `hybrid` определяет RCA 3/3, но не завершает восстановление без инструментов.
- S10-S12: `hybrid+tools` определяет RCA 3/3 и выполняет восстановление 3/3.
- Медианы для `hybrid+tools`: MTTD 11,9 с, MTTR 11,9 с, `compute_cost_ms` 4 638, `token_cost` 930,5.
- Recovery checks: 62/62 passed для `hybrid+tools`; 75/77 passed с учётом контрольного `hybrid` batch.

Сводки можно пересобрать командой:

```bash
cd prototype
python docker_mas_summary.py \
  --root results/docker_mas \
  --batch full_clean_hybrid_tools_s1_s12_seed42_20260517_fixed \
  --batch full_clean_hybrid_f_seed42_20260517_fixed
```
