# MODULE: tests.test_b1_webhook
# PURPOSE: Поведение вебхука MAX в B1: FSM-гейт согласия, идемпотентность, секрет, /reset, изоляция чатов.
# CONTRACT: /webhook/max* всегда 200 (кроме неверного секрета — 403); повтор апдейта не создаёт записей
#           и не отправляет ответов; согласие фиксируется только в состоянии 'consent'.
# DEPENDENCIES: pytest, tests.conftest.{harness,mk_update}
# GRACE-MARKUP: v21.0
"""Пункты 2–7, 10 обязательного набора: идемпотентность, секрет, гейт согласия, сброс, изоляция, кривой JSON."""

from __future__ import annotations

import json

import pytest


def _state_of(h) -> str:
    """@contract Текущее состояние единственной сессии (тесты B1 работают с одной/двумя сессиями)."""
    rows = h.rows("SELECT state FROM sessions")
    assert len(rows) == 1
    return str(rows[0][0])


# --- 2. /start и повтор того же mid ------------------------------------------
def test_start_creates_session_in_consent_state(harness, mk_update) -> None:
    """@contract /start -> 200 {ok, state:consent}; одна сессия, одно событие, ноль согласий."""
    with harness() as h:
        response = h.client.post("/webhook/max", json=mk_update(1001, "/start", mid="m1"))
        assert response.status_code == 200
        assert response.json() == {"ok": True, "state": "consent"}
        assert h.counts() == {"sessions": 1, "events": 1, "consents": 0}
        assert _state_of(h) == "consent"
        # Два текста: приветствие и текст согласия.
        assert len(h.sends) == 2
        assert all(item["dry_run"] is True for item in h.sends)
        assert "ГАРАНТ" in h.sends[0]["text"]
        assert h.sends[0]["text"] != h.sends[1]["text"]


def test_duplicate_mid_returns_duplicate_without_new_rows(harness, mk_update) -> None:
    """@contract Повтор того же mid -> 200 duplicate; sessions/events/отправки не растут."""
    with harness() as h:
        update = mk_update(1002, "/start", mid="dup-1")
        first = h.client.post("/webhook/max", json=update)
        assert first.json() == {"ok": True, "state": "consent"}
        before = h.counts()
        sends_before = len(h.sends)

        second = h.client.post("/webhook/max", json=update)
        assert second.status_code == 200
        assert second.json() == {"ok": True, "duplicate": True}
        assert h.counts() == before
        assert len(h.sends) == sends_before


def test_duplicate_by_explicit_update_id(harness, mk_update) -> None:
    """@contract Если у апдейта есть update_id, дедуп идёт по нему (даже при разных mid)."""
    with harness() as h:
        payload = mk_update(1003, "/start", mid="uid-a")
        payload["update_id"] = "server-side-1"
        assert h.client.post("/webhook/max", json=payload).json() == {"ok": True, "state": "consent"}
        payload2 = mk_update(1003, "/start", mid="uid-b")
        payload2["update_id"] = "server-side-1"
        assert h.client.post("/webhook/max", json=payload2).json() == {"ok": True, "duplicate": True}
        assert h.counts() == {"sessions": 1, "events": 1, "consents": 0}
        assert len(h.sends) == 2


def test_duplicate_by_body_sha256_when_mid_absent(harness) -> None:
    """@contract Без update_id/mid дедуп идёт по sha256 канонизированного тела."""
    with harness() as h:
        payload = {
            "update_type": "message_created",
            "message": {"sender": {"user_id": 1010}, "recipient": {"chat_id": 1010}, "body": {"text": "/start"}},
        }
        for _ in range(3):
            assert h.client.post("/webhook/max", json=payload).status_code == 200
        assert h.counts() == {"sessions": 1, "events": 1, "consents": 0}
        assert len(h.sends) == 2


# --- 3. идемпотентность под нагрузкой ----------------------------------------
def test_ten_identical_updates_one_event_one_reply(harness, mk_update) -> None:
    """
    @contract 10 подряд одинаковых апдейтов -> 1 событие, 1 ответ, 1 сессия.
    @belief [INVARIANT: idempotency] побочные эффекты возможны только после вставки update_id.
    """
    with harness() as h:
        update = mk_update(2002, "привет", mid="ten-1")
        results = [h.client.post("/webhook/max", json=update).json() for _ in range(10)]

        assert h.counts() == {"sessions": 1, "events": 1, "consents": 0}
        assert _state_of(h) == "consent"
        assert len(h.sends) == 1, "ровно один ответ на текст без согласия (consent_repeat)"
        assert sum(1 for item in results if item.get("duplicate") is True) == 9
        assert sum(1 for item in results if item.get("state") == "consent") == 1


# --- 4. секрет вебхука --------------------------------------------------------
def test_wrong_secret_is_403_and_records_nothing(harness, mk_update) -> None:
    """@contract Неверный секрет -> 403, ни одной записи в БД и ни одной отправки."""
    with harness(secret="s3cret") as h:
        response = h.client.post("/webhook/max/wrong", json=mk_update(4004, "/start", mid="sec-1"))
        assert response.status_code == 403
        assert response.json()["ok"] is False
        assert h.counts() == {"sessions": 0, "events": 0, "consents": 0}
        assert h.sends == []
        # Путь без секретного сегмента при заданном секрете тоже закрыт.
        assert h.client.post("/webhook/max", json=mk_update(4004, "/start", mid="sec-1b")).status_code == 403
        assert h.counts() == {"sessions": 0, "events": 0, "consents": 0}


def test_correct_secret_is_200(harness, mk_update) -> None:
    """@contract Верный секрет -> 200, апдейт обработан."""
    with harness(secret="s3cret") as h:
        response = h.client.post("/webhook/max/s3cret", json=mk_update(4005, "/start", mid="sec-2"))
        assert response.status_code == 200
        assert response.json() == {"ok": True, "state": "consent"}
        assert h.counts()["sessions"] == 1


def test_secret_route_open_when_secret_unset(harness, mk_update) -> None:
    """
    @contract ТЕКУЩЕЕ поведение: при пустом MAX_WEBHOOK_SECRET любой /webhook/max/{secret} обрабатывается.
    @belief [RISK] расходится с комментарием `.env.example` («без секрета /webhook/max вернёт 403»)
           — вопрос к B3: закрывать маршрут или нет (дефект D4 отчёта).
    """
    with harness(secret="") as h:
        assert h.client.post("/webhook/max/anything", json=mk_update(4006, "/start", mid="sec-3")).status_code == 200
        assert h.counts()["sessions"] == 1


# --- 5. согласие --------------------------------------------------------------
def test_consent_gate_text_without_consent(harness, mk_update) -> None:
    """@contract Текст без согласия -> state=consent, consents=0, один ответ (повтор согласия)."""
    with harness() as h:
        response = h.client.post("/webhook/max", json=mk_update(5005, "здравствуйте", mid="c-1"))
        assert response.json() == {"ok": True, "state": "consent"}
        assert h.counts() == {"sessions": 1, "events": 1, "consents": 0}
        assert _state_of(h) == "consent"
        assert len(h.sends) == 1
        assert "принимаю" in h.sends[0]["text"]


def test_consent_accept_moves_to_inn_and_records_once(harness, mk_update) -> None:
    """@contract «принимаю» -> state=inn, ровно одна запись в consents; повтор не дублирует."""
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(5006, "/start", mid="c-2"))
        assert h.counts()["consents"] == 0

        accepted = h.client.post("/webhook/max", json=mk_update(5006, "принимаю", mid="c-3"))
        assert accepted.json() == {"ok": True, "state": "inn"}
        assert h.counts() == {"sessions": 1, "events": 2, "consents": 1}
        assert _state_of(h) == "inn"

        h.client.post("/webhook/max", json=mk_update(5006, "принимаю", mid="c-4"))
        assert h.counts()["consents"] == 1, "повторное принятие не создаёт дубликат"


def test_accept_token_ignored_before_consent_state(harness, mk_update) -> None:
    """
    @contract Токен принятия в состоянии 'start' не фиксирует согласие.
    @belief [INVARIANT: consent_gate] согласие фиксируется только при state=='consent'.
    """
    with harness() as h:
        response = h.client.post("/webhook/max", json=mk_update(5007, "принимаю", mid="c-5"))
        assert response.json() == {"ok": True, "state": "consent"}
        assert h.counts()["consents"] == 0
        assert _state_of(h) == "consent"


def test_consent_accept_is_case_and_space_insensitive(harness, mk_update) -> None:
    """@contract «  ПРИНИМАЮ » приводится к нижнему регистру и обрезается -> согласие принято."""
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(5008, "/start", mid="c-6"))
        response = h.client.post("/webhook/max", json=mk_update(5008, "  ПРИНИМАЮ ", mid="c-7"))
        assert response.json() == {"ok": True, "state": "inn"}
        assert h.counts()["consents"] == 1


def test_unknown_text_after_consent_keeps_state(harness, mk_update) -> None:
    """@contract После согласия (state=inn) произвольный текст не сбрасывает состояние в B1."""
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(5009, "/start", mid="c-8"))
        h.client.post("/webhook/max", json=mk_update(5009, "принимаю", mid="c-9"))
        response = h.client.post("/webhook/max", json=mk_update(5009, "7707083893", mid="c-10"))
        assert response.json() == {"ok": True, "state": "inn"}
        assert h.counts()["consents"] == 1


# --- 6. /reset ----------------------------------------------------------------
def test_reset_clears_state_and_answers_but_keeps_consent(harness, mk_update) -> None:
    """@contract /reset -> state=start, answers_json='{}', запись в consents сохраняется."""
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(6006, "/start", mid="r-1"))
        h.client.post("/webhook/max", json=mk_update(6006, "принимаю", mid="r-2"))
        assert h.counts()["consents"] == 1
        # B1 не заполняет answers_json — готовим состояние через БД, как это сделает B2.
        h.execute("UPDATE sessions SET answers_json = ?", ('{"inn": "7707083893"}',))

        response = h.client.post("/webhook/max", json=mk_update(6006, "/reset", mid="r-3"))
        assert response.status_code == 200
        assert response.json() == {"ok": True, "state": "start"}
        state, answers = h.rows("SELECT state, answers_json FROM sessions")[0]
        assert state == "start"
        assert answers == "{}"
        assert h.counts()["consents"] == 1, "согласие — юридический факт, /reset его не удаляет"


def test_reset_on_fresh_chat_creates_single_session(harness, mk_update) -> None:
    """@contract /reset в новом чате не падает и создаёт одну сессию в состоянии start."""
    with harness() as h:
        response = h.client.post("/webhook/max", json=mk_update(6007, "/reset", mid="r-4"))
        assert response.json() == {"ok": True, "state": "start"}
        assert h.counts() == {"sessions": 1, "events": 1, "consents": 0}
        assert _state_of(h) == "start"


def test_text_after_reset_jumps_back_to_inn(harness, mk_update) -> None:
    """
    @contract ТЕКУЩЕЕ поведение: после /reset (согласие сохранено) любой текст сразу даёт state=inn.
    @belief [RISK] противоречит docstring `Repository.reset_session`
           («после reset любой текст снова упирается в гейт согласия») — дефект D3 отчёта.
    """
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(6008, "/start", mid="r-5"))
        h.client.post("/webhook/max", json=mk_update(6008, "принимаю", mid="r-6"))
        h.client.post("/webhook/max", json=mk_update(6008, "/reset", mid="r-7"))
        response = h.client.post("/webhook/max", json=mk_update(6008, "привет", mid="r-8"))
        assert response.json() == {"ok": True, "state": "inn"}
        assert h.counts()["consents"] == 1


# --- 7. изоляция чатов --------------------------------------------------------
def test_two_chats_isolated(harness, mk_update) -> None:
    """@contract Два chat_id -> две сессии с разными хешами; состояния и согласия не пересекаются."""
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(7007, "/start", mid="i-1"))
        h.client.post("/webhook/max", json=mk_update(8008, "здравствуйте", mid="i-2"))
        states = sorted(str(row[0]) for row in h.rows("SELECT state FROM sessions"))
        assert states == ["consent", "consent"]
        assert len({row[0] for row in h.rows("SELECT chat_id_hash FROM sessions")}) == 2

        h.client.post("/webhook/max", json=mk_update(7007, "принимаю", mid="i-3"))
        states = sorted(str(row[0]) for row in h.rows("SELECT state FROM sessions"))
        assert states == ["consent", "inn"]
        assert h.counts()["consents"] == 1

        rows = h.rows("SELECT s.state, COUNT(c.session_id) FROM sessions s "
                      "LEFT JOIN consents c ON c.session_id = s.id GROUP BY s.id")
        assert sorted((str(a), int(b)) for a, b in rows) == [("consent", 0), ("inn", 1)]


# --- 10. некорректные тела ----------------------------------------------------
@pytest.mark.parametrize("body", [b"not-json{", b"", b"<xml/>", b"\xff\xfe"])
def test_invalid_json_returns_200_and_no_event(harness, body: bytes) -> None:
    """@contract Не-JSON тело -> 200 {ok:false, reason:invalid_json}; событие не регистрируется."""
    with harness() as h:
        response = h.client.post("/webhook/max", content=body, headers={"Content-Type": "application/json"})
        assert response.status_code == 200
        assert response.json() == {"ok": False, "reason": "invalid_json"}
        assert h.counts() == {"sessions": 0, "events": 0, "consents": 0}


@pytest.mark.parametrize("payload", [[], [1, 2, 3], "string", 42, True, 3.14])
def test_non_object_payload_is_invalid_payload(harness, payload) -> None:
    """@contract JSON не-объект -> 200 {ok:false, reason:invalid_payload}; записей нет.

    Примечание: `json=None` в httpx означает «без тела» -> срабатывает ветка invalid_json.
    """
    with harness() as h:
        response = h.client.post("/webhook/max", json=payload)
        assert response.status_code == 200
        assert response.json() == {"ok": False, "reason": "invalid_payload"}
        assert h.counts() == {"sessions": 0, "events": 0, "consents": 0}


# --- прочие контракты приёма --------------------------------------------------
def test_non_text_update_is_ignored_but_registered(harness, mk_update) -> None:
    """@contract Апдейт без текста -> {ok, ignored}; событие регистрируется, сессия не создаётся."""
    with harness() as h:
        payload = mk_update(9009, "", mid="nt-1")
        payload["message"]["body"] = {"mid": "nt-1"}
        response = h.client.post("/webhook/max", json=payload)
        assert response.json() == {"ok": True, "ignored": True}
        assert h.counts() == {"sessions": 0, "events": 1, "consents": 0}
        assert h.sends == []


def test_whitespace_only_text_is_ignored(harness, mk_update) -> None:
    """@contract Текст из пробелов считается неинформативным (ignored)."""
    with harness() as h:
        response = h.client.post("/webhook/max", json=mk_update(9010, "   \n\t ", mid="nt-2"))
        assert response.json() == {"ok": True, "ignored": True}
        assert h.counts()["sessions"] == 0


def test_bot_started_is_treated_as_start(harness, mk_update) -> None:
    """@contract update_type=bot_started без body трактуется как /start."""
    with harness() as h:
        payload = mk_update(9011, "", update_type="bot_started", with_body=False)
        response = h.client.post("/webhook/max", json=payload)
        assert response.json() == {"ok": True, "state": "consent"}
        assert h.counts()["sessions"] == 1
        assert len(h.sends) == 2


def test_message_without_recipient_uses_sender_id(harness, mk_update) -> None:
    """@contract Личный диалог без recipient.chat_id -> chat_ref берётся из sender.user_id."""
    with harness() as h:
        payload = mk_update(9012, "/start", mid="nr-1", recipient=False)
        assert h.client.post("/webhook/max", json=payload).json() == {"ok": True, "state": "consent"}
        assert h.counts()["sessions"] == 1
        assert h.sends[0]["chat_id"] == 9012


def test_message_without_any_chat_reference_is_ignored(harness, mk_update) -> None:
    """@contract Нет ни recipient.chat_id, ни sender.user_id -> ignored, сессия не создаётся."""
    with harness() as h:
        payload = mk_update(0, "/start", mid="nr-2", recipient=False, sender=False)
        assert h.client.post("/webhook/max", json=payload).json() == {"ok": True, "ignored": True}
        assert h.counts()["sessions"] == 0


def test_long_unicode_text_does_not_break_webhook(harness, mk_update) -> None:
    """@contract 10 000 символов (кириллица + эмодзи) обрабатываются за один шаг без 5xx."""
    with harness() as h:
        text = ("тест ы " * 1500)[:10_000] + "🙂"
        response = h.client.post("/webhook/max", json=mk_update(9013, text, mid="long-1"))
        assert response.status_code == 200
        assert response.json() == {"ok": True, "state": "consent"}
        assert h.counts()["sessions"] == 1


def test_malformed_message_object_does_not_crash(harness) -> None:
    """@contract message/body/sender/recipient неверного типа -> ignored, без 5xx."""
    with harness() as h:
        for payload in (
            {"update_type": "message_created", "message": "not-a-dict"},
            {"update_type": "message_created", "message": {"sender": "x", "recipient": [], "body": 5}},
            {"update_type": "message_created", "message": {"recipient": {"chat_id": 1}, "body": []}},
        ):
            response = h.client.post("/webhook/max", json=payload)
            assert response.status_code == 200
            assert response.json() == {"ok": True, "ignored": True}
        assert h.counts()["sessions"] == 0


def test_webhook_response_is_json_serializable_state_only(harness, mk_update) -> None:
    """@contract Ответ вебхука не содержит тел сообщений и chat_id (только ok/state/duplicate/ignored)."""
    with harness() as h:
        response = h.client.post("/webhook/max", json=mk_update(9014, "/start", mid="resp-1"))
        body = response.json()
        assert set(body) <= {"ok", "state", "duplicate", "ignored", "deferred", "reason"}
        assert "9014" not in response.text
        assert json.dumps(body)  # сериализуемо


def test_parallel_identical_updates_register_once(harness, mk_update) -> None:
    """
    @contract 10 одновременных одинаковых апдейтов -> 1 событие, 1 сессия, 1 ответ.
    @belief [INVARIANT: idempotency] PK events.update_id работает и при гонке потоков.
    """
    from concurrent.futures import ThreadPoolExecutor

    with harness() as h:
        update = mk_update(2100, "привет", mid="par-1")

        def post(_: int) -> dict:
            response = h.client.post("/webhook/max", json=update)
            assert response.status_code == 200
            return response.json()

        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(post, range(10)))

        assert h.counts() == {"sessions": 1, "events": 1, "consents": 0}
        assert sum(1 for item in results if item.get("duplicate") is True) == 9
        assert len(h.sends) == 1
