# MODULE: tests.test_b4_pii
# PURPOSE: Пункт 3 (pii_guard: телефон/e-mail/СНИЛС/паспорт/ФИО в свободном поле и в ручном названии)
#          и пункт 4 (строгий ИНН в диалоге при эталонном validate_inn).
# CONTRACT: ввод с ПДн отклоняется без сохранения (answers_json/org_profiles не меняются),
#           «0000000000»/«1111111111» диалог не принимает, но validate_inn остаётся эталоном ФНС.
# DEPENDENCIES: app.core.pii_guard, app.core.enrich.inn, tests.conftest.{harness,wizard}
# GRACE-MARKUP: v21.0
"""ПДн-гейт и строгий ИНН: проверка через диалог (вебхук) и на уровне модулей."""

from __future__ import annotations

import json

import pytest

from app.core.enrich.inn import (
    REASON_REPEATED,
    has_repeated_digits,
    inn_reject_reason,
    validate_inn,
    validate_inn_strict,
)
from app.core.pii_guard import (
    MAX_FREE_TEXT,
    RULE_EMAIL,
    RULE_FIO,
    RULE_PASSPORT,
    RULE_PHONE,
    RULE_SNILS,
    has_pii,
    labels,
    safe_text,
    scan,
)

# Образцы ПДн: (ввод, ожидаемый код правила, ожидаемая подпись в ответе).
PII_SAMPLES = [
    ("+7 999 123-45-67", RULE_PHONE, "телефон"),
    ("8 (999) 123-45-67", RULE_PHONE, "телефон"),
    ("ivanov@example.com", RULE_EMAIL, "e-mail"),
    ("123-456-789 00", RULE_SNILS, "СНИЛС"),
    ("4510 123456", RULE_PASSPORT, "паспортные данные"),
    ("Иванов Иван Иванович", RULE_FIO, "ФИО"),
    ("Иванов Иван", RULE_FIO, "ФИО"),
]


def _reach_license_number(h, wizard, chat: int) -> None:
    """@contract Доводит анкету до свободного поля «Номер лицензии» (max_len=50)."""
    wizard.enter_questions(h, chat)
    wizard.send(h, chat, "commercial")
    wizard.send(h, chat, "1_5")
    wizard.send(h, chat, "accounting")
    wizard.send(h, chat, "win10")
    wizard.send(h, chat, "vipnet")   # скрывает вопрос про замену СЗИ
    wizard.send(h, chat, "fstek")    # открывает вопрос про номер лицензии
    assert "Номер лицензии" in h.sends[-1]["text"]


def _answers(h) -> dict[str, str]:
    """@contract Текущие ответы анкеты из тестовой БД."""
    return json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])


# --- 3. pii_guard в свободном поле анкеты ------------------------------------
@pytest.mark.parametrize(("sample", "rule", "label"), PII_SAMPLES)
def test_free_text_pii_is_rejected(harness, wizard, sample: str, rule: str, label: str) -> None:
    """
    @contract Свободный ответ с ПДн отклоняется: просьба убрать, ответ не сохранён.
    @belief [INVARIANT: no_pii] значение с ПДн не попадает в answers_json и в логи.
    """
    chat = 8000
    with harness() as h:
        _reach_license_number(h, wizard, chat)
        before = _answers(h)

        response = wizard.send(h, chat, sample)

        assert response.json() == {"ok": True, "state": "questions"}
        reply = h.sends[-1]["text"]
        assert "персональные данные" in reply
        assert label in reply, f"в ответе нет категории {label}: {reply}"
        assert sample not in reply, "значение ПДн не должно возвращаться в ответе"
        assert _answers(h) == before, "ответы анкеты не должны меняться"
        assert "fstek_number" not in _answers(h)
        assert sample not in h.log_text, "значение ПДн попало в лог"
        assert rule in h.log_text, "в логе должен быть только код правила"


@pytest.mark.parametrize(
    ("sample", "rule", "label"),
    [
        ("+7 999 123-45-67", RULE_PHONE, "телефон"),
        ("8 (999) 123-45-67", RULE_PHONE, "телефон"),
        ("ivanov@example.com", RULE_EMAIL, "e-mail"),
        ("Иванов Иван Иванович", RULE_FIO, "ФИО"),
        ("Иванов Иван", RULE_FIO, "ФИО"),
    ],
)
def test_manual_org_name_pii_is_rejected(harness, wizard, sample: str, rule: str, label: str) -> None:
    """
    @contract Ручное название с ПДн, содержащими нецифровые символы (телефон с «+», e-mail, ФИО),
              отклоняется: org_profiles не создаётся.
    @belief [INVARIANT: no_pii_org] ввод с ПДн не сохраняется даже как название организации.
    """
    chat = 8100
    with harness() as h:
        wizard.send(h, chat, "/start")
        wizard.send(h, chat, "принимаю")
        response = wizard.send(h, chat, sample)

        assert response.json() == {"ok": True, "state": "inn"}
        reply = h.sends[-1]["text"]
        assert "персональные данные" in reply
        assert label in reply
        assert sample not in reply
        assert h.counts_all()["org_profiles"] == 0
        assert sample not in h.log_text


@pytest.mark.parametrize(
    ("sample", "label"),
    [("123-456-789 00", "СНИЛС"), ("4510 123456", "паспортные данные")],
)
def test_digit_pii_in_manual_org_is_rejected_as_pii(harness, wizard, sample: str, label: str) -> None:
    """
    @contract Цифровые ПДн в ручном названии организации получают просьбу убрать ПДн
              (как телефон и e-mail), а не ошибку формата ИНН.
    @belief [REGRESSION: D2] Раньше срабатывала ветка ИНН («Проверка ИНН не прошла…»), потому что
           normalize_inn + isdigit выполнялись до PII-скана.
    """
    chat = 8101
    with harness() as h:
        wizard.send(h, chat, "/start")
        wizard.send(h, chat, "принимаю")
        response = wizard.send(h, chat, sample)

        assert response.json() == {"ok": True, "state": "inn"}
        reply = h.sends[-1]["text"]
        assert "персональные данные" in reply, f"ожидалась просьба убрать {label}, получено: {reply}"
        assert label in reply
        assert "Проверка ИНН не прошла" not in reply, "отпечаток старого поведения: ветка ИНН не должна срабатывать"
        assert sample not in reply
        assert h.counts_all()["org_profiles"] == 0
        assert sample not in h.log_text


def test_legal_forms_accepted_as_org(harness, wizard) -> None:
    """@contract Легальные формы организаций сохраняются без ПДн-отказа (три разных чата)."""
    names = ("ООО Ромашка", "ПАО Газпром", "АНО «Институт развития»")
    with harness() as h:
        for index, name in enumerate(names):
            chat = 8200 + index
            wizard.send(h, chat, "/start")
            wizard.send(h, chat, "принимаю")
            response = wizard.send(h, chat, name)
            assert response.json() == {"ok": True, "state": "inn"}
            assert "персональные данные" not in h.sends[-1]["text"], f"ложный отказ для {name!r}"
        assert h.counts_all()["org_profiles"] == len(names)


def test_pii_scan_returns_codes_not_fragments() -> None:
    """@contract scan() возвращает только коды правил, без фрагментов ввода (безопасно для логов)."""
    text = "звоните +7 999 123-45-67 или пишите ivanov@example.com"
    rules = scan(text)
    assert rules == (RULE_PHONE, RULE_EMAIL)
    assert all(fragment not in str(rules) for fragment in ("999", "@", "ivanov"))
    assert has_pii(text) is True
    assert has_pii("просто текст про Windows 10 и 6 АРМ") is False


def test_safe_text_truncates_but_keeps_pii_flags() -> None:
    """@contract safe_text нормализует и обрезает, но ПДн не «чистит» молча — возвращает правила."""
    long_text = "  я" * 300
    value, rules = safe_text(long_text, max_len=MAX_FREE_TEXT)
    assert len(value) <= MAX_FREE_TEXT
    assert "  " not in value

    value, rules = safe_text(" тел  +7 999 123-45-67 ", max_len=MAX_FREE_TEXT)
    assert rules == (RULE_PHONE,)
    assert "+7 999 123-45-67" in value, "safe_text не должен вырезать ПДн: решение за вызывающим слоем"
    with pytest.raises(ValueError):
        safe_text("x", max_len=0)


def test_labels_map_rule_codes() -> None:
    """@contract labels() даёт русские подписи; неизвестный код остаётся как есть."""
    assert labels((RULE_PHONE, RULE_EMAIL)) == "телефон, e-mail"
    assert labels((RULE_SNILS,)) == "СНИЛС"
    assert labels(("unknown_rule",)) == "unknown_rule"
    assert labels((RULE_FIO,), {"fio": "Ф.И.О."}) == "Ф.И.О."


def test_snils_and_passport_patterns_are_distinct() -> None:
    """@contract СНИЛС и паспорт распознаются раздельно (не путаются между собой)."""
    assert scan("123-456-789 00") == (RULE_SNILS,)
    assert scan("4510 123456") == (RULE_PASSPORT,)
    assert scan("4510-123456") == (RULE_PASSPORT,)
    assert scan("4510 № 123456") == (RULE_PASSPORT,)
    assert scan("12345678901") == (RULE_SNILS,)


# --- 4. строгий ИНН в диалоге ------------------------------------------------
@pytest.mark.parametrize("inn_value", ["0000000000", "1111111111", "000000000000"])
def test_dialog_rejects_placeholder_inn(harness, wizard, inn_value: str) -> None:
    """
    @contract Диалог не принимает «нулевой»/повторяющийся ИНН: остаётся на шаге ИНН, без организации.
    @belief [INVARIANT: no_placeholder_inn] заглушка не доходит до api-fns и документов.
    """
    chat = 8300
    with harness() as h:
        wizard.send(h, chat, "/start")
        wizard.send(h, chat, "принимаю")
        response = wizard.send(h, chat, inn_value)

        assert response.json() == {"ok": True, "state": "inn"}
        reply = h.sends[-1]["text"]
        assert "Проверка ИНН не прошла" in reply
        assert inn_value not in reply, "ИНН не должен повторяться в ответе"
        assert h.counts_all()["org_profiles"] == 0
        assert h.counts_all()["inn_cache"] == 0


def test_zero_inn_reason_is_about_repeated_digits(harness, wizard) -> None:
    """@contract Для «0000000000» причина именно про одинаковые цифры (контрольная сумма сходится)."""
    chat = 8301
    with harness() as h:
        wizard.send(h, chat, "/start")
        wizard.send(h, chat, "принимаю")
        wizard.send(h, chat, "0000000000")
        assert REASON_REPEATED in h.sends[-1]["text"]


def test_reference_validator_still_accepts_all_zero() -> None:
    """
    @contract Контракт разделения функций: validate_inn — эталон ФНС (all-zero проходит),
              validate_inn_strict — гейт диалога (all-zero отклоняется).
    @belief [INVARIANT: split_contract] это не дефект, а осознанное разделение ответственности.
    """
    assert validate_inn("0000000000") is True
    assert validate_inn("000000000000") is True
    assert validate_inn_strict("0000000000") is False
    assert validate_inn_strict("000000000000") is False
    assert validate_inn("7736050003") is True
    assert validate_inn_strict("7736050003") is True
    assert has_repeated_digits("0000000000") is True
    assert has_repeated_digits("1111111111") is True
    assert has_repeated_digits("7736050003") is False
    assert has_repeated_digits("abc") is False
    assert has_repeated_digits("") is False


def test_repeated_reason_does_not_echo_digits() -> None:
    """@contract Причина про повторяющиеся цифры не содержит самого значения."""
    reason = inn_reject_reason("0000000000")
    assert reason == REASON_REPEATED
    assert "0000" not in reason
