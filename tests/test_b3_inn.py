# MODULE: tests.test_b3_inn
# PURPOSE: Пункт 1 (контрольные суммы ИНН, нормализация, отсутствие эха) и пункт 7 (точные команды).
# CONTRACT: validate_inn согласован с весами ФНС; ответы на невалидный ИНН не содержат введённых цифр;
#           `/starter`, `/startx`, `текст /start` не являются командой `/start`.
# DEPENDENCIES: app.core.enrich.inn, tests.conftest.{harness,mk_update}
# GRACE-MARKUP: v21.0
"""Проверка ИНН и распознавания команд. Без сети: обогащение в тестах отключено (нет ключа)."""

from __future__ import annotations

import re

import pytest

from app.core.enrich.inn import (
    REASON_CHECKSUM,
    REASON_LENGTH,
    REASON_NOT_DIGITS,
    inn_kind,
    inn_reject_reason,
    normalize_inn,
    validate_inn,
)

# Эталонные ИНН (публичные реквизиты известных организаций/примеров ФНС).
VALID_LEGAL = ("7736050003", "7707083893")
VALID_IP = ("500100732259",)
INVALID_CHECKSUM = ("7736050004", "7707083894", "500100732258")

DIGIT_RUNS = re.compile(r"\d{4,}")


def _reference_control(digits: list[int], weights: tuple[int, ...]) -> int:
    """@contract Независимая реализация контрольной цифры ФНС (для кросс-проверки валидатора)."""
    total = 0
    for weight, digit in zip(weights, digits):
        total += weight * digit
    return total % 11 % 10


def _reference_valid(inn: str) -> bool:
    """@contract Независимая проверка ИНН 10/12 по весам ФНС."""
    if not inn.isdigit():
        return False
    if len(inn) == 10:
        digits = [int(char) for char in inn]
        return _reference_control(digits, (2, 4, 10, 3, 5, 9, 4, 6, 8)) == digits[9]
    if len(inn) == 12:
        digits = [int(char) for char in inn]
        if _reference_control(digits, (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)) != digits[10]:
            return False
        return _reference_control(digits, (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)) == digits[11]
    return False


# --- 1. контрольные суммы и нормализация --------------------------------------
@pytest.mark.parametrize("inn", VALID_LEGAL + VALID_IP)
def test_valid_inn_accepted(inn: str) -> None:
    """@contract Эталонные 10- и 12-значные ИНН проходят проверку."""
    assert validate_inn(inn) is True
    assert inn_reject_reason(inn) == ""


@pytest.mark.parametrize("inn", INVALID_CHECKSUM)
def test_invalid_checksum_rejected(inn: str) -> None:
    """@contract ИНН с неверной контрольной цифрой отклоняется с причиной про сумму."""
    assert validate_inn(inn) is False
    assert inn_reject_reason(inn) == REASON_CHECKSUM


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" 7736 050 003 ", "7736050003"),
        ("7736-050-003", "7736050003"),
        ("7736–050—003", "7736050003"),  # en dash / em dash
        ("7736_050_003", "7736050003"),
        ("\t7736\n050\t003", "7736050003"),
        ("", ""),
        (7736050003, "7736050003"),
    ],
)
def test_normalize_strips_separators(raw, expected: str) -> None:
    """@contract Разделители (пробелы/дефисы/тире/подчёркивания) не мешают распознать ИНН."""
    assert normalize_inn(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["7736 050-003", " 7736–050—003 ", "77 360 500 03", "500-100-732-259"],
)
def test_validate_ignores_separators(raw: str) -> None:
    """@contract Валидация работает на нормализованном значении (с разделителями — True)."""
    assert validate_inn(raw) is True
    assert inn_reject_reason(raw) == ""


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("", REASON_LENGTH),
        ("123", REASON_LENGTH),
        ("773605000", REASON_LENGTH),
        ("77360500031", REASON_LENGTH),
        ("77360500037736050003", REASON_LENGTH),
        ("abcdefghij", REASON_NOT_DIGITS),
        ("7736O50003", REASON_NOT_DIGITS),  # латинская O вместо нуля
    ],
)
def test_reject_reasons(raw: str, reason: str) -> None:
    """@contract Причина отказа точная: длина / нецифры / контрольная сумма."""
    assert validate_inn(raw) is False
    assert inn_reject_reason(raw) == reason


def test_all_zero_inn_passes_checksum_current_behaviour() -> None:
    """
    @contract ТЕКУЩЕЕ поведение: «0000000000» проходит валидацию — контрольная сумма нулевая.
    @belief [GAP] ФНС такие ИНН не выдаёт; в B4 рекомендуется явный отказ на нулевой ИНН
           (иначе пустой/заглушечный ввод уходит в api-fns и в документы).
    """
    assert validate_inn("0000000000") is True
    assert validate_inn("000000000000") is True


def test_reason_does_not_echo_input() -> None:
    """@contract Причина отказа не содержит введённых цифр (ИНН не утекает в ответ)."""
    for raw in ("7736050004", "7736 050 004", "123", "7707083894"):
        reason = inn_reject_reason(raw)
        assert reason
        assert raw not in reason
        assert not DIGIT_RUNS.findall(reason), f"в причине отказа остались цифры: {reason!r}"


@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        ("7736050003", "legal"),
        ("7736 050 003", "legal"),
        ("500100732259", "ip"),
        ("7736050004", "legal"),  # тип по длине, а не по валидности
        ("123", "unknown"),
        ("", "unknown"),
        ("abcdefghij", "unknown"),
    ],
)
def test_inn_kind(raw: str, kind: str) -> None:
    """@contract Тип субъекта определяется длиной цифр (10 — ЮЛ, 12 — ИП)."""
    assert inn_kind(raw) == kind


def test_validator_matches_reference_implementation() -> None:
    """@contract Валидатор совпадает с независимой реализацией весов ФНС на переборе значений."""
    samples = [
        "7736050003", "7707083893", "500100732259", "500100732258",
        "0000000000", "1111111111", "1234567890", "123456789012",
        "7736050004", "7830000000", "7736000000", "7736050000",
    ]
    samples += [f"{1000000000 + index}" for index in range(0, 200, 7)]
    samples += [f"{100000000000 + index}" for index in range(0, 200, 11)]
    mismatched = [value for value in samples if validate_inn(value) != _reference_valid(value)]
    assert mismatched == [], f"расхождение с эталонным алгоритмом: {mismatched}"
    assert sum(1 for value in samples if validate_inn(value)) >= 2, "выборка должна содержать валидные ИНН"


# --- 7. точные команды --------------------------------------------------------
@pytest.mark.parametrize("text", ["/starter", "/startx", "/startle", "/ starters", "start"])
def test_command_lookalikes_do_not_start_dialog(harness, mk_update, text: str) -> None:
    """
    @contract Похожие на команду строки не срабатывают как `/start`:
              без согласия -> один ответ (повтор согласия), а не приветствие+согласие.
    """
    with harness() as h:
        response = h.client.post("/webhook/max", json=mk_update(3100, text, mid="cmd-1"))
        assert response.status_code == 200
        assert response.json() == {"ok": True, "state": "consent"}
        assert len(h.sends) == 1, f"«{text}» обработано как /start (2 ответа вместо 1)"
        assert "Пока согласие не принято" in h.sends[0]["text"]


def test_text_with_command_inside_is_not_command(harness, mk_update) -> None:
    """@contract «текст /start» — не команда: диалог не сбрасывается."""
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(3101, "/start", mid="cmd-2"))
        h.client.post("/webhook/max", json=mk_update(3101, "принимаю", mid="cmd-3"))
        assert h.counts()["consents"] == 1
        response = h.client.post("/webhook/max", json=mk_update(3101, "текст /start", mid="cmd-4"))
        assert response.json() == {"ok": True, "state": "inn"}
        assert h.counts()["consents"] == 1


def test_command_suffix_bot_is_still_command(harness, mk_update) -> None:
    """@contract `/start@garant_bot` — та же команда `/start` (суффикс @bot отбрасывается)."""
    with harness() as h:
        response = h.client.post("/webhook/max", json=mk_update(3102, "/start@garant_bot", mid="cmd-5"))
        assert response.json() == {"ok": True, "state": "consent"}
        assert len(h.sends) == 2, "ожидались приветствие + текст согласия"


@pytest.mark.parametrize("text", ["/resetx", "/resetter", "/reset!"])
def test_reset_lookalikes(harness, mk_update, text: str) -> None:
    """@contract Похожие на `/reset` строки не сбрасывают сессию."""
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(3103, "/start", mid="cmd-6"))
        h.client.post("/webhook/max", json=mk_update(3103, "принимаю", mid="cmd-7"))
        response = h.client.post("/webhook/max", json=mk_update(3103, text, mid="cmd-8"))
        assert response.json() == {"ok": True, "state": "inn"}
        assert h.counts()["consents"] == 1


def test_reset_with_trailing_words_is_command(harness, mk_update) -> None:
    """
    @contract ТЕКУЩЕЕ поведение: команда — первое слово (`/reset please` = `/reset`).
    @belief [AUDIT] документирует контракт `_command_token`: суффикс из слов допустим,
           а неизвестный токен (`/resetx`) — нет.
    """
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(3105, "/start", mid="cmd-9"))
        h.client.post("/webhook/max", json=mk_update(3105, "принимаю", mid="cmd-10"))
        response = h.client.post("/webhook/max", json=mk_update(3105, "/reset please", mid="cmd-11"))
        assert response.json() == {"ok": True, "state": "start"}
        assert h.counts()["consents"] == 1


def test_invalid_inn_reply_has_no_echo(harness, mk_update) -> None:
    """@contract Сообщение о невалидном ИНН не содержит введённых цифр (ни в ответе, ни в логах)."""
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(3104, "/start", mid="echo-1"))
        h.client.post("/webhook/max", json=mk_update(3104, "принимаю", mid="echo-2"))
        reply = h.client.post("/webhook/max", json=mk_update(3104, "7736050004", mid="echo-3"))
        assert reply.json() == {"ok": True, "state": "inn"}
        text = h.sends[-1]["text"]
        assert "контрольная сумма" in text
        assert "7736050004" not in text
        assert "7736050004" not in h.log_text
