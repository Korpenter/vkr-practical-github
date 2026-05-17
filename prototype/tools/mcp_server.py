"""
MCP-сервер для режима hybrid+tools.

Предоставляет пять инструментов для LLM-агента:
- execute_sql: SQL-запрос к PostgreSQL
- execute_sql_write: ограниченные SQL-действия ремедиации
- docker_logs: Чтение логов контейнера
- docker_exec: Выполнение команды в контейнере
- docker_restart: Перезапуск разрешенного сервисного контейнера

Архитектурное решение: Python-модуль (Вариант B),
инструменты доступны LLM-агенту и policy-gated планам.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from typing import Any

logger = logging.getLogger(__name__)

# Ограничения безопасности
MAX_SQL_RESULT_ROWS = 50
MAX_LOG_LINES = 100
COMMAND_TIMEOUT = 15
RESTART_TIMEOUT = 30
ALLOWED_SQL_PREFIXES = ("SELECT", "SHOW", "EXPLAIN")
DANGEROUS_SQL_KEYWORDS = ("DROP", "DELETE", "TRUNCATE", "ALTER", "INSERT", "UPDATE", "GRANT")
LOG_ORACLE_PATTERNS = (
    "/inject/",
    " injected:",
)
OUTPUT_REDACTIONS = (
    ("order-service-db-lock-" + "blocker", "db-lock-blocking-session"),
    ("order-service-db-lock-" + "waiter", "db-lock-waiting-session"),
    ("wrong-upstream" + ".invalid", "unresolved-upstream-host"),
)
ALLOWED_DOCKER_CONTAINERS = {
    "api-gateway", "user-service", "order-service",
    "payment-service", "db-primary",
}
ALLOWED_DOCKER_RESTART_CONTAINERS = {
    "api-gateway", "user-service", "order-service", "payment-service",
}


def _find_dangerous_sql_keyword(sql_upper: str) -> str | None:
    """Return a forbidden SQL keyword when it appears as a standalone token."""
    tokens = set(re.findall(r"[A-Z_]+", sql_upper))
    for keyword in DANGEROUS_SQL_KEYWORDS:
        if keyword in tokens:
            return keyword
    return None


def _sanitize_docker_logs(output: str) -> str:
    """Remove benchmark injection-control traces from logs shown to agents."""
    clean_lines: list[str] = []
    for line in output.splitlines():
        low = line.lower()
        if any(pattern in low for pattern in LOG_ORACLE_PATTERNS):
            continue
        clean_lines.append(_redact_oracle_tokens(line))
    if not clean_lines:
        return ""
    return "\n".join(clean_lines) + ("\n" if output.endswith("\n") else "")


def _redact_oracle_tokens(output: str) -> str:
    clean = output
    for old, new in OUTPUT_REDACTIONS:
        clean = clean.replace(old, new)
    return clean


class MCPToolServer:
    """
    MCP-совместимый сервер инструментов.

    Предоставляет LLM-агенту инструментальный доступ
    для диагностики инцидентов, требующих tool-use.
    """

    def __init__(
        self,
        db_host: str = "localhost",
        db_port: int = 5432,
        db_name: str = "appdb",
        db_user: str = "appuser",
        db_password: str = "apppass",
    ) -> None:
        self.db_dsn = (
            f"host={db_host} port={db_port} "
            f"dbname={db_name} user={db_user} password={db_password}"
        )
        self._tool_call_log: list[dict[str, Any]] = []

    @property
    def tool_call_log(self) -> list[dict[str, Any]]:
        """Лог вызовов инструментов для аудита."""
        return list(self._tool_call_log)

    def reset_log(self) -> None:
        """Clear per-run tool call audit log."""
        self._tool_call_log.clear()

    def get_tools_description(self) -> list[dict[str, Any]]:
        """
        Описание доступных инструментов в формате MCP/OpenAI tools.

        Используется для формирования промпта LLM-агенту.
        """
        return [
            {
                "type": "function",
                "function": {
                    "name": "execute_sql",
                    "description": (
                        "Выполнить SQL-запрос к PostgreSQL базе данных. "
                        "Только SELECT/SHOW запросы. Для диагностики блокировок, "
                        "активных соединений, размера таблиц."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "SQL-запрос (только SELECT/SHOW)",
                            },
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "docker_logs",
                    "description": (
                        "Прочитать последние N строк логов Docker-контейнера. "
                        "Для поиска ошибок аутентификации, конфигурации."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "container": {
                                "type": "string",
                                "description": "Имя контейнера (api-gateway, user-service, order-service, payment-service)",
                            },
                            "tail": {
                                "type": "integer",
                                "description": "Количество последних строк (по умолчанию 50)",
                            },
                        },
                        "required": ["container"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "docker_exec",
                    "description": (
                        "Выполнить команду внутри Docker-контейнера. "
                        "Для проверки переменных окружения, конфигурации."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "container": {
                                "type": "string",
                                "description": "Имя контейнера",
                            },
                            "command": {
                                "type": "string",
                                "description": "Команда для выполнения (например, 'env | grep UPSTREAM')",
                            },
                        },
                        "required": ["container", "command"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "execute_sql_write",
                    "description": (
                        "Выполнить SQL-запрос на запись (pg_terminate_backend, UPDATE). "
                        "Используется для РЕМЕДИАЦИИ: завершение блокирующих транзакций."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "SQL-запрос (pg_terminate_backend и т.д.)",
                            },
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "docker_restart",
                    "description": (
                        "Перезапустить разрешённый Docker-контейнер сервиса. "
                        "Используется как MCP-ремедиация после "
                        "диагностической проверки."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "container": {
                                "type": "string",
                                "description": (
                                    "Имя контейнера (api-gateway, user-service, "
                                    "order-service, payment-service)"
                                ),
                            },
                        },
                        "required": ["container"],
                    },
                },
            },
        ]

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """
        Вызов инструмента по имени.

        Returns:
            {"success": bool, "result": str, "error": str | None}
        """
        log_entry = {
            "tool": tool_name,
            "arguments": arguments,
            "timestamp": __import__("time").time(),
        }

        try:
            if tool_name == "execute_sql":
                result = self._execute_sql(arguments.get("query", ""))
            elif tool_name == "execute_sql_write":
                result = self._execute_sql_write(arguments.get("query", ""))
            elif tool_name == "docker_logs":
                result = self._docker_logs(
                    arguments.get("container", ""),
                    arguments.get("tail", 50),
                )
            elif tool_name == "docker_exec":
                result = self._docker_exec(
                    arguments.get("container", ""),
                    arguments.get("command", ""),
                )
            elif tool_name == "docker_restart":
                result = self._docker_restart(arguments.get("container", ""))
            else:
                result = {"success": False, "result": "", "error": f"Unknown tool: {tool_name}"}
        except Exception as exc:
            result = {"success": False, "result": "", "error": str(exc)}

        log_entry["result"] = result
        self._tool_call_log.append(log_entry)
        return result

    def _execute_sql(self, query: str) -> dict[str, Any]:
        """Выполнение SELECT/SHOW SQL-запроса."""
        query = query.strip()

        # Проверка безопасности
        upper = query.upper()
        if not any(upper.startswith(prefix) for prefix in ALLOWED_SQL_PREFIXES):
            return {
                "success": False,
                "result": "",
                "error": f"Только SELECT/SHOW запросы. Получен: {query[:30]}...",
            }

        dangerous_keyword = _find_dangerous_sql_keyword(upper)
        if dangerous_keyword:
            return {
                "success": False,
                "result": "",
                "error": f"Запрещённое ключевое слово: {dangerous_keyword}",
            }

        try:
            import psycopg2
            conn = psycopg2.connect(self.db_dsn, connect_timeout=5)
            cur = conn.cursor()
            cur.execute(query)

            # Получаем заголовки колонок
            columns = [desc[0] for desc in cur.description] if cur.description else []
            rows = cur.fetchmany(MAX_SQL_RESULT_ROWS)

            cur.close()
            conn.close()

            # Форматируем результат
            result_lines = [" | ".join(columns)]
            result_lines.append("-" * len(result_lines[0]))
            for row in rows:
                result_lines.append(" | ".join(str(v) for v in row))

            return {
                "success": True,
                "result": _redact_oracle_tokens("\n".join(result_lines)),
                "error": None,
                "row_count": len(rows),
                "columns": columns,
            }
        except Exception as exc:
            return {"success": False, "result": "", "error": str(exc)}

    def _execute_sql_write(self, query: str) -> dict[str, Any]:
        """Выполнение SQL-запроса на запись (для ремедиации)."""
        query = query.strip()

        # Разрешаем только безопасные write-операции
        upper = query.upper()
        allowed_writes = ("SELECT PG_TERMINATE_BACKEND", "SELECT PG_CANCEL_BACKEND")

        if not any(upper.startswith(prefix) for prefix in allowed_writes):
            return {
                "success": False,
                "result": "",
                "error": f"Разрешены только pg_terminate_backend/pg_cancel_backend. Получен: {query[:50]}...",
            }

        try:
            import psycopg2
            conn = psycopg2.connect(self.db_dsn, connect_timeout=5)
            cur = conn.cursor()
            cur.execute(query)
            result = cur.fetchone()
            conn.commit()
            cur.close()
            conn.close()

            return {
                "success": True,
                "result": _redact_oracle_tokens(str(result) if result else "Executed"),
                "error": None,
            }
        except Exception as exc:
            return {"success": False, "result": "", "error": str(exc)}

    def _docker_logs(self, container: str, tail: int = 50) -> dict[str, Any]:
        """docker logs --tail N <container>."""
        # Валидация имени контейнера
        if container not in ALLOWED_DOCKER_CONTAINERS:
            return {
                "success": False,
                "result": "",
                "error": f"Контейнер {container} не в списке разрешённых: {ALLOWED_DOCKER_CONTAINERS}",
            }

        tail = min(tail, MAX_LOG_LINES)

        try:
            result = subprocess.run(
                ["docker", "logs", container, "--tail", str(tail)],
                capture_output=True, text=True, timeout=COMMAND_TIMEOUT,
            )
            # docker logs может выводить в stderr
            output = result.stdout + result.stderr
            output = _sanitize_docker_logs(output)

            return {
                "success": result.returncode == 0,
                "result": output[-5000:] if len(output) > 5000 else output,  # Ограничение размера
                "error": None if result.returncode == 0 else f"Exit code: {result.returncode}",
            }
        except subprocess.TimeoutExpired:
            return {"success": False, "result": "", "error": "Timeout"}
        except FileNotFoundError:
            return {"success": False, "result": "", "error": "docker not found"}

    def _docker_exec(self, container: str, command: str) -> dict[str, Any]:
        """docker exec <container> <command>."""
        if container not in ALLOWED_DOCKER_CONTAINERS:
            return {
                "success": False,
                "result": "",
                "error": f"Контейнер {container} не в списке разрешённых",
            }

        # Запрещаем опасные команды
        dangerous_commands = ("rm ", "kill ", "shutdown", "reboot", "dd ", "mkfs")
        if any(cmd in command.lower() for cmd in dangerous_commands):
            return {
                "success": False,
                "result": "",
                "error": f"Опасная команда запрещена: {command}",
            }

        try:
            result = subprocess.run(
                ["docker", "exec", container, "sh", "-c", command],
                capture_output=True, text=True, timeout=COMMAND_TIMEOUT,
            )
            output = result.stdout + result.stderr

            return {
                "success": result.returncode == 0,
                "result": _redact_oracle_tokens(output[-5000:] if len(output) > 5000 else output),
                "error": None if result.returncode == 0 else f"Exit code: {result.returncode}",
            }
        except subprocess.TimeoutExpired:
            return {"success": False, "result": "", "error": "Timeout"}
        except FileNotFoundError:
            return {"success": False, "result": "", "error": "docker not found"}

    def _docker_restart(self, container: str) -> dict[str, Any]:
        """docker restart <container> for explicitly allowed service containers."""
        if container not in ALLOWED_DOCKER_RESTART_CONTAINERS:
            return {
                "success": False,
                "result": "",
                "error": (
                    f"Контейнер {container} не в списке разрешённых "
                    f"для restart: {ALLOWED_DOCKER_RESTART_CONTAINERS}"
                ),
            }

        try:
            result = subprocess.run(
                ["docker", "restart", container],
                capture_output=True, text=True, timeout=RESTART_TIMEOUT,
            )
            output = (result.stdout + result.stderr).strip()
            return {
                "success": result.returncode == 0,
                "result": output[-5000:] if len(output) > 5000 else output,
                "error": None if result.returncode == 0 else f"Exit code: {result.returncode}",
            }
        except subprocess.TimeoutExpired:
            return {"success": False, "result": "", "error": "Timeout"}
        except FileNotFoundError:
            return {"success": False, "result": "", "error": "docker not found"}

    def get_tools_prompt_section(self) -> str:
        """
        Формирование секции промпта с описанием доступных инструментов.

        Используется AIDiagnosticsAgent в режиме hybrid+tools.
        """
        tools = self.get_tools_description()
        lines = ["## Доступные инструменты (MCP)"]
        lines.append("Ты можешь вызывать следующие инструменты для диагностики:")
        lines.append("")
        for tool in tools:
            func = tool["function"]
            lines.append(f"### {func['name']}")
            lines.append(f"{func['description']}")
            params = func.get("parameters", {}).get("properties", {})
            if params:
                lines.append("Параметры:")
                for pname, pinfo in params.items():
                    lines.append(f"  - {pname}: {pinfo.get('description', '')}")
            lines.append("")

        lines.append("## Формат вызова инструмента")
        lines.append('Для вызова инструмента добавь в JSON-ответ поле "tool_calls":')
        lines.append('```json')
        lines.append('{')
        lines.append('  "tool_calls": [')
        lines.append('    {"name": "execute_sql", "arguments": {"query": "SELECT ..."}}')
        lines.append('  ]')
        lines.append('}')
        lines.append('```')
        return "\n".join(lines)
