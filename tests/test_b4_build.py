# MODULE: tests.test_b4_build
# PURPOSE: Пункт 6: состояние `build` идемпотентно по повторному «подтвердить»; /reset и /start из `build`.
# CONTRACT: первое «подтвердить» -> build + «собираю»; повтор -> «Комплект уже собирается…» без второй сборки;
#           /reset -> start с пустыми answers; повторный /start не плодит комплекты.
# DEPENDENCIES: tests.conftest.{harness,wizard}
# GRACE-MARKUP: v21.0
"""Шаг сборки B4 (заглушка B6): идемпотентность и выходы из состояния build."""

from __future__ import annotations

import json

# Маршрут без условных вопросов: 8 ответов до сводки (szi=vipnet, fstek=none -> 9 вопросов).
ANSWERS = ["6_20", "education", "win10", "vipnet", "none", "uz3", "no", "пропустить"]


def _answers(h) -> dict[str, str]:
    """@contract Текущие ответы анкеты из тестовой БД."""
    return json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])


def _to_summary(h, wizard, chat: int, org_type: str = "university") -> str:
    """@contract Заполняет анкету до сводки и возвращает её текст."""
    wizard.enter_questions(h, chat)
    wizard.send(h, chat, org_type)
    for value in ANSWERS:
        wizard.send(h, chat, value)
    summary = h.sends[-1]["text"]
    assert "Анкета заполнена" in summary, summary
    return summary


def _to_build(h, wizard, chat: int, org_type: str = "university") -> None:
    """@contract Доводит сессию до состояния `build`."""
    _to_summary(h, wizard, chat, org_type)
    assert wizard.send(h, chat, "подтвердить").json() == {"ok": True, "state": "build"}


def test_first_confirm_starts_build_with_docset(harness, wizard) -> None:
    """
    @contract Первое «подтвердить» -> state=build, ответ «принял анкету» с комплектом документов.
    @belief [INVARIANT] сборка пока заглушка B6: файлы не создаются, но состав комплекта известен.
    """
    chat = 9100
    with harness() as h:
        _to_summary(h, wizard, chat, "university")
        response = wizard.send(h, chat, "подтвердить")

        assert response.json() == {"ok": True, "state": "build"}
        reply = h.sends[-1]["text"]
        assert "Собираю комплект" in reply
        assert "21 документ (вуз)" in reply, reply
        assert "B6" in reply


def test_double_confirm_is_idempotent(harness, wizard) -> None:
    """
    @contract Двойное «подтвердить» -> один комплект; второй ответ «Комплект уже собирается…».
    @belief [INVARIANT: build_idempotent] повторное подтверждение не запускает сборку дважды.
    """
    chat = 9101
    with harness() as h:
        _to_build(h, wizard, chat)
        first_started = h.sends[-1]["text"]
        assert "Собираю комплект" in first_started

        repeat = wizard.send(h, chat, "подтвердить")

        assert repeat.json() == {"ok": True, "state": "build"}
        assert h.sends[-1]["text"].startswith("Комплект уже собирается")
        assert h.counts()["sessions"] == 1
        assert h.rows("SELECT state FROM sessions")[0][0] == "build"


def test_build_does_not_change_answers(harness, wizard) -> None:
    """@contract Шаг сборки не меняет ответы анкеты: answers_json идентичен до и после."""
    chat = 9102
    with harness() as h:
        _to_summary(h, wizard, chat)
        before = _answers(h)
        wizard.send(h, chat, "подтвердить")
        wizard.send(h, chat, "подтвердить")
        assert _answers(h) == before
        assert len(before) == 9, "ожидались ответы на все 9 видимых вопросов"


def test_arbitrary_text_in_build_keeps_state(harness, wizard) -> None:
    """@contract Любой текст в состоянии build (кроме /start и /reset) -> «уже собирается»."""
    chat = 9103
    with harness() as h:
        _to_build(h, wizard, chat)
        for text in ("что-нибудь", "1", "да", "верно"):
            response = wizard.send(h, chat, text)
            assert response.json() == {"ok": True, "state": "build"}
            assert h.sends[-1]["text"].startswith("Комплект уже собирается")


def test_reset_from_build_clears_everything(harness, wizard) -> None:
    """
    @contract /reset из build -> state=start, answers_json='{}', организация удалена, согласие сохранено.
    @belief [INVARIANT: consent_survives_reset] согласие — юридический факт, /reset его не отзывает.
    """
    chat = 9104
    with harness() as h:
        _to_build(h, wizard, chat)
        assert h.counts_all()["org_profiles"] == 1

        response = wizard.send(h, chat, "/reset")

        assert response.json() == {"ok": True, "state": "start"}
        assert _answers(h) == {}
        assert h.counts_all()["org_profiles"] == 0
        assert h.counts()["consents"] == 1
        assert h.rows("SELECT state FROM sessions")[0][0] == "start"


def test_start_from_build_returns_to_consent_without_build_duplication(harness, wizard) -> None:
    """@contract /start из build -> consent с пустыми ответами; второго «собираю комплект» нет."""
    chat = 9105
    with harness() as h:
        _to_build(h, wizard, chat)
        before = len(h.sends)
        started = wizard.send(h, chat, "/start")

        assert started.json() == {"ok": True, "state": "consent"}
        assert _answers(h) == {}
        assert len(h.sends) - before == 2, "на /start ожидались ровно приветствие + текст согласия"
        assert not any("Собираю комплект" in item["text"] for item in h.sends[before:])


def test_second_full_pass_after_reset(harness, wizard) -> None:
    """@contract После /reset анкета проходится заново и снова доходит до build (без остатков)."""
    chat = 9106
    with harness() as h:
        _to_build(h, wizard, chat, "school")
        wizard.send(h, chat, "/reset")
        _to_build(h, wizard, chat, "commercial")

        assert h.counts()["sessions"] == 1
        answers = _answers(h)
        assert answers["org_type"] == "commercial"
        assert "21 документ" not in h.sends[-1]["text"]
        assert "15 документов (коммерческая организация)" in h.sends[-1]["text"]
