# MODULE: channels.build_flow
# PURPOSE: Общий для MAX и Telegram шаг сборки комплекта после подтверждения анкеты (B6).
# CONTRACT: build_outcome_text() никогда не поднимает исключений: BuildFailed -> текст
#           «Не могу собрать: не хватает …», прочие ошибки -> лог + текст ошибки сборки;
#           при отсутствии docgen возвращает None (старое поведение без сборки).
# DEPENDENCIES: app.core.docgen.zip_builder, app.core.log
# GRACE-MARKUP: v21.0
"""Склейка docgen с канальными роутерами: один код для MAX и TG."""

from __future__ import annotations

from typing import Any, Mapping

from app.core.docgen.render import BuildFailed
from app.core.log import block, get_logger

_LOG = get_logger("channels.build_flow")

_FALLBACK_DONE = "Готово: {n} документов, ссылка: {url} (действует 15 мин)"
_FALLBACK_FAILED = "Не могу собрать: не хватает {missing}."


class _SafeVars(dict):
    """@contract Словарь подстановок: отсутствующий ключ превращается в пустую строку."""

    def __missing__(self, key: str) -> str:  # noqa: D105 — тривиальная реализация
        return ""


def _engine_text(engine: Any, key: str, fallback: str) -> str:
    """
    @contract Текст сценария по ключу с фолбэком, если ключа нет в загруженном сценарии.
    @pre engine предоставляет .text(key) -> str.
    @post Возвращает текст из JSON сценария либо встроенный фолбэк.
    @param engine Движок диалога.
    @param key Ключ текста (build_done/build_failed).
    @param fallback Запасной текст.
    @return str
    """
    try:
        return str(engine.text(key))
    except (KeyError, AttributeError):
        return fallback


def build_outcome_text(
    docgen: Any,
    engine: Any,
    org: Mapping[str, Any] | None,
    answers: Mapping[str, str] | None,
    *,
    subject_kind: str,
    subject_id: str,
) -> tuple[str, bool] | None:
    """
    @contract Собирает комплект и возвращает (текст для чата, успех) либо None без docgen.
    @pre org — публичные реквизиты организации; answers — allowlist-ответы анкеты.
    @post Успех: текст «Готово: N документов, ссылка: … (действует 15 мин)».
          BuildFailed: текст «Не могу собрать: не хватает …» (missing через запятую), ok=False.
          Любое другое исключение логируется (без текста исключения) и не роняет диалог.
    @param docgen DocGenService либо None.
    @param engine Движок диалога (тексты из JSON сценария).
    @param org Публичные реквизиты организации.
    @param answers Ответы анкеты.
    @param subject_kind session | client.
    @param subject_id Идентификатор сессии/профиля.
    @return tuple[str, bool] | None
    @belief [INVARIANT] в логи не попадают токен выдачи, реквизиты и тексты документов.
    """
    if docgen is None:
        return None
    try:
        result = docgen.build(
            org=org or {},
            answers=answers or {},
            subject_kind=subject_kind,
            subject_id=subject_id,
        )
    except BuildFailed as exc:
        missing = ", ".join(exc.missing) or "данных"
        _LOG.warning(
            block("channels.build_flow", "build_outcome_text", "FAIL", f"missing_items={len(exc.missing)}")
        )
        template = _engine_text(engine, "build_failed", _FALLBACK_FAILED)
        return template.format_map(_SafeVars(missing=missing)), False
    except Exception as exc:  # noqa: BLE001 — сборка не должна ронять диалог
        _LOG.error(block("channels.build_flow", "build_outcome_text", "ERROR", f"{type(exc).__name__}"))
        template = _engine_text(engine, "build_failed", _FALLBACK_FAILED)
        return template.format_map(_SafeVars(missing="внутренняя ошибка сборки")), False
    _LOG.info(
        block(
            "channels.build_flow",
            "build_outcome_text",
            "END",
            f"docs={result.documents} warnings={len(result.warnings)}",
        )
    )
    template = _engine_text(engine, "build_done", _FALLBACK_DONE)
    return template.format_map(_SafeVars(n=str(result.documents), url=result.url)), True
