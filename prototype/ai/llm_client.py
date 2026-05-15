"""
Клиент для взаимодействия с LLM через OpenAI-совместимый API.

Поддерживает:
- OpenRouter (облачные модели: Gemini, GPT)
- Ollama (локальные модели: qwen3, llama3.1)
- Response caching для воспроизводимости
- Usage accounting (input/output tokens per call)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Конфигурация по умолчанию
DEFAULT_MODEL = "google/gemini-3-flash-preview"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

# Ollama defaults
OLLAMA_BASE_URL = "http://localhost:11434/v1"
OLLAMA_DEFAULT_MODEL = "qwen3:8b"


class LLMClient:
    """
    Клиент для вызовов LLM через OpenAI-совместимый API.

    Поддерживает:
    - Стандартные запросы chat completion
    - Reasoning tokens (thinking) для моделей с поддержкой
    - Структурированный вывод через system prompt
    - Грейсфул фолбэк при ошибках API
    - Response caching для воспроизводимости
    - Usage accounting (tokens per call)
    """

    def __init__(
        self,
        api_key: str | None = None,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        cache_dir: str | Path | None = None,
        enable_cache: bool = True,
    ):
        self.api_key = api_key or os.environ.get("OPENROUTER_API_KEY", "")
        self.model = model
        self.base_url = base_url

        # Lazy import to avoid blocking at module level
        from openai import OpenAI
        self.client = OpenAI(base_url=base_url, api_key=self.api_key or "ollama")
        self._enabled = bool(self.api_key) or self._is_ollama()

        # Response cache
        self._cache_enabled = enable_cache
        self._cache_dir: Path | None = None
        if cache_dir:
            self._cache_dir = Path(cache_dir)
            self._cache_dir.mkdir(parents=True, exist_ok=True)

        # Usage accounting (cumulative, reset by get_and_reset_usage)
        self._usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "call_count": 0,
        }

        # Reasoning trace log (NDJSON lines)
        self._reasoning_log: list[dict[str, Any]] = []

        if self._enabled:
            backend = "Ollama" if self._is_ollama() else "OpenRouter"
            logger.info(f"[LLMClient] Инициализирован ({backend}, модель: {self.model})")
        else:
            logger.warning("[LLMClient] API-ключ не задан, AI-функции отключены")

    def _is_ollama(self) -> bool:
        """Check if this client is configured for local Ollama."""
        return "localhost" in self.base_url or "127.0.0.1" in self.base_url

    @property
    def is_enabled(self) -> bool:
        return self._enabled

    @property
    def reasoning_log(self) -> list[dict[str, Any]]:
        """Access the reasoning trace log."""
        return list(self._reasoning_log)

    def get_and_reset_usage(self) -> dict[str, int]:
        """Get cumulative usage since last reset and zero counters."""
        usage = dict(self._usage)
        self._usage = {"input_tokens": 0, "output_tokens": 0, "call_count": 0}
        return usage

    def get_total_usage(self) -> dict[str, int]:
        """Get current cumulative usage without resetting."""
        return dict(self._usage)

    def query(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.3,
        max_tokens: int = 2000,
        reasoning_effort: str = "low",
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Запрос к LLM.

        Args:
            response_format: Optional OpenRouter structured output spec.
                Example: {"type": "json_schema", "json_schema": {...}}

        Возвращает словарь:
        {
            "content": str,       # основной ответ
            "reasoning": str,     # рассуждения (если модель поддерживает)
            "success": bool,
            "error": str | None,
        }
        """
        if not self._enabled:
            return {
                "content": "",
                "reasoning": "",
                "success": False,
                "error": "API-ключ не задан",
            }

        # Check cache first
        cache_key = self._cache_key(system_prompt, user_prompt, temperature, max_tokens, reasoning_effort)
        cached = self._read_cache(cache_key)
        if cached is not None:
            logger.info(f"[LLMClient] Cache hit ({cache_key[:12]}...)")
            self._usage["call_count"] += 1
            # Estimate tokens from cached response
            self._usage["input_tokens"] += cached.get("_cached_input_tokens", 0)
            self._usage["output_tokens"] += cached.get("_cached_output_tokens", 0)
            return {
                "content": cached.get("content", ""),
                "reasoning": cached.get("reasoning", ""),
                "success": True,
                "error": None,
            }

        try:
            # Build request — Ollama doesn't support reasoning extra_body
            kwargs: dict[str, Any] = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if not self._is_ollama():
                extra_body: dict[str, Any] = {
                    "reasoning": {
                        "effort": reasoning_effort,
                    }
                }
                kwargs["extra_body"] = extra_body

            # Structured output (OpenRouter json_schema)
            if response_format and not self._is_ollama():
                kwargs["response_format"] = response_format

            response = self.client.chat.completions.create(**kwargs)

            msg = response.choices[0].message
            content = getattr(msg, "content", "") or ""
            reasoning = getattr(msg, "reasoning", "") or ""

            # Extract usage from response
            usage = getattr(response, "usage", None)
            input_tokens = getattr(usage, "prompt_tokens", 0) or 0 if usage else 0
            output_tokens = getattr(usage, "completion_tokens", 0) or 0 if usage else 0

            self._usage["input_tokens"] += input_tokens
            self._usage["output_tokens"] += output_tokens
            self._usage["call_count"] += 1

            logger.info(f"[LLMClient] Ответ получен "
                        f"({len(content)} символов, reasoning: {len(reasoning)} символов, "
                        f"tokens: {input_tokens}+{output_tokens})")

            # Record reasoning trace
            self._reasoning_log.append({
                "model": self.model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "reasoning_length": len(reasoning),
                "content_length": len(content),
                "temperature": temperature,
                "cache_hit": False,
            })

            # Write to cache
            self._write_cache(cache_key, {
                "content": content,
                "reasoning": reasoning,
                "_cached_input_tokens": input_tokens,
                "_cached_output_tokens": output_tokens,
                "_model": self.model,
                "_temperature": temperature,
            })

            return {
                "content": content,
                "reasoning": reasoning,
                "success": True,
                "error": None,
            }

        except Exception as exc:
            logger.error(f"[LLMClient] Ошибка API: {exc}")
            self._reasoning_log.append({
                "model": self.model,
                "error": str(exc),
                "cache_hit": False,
            })
            return {
                "content": "",
                "reasoning": "",
                "success": False,
                "error": str(exc),
            }

    def query_json(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        """
        Запрос к LLM с ожиданием JSON-ответа.

        Args:
            json_schema: Optional JSON Schema dict for OpenRouter structured outputs.
                If provided, uses response_format={"type": "json_schema", ...} to
                enforce schema compliance at the API level.
        """
        # Build response_format if schema provided
        response_format = None
        if json_schema and not self._is_ollama():
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": json_schema.get("name", "response"),
                    "strict": True,
                    "schema": json_schema.get("schema", json_schema),
                },
            }

        result = self.query(
            system_prompt, user_prompt,
            response_format=response_format,
            **kwargs,
        )
        if not result["success"]:
            return result

        content = result["content"]
        # Попробовать извлечь JSON из markdown-блока
        try:
            if "```json" in content:
                start = content.index("```json") + 7
                end = content.index("```", start)
                content = content[start:end].strip()
            elif "```" in content:
                start = content.index("```") + 3
                end = content.index("```", start)
                content = content[start:end].strip()
        except ValueError:
            pass  # Не удалось извлечь — пробуем парсить как есть

        try:
            result["parsed_json"] = json.loads(content)
        except json.JSONDecodeError:
            result["parsed_json"] = None
            logger.warning("[LLMClient] Не удалось распарсить JSON из ответа")

        return result

    # --- Cache helpers ---

    def _cache_key(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
        reasoning_effort: str,
    ) -> str:
        """Generate a deterministic cache key from request parameters."""
        payload = json.dumps({
            "model": self.model,
            "system": system_prompt,
            "user": user_prompt,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "reasoning_effort": reasoning_effort,
        }, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode()).hexdigest()

    def _read_cache(self, cache_key: str) -> dict[str, Any] | None:
        """Read a cached response if it exists."""
        if not self._cache_enabled or not self._cache_dir:
            return None
        cache_file = self._cache_dir / f"{cache_key}.json"
        if not cache_file.exists():
            return None
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    def _write_cache(self, cache_key: str, data: dict[str, Any]) -> None:
        """Write a response to cache."""
        if not self._cache_enabled or not self._cache_dir:
            return
        cache_file = self._cache_dir / f"{cache_key}.json"
        try:
            cache_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            logger.warning(f"[LLMClient] Ошибка записи в кэш: {exc}")


# ---------------------------------------------------------------------------
# Factory helpers
# ---------------------------------------------------------------------------

def create_llm_client(
    provider: str = "openrouter",
    model: str | None = None,
    api_key: str | None = None,
    cache_dir: str | Path | None = None,
    enable_cache: bool = True,
) -> LLMClient:
    """
    Factory for creating LLMClient instances.

    Args:
        provider: "openrouter" or "ollama"
        model: Model name (defaults per provider)
        api_key: API key (required for openrouter, ignored for ollama)
        cache_dir: Path to cache directory
        enable_cache: Whether to enable response caching

    Returns:
        Configured LLMClient instance
    """
    if provider == "ollama":
        return LLMClient(
            api_key="ollama",
            model=model or OLLAMA_DEFAULT_MODEL,
            base_url=OLLAMA_BASE_URL,
            cache_dir=cache_dir,
            enable_cache=enable_cache,
        )
    else:
        return LLMClient(
            api_key=api_key,
            model=model or DEFAULT_MODEL,
            base_url=DEFAULT_BASE_URL,
            cache_dir=cache_dir,
            enable_cache=enable_cache,
        )
