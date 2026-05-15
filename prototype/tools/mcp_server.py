"""
MCP-сервер для режима hybrid+tools.

Предоставляет три инструмента для LLM-агента:
- execute_sql: SQL-запрос к PostgreSQL
- docker_logs: Чтение логов контейнера
- docker_exec: Выполнение команды в контейнере

Архитектурное решение: Python-модуль (Вариант B),
LLM решает когда и какой инструмент вызвать.
"""

from __future__ import annotations

import json
import logging
import subprocess
from typing import Any

import requests

logger = logging.getLogger(__name__)

# Ограничения безопасности
MAX_SQL_RESULT_ROWS = 50
MAX_LOG_LINES = 100
COMMAND_TIMEOUT = 15
ALLOWED_SQL_PREFIXES = ("SELECT", "SHOW", "EXPLAIN")
DANGEROUS_SQL_KEYWORDS = ("DROP", "DELETE", "TRUNCATE", "ALTER", "INSERT", "UPDATE", "GRANT")
ALLOWED_HTTP_POST_URLS = {
    "http://localhost:8080/inject/reset",
    "http://localhost:8081/inject/reset",
    "http://localhost:8082/inject/reset",
    "http://localhost:8083/inject/reset",
}


class MCPToolServer:
    """
    MCP-совместимый сервер инструментов.

    Предоставляет LLM-агенту инструментальный доступ
    для диагностики инцидентов категории F (S10–S12).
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
                    "name": "http_post",
                    "description": (
                        "Выполнить безопасный POST на заранее разрешённый endpoint "
                        "ремедиации /inject/reset в локальном стенде."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "url": {
                                "type": "string",
                                "description": "URL из allow-list локальных /inject/reset endpoint",
                            },
                        },
                        "required": ["url"],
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
            elif tool_name == "http_post":
                result = self._http_post(arguments.get("url", ""))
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

        for kw in DANGEROUS_SQL_KEYWORDS:
            if kw in upper:
                return {
                    "success": False,
                    "result": "",
                    "error": f"Запрещённое ключевое слово: {kw}",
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
                "result": "\n".join(result_lines),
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
                "result": str(result) if result else "Executed",
                "error": None,
            }
        except Exception as exc:
            return {"success": False, "result": "", "error": str(exc)}

    def _docker_logs(self, container: str, tail: int = 50) -> dict[str, Any]:
        """docker logs --tail N <container>."""
        # Валидация имени контейнера
        allowed_containers = {
            "api-gateway", "user-service", "order-service",
            "payment-service", "db-primary",
        }
        if container not in allowed_containers:
            return {
                "success": False,
                "result": "",
                "error": f"Контейнер {container} не в списке разрешённых: {allowed_containers}",
            }

        tail = min(tail, MAX_LOG_LINES)

        try:
            result = subprocess.run(
                ["docker", "logs", container, "--tail", str(tail)],
                capture_output=True, text=True, timeout=COMMAND_TIMEOUT,
            )
            # docker logs может выводить в stderr
            output = result.stdout + result.stderr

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
        allowed_containers = {
            "api-gateway", "user-service", "order-service",
            "payment-service", "db-primary",
        }
        if container not in allowed_containers:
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
                "result": output[-5000:] if len(output) > 5000 else output,
                "error": None if result.returncode == 0 else f"Exit code: {result.returncode}",
            }
        except subprocess.TimeoutExpired:
            return {"success": False, "result": "", "error": "Timeout"}
        except FileNotFoundError:
            return {"success": False, "result": "", "error": "docker not found"}

    def _http_post(self, url: str) -> dict[str, Any]:
        """Safe POST wrapper for local reset endpoints only."""
        if url not in ALLOWED_HTTP_POST_URLS:
            return {
                "success": False,
                "result": "",
                "error": f"URL not allowed: {url}",
            }

        try:
            resp = requests.post(url, timeout=COMMAND_TIMEOUT)
            return {
                "success": 200 <= resp.status_code < 300,
                "result": resp.text[-2000:],
                "error": None if 200 <= resp.status_code < 300 else f"HTTP {resp.status_code}",
                "status_code": resp.status_code,
            }
        except requests.RequestException as exc:
            return {"success": False, "result": "", "error": str(exc)}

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
