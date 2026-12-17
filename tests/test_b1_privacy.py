# MODULE: tests.test_b1_privacy
# PURPOSE: Скан хранилища и логов на ПДн этапа B1: ИНН/телефон, '@', ФИО, открытый chat_id, тела сообщений.
# CONTRACT: после полного прогона (start -> текст с телефоном и ФИО -> согласие -> reset) в
#           `*.db`, `*.db-wal`, `*.db-shm` и логах нет ни одного совпадения чувствительных паттернов.
# DEPENDENCIES: pytest, tests.conftest.harness, sqlite3
# GRACE-MARKUP: v21.0
"""Пункт 8 обязательного набора: сканирование БД (-wal/-shm) и логов на ПДн."""

from __future__ import annotations

import logging
import re
import sqlite3

import pytest

from app.core.log import QueryRedactionFilter, silence_third_party_loggers

# Открытые идентификаторы заведомо попадают в диапазон \d{10,12}, который проверяет тест.
CHAT_ID = 987654321012
USER_ID = 123456789012
PHONE_TEXT = "Иван Иванович Петров, перезвоните на +7 999 123-45-67"
PHONE_FRAGMENT = "999 123-45-67"
NAME_FRAGMENT = "Иван Иванович"

DIGITS_10_12 = re.compile(r"\d{10,12}")
HEX_RUN = re.compile(r"[0-9a-fA-F]{32,}")  # sha256/uuid — псевдонимы, не ПДн
FIO_PATTERN = re.compile(r"[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+(?:ович|евич|овна|евна)")


def _mask_hashes(text: str) -> str:
    """
    @contract Убирает длинные hex-дайджесты (sha256 сессий/чатов) перед regex-сканом.
    @belief [INVARIANT] 10+ подряд идущих десятичных цифр внутри hex-дайджеста — не ПДн,
            иначе тест даёт ложные срабатывания на случайных дайджестах.
    """
    return HEX_RUN.sub(" ", text)


def _text_values(db_path) -> list[str]:
    """@contract Все текстовые значения всех таблиц тестовой БД (по схеме, без чтения файла)."""
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        values: list[str] = []
        for table in tables:
            columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
            for row in conn.execute(f"SELECT * FROM {table}"):
                for cell in row:
                    if cell is not None:
                        values.append(str(cell))
        return values
    finally:
        conn.close()


def _columns(db_path) -> dict[str, list[str]]:
    """@contract Схема БД: имя таблицы -> список колонок (для проверки отсутствия ПДн-колонок)."""
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {table: [row[1] for row in conn.execute(f"PRAGMA table_info({table})")] for table in tables}
    finally:
        conn.close()


@pytest.fixture
def privacy_run(harness, mk_update):
    """
    @contract Полный прогон B1 с «грязными» пользовательскими данными.
    @post Возвращает поднятый Harness; БД и логи содержат результаты 4 апдейтов.
    """
    with harness(log_level="DEBUG") as h:
        assert h.client.post("/webhook/max", json=mk_update(CHAT_ID, "/start", mid="p-1")).status_code == 200
        assert h.client.post("/webhook/max", json=mk_update(CHAT_ID, PHONE_TEXT, mid="p-2")).status_code == 200
        assert h.client.post(
            "/webhook/max", json=mk_update(CHAT_ID, "принимаю", mid="p-3", user_id=USER_ID)
        ).status_code == 200
        assert h.client.post("/webhook/max", json=mk_update(CHAT_ID, "/reset", mid="p-4")).status_code == 200
        assert h.counts() == {"sessions": 1, "events": 4, "consents": 1}
        yield h


def test_db_files_exist_and_wal_is_enabled(privacy_run) -> None:
    """@contract WAL-режим подтверждён файлами -wal/-shm на диске (иначе скан неполный)."""
    h = privacy_run
    names = {path.name for path in h.db_files()}
    assert "garant_mvp.db" in names
    assert "garant_mvp.db-wal" in names, "WAL-файл обязателен: в нём лежат последние записи"


def test_no_10_12_digit_sequences_in_storage(privacy_run) -> None:
    """
    @contract Скан .db/.db-wal/.db-shm на `\\d{10,12}` -> 0 совпадений после маскировки дайджестов.
    @belief [INVARIANT] ИНН (10/12) и телефон в открытом виде не хранятся.
    """
    h = privacy_run
    hits: list[str] = []
    for path in h.db_files():
        raw = path.read_bytes().decode("latin-1", errors="ignore")
        for match in DIGITS_10_12.finditer(_mask_hashes(raw)):
            hits.append(f"{path.name}: {match.group(0)}")
    assert hits == [], f"найдены числовые ПДн в файлах БД: {hits}"


def test_open_chat_and_user_ids_absent_from_storage(privacy_run) -> None:
    """@contract Открытые chat_id=987654321012 и user_id=123456789012 не встречаются в файлах БД."""
    h = privacy_run
    for path in h.db_files():
        raw = path.read_bytes().decode("latin-1", errors="ignore")
        assert str(CHAT_ID) not in raw, f"{path.name}: открытый chat_id в файлах БД"
        assert str(USER_ID) not in raw, f"{path.name}: открытый user_id в файлах БД"


def test_storage_has_no_pii_columns(privacy_run) -> None:
    """
    @contract В схеме B1 нет колонок под тексты сообщений, ИНН, телефоны, открытые id и ФИО.
    @belief [INVARIANT] отрицание по схеме надёжнее, чем regex по бинарному файлу
            (SQLite пишет INTEGER в двоичном виде — десятичный regex его не увидит).
    """
    schema = _columns(privacy_run.db_path)
    assert set(schema) >= {"sessions", "events", "consents"}
    forbidden = re.compile(r"(^|_)(text|message|msg|body|phone|tel|inn|snils|passport|fio|name|email|chat_id|user_id)($|_)")
    for table, columns in schema.items():
        for column in columns:
            if column.endswith("_hash"):
                continue  # псевдоним sha256 — допустим, это не ПДн
            assert not forbidden.search(column), f"колонка {table}.{column} выглядит как ПДн-поле"


def test_text_values_match_allowlist(privacy_run) -> None:
    """@contract Каждое текстовое значение БД соответствует ожидаемому формату (state/hash/json/iso)."""
    allowed = re.compile(
        r"^(max|web|tg|start|consent|inn|questions|build|done|\{\}|[a-z_]+_v\d+|"
        r"[0-9a-f]{32,}|ses_[0-9a-f]{32}|max:(mid:)?[\w\-.:]+|\d{4}-\d{2}-\d{2}T[\d:+]+\+00:00)?$"
    )
    for value in _text_values(privacy_run.db_path):
        assert allowed.search(value), f"подозрительное значение в БД: {value[:60]!r}"


def test_phone_name_and_body_absent_from_all_text_values(privacy_run) -> None:
    """@contract Значения БД не содержат телефон, ФИО, '@' и текст сообщения."""
    for value in _text_values(privacy_run.db_path):
        assert PHONE_FRAGMENT not in value
        assert NAME_FRAGMENT not in value
        assert "@" not in value
        assert PHONE_TEXT not in value


def test_logs_have_no_10_12_digits_or_fio(privacy_run) -> None:
    """@contract Логи: 0 совпадений `\\d{10,12}`, ФИО-паттерна и '@'."""
    h = privacy_run
    masked = _mask_hashes(h.log_text)
    assert DIGITS_10_12.findall(masked) == [], "в логах найдены 10–12-значные числовые ПДн"
    assert FIO_PATTERN.findall(h.log_text) == [], "в логах найдено ФИО"
    assert "@" not in h.log_text, "в логах найдена '@' (email/упоминание)"


def test_logs_have_no_open_chat_id(privacy_run) -> None:
    """@contract Открытые chat_id/user_id не попадают в логи (только префикс sha256)."""
    h = privacy_run
    assert str(CHAT_ID) not in h.log_text
    assert str(USER_ID) not in h.log_text


def test_logs_have_no_message_bodies(privacy_run) -> None:
    """@contract Тексты сообщений пользователя не логируются (ни фрагментами, ни целиком)."""
    h = privacy_run
    for fragment in (PHONE_TEXT, PHONE_FRAGMENT, NAME_FRAGMENT, "принимаю", "/start", "/reset"):
        assert fragment not in h.log_text, f"в логах найдено тело сообщения: {fragment!r}"


def test_logs_have_no_token(privacy_run) -> None:
    """@contract Токен бота не попадает в логи ни в одном виде."""
    h = privacy_run
    token = h.settings.max_bot_token
    assert token, "токен должен быть прочитан из .env для осмысленной проверки"
    assert token not in h.log_text
    assert token[:16] not in h.log_text, "префикс 16 символов токена тоже недопустим"


def test_logs_contain_expected_blocks(privacy_run) -> None:
    """@contract Логи содержат GRACE-блоки пути исполнения (проверка, что скан не пустой)."""
    h = privacy_run
    assert h.logs, "перехват логов пуст — проверки выше были бы тривиальными"
    assert "[max_router][handle_update]" in h.log_text
    assert "[db.repositories]" in h.log_text


# --- сторонние логгеры: редактирование query-параметров (регресс D1) ----------
class _RecordCollect(logging.Handler):
    """@contract Копирует отформатированные сообщения логгера в список (для проверки фильтра)."""

    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102 — тестовый сборщик
        self.messages.append(record.getMessage())


def test_third_party_logger_redacts_query_ids() -> None:
    """
    @contract Запись стороннего логгера с `?chat_id=<id>&user_id=<id>` выходит как `<redacted>`.
    @belief [REGRESSION: D1] httpx печатает URL с query на INFO; фильтр обязан вычистить значения,
           даже если библиотека снова начнёт писать или кто-то поднимет её уровень.
    """
    silence_third_party_loggers()
    httpx_logger = logging.getLogger("httpx")
    collector = _RecordCollect()
    httpx_logger.addHandler(collector)
    try:
        httpx_logger.warning(
            "HTTP Request: POST https://max.invalid/messages?chat_id=123456789&user_id=987654321 HTTP/1.1 200 OK"
        )
        # args-подстановка (%s) тоже должна редактироваться: getMessage() склеивает args.
        httpx_logger.warning("HTTP Request: POST /messages?chat_id=%s HTTP/1.1 200", 555666777)
        # INFO не должен создавать записи вовсе (логгер приглушён до WARNING).
        httpx_logger.info("HTTP Request: POST /messages?chat_id=111222333 HTTP/1.1 200 OK")
    finally:
        httpx_logger.removeHandler(collector)

    text = "\n".join(collector.messages)
    assert collector.messages, "WARNING-записи должны проходить в лог"
    assert "<redacted>" in text
    assert "chat_id=<redacted>" in text
    assert "user_id=<redacted>" in text
    for leaked in ("123456789", "987654321", "555666777", "111222333"):
        assert leaked not in text, f"открытый id попал в лог: {leaked}"


def test_httpx_logger_silenced_to_warning() -> None:
    """@contract httpx/httpcore/urllib3 не пишут ниже WARNING, фильтр не дублируется при повторе."""
    silence_third_party_loggers()
    silence_third_party_loggers()
    for name in ("httpx", "httpcore", "urllib3"):
        logger = logging.getLogger(name)
        assert logger.level >= logging.WARNING, f"{name} должен быть приглушён до WARNING"
        filters = [item for item in logger.filters if isinstance(item, QueryRedactionFilter)]
        assert len(filters) == 1, f"{name}: фильтр редактирования должен быть ровно один"


def test_app_lifespan_silences_third_party_loggers(harness) -> None:
    """@contract После старта приложения (lifespan) сторонние HTTP-логгеры уже приглушены."""
    with harness() as h:
        assert h.client.get("/healthz").status_code == 200
        assert logging.getLogger("httpx").level >= logging.WARNING


def test_redaction_filter_keeps_plain_messages() -> None:
    """@contract Строки без '=' не меняются: фильтр не портит обычные сообщения."""
    record = logging.LogRecord("garant.test", logging.INFO, __file__, 1, "state=start->consent", None, None)
    assert QueryRedactionFilter().filter(record) is True
    assert record.getMessage() == "state=start->consent"
