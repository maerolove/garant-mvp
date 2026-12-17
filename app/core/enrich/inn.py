# MODULE: core.enrich.inn
# PURPOSE: Нормализация и проверка ИНН (10 цифр — ЮЛ, 12 — ИП) с контрольными суммами ФНС.
# CONTRACT: validate_inn() — чистый контроль ФНС (эталон для сверки с независимой реализацией);
#           validate_inn_strict() добавляет отказ для ИНН из одинаковых цифр (нулевой ИНН и т.п.),
#           и именно он используется диалогом, чтобы заглушечный ввод не уходил в api-fns/документы.
#           Причины отказа возвращаются без эха введённых цифр (ИНН не утечёт в ответы/логи).
# DEPENDENCIES: stdlib re
# GRACE-MARKUP: v21.0
"""Проверка ИНН по весам ФНС + строгий режим для диалога (без «0000000000»)."""

from __future__ import annotations

import re

# Разделители, которые пользователь может ввести: пробелы, дефисы, подчёркивания, тире.
_SEPARATORS = re.compile(r"[\s\-–—_]+")
_LEGAL_WEIGHTS = (2, 4, 10, 3, 5, 9, 4, 6, 8)
_IP_WEIGHTS_11 = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
_IP_WEIGHTS_12 = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)

REASON_NOT_DIGITS = "допустимы только цифры"
REASON_LENGTH = "ИНН состоит из 10 цифр (организация) или 12 цифр (ИП)"
REASON_CHECKSUM = "контрольная сумма не сходится, проверьте цифры"
REASON_REPEATED = "все цифры одинаковые — такого ИНН не существует"


def normalize_inn(raw: str | int) -> str:
    """
    @contract Убирает разделители (пробелы, дефисы, подчёркивания) из введённого ИНН.
    @pre raw приводим к строке; пустой ввод допустим.
    @post Результат содержит только символы исходной строки без разделителей.
    @param raw Пользовательский ввод.
    @return str (может быть пустой строкой)
    @belief [INVARIANT] нормализация не логируется и не меняет порядок цифр.
    """
    return _SEPARATORS.sub("", str(raw or "")).strip()


def _control(digits: list[int], weights: tuple[int, ...]) -> int:
    """@contract Контрольная цифра ФНС: (sum(w*d) % 11) % 10; @pre len(digits) >= len(weights)."""
    return sum(weight * digit for weight, digit in zip(weights, digits)) % 11 % 10


def validate_inn(raw: str | int) -> bool:
    """
    @contract Проверяет ИНН по длине и контрольным суммам ФНС (без дополнительных эвристик).
    @pre raw — произвольный пользовательский ввод.
    @post Исключения не поднимаются; разделители игнорируются.
    @param raw Нормализуемый ИНН (10 или 12 цифр).
    @return True только для ИНН с верными контрольными цифрами.
    @belief [INVARIANT: checksum] 7736050003 (Газпром) -> True; 123 -> False.
    @belief [INVARIANT] функция остаётся эталоном сверки с независимой реализацией весов ФНС,
            поэтому «странные» ИНН (0000000000) отсекает validate_inn_strict, а не она.
    """
    value = normalize_inn(raw)
    if not value.isdigit():
        return False
    if len(value) == 10:
        digits = [int(char) for char in value]
        return _control(digits, _LEGAL_WEIGHTS) == digits[9]
    if len(value) == 12:
        digits = [int(char) for char in value]
        if _control(digits, _IP_WEIGHTS_11) != digits[10]:
            return False
        return _control(digits, _IP_WEIGHTS_12) == digits[11]
    return False


def has_repeated_digits(raw: str | int) -> bool:
    """
    @contract Определяет ИНН из одинаковых цифр («0000000000», «1111111111»).
    @pre raw — произвольный ввод.
    @post Для нецифрового/пустого ввода возвращает False (этим занимается validate_inn).
    @param raw Пользовательский ввод.
    @return bool
    @belief [INVARIANT] ФНС такие ИНН не выдаёт, хотя арифметика контрольной суммы сходится.
    """
    value = normalize_inn(raw)
    return bool(value) and value.isdigit() and len(set(value)) == 1


def validate_inn_strict(raw: str | int) -> bool:
    """
    @contract Строгая проверка ИНН для диалога: контроль ФНС + запрет одинаковых цифр.
    @pre raw — произвольный пользовательский ввод.
    @post Возвращает False для «0000000000»/«1111111111» и прочих повторов.
    @param raw Пользовательский ввод.
    @return bool
    @belief [INVARIANT: no_placeholder_inn] заглушечный/нулевой ИНН не доходит до api-fns и документов.
    """
    return validate_inn(raw) and not has_repeated_digits(raw)


def inn_kind(raw: str | int) -> str:
    """
    @contract Определяет тип субъекта по ИНН.
    @pre raw может быть любым вводом.
    @post Возвращает "legal" (10 цифр), "ip" (12 цифр) или "unknown".
    @param raw Пользовательский ввод.
    @return "legal" | "ip" | "unknown"
    @belief [INVARIANT] тип определяется по количеству цифр, а не по валидности контрольной суммы.
    """
    value = normalize_inn(raw)
    if len(value) == 10 and value.isdigit():
        return "legal"
    if len(value) == 12 and value.isdigit():
        return "ip"
    return "unknown"


def inn_reject_reason(raw: str | int) -> str:
    """
    @contract Объясняет, почему ИНН не принят (без эха введённых цифр).
    @pre raw — пользовательский ввод.
    @post Для строго валидного ИНН возвращает пустую строку; для повторов — причину про цифры.
    @param raw Пользовательский ввод.
    @return str — короткая причина для сообщения пользователю.
    @belief [INVARIANT] текст причины не содержит введённых цифр (нет утечки ИНН в ответы/логи).
    """
    value = normalize_inn(raw)
    if not value:
        return REASON_LENGTH
    if not value.isdigit():
        return REASON_NOT_DIGITS
    if len(value) not in (10, 12):
        return REASON_LENGTH
    if has_repeated_digits(value):
        return REASON_REPEATED
    return "" if validate_inn(value) else REASON_CHECKSUM
