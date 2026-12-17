# MODULE: channels.build_flow
# PURPOSE: Общий для MAX и Telegram шаг сборки комплекта после подтверждения анкеты (B6) + артефакт ZIP.
# CONTRACT: build_outcome() никогда не поднимает исключений: BuildFailed -> текст «Не могу собрать…»,
#           прочие ошибки -> лог + текст ошибки сборки; при отсутствии docgen возвращает None.
#           BuildOutcome несёт ZIP-байты, имя файла и подпись для доставки файлом прямо в чат.
# DEPENDENCIES: app.core.docgen.zip_builder, app.core.log
# GRACE-MARKUP: v21.0
"""Склейка docgen с канальными роутерами: один код для MAX и TG + доставка ZIP вложением."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from app.core.docgen.render import BuildFailed
# Хелпер имени файла ZIP вынесен в docgen (без циклического импорта); имя реэкспортируется
# из build_flow для обратной совместимости импортов.
from app.core.docgen.zip_builder import build_artifact_filename
from app.core.log import block, get_logger

_LOG = get_logger("channels.build_flow")

_FALLBACK_DONE = "Готово: {n} документов, ссылка: {url} (действует 15 мин)"
_FALLBACK_FAILED = "Не могу собрать: не хватает {missing}."


class _SafeVars(dict):
    """@contract Словарь подстановок: отсутствующий плейсхолдер превращается в пустую строку."""

    def __missing__(self, key: str) -> str:  # noqa: D105 — тривиальная реализация
        return ""


@dataclass(frozen=True, slots=True)
class BuildOutcome:
    """
    @class BuildOutcome
    @contract Итог шага сборки: текст для чата, флаг успеха, ZIP-байты и метаданные для вложения.
    @dependencies нет
    @grace-markup v21.0
    """

    text: str
    ok: bool
    filename: str = ""
    content: bytes = b""
    codes: tuple[str, ...] = ()
    os_text: str = ""
    url: str = ""
    documents: int = 0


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


def build_caption(outcome: BuildOutcome) -> str:
    """
    @contract Подпись к ZIP-файлу в чате: число документов, состав, ОС и (если абсолютная) ссылка.
    @pre outcome.ok=True и заполнены codes/os_text/url.
    @post Возвращает строку ≤1000 символов (лимит подписи TG — 1024).
    @param outcome Итог сборки.
    @return str
    @belief [INVARIANT] в подпись не попадают реквизиты организации и ПДн — только коды и ОС.
    """
    parts = [f"Комплект документов ГАРАНТ: {outcome.documents or len(outcome.codes)} шт."]
    if outcome.codes:
        parts.append("Состав: " + ", ".join(outcome.codes) + ".")
    parts.append("ОС: " + (outcome.os_text or "не указана") + ".")
    if outcome.url.startswith(("http://", "https://")):
        parts.append(f"Ссылка: {outcome.url} (15 мин, одноразово).")
    return " ".join(parts)[:1000]


def build_outcome(
    docgen: Any,
    engine: Any,
    org: Mapping[str, Any] | None,
    answers: Mapping[str, str] | None,
    *,
    subject_kind: str,
    subject_id: str,
) -> BuildOutcome | None:
    """
    @contract Собирает комплект и возвращает BuildOutcome с ZIP-байтами (или None без docgen).
    @pre org — публичные реквизиты организации; answers — allowlist-ответы анкеты.
    @post Успех: text «Готово: N документов, ссылка: …», ok=True, content=ZIP, filename, codes, os_text.
          BuildFailed: text «Не могу собрать: не хватает …», ok=False, content=b"".
          Любое другое исключение логируется (без текста исключения) и не роняет диалог.
    @param docgen DocGenService либо None.
    @param engine Движок диалога (тексты из JSON сценария).
    @param org Публичные реквизиты организации.
    @param answers Ответы анкеты.
    @param subject_kind session | client.
    @param subject_id Идентификатор сессии/профиля.
    @return BuildOutcome | None
    @belief [INVARIANT] в логи не попадают токен выдачи, реквизиты и тексты документов.
    @belief [INVARIANT] ZIP-байты для вложения берутся из BuildResult, одноразовая ссылка /d/ не гасится.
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
            block("channels.build_flow", "build_outcome", "FAIL", f"missing_items={len(exc.missing)}")
        )
        template = _engine_text(engine, "build_failed", _FALLBACK_FAILED)
        return BuildOutcome(text=template.format_map(_SafeVars(missing=missing)), ok=False)
    except Exception as exc:  # noqa: BLE001 — сборка не должна ронять диалог
        _LOG.error(block("channels.build_flow", "build_outcome", "ERROR", f"{type(exc).__name__}"))
        template = _engine_text(engine, "build_failed", _FALLBACK_FAILED)
        return BuildOutcome(text=template.format_map(_SafeVars(missing="внутренняя ошибка сборки")), ok=False)
    _LOG.info(
        block(
            "channels.build_flow",
            "build_outcome",
            "END",
            f"docs={result.documents} warnings={len(result.warnings)} bytes={len(result.zip_content)}",
        )
    )
    template = _engine_text(engine, "build_done", _FALLBACK_DONE)
    text = template.format_map(_SafeVars(n=str(result.documents), url=result.url))
    return BuildOutcome(
        text=text,
        ok=True,
        filename=build_artifact_filename(org),
        content=result.zip_content,
        codes=tuple(result.codes),
        os_text=str(getattr(result, "os_text", "") or ""),
        url=result.url,
        documents=result.documents,
    )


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
    @contract Совместимая обёртка: (текст, успех) из build_outcome либо None без docgen.
    @pre см. build_outcome.
    @post Возвращает (outcome.text, outcome.ok) либо None.
    @param docgen DocGenService либо None.
    @param engine Движок диалога.
    @param org Публичные реквизиты организации.
    @param answers Ответы анкеты.
    @param subject_kind session | client.
    @param subject_id Идентификатор сессии/профиля.
    @return tuple[str, bool] | None
    """
    outcome = build_outcome(
        docgen,
        engine,
        org,
        answers,
        subject_kind=subject_kind,
        subject_id=subject_id,
    )
    return (outcome.text, outcome.ok) if outcome is not None else None
