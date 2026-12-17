# MODULE: tests.test_b1_storage
# PURPOSE: Схема и семантика SQLite B1: WAL, UNIQUE/PK-ограничения, at-most-once, «B1 не пишет ответов».
# CONTRACT: повтор update_id физически невозможен (PK), одна сессия на чат (UNIQUE),
#           согласие идемпотентно (PK session+version), answers_json в B1 остаётся '{}'.
# DEPENDENCIES: pytest, sqlite3, tests.conftest.harness
# GRACE-MARKUP: v21.0
"""Проверки уровня хранилища: то, что нельзя доказать через HTTP-ответы."""

from __future__ import annotations

import hashlib
import re
import sqlite3

import pytest


def _connect(path):
    """@contract Соединение к тестовой БД с включёнными внешними ключами (как в schema.sql)."""
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def test_journal_mode_is_wal(harness) -> None:
    """@contract БД работает в WAL: PRAGMA journal_mode = 'wal', файл -wal создаётся."""
    with harness() as h:
        h.client.post("/webhook/max", json={"update_type": "message_created", "message": {"recipient": {"chat_id": 1}, "body": {"mid": "w-1", "text": "/start"}}})
        conn = _connect(h.db_path)
        try:
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        finally:
            conn.close()
        assert any(path.name.endswith("-wal") for path in h.db_files())


def test_sessions_unique_channel_chat_hash(harness) -> None:
    """@contract UNIQUE(channel, chat_id_hash) физически запрещает вторую сессию на тот же чат."""
    with harness() as h:
        h.client.post("/webhook/max", json={"update_type": "message_created", "message": {"recipient": {"chat_id": 55}, "body": {"mid": "u-1", "text": "/start"}}})
        chat_hash = h.rows("SELECT chat_id_hash FROM sessions")[0][0]
        conn = _connect(h.db_path)
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO sessions (id, channel, chat_id_hash, state, answers_json, created_at, updated_at)"
                    " VALUES ('ses_dup', 'max', ?, 'start', '{}', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
                    (chat_hash,),
                )
        finally:
            conn.close()


def test_events_primary_key_blocks_second_registration(harness) -> None:
    """@contract PK events.update_id: повторная вставка того же id упирается в IntegrityError."""
    with harness() as h:
        h.client.post("/webhook/max", json={"update_type": "message_created", "message": {"recipient": {"chat_id": 56}, "body": {"mid": "e-1", "text": "/start"}}})
        update_id = h.rows("SELECT update_id FROM events")[0][0]
        assert update_id == "max:mid:e-1"
        conn = _connect(h.db_path)
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO events (update_id, received_at) VALUES (?, ?)", (update_id, "2026-01-01T00:00:00+00:00"))
        finally:
            conn.close()


def test_consents_unique_per_session_and_version(harness) -> None:
    """@contract PK(session_id, version) не даёт зафиксировать одно согласие дважды."""
    with harness() as h:
        h.client.post("/webhook/max", json={"update_type": "message_created", "message": {"recipient": {"chat_id": 57}, "body": {"mid": "k-1", "text": "/start"}}})
        h.client.post("/webhook/max", json={"update_type": "message_created", "message": {"recipient": {"chat_id": 57}, "body": {"mid": "k-2", "text": "принимаю"}}})
        session_id, version = h.rows("SELECT session_id, version FROM consents")[0]
        conn = _connect(h.db_path)
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO consents (session_id, version, accepted_at, ip_hash, ua_hash) VALUES (?, ?, ?, '', '')",
                    (session_id, version, "2026-01-01T00:00:00+00:00"),
                )
        finally:
            conn.close()


def test_consents_cascade_on_session_delete(harness) -> None:
    """@contract ON DELETE CASCADE: удаление сессии уносит её согласия (нет «висячих» фактов)."""
    with harness() as h:
        h.client.post("/webhook/max", json={"update_type": "message_created", "message": {"recipient": {"chat_id": 58}, "body": {"mid": "casc-1", "text": "/start"}}})
        h.client.post("/webhook/max", json={"update_type": "message_created", "message": {"recipient": {"chat_id": 58}, "body": {"mid": "casc-2", "text": "принимаю"}}})
        assert h.counts()["consents"] == 1
        conn = _connect(h.db_path)
        try:
            conn.execute("DELETE FROM sessions")
            conn.commit()
            assert conn.execute("SELECT COUNT(*) FROM consents").fetchone()[0] == 0
        finally:
            conn.close()


def test_b1_never_fills_answers_json(harness, mk_update) -> None:
    """@contract За весь прогон B1 answers_json остаётся '{}': вопросов ещё нет, ответы не выдумываются."""
    with harness() as h:
        for index, text in enumerate(("/start", "принимаю", "7707083893", "/reset"), start=1):
            h.client.post("/webhook/max", json=mk_update(2010, text, mid=f"ans-{index}"))
        answers = h.rows("SELECT answers_json FROM sessions")
        assert [row[0] for row in answers] == ["{}"]


def test_start_twice_keeps_one_session_and_one_consent(harness, mk_update) -> None:
    """@contract Повторный /start: одна сессия, согласие не теряется, событие добавляется."""
    with harness() as h:
        h.client.post("/webhook/max", json=mk_update(2011, "/start", mid="tw-1"))
        h.client.post("/webhook/max", json=mk_update(2011, "принимаю", mid="tw-2"))
        assert h.client.post("/webhook/max", json=mk_update(2011, "/start", mid="tw-3")).json() == {
            "ok": True,
            "state": "consent",
        }
        assert h.counts() == {"sessions": 1, "events": 3, "consents": 1}
        # Согласие версии остаётся действительным: следующий текст сразу уходит на шаг 'inn'.
        assert h.client.post("/webhook/max", json=mk_update(2011, "да", mid="tw-4")).json() == {
            "ok": True,
            "state": "inn",
        }


def test_event_is_registered_before_step_execution(harness, mk_update, monkeypatch) -> None:
    """
    @contract Падение шага FSM не отменяет регистрацию события: апдейт не будет обработан дважды.
    @belief [INVARIANT: at_most_once] MAX повторит доставку, но дедуп уже сработает.
    """
    with harness() as h:
        def boom(*args, **kwargs):
            raise RuntimeError("engine exploded")

        monkeypatch.setattr(h.app.state.engine, "handle_text", boom)
        response = h.client.post("/webhook/max", json=mk_update(2012, "/start", mid="boom-1"))
        assert response.status_code == 200
        assert response.json() == {"ok": False, "reason": "internal"}
        assert h.counts() == {"sessions": 1, "events": 1, "consents": 0}
        assert h.sends == []


def test_unexpected_router_error_is_never_5xx(harness, mk_update, monkeypatch) -> None:
    """@contract Любое необработанное исключение маршрутизатора -> 200 {ok:false, reason:internal}."""
    with harness() as h:
        async def boom(payload):
            raise RuntimeError("router exploded")

        monkeypatch.setattr(h.app.state.router, "handle_update", boom)
        response = h.client.post("/webhook/max", json=mk_update(2013, "/start", mid="boom-2"))
        assert response.status_code == 200
        assert response.json() == {"ok": False, "reason": "internal"}
        assert h.counts() == {"sessions": 0, "events": 0, "consents": 0}


def test_numeric_update_id_is_stored_verbatim(harness, mk_update) -> None:
    """
    @contract ТЕКУЩЕЕ поведение: числовой update_id (как его может отдавать MAX) пишется в events как есть.
    @belief [RISK] 10-значный update_id сам по себе даёт совпадение privacy-скана `\\d{10,12}`;
           решение (хешировать update_id или ослабить критерий) — задача B3.
    """
    with harness() as h:
        payload = mk_update(2014, "/start", mid="num-1")
        payload["update_id"] = 1234567890
        assert h.client.post("/webhook/max", json=payload).status_code == 200
        assert h.rows("SELECT update_id FROM events") == [("max:1234567890",)]


def test_chat_id_hash_is_not_recoverable_without_salt(harness) -> None:
    """
    @contract chat_id_hash нельзя сопоставить с открытым id перебором, даже если HASH_SALT пуст.
    @belief [REGRESSION: D2] Раньше при пустой соли сервис писал sha256(":max:1234"), и перебор
           последовательных chat_id восстанавливал id (enumerated_match=[1234]). Теперь сервис
           всегда хеширует ключом (HASH_SALT либо ключ процесса), поэтому без ключа перебор не работает.
    """
    from app.core.hashing import hash_ref

    with harness(salt="") as h:
        h.client.post(
            "/webhook/max",
            json={"update_type": "message_created",
                  "message": {"recipient": {"chat_id": 1234}, "body": {"mid": "salt-1", "text": "/start"}}},
        )
        stored = h.rows("SELECT chat_id_hash FROM sessions")[0][0]
        assert h.settings.hash_salt == ""
        assert h.settings.hash_key, "в dev должен подставляться ключ процесса"
        matches = [candidate for candidate in range(1, 2000) if hash_ref("max", candidate, "") == stored]
        assert matches == [], f"хеш раскрывается перебором: chat_id={matches}"
        # Ключёвый HMAC-SHA256 (64 hex), а не прежний sha256 без ключа.
        assert re.fullmatch(r"[0-9a-f]{64}", stored)
        assert stored != hashlib.sha256(f":max:1234".encode()).hexdigest()
        assert stored != hashlib.sha256(f"max:1234".encode()).hexdigest()


def test_hash_ref_is_keyed_hmac() -> None:
    """@contract hash_ref(непустой ключ) — детерминированный HMAC-SHA256, отличный от бесключевого."""
    from app.core.hashing import hash_ref

    keyed = hash_ref("max", 42, "secret-key")
    assert re.fullmatch(r"[0-9a-f]{64}", keyed)
    assert keyed == hash_ref("max", 42, "secret-key"), "одинаковый вход -> одинаковый хеш"
    assert keyed != hash_ref("max", 42, ""), "бесключевой хеш не должен совпадать с ключевым"
    assert keyed != hash_ref("max", 42, "other-key"), "другой ключ -> другой хеш"
    assert keyed != hash_ref("tel", 42, "secret-key"), "канал входит в материал"
    assert keyed == hash_ref("max", "42", "secret-key"), "int и str идентификатора эквивалентны"


def test_process_key_is_stable_secret_hex() -> None:
    """@contract Ключ процесса генерируется один раз, непустой, 64 hex-символа."""
    from app.core.hashing import process_key

    first = process_key()
    assert first == process_key(), "ключ процесса должен быть стабилен в рамках процесса"
    assert re.fullmatch(r"[0-9a-f]{64}", first)
