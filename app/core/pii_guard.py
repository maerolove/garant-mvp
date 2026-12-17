# MODULE: core.pii_guard
# PURPOSE: Защита свободного ввода от ПДн: телефон, e-mail, СНИЛС, паспорт, ФИО-эвристика.
# CONTRACT: scan() возвращает только коды правил (никогда — сам фрагмент и сам текст),
#           поэтому результат безопасно логировать; safe_text() обрезает и нормализует ввод,
#           но не «чистит» его молча: при найденных ПДн значение НЕ сохраняется вызывающим слоем.
# DEPENDENCIES: stdlib re
# GRACE-MARKUP: v21.0
"""Сканер ПДн для свободного текста. ПДн не нужны сервису — ввод отклоняется, а не маскируется."""

from __future__ import annotations

import re
from typing import Final

RULE_PHONE: Final[str] = "phone"
RULE_EMAIL: Final[str] = "email"
RULE_SNILS: Final[str] = "snils"
RULE_PASSPORT: Final[str] = "passport"
RULE_FIO: Final[str] = "fio"

MAX_FREE_TEXT: Final[int] = 200

# Телефон: +7/8/7 + 10 цифр с произвольными разделителями (скобки, пробелы, дефисы).
_PHONE = re.compile(r"(?<!\d)(?:\+7|8|7)[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# СНИЛС: 123-456-789 00 либо 11 цифр подряд.
_SNILS = re.compile(r"(?<!\d)\d{3}-\d{3}-\d{3}[\s-]?\d{2}(?!\d)|(?<!\d)\d{11}(?!\d)")
# Паспорт: «4510 123456», «4510-123456», «4510 № 123456». Разделитель обязателен:
# иначе любой 10-значный ИНН («7736050003») ложно считался бы паспортом.
_PASSPORT = re.compile(r"(?<!\d)\d{4}[\s\-№]+\d{6}(?!\d)")
# ФИО-эвристика: 2–3 слова с заглавной буквы подряд (кириллица или латиница).
_FIO = re.compile(r"(?:[А-ЯЁ][а-яё]{1,}|[A-Z][a-z]{1,})(?:\s+(?:[А-ЯЁ][а-яё]{1,}|[A-Z][a-z]{1,})){1,2}")

# Легальные формы: «ООО Ромашка» — организация, а не ФИО.
_LEGAL_FORMS: Final[frozenset[str]] = frozenset(
    {
        "ооо", "ао", "пао", "зао", "оао", "нао", "ип", "гк", "фгуп", "гуп", "муп", "ано", "чоу", "чу",
        "гбоу", "гбпоу", "гапоу", "маоу", "мбдоу", "фгбоу", "фгаоу", "фгбну", "фиц",
        "гбу", "мбу", "гау", "фку", "фгбу", "ноу", "оу", "оллс", "ltd", "llc", "inc",
    }
)
_WHITESPACE = re.compile(r"\s+")


def _fio_hits(text: str) -> bool:
    """
    @contract Ищет ФИО-подобную последовательность, игнорируя легальные формы организаций.
    @pre text — произвольная строка.
    @post Возвращает True, если найдена пара/тройка слов с заглавной буквы не из легальной формы.
    @param text Проверяемый текст.
    @return bool
    @belief [INVARIANT] «ООО Ромашка» и «ПАО Газпром» не считаются ФИО.
    """
    for match in _FIO.finditer(text):
        words = match.group(0).split()
        if words and words[0].lower().strip(".") in _LEGAL_FORMS:
            continue
        return True
    return False


def scan(text: str) -> tuple[str, ...]:
    """
    @contract Сканирует свободный текст на ПДн и возвращает коды найденных правил.
    @pre text может быть любым пользовательским вводом (включая пустой).
    @post Возвращаются только коды правил в стабильном порядке, без фрагментов текста.
    @param text Проверяемый текст.
    @return tuple[str, ...] — подмножество {phone,email,snils,passport,fio}.
    @belief [INVARIANT] результат безопасен для логов: ни одного символа ввода в нём нет.
    """
    value = str(text or "")
    hits: list[str] = []
    if _PHONE.search(value):
        hits.append(RULE_PHONE)
    if _EMAIL.search(value):
        hits.append(RULE_EMAIL)
    if _SNILS.search(value):
        hits.append(RULE_SNILS)
    if _PASSPORT.search(value):
        hits.append(RULE_PASSPORT)
    if _fio_hits(value):
        hits.append(RULE_FIO)
    return tuple(hits)


def has_pii(text: str) -> bool:
    """
    @contract Быстрая проверка «есть ли ПДн во вводе».
    @pre text — произвольная строка.
    @post Не меняет текст и не пишет в лог содержимое.
    @param text Проверяемый текст.
    @return bool
    @belief [INVARIANT] has_pii(t) == bool(scan(t)).
    """
    return bool(scan(text))


def normalize_text(text: str) -> str:
    """
    @contract Нормализует свободный текст: схлопывает пробелы и обрезает края, БЕЗ усечения длины.
    @pre text — произвольная строка (включая пустую).
    @post Длина не ограничивается: решение «слишком длинно» принимает вызывающий слой.
    @param text Пользовательский ввод.
    @return str
    @belief [INVARIANT] длина нормализованного текста известна вызывающему слою для честного отказа.
    """
    return _WHITESPACE.sub(" ", str(text or "")).strip()


def safe_text(text: str, *, max_len: int = MAX_FREE_TEXT) -> tuple[str, tuple[str, ...]]:
    """
    @contract Нормализует свободный текст (пробелы, обрезка) и сообщает найденные ПДн-правила.
    @pre text — произвольный ввод; max_len > 0.
    @post Возвращает (значение, правила); значение обрезано до max_len и без лишних пробелов,
          но НЕ очищено от ПДн — решение о сохранении принимает вызывающий слой.
    @param text Пользовательский ввод.
    @param max_len Лимит длины свободного ответа.
    @return tuple[str, tuple[str, ...]]
    @throws ValueError если max_len <= 0.
    @belief [INVARIANT] при непустых правилах значение не должно попасть в БД.
    @belief [INVARIANT] диалог использует normalize_text + явный отказ, safe_text оставлен
            для мест, где обрезка допустима (например, служебные превью).
    """
    if max_len <= 0:
        raise ValueError("max_len must be positive")
    value = normalize_text(text)[:max_len].strip()
    return value, scan(value)


def labels(rules: tuple[str, ...], mapping: dict[str, str] | None = None) -> str:
    """
    @contract Человекочитаемые названия найденных категорий ПДн.
    @pre rules — коды правил из scan().
    @post Возвращает строку через запятую; неизвестные коды передаются как есть.
    @param rules Коды правил.
    @param mapping Опциональные подписи из сценария (ru-локализация).
    @return str
    @belief [INVARIANT] подписи не содержат значений из пользовательского ввода.
    """
    default = {
        RULE_PHONE: "телефон",
        RULE_EMAIL: "e-mail",
        RULE_SNILS: "СНИЛС",
        RULE_PASSPORT: "паспортные данные",
        RULE_FIO: "ФИО",
    }
    source = mapping or default
    return ", ".join(source.get(rule, rule) for rule in rules)
