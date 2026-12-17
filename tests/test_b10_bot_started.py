# MODULE: tests.test_b10_bot_started
# PURPOSE: B10 (реальный bot_started MAX): верхнеуровневые chat_id/user без message -> /start,
#          приветствие + согласие с кнопкой «Принимаю» (c:accept); дедуп по каноническому JSON;
#          fallback на user.user_id и вложенный message (регресс); связка bot_started -> c:accept -> inn.
# CONTRACT: настоящий bot_started MAX (chat_id, user.user_id, timestamp, payload, user_locale, без message)
#           трактуется как /start (2 исходящих: приветствие + согласие с c:accept); повтор того же тела —
#           duplicate без отправок; другой timestamp — новый апдейт; без chat_id/user/message — ignored
#           без сессии и отправок; верхнеуровневый chat_id приоритетнее вложенного message.
# DEPENDENCIES: tests.conftest.harness, app.channels.max_client.MaxClient, app.config.SCENARIO_FILE
# GRACE-MARKUP: v21.0
"""Регресс реального bot_started MAX (без message): /start -> приветствие + согласие -> ИНН. Сеть не используется."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from app.channels.max_client import MaxClient
from app.core.dialog.ui_texts import load_ui, button_label
from app.config import SCENARIO_FILE

UI = load_ui(SCENARIO_FILE)
CHAT = 1234567890
MENU_PAYLOADS = ["m:fill", "m:profile", "m:ai", "m:what", "m:contact"]


# --- помощники ----------------------------------------------------------------
def _rows(h, sql: str, params: tuple = ()) -> list[dict]:
    """@contract Чтение тестовой БД (имена колонок как в SQLite)."""
    conn = sqlite3.connect(str(h.db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _capture_max(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """
    @contract Оборачивает MaxClient.send_message (после спая harness), записывая text и buttons.
    @pre Вызывать внутри `with harness(...) as h:` — оригинал уже является счётчиком harness.
    """
    sent: list[dict[str, Any]] = []
    original = MaxClient.send_message

    async def spy(self: MaxClient, chat_id: Any, text: str, **kwargs: Any) -> Any:
        sent.append({"chat_id": chat_id, "text": text, "buttons": kwargs.get("buttons")})
        return await original(self, chat_id, text, **kwargs)

    monkeypatch.setattr(MaxClient, "send_message", spy)
    return sent


def _max_payloads(entry: dict[str, Any]) -> list[str]:
    """@contract Callback-payload'ы кнопок MAX в порядке рядов."""
    buttons = entry.get("buttons") or []
    return [str(btn["payload"]) for row in buttons for btn in row if btn.get("payload")]


def _bot_started(**overrides: Any) -> dict[str, Any]:
    """
    @contract Реальный апдейт bot_started от MAX: chat_id/user/timestamp на верхнем уровне, БЕЗ message.
    @pre Значения по умолчанию — валидный личный чат CHAT.
    """
    payload: dict[str, Any] = {
        "update_type": "bot_started",
        "timestamp": 1766000000123,
        "chat_id": CHAT,
        "user": {"user_id": CHAT, "first_name": "Тест", "is_bot": False},
        "payload": None,
        "user_locale": "ru",
    }
    payload.update(overrides)
    return payload


def _callback(chat_id: int, data: str, callback_id: str, timestamp: int) -> dict[str, Any]:
    """@contract Апдейт message_callback MAX (нажатие inline-кнопки) для чата chat_id."""
    return {
        "update_type": "message_callback",
        "callback": {"callback_id": callback_id, "payload": data, "timestamp": timestamp},
        "message": {
            "recipient": {"chat_id": chat_id},
            "sender": {"user_id": chat_id},
            "body": {"mid": f"cb-mid-{callback_id}"},
        },
    }


def _post(h, payload: dict[str, Any]) -> dict[str, Any]:
    """@contract POST /webhook/max: всегда 200 и JSON-итог обработки."""
    response = h.client.post("/webhook/max", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


# --- 1. Реальный bot_started -> согласие с кнопкой ----------------------------
def test_real_bot_started_returns_consent_with_two_messages_and_accept_button(harness, monkeypatch) -> None:
    """
    @contract Реальный bot_started (без message, chat_id на верхнем уровне) -> 200 state=consent;
              ровно 2 исходящих: приветствие и текст согласия consent_v2 с кнопкой «Принимаю» (c:accept);
              исходящие адресованы chat_id; сессия создана в consent, согласие ещё не записано.
    @belief [INVARIANT] открытие бота («Начать») показывает согласие на обработку данных до анкеты.
    """
    with harness(dry_run="1") as h:
        sent = _capture_max(monkeypatch)
        engine = h.app.state.engine
        welcome = engine.text("welcome")
        consent = engine.text("consent")

        result = _post(h, _bot_started())

        assert result == {"ok": True, "state": "consent"}
        assert len(sent) == 2, f"ожидались приветствие + согласие, отправлено: {sent}"
        assert [entry["chat_id"] for entry in sent] == [CHAT, CHAT]
        assert sent[0]["text"] == welcome
        assert "не хранит" in sent[0]["text"], "приветствие содержит уведомление о нехранении ПДн"
        assert _max_payloads(sent[0]) == [], "у приветствия кнопок быть не должно"
        assert sent[1]["text"] == consent
        assert "consent_v2" in sent[1]["text"]
        assert _max_payloads(sent[1]) == ["c:accept"]
        buttons = [btn for row in sent[1]["buttons"] for btn in row]
        assert buttons[0]["type"] == "callback"
        assert button_label(UI, "accept") == buttons[0]["text"]
        assert "Принимаю" in buttons[0]["text"]

        sessions = _rows(h, "SELECT state FROM sessions")
        assert sessions == [{"state": "consent"}]
        assert _rows(h, "SELECT COUNT(*) AS n FROM consents")[0]["n"] == 0
        assert h.counts()["events"] == 1


# --- 2. Повтор того же тела -> duplicate --------------------------------------
def test_same_bot_started_body_is_duplicate_without_new_sends(harness, monkeypatch) -> None:
    """
    @contract Повтор идентичного bot_started -> {"ok": True, "duplicate": True}, новых исходящих 0;
              fallback-ключ дедупликации по каноническому JSON стабилен при повторе.
    """
    with harness(dry_run="1") as h:
        sent = _capture_max(monkeypatch)
        payload = _bot_started()

        first = _post(h, payload)
        assert first == {"ok": True, "state": "consent"}
        assert len(sent) == 2

        second = _post(h, payload)

        assert second == {"ok": True, "duplicate": True}
        assert len(sent) == 2, "повтор не должен ничего отправлять"
        assert _rows(h, "SELECT COUNT(*) AS n FROM sessions")[0]["n"] == 1
        assert h.counts()["events"] == 1


# --- 3. Тот же chat_id, другой timestamp -> не duplicate ----------------------
def test_bot_started_same_chat_new_timestamp_is_not_duplicate(harness, monkeypatch) -> None:
    """@contract Тот же chat_id с другим timestamp — отдельный апдейт (не duplicate), state=consent."""
    with harness(dry_run="1") as h:
        sent = _capture_max(monkeypatch)

        first = _post(h, _bot_started(timestamp=1766000000001))
        second = _post(h, _bot_started(timestamp=1766000000002))

        assert first == {"ok": True, "state": "consent"}
        assert second == {"ok": True, "state": "consent"}
        assert len(sent) == 4, "каждый новый bot_started шлёт приветствие + согласие"
        assert [entry["chat_id"] for entry in sent] == [CHAT] * 4
        assert _rows(h, "SELECT COUNT(*) AS n FROM sessions")[0]["n"] == 1, "чат один — сессия одна"
        assert h.counts()["events"] == 2


# --- 4. Без chat_id, но с user.user_id ----------------------------------------
def test_bot_started_without_chat_id_uses_user_id(harness, monkeypatch) -> None:
    """
    @contract bot_started без chat_id, но с user.user_id -> 200 state=consent;
              сообщения отправляются на user.user_id (личный диалог).
    """
    with harness(dry_run="1") as h:
        sent = _capture_max(monkeypatch)
        payload = {
            "update_type": "bot_started",
            "timestamp": 1766000000200,
            "user": {"user_id": 555666777, "first_name": "Тест"},
            "payload": None,
            "user_locale": "ru",
        }

        result = _post(h, payload)

        assert result == {"ok": True, "state": "consent"}
        assert len(sent) == 2
        assert [entry["chat_id"] for entry in sent] == [555666777, 555666777]
        assert _max_payloads(sent[1]) == ["c:accept"]
        assert _rows(h, "SELECT state FROM sessions") == [{"state": "consent"}]


# --- 5. Нет chat_id / user / message -> ignored -------------------------------
@pytest.mark.parametrize(
    "payload",
    [
        {
            "update_type": "bot_started",
            "timestamp": 1766000000301,
            "payload": None,
            "user_locale": "ru",
        },
        {
            "update_type": "bot_started",
            "timestamp": 1766000000302,
            "user": {},
            "payload": None,
            "user_locale": "ru",
        },
    ],
    ids=["no_user_key", "empty_user_object"],
)
def test_bot_started_without_any_chat_reference_is_ignored(harness, monkeypatch, payload: dict) -> None:
    """
    @contract bot_started без chat_id/user.user_id/message -> 200 ignored; сессия не создана, 0 исходящих.
    @belief [INVARIANT] отсутствие идентификатора чата не должно создавать «фантомную» сессию.
    """
    with harness(dry_run="1") as h:
        sent = _capture_max(monkeypatch)

        result = _post(h, payload)

        assert result == {"ok": True, "ignored": True}
        assert sent == [], "исходящих быть не должно"
        assert _rows(h, "SELECT COUNT(*) AS n FROM sessions")[0]["n"] == 0
        assert h.counts()["events"] == 1, "апдейт зарегистрирован, но проигнорирован"
        assert h.counts()["consents"] == 0


# --- 6. Регресс вложенного message и приоритет chat_id ------------------------
def test_bot_started_with_nested_message_still_works(harness, monkeypatch) -> None:
    """@contract Старый формат/моки: bot_started с вложенным message (recipient.chat_id) -> как раньше /start."""
    with harness(dry_run="1") as h:
        sent = _capture_max(monkeypatch)
        payload = {
            "update_type": "bot_started",
            "message": {"recipient": {"chat_id": 9011}, "sender": {"user_id": 9011}},
        }

        result = _post(h, payload)

        assert result == {"ok": True, "state": "consent"}
        assert len(sent) == 2
        assert [entry["chat_id"] for entry in sent] == [9011, 9011]
        assert _max_payloads(sent[1]) == ["c:accept"]


def test_bot_started_top_level_chat_id_has_priority_over_nested_message(harness, monkeypatch) -> None:
    """
    @contract Приоритет chat_ref: payload.chat_id -> payload.user.user_id -> message.recipient.chat_id;
              вложенный message не перебивает верхнеуровневые поля.
    """
    with harness(dry_run="1") as h:
        sent = _capture_max(monkeypatch)

        p1 = {
            "update_type": "bot_started",
            "timestamp": 1766000000401,
            "chat_id": 222333444,
            "user": {"user_id": 222333444},
            "message": {"recipient": {"chat_id": 9011}, "sender": {"user_id": 9011}},
        }
        assert _post(h, p1) == {"ok": True, "state": "consent"}
        assert len(sent) == 2
        assert [entry["chat_id"] for entry in sent] == [222333444, 222333444]

        sent.clear()
        p2 = {
            "update_type": "bot_started",
            "timestamp": 1766000000402,
            "user": {"user_id": 333444555},
            "message": {"recipient": {"chat_id": 9011}, "sender": {"user_id": 9011}},
        }
        assert _post(h, p2) == {"ok": True, "state": "consent"}
        assert len(sent) == 2
        assert [entry["chat_id"] for entry in sent] == [333444555, 333444555], "user.user_id выше вложенного message"
        assert 9011 not in [entry["chat_id"] for entry in sent]


# --- 7. End-to-end: bot_started -> c:accept -> inn ----------------------------
def test_bot_started_then_accept_callback_moves_to_inn(harness, monkeypatch) -> None:
    """
    @contract Связка bot_started -> нажатие «Принимаю» (message_callback c:accept) -> state=inn;
              согласие consent_v2 записано в consents, отправлены шаг ИНН и меню из 5 кнопок.
    @belief [INVARIANT] клиент с открытия бота может согласиться кнопкой (без ручного ввода «принимаю»).
    """
    with harness(dry_run="1") as h:
        sent = _capture_max(monkeypatch)
        assert _post(h, _bot_started()) == {"ok": True, "state": "consent"}
        assert len(sent) == 2
        assert _max_payloads(sent[1]) == ["c:accept"]

        sent.clear()
        result = _post(h, _callback(CHAT, "c:accept", "accept-1", 1766000000501))

        assert result == {"ok": True, "state": "inn"}
        assert sent, "после принятия согласия должен уйти шаг ИНН"
        assert sent[-1]["text"] == h.app.state.engine.text("inn_prompt")
        assert _max_payloads(sent[-1]) == MENU_PAYLOADS
        assert _rows(h, "SELECT state FROM sessions") == [{"state": "inn"}]
        consents = _rows(h, "SELECT version, ip_hash, ua_hash FROM consents")
        assert len(consents) == 1
        assert consents[0]["version"] == "consent_v2"
        assert consents[0]["ip_hash"] == "" and consents[0]["ua_hash"] == ""
