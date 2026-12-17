# MODULE: core.svg.llm
# PURPOSE: Опциональное LLM-улучшение компоновки SVG (B7) через OpenRouter (бесплатная модель из ENV).
# CONTRACT: request_suggestion() никогда не поднимает исключений: при выключенном флаге/пустом ключе,
#           таймауте (15 с), ошибке сети/формата (1 ретрай) возвращает None -> фолбэк на детерминированный SVG.
#           LLM возвращает ТОЛЬКО {"positions": {id: [x,y]}, "annotations": {id: str}} — не SVG-разметку.
# DEPENDENCIES: urllib.request, json (stdlib), app.core.log
# GRACE-MARKUP: v21.0
"""OpenRouter-клиент для подсказок компоновки. Ключ и модель — только из ENV, ключ не логируется."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Final, Mapping

from app.core.log import block, get_logger

_LOG = get_logger("core.svg.llm")
DEFAULT_BASE_URL: Final[str] = "https://openrouter.ai/api/v1/chat/completions"
_SYSTEM_PROMPT: Final[str] = (
    "Ты помощник по компоновке технической схемы (SVG 1200x760). "
    "Тебе дан JSON с блоками (id, title, lines, x, y, w, h). "
    "Предложи только новые координаты верхнего левого угла блоков (positions: {id: [x, y]}) "
    "и короткие текстовые подписи к блокам (annotations: {id: строка до 80 символов}). "
    "Не придумывай новые числа АРМ и реквизиты. Не рисуй SVG. "
    "Ответь строго одним JSON-объектом без пояснений и без Markdown."
)


def _post_json(url: str, payload: dict[str, Any], headers: Mapping[str, str], timeout: float) -> dict[str, Any]:
    """
    @contract POST JSON в OpenRouter и разбор ответа.
    @pre url — https-эндпоинт chat/completions; payload — словарь запроса.
    @post Возвращает распарсенный JSON-объект ответа.
    @param url Адрес эндпоинта.
    @param payload Тело запроса.
    @param headers Заголовки (включая Authorization).
    @param timeout Таймаут в секундах.
    @return dict[str, Any]
    @throws urllib.error.URLError/TimeoutError/ValueError при сетевых/ format-ошибках.
    @belief [AUDIT] ключ передаётся только в заголовке и не пишется в лог.
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json", **dict(headers)},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("response_not_object")
    return parsed


def _extract_content(response: Mapping[str, Any]) -> str | None:
    """@contract Достаёт строку content из ответа OpenRouter (choices[0].message.content)."""
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    return content if isinstance(content, str) else None


def parse_suggestion(content: str) -> dict[str, Any] | None:
    """
    @contract Разбирает текстовый ответ модели в {"positions","annotations"} (без разметки).
    @pre content — строка от LLM (может быть в ```json ...``` или с мусором).
    @post Возвращает только словари positions/annotations (значения не проверяются — это делает schema.py).
    @param content Текст ответа.
    @return dict[str, Any] | None (None, если JSON не найден/не объект/нет нужных ключей)
    @belief [INVARIANT: no_svg_from_llm] поля svg/html/... игнорируются — принимаются только координаты/подписи.
    """
    if not isinstance(content, str):
        return None
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    result: dict[str, Any] = {}
    if isinstance(parsed.get("positions"), dict):
        result["positions"] = parsed["positions"]
    if isinstance(parsed.get("annotations"), dict):
        result["annotations"] = parsed["annotations"]
    return result or None


def build_messages(description: str) -> list[dict[str, str]]:
    """
    @contract Формирует messages для chat/completions (system + user с JSON-описанием layout).
    @pre description — строка describe_layout().
    @post Два сообщения; в user нет ничего, кроме описания блоков и требуемой схемы ответа.
    @param description JSON-описание layout.
    @return list[dict[str, str]]
    """
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                "Описание схемы (JSON):\n" + description + "\n\n"
                'Верни JSON вида {"positions": {"arms": [80, 260]}, "annotations": {"szi": "..."}}.'
            ),
        },
    ]


def request_suggestion(
    description: str,
    *,
    api_key: str,
    model: str,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = 15.0,
    retries: int = 1,
) -> dict[str, Any] | None:
    """
    @contract Запрашивает у OpenRouter улучшение компоновки; при любой ошибке -> None (фолбэк).
    @pre api_key/model непустые (иначе сразу None); base_url — chat/completions эндпоинт.
    @post Успех -> {"positions"?, "annotations"?} (только числа/строки); ошибка/таймаут/мусор -> None
          после 1 ретрая. Исключения наружу не выходят.
    @param description JSON-описание layout.
    @param api_key Ключ OpenRouter (секрет из ENV).
    @param model Имя бесплатной модели OpenRouter (из ENV SVG_LLM_MODEL).
    @param base_url Эндпоинт (по умолчанию OpenRouter; переопределяется для тестов/прокси).
    @param timeout Таймаут запроса, с (по умолчанию 15).
    @param retries Число повторов при ошибке (по умолчанию 1).
    @return dict[str, Any] | None
    @belief [INVARIANT: fallback_safe] при выключенном флаге/ошибке/таймауте сборка получает детерминированный SVG.
    @belief [INVARIANT: key_not_logged] ключ и тело ответа не логируются.
    """
    key = (api_key or "").strip()
    name = (model or "").strip()
    if not key or not name:
        return None
    url = (base_url or DEFAULT_BASE_URL).strip()
    payload: dict[str, Any] = {
        "model": name,
        "messages": build_messages(description),
        "temperature": 0.2,
        "max_tokens": 400,
    }
    headers = {"Authorization": f"Bearer {key}", "X-Title": "garant-mvp-schema"}
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        try:
            response = _post_json(url, payload, headers, float(timeout))
            content = _extract_content(response)
            suggestion = parse_suggestion(content) if content else None
            if suggestion is not None:
                _LOG.info(block("core.svg.llm", "request_suggestion", "END", f"attempt={attempt + 1}"))
                return suggestion
            _LOG.warning(block("core.svg.llm", "request_suggestion", "WARN", f"bad_format attempt={attempt + 1}"))
        except Exception as exc:  # noqa: BLE001 — LLM опционален, любая ошибка = фолбэк
            _LOG.warning(
                block("core.svg.llm", "request_suggestion", "WARN", f"{type(exc).__name__} attempt={attempt + 1}")
            )
    return None
