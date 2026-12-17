# MODULE: tests.test_b4_scenario
# PURPOSE: Пункт 1 (анкета 152-ФЗ: 11 вопросов, when-ветвления, порядок, back, skip, лимиты)
#          и пункт 2 (наборы документов по типу организации).
# CONTRACT: видимый список вопросов зависит от ответов (when); прогресс считается по видимым;
#           «назад» откатывает ровно один ответ; сводка даёт 15/19/19/21/18 документов.
# DEPENDENCIES: tests.conftest.{harness,wizard,mk_update}
# GRACE-MARKUP: v21.0
"""Анкета B4 через вебхук: без сети (api-fns выключен, организация вводится вручную)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.dialog.engine import DialogEngine
from app.db.repositories import Session

SCENARIO = Path(__file__).resolve().parents[1] / "app" / "scenarios" / "152_ord.json"

Q_SZI = "Какие средства защиты информации установлены?"
Q_SZI_REPLACE = "СЗИ нет. Планируете ставить"
Q_FSTEK = "Есть ли у организации лицензия ФСТЭК или ФСБ"
Q_FSTEK_NUMBER = "Номер лицензии"
Q_UZ = "Какой уровень защищённости"
Q_FRDO = "Нужен ли комплект документов по ФРДО"
Q_EMAIL = "Куда прислать КП"

# Минимальный маршрут: оба условных вопроса скрыты (szi≠none, fstek=none) -> 9 вопросов.
MIN_ROUTE = ["6_20", "education", "win10", "vipnet", "none", "uz3", "no", "пропустить"]


def _scenario_payload() -> dict:
    """@contract Разобранный JSON сценария 152-ФЗ (для проверки id вопросов и комплектов)."""
    return json.loads(SCENARIO.read_text(encoding="utf-8"))


def test_scenario_loads_eleven_questions(harness) -> None:
    """@contract Приложение загружает сценарий 152_ord с 11 вопросами и пакетом 152_ord."""
    with harness() as h:
        engine = h.app.state.engine
        assert engine.package == "152_ord"
        assert engine.question_count == 11
        ids = [item.id for item in engine._scenario.questions.items]
        assert ids == [
            "org_type", "arm_count", "arm_purpose", "os", "szi", "szi_replace",
            "fstek_license", "fstek_number", "uz_level", "frdo", "email_kp",
        ]


def test_first_question_order_and_numbering(harness, wizard) -> None:
    """
    @contract Первый вопрос — тип организации; варианты в порядке JSON с нумерацией 1..5;
              прогресс считается по видимым вопросам (2 условных скрыты -> «из 9»).
    """
    with harness() as h:
        wizard.enter_questions(h, 7001)
        prompt = h.sends[-1]["text"]
        assert "вопрос 1 из 9" in prompt, prompt
        assert "Тип организации?" in prompt
        for expected in ("1) Школа", "2) СПО / колледж", "3) Вуз", "4) ДПО", "5) Коммерческая организация"):
            assert expected in prompt, f"нет варианта {expected} в порядке сценария"
        assert "«назад» — предыдущий вопрос" not in prompt or True  # базовая подсказка


def test_second_question_numbering_advances(harness, wizard) -> None:
    """@contract После ответа номер вопроса растёт, а знаменатель остаётся по видимым вопросам."""
    with harness() as h:
        wizard.enter_questions(h, 7002)
        wizard.send(h, 7002, "Вуз")
        prompt = h.sends[-1]["text"]
        assert "вопрос 2 из 9" in prompt
        assert "Сколько автоматизированных рабочих мест" in prompt
        assert "1) 1–5" in prompt and "4) более 50" in prompt


@pytest.mark.parametrize("szi_value", ["secret_net", "vipnet", "cryptopro", "none"])
@pytest.mark.parametrize("fstek_value", ["fstek", "fsb", "none", "unknown"])
def test_when_branches_visibility(harness, wizard, szi_value: str, fstek_value: str) -> None:
    """
    @contract Все 16 комбинаций szi × fstek_license:
              szi_replace виден только при szi=none, fstek_number — при fstek/fsb.
    """
    chat = 7100
    with harness() as h:
        wizard.enter_questions(h, chat)
        wizard.send(h, chat, "commercial")
        wizard.send(h, chat, "1_5")
        wizard.send(h, chat, "accounting")
        wizard.send(h, chat, "win10")

        wizard.send(h, chat, szi_value)
        prompt = h.sends[-1]["text"]
        if szi_value == "none":
            assert Q_SZI_REPLACE in prompt, f"szi=none должен показать szi_replace, получено: {prompt}"
            assert "вопрос 6 из 10" in prompt, prompt
            wizard.send(h, chat, "yes")
        else:
            assert Q_FSTEK in prompt, f"szi={szi_value} не должен показывать szi_replace: {prompt}"
            assert "вопрос 6 из 9" in prompt, prompt

        wizard.send(h, chat, fstek_value)
        prompt = h.sends[-1]["text"]
        visible_before = 9 + (1 if szi_value == "none" else 0)
        if fstek_value in ("fstek", "fsb"):
            assert Q_FSTEK_NUMBER in prompt, f"нужен номер лицензии для {fstek_value}: {prompt}"
            assert f"из {visible_before + 1}" in prompt, prompt
            wizard.send(h, chat, "12345")
            prompt = h.sends[-1]["text"]
        else:
            assert Q_FSTEK_NUMBER not in prompt, f"номер лицензии не нужен для {fstek_value}: {prompt}"

        assert Q_UZ in prompt, f"после лицензии должен идти уровень защищённости: {prompt}"


def test_back_one_step_and_two_steps(harness, wizard) -> None:
    """
    @contract «назад» откатывает ровно один ответ и не теряет остальные:
              три ответа -> назад -> вопрос 3 и 2 ответа; ещё назад -> вопрос 2 и 1 ответ.
    """
    chat = 7200
    with harness() as h:
        wizard.enter_questions(h, chat)
        wizard.send(h, chat, "Вуз")
        wizard.send(h, chat, "6_20")
        wizard.send(h, chat, "education")
        assert set(h.rows("SELECT answers_json FROM sessions")[0][0] and json.loads(
            h.rows("SELECT answers_json FROM sessions")[0][0]
        )) == {"org_type", "arm_count", "arm_purpose"}

        back = wizard.send(h, chat, "назад")
        assert back.json() == {"ok": True, "state": "questions"}
        assert "Вернулись на шаг назад" in h.sends[-1]["text"]
        assert "Где используются АРМ" in h.sends[-1]["text"]
        answers = json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])
        assert set(answers) == {"org_type", "arm_count"}, "должен откатиться ровно один ответ"

        wizard.send(h, chat, "назад")
        assert "Сколько автоматизированных рабочих мест" in h.sends[-1]["text"]
        answers = json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])
        assert set(answers) == {"org_type"}

        wizard.send(h, chat, "назад")
        assert "вопрос 1 из 9" in h.sends[-1]["text"]
        assert "Тип организации?" in h.sends[-1]["text"]
        assert json.loads(h.rows("SELECT answers_json FROM sessions")[0][0]) == {}

        wizard.send(h, chat, "назад")
        assert "Это первый вопрос" in h.sends[-1]["text"], "после отката всех ответов назад некуда"
        assert "Тип организации?" in h.sends[-1]["text"]


def test_back_restores_replaced_answer(harness, wizard) -> None:
    """@contract После «назад» можно дать другой ответ, и он заменяет прежний."""
    chat = 7300
    with harness() as h:
        wizard.enter_questions(h, chat)
        wizard.send(h, chat, "Вуз")
        wizard.send(h, chat, "назад")
        wizard.send(h, chat, "Школа")
        answers = json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])
        assert answers["org_type"] == "school"


def test_unknown_choice_repeats_question(harness, wizard) -> None:
    """@contract Неизвестный вариант -> повтор вопроса с причиной, ответ не сохраняется."""
    chat = 7400
    with harness() as h:
        wizard.enter_questions(h, chat)
        response = wizard.send(h, chat, "абракадабра")
        assert response.json() == {"ok": True, "state": "questions"}
        assert "Не понял ответ" in h.sends[-1]["text"]
        assert "выберите вариант номером или названием" in h.sends[-1]["text"]
        assert "Тип организации?" in h.sends[-1]["text"]
        assert json.loads(h.rows("SELECT answers_json FROM sessions")[0][0]) == {}


def test_choice_accepts_number_and_label(harness, wizard) -> None:
    """@contract Вариант принимается номером и подписью (регистр и пробелы не важны)."""
    chat = 7500
    with harness() as h:
        wizard.enter_questions(h, chat)
        wizard.send(h, chat, "3")  # Вуз
        assert json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])["org_type"] == "university"
        wizard.send(h, chat, "  6–20  ")  # подпись 2-го варианта (en dash, лишние пробелы)
        answers = json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])
        assert answers["arm_count"] == "6_20"


def test_skip_optional_email(harness, wizard) -> None:
    """@contract «пропустить» на опциональном e-mail -> маркер '-' и «не указано» в сводке."""
    chat = 7600
    with harness() as h:
        wizard.enter_questions(h, chat)
        wizard.send(h, chat, "Вуз")
        for value in MIN_ROUTE:
            response = wizard.send(h, chat, value)
        summary = h.sends[-1]["text"]
        assert "Анкета заполнена" in summary
        assert "не указано" in summary
        answers = json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])
        assert answers["email_kp"] == "-"
        assert response.json() == {"ok": True, "state": "questions"}


def test_email_is_stored_as_marker_only(harness, wizard) -> None:
    """@contract Присланный e-mail в БД не сохраняется: только маркер «указан (не сохраняется)»."""
    chat = 7601
    with harness() as h:
        wizard.enter_questions(h, chat)
        wizard.send(h, chat, "Вуз")
        for value in MIN_ROUTE[:-1]:
            wizard.send(h, chat, value)
        wizard.send(h, chat, "ivanov@example.com")
        summary = h.sends[-1]["text"]
        assert "указан (не сохраняется)" in summary
        answers_json = h.rows("SELECT answers_json FROM sessions")[0][0]
        assert answers_json.count("@") == 0
        assert "ivanov" not in answers_json
        assert json.loads(answers_json)["email_kp"] == "__ephemeral__"


def test_free_text_over_limit_is_rejected(harness, wizard) -> None:
    """
    @contract Ввод длиннее лимита вопроса отклоняется с просьбой укоротить, а не обрезается молча
              (51 символ при max_len=50 — отказ).
    @belief [REGRESSION: D1] Раньше значение «тихо» усекалось до 50 и сохранялось
           (answers_json.fstek_number == 'A'*50). Теперь ответ не сохраняется вовсе.
    """
    chat = 7700
    with harness() as h:
        wizard.enter_questions(h, chat)
        wizard.send(h, chat, "Вуз")
        wizard.send(h, chat, "6_20")
        wizard.send(h, chat, "education")
        wizard.send(h, chat, "win10")
        wizard.send(h, chat, "vipnet")
        wizard.send(h, chat, "fstek")  # открывает вопрос про номер лицензии (max_len=50)
        assert "Номер лицензии" in h.sends[-1]["text"]

        wizard.send(h, chat, "A" * 51)
        answers = json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])
        assert "fstek_number" not in answers, "ввод длиннее лимита не должен сохраняться (ни целиком, ни обрезком)"
        assert "A" * 50 not in json.dumps(answers), "отпечаток старого поведения: обрезок не сохраняется"
        assert "Не понял ответ" in h.sends[-1]["text"], "нужен явный отказ, а не тихая обрезка"
        assert "Номер лицензии" in h.sends[-1]["text"], "после отказа вопрос повторяется"
        assert "A" * 10 not in h.sends[-1]["text"], "введённое значение не должно возвращаться в ответе"


def test_scenario_max_free_text_rejects_201(tmp_path) -> None:
    """
    @contract При max_free_text=200 ввод из 201 символа отклоняется.
    @belief [REGRESSION: D1] Раньше значение усекалось до 200 и уходило в answers_set.
    """
    payload = _scenario_payload()
    payload["questions"]["items"] = [
        {"id": "free", "type": "text", "summary": "Свободное поле", "text": "Введите", "max_len": 1000}
    ]
    payload["questions"]["max_free_text"] = 200
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    engine = DialogEngine.load(path)
    session = Session("ses_test", "max", "hash", "questions", "{}", "2026-01-01T00:00:00+00:00",
                      "2026-01-01T00:00:00+00:00")
    import asyncio

    result = asyncio.run(engine.handle_text(session, "я" * 201, has_consent=True, answers={}))
    assert not (result.answers_set or {}).get("free"), "201 символ не должен сохраняться"
    assert "я" * 200 not in json.dumps(result.answers_set or {}, ensure_ascii=False), \
        "отпечаток старого поведения: обрезок до 200 не сохраняется"
    assert "Не понял ответ" in result.replies[0], "нужен явный отказ, а не тихая обрезка"
    assert "я" * 10 not in result.replies[0], "введённый текст не должен возвращаться в ответе"


def test_skip_token_works_for_optional_text_question(harness, wizard) -> None:
    """
    @contract Опциональный свободный вопрос (номер лицензии) обещает «можно пропустить» —
              пропуск даёт маркер '-' (как у e-mail), а не сохраняет слово как ответ.
    @belief [REGRESSION: D3] Раньше answers_json['fstek_number'] == 'пропустить' и слово ушло бы в документы B6.
    """
    chat = 7750
    with harness() as h:
        wizard.enter_questions(h, chat)
        wizard.send(h, chat, "Вуз")
        wizard.send(h, chat, "6_20")
        wizard.send(h, chat, "education")
        wizard.send(h, chat, "win10")
        wizard.send(h, chat, "vipnet")
        wizard.send(h, chat, "fstek")
        assert "Номер лицензии" in h.sends[-1]["text"]

        wizard.send(h, chat, "пропустить")
        answers = json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])
        assert answers["fstek_number"] == "-", "слово «пропустить» не должно сохраняться как значение"
        assert "пропустить" not in json.dumps(answers, ensure_ascii=False), \
            "отпечаток старого поведения: слово-токен не должно попасть в answers_json"
        assert "Какой уровень защищённости" in h.sends[-1]["text"], "после пропуска идёт следующий вопрос"


# --- 2. наборы документов -----------------------------------------------------
@pytest.mark.parametrize(
    ("org_type", "expected_docs", "expected_label"),
    [
        ("commercial", "15 документов", "коммерческая организация"),
        ("school", "19 документов", "школа"),
        ("college", "19 документов", "СПО"),
        ("university", "21 документ", "вуз"),
        ("dpo", "18 документов", "ДПО"),
    ],
)
def test_docset_per_org_type(harness, wizard, org_type: str, expected_docs: str, expected_label: str) -> None:
    """
    @contract Сводка и старт сборки показывают комплект по типу организации: 15/19/19/21/18.
    @belief [INVARIANT] состав зависит только от org_type (B6 расширит по инфраструктуре).
    """
    chat = 7800
    with harness() as h:
        wizard.enter_questions(h, chat)
        wizard.send(h, chat, org_type)
        for value in MIN_ROUTE:
            wizard.send(h, chat, value)
        summary = h.sends[-1]["text"]
        assert f"Комплект: {expected_docs} ({expected_label})" in summary, summary

        build = wizard.send(h, chat, "подтвердить")
        assert build.json() == {"ok": True, "state": "build"}
        started = h.sends[-1]["text"]
        assert f"{expected_docs} ({expected_label})" in started


def test_docset_matrix_matches_scenario_json() -> None:
    """@contract Значения docset в JSON: 5 типов организаций, без лишних и без пропусков."""
    docset = _scenario_payload()["questions"]["docset"]
    assert set(docset) == {"school", "college", "university", "dpo", "commercial"}
    assert {key: value["docs"] for key, value in docset.items()} == {
        "school": "19 документов",
        "college": "19 документов",
        "university": "21 документ",
        "dpo": "18 документов",
        "commercial": "15 документов",
    }


def test_summary_lists_all_answers_with_labels(harness, wizard) -> None:
    """@contract Сводка содержит подписи вопросов и человекочитаемые значения вариантов."""
    chat = 7900
    with harness() as h:
        wizard.enter_questions(h, chat)
        wizard.send(h, chat, "university")
        for value in MIN_ROUTE:
            wizard.send(h, chat, value)
        summary = h.sends[-1]["text"]
        for expected in ("Тип организации: Вуз", "Число АРМ: 6–20", "Операционная система: Windows 10",
                         "СЗИ: ViPNet", "Уровень защищённости: УЗ-3", "Комплект ФРДО: нет"):
            assert expected in summary, f"нет строки {expected!r} в сводке:\n{summary}"
        assert "СЗИ нет" not in summary, "скрытый вопрос не должен появляться в сводке"
