# MODULE: tests.test_c4_leads
# PURPOSE: C4 (REBUILD_MAP_PLAN §2): POST /leads — заявка менеджеру (публичная, без Bearer, гейт модуля
#          manager): фолбэк на ботов при отсутствии/сбое канала, доставка через MAX/TG-клиент,
#          400 invalid_json/invalid_body/empty_lead, 413 (>4 КБ), 429 rate_limited + Retry-After,
#          allowlist/обрезка полей, отсутствие записи в БД и ПДн в логах.
# CONTRACT: 200 без канала -> {ok:true,delivered:false,fallback:"bot",bot_links:{max,tg}}; с LEADS_CHANNEL=
#           max|tg + LEADS_CHAT_ID и успешной отправке -> {ok:true,delivered:true}; ошибка отправки ->
#           фолбэк + WARN без текста заявки; 400 invalid_json/invalid_body/empty_lead; 413 too_big
#           (Content-Length и поток >4096); 429 rate_limited + Retry-After: 60 (≤30/час на процесс);
#           выключенный manager -> 503 module_disabled; в БД и логи — только topic_len/has_contact/delivered.
# DEPENDENCIES: tests.conftest.harness, app.api.content, app.channels.{max_client,tg_client}
# GRACE-MARKUP: v21.0
"""Заявка менеджеру POST /leads: фолбэк, доставка, валидация, рейт-лимит, приватность."""

from __future__ import annotations

import logging
import time

import pytest

from app.api import content as content_module

API_TOKEN = "test-api-token-0123456789abcdef"
BOT_LINKS = {"max": "https://max.ru/se15235291_bot", "tg": "https://t.me/Frdogarantbot"}
FALLBACK = {"ok": True, "delivered": False, "fallback": "bot", "bot_links": BOT_LINKS}
DELIVERED = {"ok": True, "delivered": True}
LEAD = {
    "topic": "Демо ЕТК",
    "message": "Нужна помощь с ЕТК",
    "contact": "kp@example.test",
    "name": "Иван",
    "org": "ООО Ромашка",
}
LEAD_TEXT = (
    "Заявка из приложения ГАРАНТ\n"
    "Тема: Демо ЕТК\n"
    "Имя: Иван\n"
    "Организация: ООО Ромашка\n"
    "Контакт: kp@example.test\n"
    "Сообщение: Нужна помощь с ЕТК"
)


@pytest.fixture(autouse=True)
def _fresh_rate_window():
    """@contract Чистое окно рейт-лимита до и после каждого теста (общий deque модуля не протекает)."""
    content_module._LEAD_TIMES.clear()
    yield
    content_module._LEAD_TIMES.clear()


def _recorder(sent: list[dict], *, error: Exception | None = None, result: dict | None = None):
    """@contract Асинхронная заглушка send_message: пишет (chat_id, text, kwargs) и, опционально, падает."""

    async def fake(chat_id, text, **kwargs):
        sent.append({"chat_id": chat_id, "text": text, "kwargs": kwargs})
        if error is not None:
            raise error
        return result if result is not None else {"ok": True}

    return fake


def _db_snapshot(h) -> tuple:
    """@contract Снимок всех таблиц БД (все, что есть в схеме) для проверки «ничего не записано»."""
    tables = (
        "sessions", "events", "consents", "inn_cache", "org_profiles", "client_profiles",
        "profile_versions", "profile_files", "profile_exports", "builds", "audit_log",
    )
    return tuple(int(h.rows(f"SELECT COUNT(*) FROM {table}")[0][0]) for table in tables)


def _attach_caplog(caplog) -> logging.Logger:
    """@contract Вешает caplog.handler на root после lifespan (basicConfig(force=True) снял бы его)."""
    root = logging.getLogger()
    root.addHandler(caplog.handler)
    return root


def _lead_body(total_bytes: int) -> bytes:
    """@contract JSON-тело заявки заданной длины (валидный message, добивка пробелами в message)."""
    base = '{"message":"%s"}'
    pad = total_bytes - len(base % "")
    body = (base % ("x" * pad)).encode("utf-8")
    assert len(body) == total_bytes
    return body


# --- 1. Фолбэк на ботов (канал не настроен) --------------------------------------------
def test_leads_without_channel_returns_bot_fallback(harness) -> None:
    """
    @contract Без LEADS_CHANNEL/LEADS_CHAT_ID POST /leads -> 200 {ok:true, delivered:false, fallback:"bot",
              bot_links:{max,tg}}; боты ничего не получают (h.sends пуст); в лог пишется END с
              topic_len/has_contact/delivered=False/channel=none; БД не меняется; Bearer не нужен.
    """
    with harness() as h:
        before = _db_snapshot(h)
        response = h.client.post("/leads", json=LEAD)

        assert response.status_code == 200, response.text[:200]
        assert response.json() == FALLBACK
        assert h.sends == [], "без канала менеджера сообщения ботам не отправляются"
        assert "[api.content][create_lead][END]" in h.log_text
        assert "topic_len=8 has_contact=True delivered=False channel=none" in h.log_text
        assert _db_snapshot(h) == before


def test_leads_public_without_bearer_even_when_api_token_set(harness) -> None:
    """@contract При заданном API_TOKEN /leads остаётся публичным (без Bearer -> 200 фолбэк)."""
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = h.client.post("/leads", json={"message": "Привет"})

        assert response.status_code == 200, response.text[:200]
        assert response.json() == FALLBACK


def test_leads_minimal_payloads_message_or_contact(harness) -> None:
    """@contract Достаточно непустого message ИЛИ contact: {'message'} и {'contact'} -> 200 фолбэк."""
    with harness() as h:
        only_message = h.client.post("/leads", json={"message": "Привет"})
        only_contact = h.client.post("/leads", json={"contact": "@tg_user"})

        assert only_message.status_code == 200 and only_message.json() == FALLBACK
        assert only_contact.status_code == 200 and only_contact.json() == FALLBACK
        assert "has_contact=False" in h.log_text and "has_contact=True" in h.log_text


# --- 2. Доставка через MAX/TG ----------------------------------------------------------
def test_leads_delivered_via_max_channel(harness, monkeypatch) -> None:
    """
    @contract LEADS_CHANNEL=max + LEADS_CHAT_ID=555 -> send_message вызывается 1 раз с chat_id '555'
              и текстом «Заявка из приложения ГАРАНТ» + Тема/Имя/Организация/Контакт/Сообщение;
              ответ {ok:true,delivered:true}; в логе delivered=True channel=max; БД не меняется.
    """
    sent: list[dict] = []
    with harness(env={"LEADS_CHANNEL": "max", "LEADS_CHAT_ID": "555"}) as h:
        before = _db_snapshot(h)
        monkeypatch.setattr(h.app.state.max_client, "send_message", _recorder(sent, result={"ok": True}))

        response = h.client.post("/leads", json=LEAD)

        assert response.status_code == 200, response.text[:200]
        assert response.json() == DELIVERED
        assert len(sent) == 1
        assert sent[0]["chat_id"] == "555"
        assert sent[0]["text"] == LEAD_TEXT
        assert "[api.content][create_lead][END]" in h.log_text
        assert "delivered=True channel=max" in h.log_text
        assert _db_snapshot(h) == before


def test_leads_delivered_via_tg_channel(harness, monkeypatch) -> None:
    """@contract LEADS_CHANNEL=tg + LEADS_CHAT_ID=777 -> отправка через tg_client (chat '777'), delivered:true."""
    sent: list[dict] = []
    with harness(env={"LEADS_CHANNEL": "tg", "LEADS_CHAT_ID": "777"}) as h:
        monkeypatch.setattr(h.app.state.tg_client, "send_message", _recorder(sent, result={"message_id": 1}))

        response = h.client.post("/leads", json={"message": "TG message", "contact": "@tg"})

        assert response.status_code == 200, response.text[:200]
        assert response.json() == DELIVERED
        assert len(sent) == 1
        assert sent[0]["chat_id"] == "777"
        assert sent[0]["text"] == "Заявка из приложения ГАРАНТ\nКонтакт: @tg\nСообщение: TG message"
        assert "delivered=True channel=tg" in h.log_text


def test_leads_channel_value_is_normalized(harness, monkeypatch) -> None:
    """@contract LEADS_CHANNEL/LEADS_CHAT_ID нормализуются: ' MAX ' и ' 9 ' -> канал max, chat_id '9'."""
    sent: list[dict] = []
    with harness(env={"LEADS_CHANNEL": " MAX ", "LEADS_CHAT_ID": " 9 "}) as h:
        monkeypatch.setattr(h.app.state.max_client, "send_message", _recorder(sent))

        response = h.client.post("/leads", json={"message": "hi"})

        assert response.status_code == 200 and response.json() == DELIVERED
        assert sent and sent[0]["chat_id"] == "9"
        assert sent[0]["text"] == "Заявка из приложения ГАРАНТ\nСообщение: hi"


def test_leads_send_error_returns_fallback_and_warns_without_text(harness, monkeypatch, caplog) -> None:
    """
    @contract Ошибка отправки (исключение клиента) -> 200 фолбэк на ботов; в лог WARN
              '[api.content][deliver_lead][WARN] channel=max error=RuntimeError' и END delivered=False
              channel=max; текст заявки, контакт и имя в лог не попадают (ни harness, ни caplog).
    @belief [INVARIANT: lead_no_pii_logs] сбой доставки не превращается в 500 и не логирует ПДн.
    """
    secret_lead = {
        "topic": "СЕКРЕТ-ТЕМА-7913",
        "message": "СЕКРЕТ-СООБЩЕНИЕ-7913",
        "contact": "secret-contact@example.test",
        "name": "Секретноеимя",
        "org": "Секретнаяорганизация",
    }
    with harness(env={"LEADS_CHANNEL": "max", "LEADS_CHAT_ID": "555"}) as h:
        before = _db_snapshot(h)
        root = _attach_caplog(caplog)
        try:
            with caplog.at_level(logging.DEBUG):
                monkeypatch.setattr(
                    h.app.state.max_client, "send_message",
                    _recorder([], error=RuntimeError("smtp down")),
                )
                response = h.client.post("/leads", json=secret_lead)
        finally:
            root.removeHandler(caplog.handler)

        assert response.status_code == 200, response.text[:200]
        assert response.json() == FALLBACK
        assert "[api.content][deliver_lead][WARN] channel=max error=RuntimeError" in h.log_text
        assert "[api.content][create_lead][END]" in h.log_text
        assert "delivered=False channel=max" in h.log_text
        logs = h.log_text + "\n" + caplog.text
        assert caplog.text, "caplog пуст: проверка была бы вакуумной"
        for secret in ("7913", "СЕКРЕТ", "secret-contact@example.test", "example.test", "Секретноеимя",
                       "Секретнаяорганизация"):
            assert secret not in logs, f"ПДн заявки в логах: {secret}"
        assert _db_snapshot(h) == before


@pytest.mark.parametrize(
    ("env", "channel", "chat_id", "delivered"),
    [
        ({"LEADS_CHANNEL": "max"}, "max", None, False),
        ({"LEADS_CHANNEL": "max", "LEADS_CHAT_ID": "   "}, "max", None, False),
        ({"LEADS_CHANNEL": "email", "LEADS_CHAT_ID": "1"}, "none", None, False),
        ({"LEADS_CHANNEL": "max", "LEADS_CHAT_ID": "555"}, "max", "555", True),
    ],
)
def test_leads_misconfigured_channel_falls_back(
    harness, monkeypatch, env: dict, channel: str, chat_id, delivered: bool
) -> None:
    """
    @contract Неполная/неизвестная конфигурация канала: без chat_id -> фолбэк channel=max; неизвестный
              канал 'email' -> фолбэк channel=none (клиент не вызывается); корректная пара -> доставка.
    """
    sent: list[dict] = []
    with harness(env=env) as h:
        recorder = _recorder(sent, error=RuntimeError("must not call")) if channel == "none" else _recorder(sent)
        monkeypatch.setattr(h.app.state.max_client, "send_message", recorder)

        response = h.client.post("/leads", json={"message": "ping"})

        assert response.status_code == 200, response.text[:200]
        body = response.json()
        assert body.get("delivered") is delivered
        if delivered:
            assert body == DELIVERED and len(sent) == 1 and sent[0]["chat_id"] == chat_id
        else:
            assert body == FALLBACK and sent == []
        assert f"channel={channel}" in h.log_text


def test_leads_missing_channel_client_falls_back(harness, monkeypatch) -> None:
    """@contract Канал настроен, но клиента в app.state нет (None) -> фолбэк на ботов без исключения."""
    with harness(env={"LEADS_CHANNEL": "tg", "LEADS_CHAT_ID": "777"}) as h:
        monkeypatch.setattr(h.app.state, "tg_client", None)

        response = h.client.post("/leads", json={"message": "ping"})

        assert response.status_code == 200, response.text[:200]
        assert response.json() == FALLBACK
        assert "delivered=False channel=tg" in h.log_text


# --- 3. Валидация: 400 / 413 -----------------------------------------------------------
@pytest.mark.parametrize("raw", [b"", b"{bad", b"{'a': 1}", b'{"message": "unterminated', b"\xff\xfe"])
def test_leads_invalid_json_returns_400(harness, raw: bytes) -> None:
    """@contract Пустое тело, битый JSON, нечитаемая кодировка -> 400 {"ok":false,"reason":"invalid_json"}."""
    with harness() as h:
        before = _db_snapshot(h)
        response = h.client.post("/leads", content=raw, headers={"Content-Type": "application/json"})

        assert response.status_code == 400, (raw, response.status_code, response.text[:120])
        assert response.json() == {"ok": False, "reason": "invalid_json"}
        assert _db_snapshot(h) == before


@pytest.mark.parametrize("raw", [b"[]", b"[1, 2]", b"null", b"true", b"123", b'"text"'])
def test_leads_non_object_body_returns_400_invalid_body(harness, raw: bytes) -> None:
    """@contract Верхний уровень JSON не объект (массив/null/bool/число/строка) -> 400 invalid_body."""
    with harness() as h:
        response = h.client.post("/leads", content=raw, headers={"Content-Type": "application/json"})

        assert response.status_code == 400, (raw, response.status_code, response.text[:120])
        assert response.json() == {"ok": False, "reason": "invalid_body"}


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"topic": "Тема"},
        {"topic": "Тема", "name": "Иван", "org": "ООО"},
        {"message": "   ", "contact": "  "},
        {"message": "", "contact": ""},
        {"message": 123, "contact": ["x"]},
        {"message": None, "contact": True},
        {"message": {"text": "hi"}, "contact": 5},
        {"unknown": "полезная нагрузка"},
    ],
)
def test_leads_without_message_and_contact_returns_400_empty_lead(harness, payload: dict) -> None:
    """
    @contract Нужно непустое message ИЛИ contact (после trim; только строки): иначе 400 empty_lead
              (не-строки/пробелы считаются отсутствием).
    """
    with harness() as h:
        response = h.client.post("/leads", json=payload)

        assert response.status_code == 400, (payload, response.status_code, response.text[:120])
        assert response.json() == {"ok": False, "reason": "empty_lead"}


def test_leads_body_size_limit_4096(harness) -> None:
    """
    @contract Лимит тела 4096 Б: 4096 -> 200, 4097 -> 413 too_big (Content-Length);
              потоковое тело без Content-Length >4096 -> 413 too_big; поток ≤4096 -> 200.
    @belief [INVARIANT: bounded_read] гигантское тело не читается целиком и не доставляется.
    """
    assert content_module._LEAD_BODY_LIMIT_BYTES == 4096
    with harness() as h:
        headers = {"Content-Type": "application/json"}
        at_limit = h.client.post("/leads", content=_lead_body(4096), headers=headers)
        assert at_limit.status_code == 200, at_limit.text[:120]
        assert at_limit.json() == FALLBACK

        over = h.client.post("/leads", content=_lead_body(4097), headers=headers)
        assert over.status_code == 413, over.text[:120]
        assert over.json() == {"ok": False, "reason": "too_big"}

        def big_stream():
            yield b'{"message":"'
            yield b"x" * 3000
            yield b"x" * 3000
            yield b'"}'

        streamed = h.client.post("/leads", content=big_stream(), headers=headers)
        assert streamed.request.headers.get("content-length") is None, "поток должен идти без Content-Length"
        assert streamed.status_code == 413, streamed.text[:120]
        assert streamed.json() == {"ok": False, "reason": "too_big"}

        def small_stream():
            yield b'{"message":"'
            yield b"ok"
            yield b'"}'

        streamed_ok = h.client.post("/leads", content=small_stream(), headers=headers)
        assert streamed_ok.status_code == 200 and streamed_ok.json() == FALLBACK


# --- 4. Рейт-лимит 429 -----------------------------------------------------------------
def test_leads_rate_limit_returns_429_with_retry_after(harness, monkeypatch) -> None:
    """
    @contract Не более _LEAD_MAX_PER_WINDOW (по умолчанию 30) за _LEAD_WINDOW_S (3600 с) на процесс:
              при лимите 2 третий POST -> 429 {"ok":false,"reason":"rate_limited"} + Retry-After: 60
              (повторный — тоже 429); сообщение менеджеру не отправляется; в лог RATE rate_limited;
              после истечения окна заявки снова принимаются.
    @belief [INVARIANT] rate-limit не пропускает спам-заявки в чат менеджера.
    """
    assert content_module._LEAD_MAX_PER_WINDOW == 30
    assert content_module._LEAD_WINDOW_S == 3600.0
    sent: list[dict] = []
    with harness(env={"LEADS_CHANNEL": "max", "LEADS_CHAT_ID": "555"}) as h:
        monkeypatch.setattr(content_module, "_LEAD_MAX_PER_WINDOW", 2)
        monkeypatch.setattr(h.app.state.max_client, "send_message", _recorder(sent))

        first = h.client.post("/leads", json={"message": "1"})
        second = h.client.post("/leads", json={"message": "2"})
        third = h.client.post("/leads", json={"message": "3"})
        fourth = h.client.post("/leads", json={"message": "4"})

        assert first.json() == DELIVERED and second.json() == DELIVERED
        assert len(sent) == 2, "отклонённые лимитом заявки не должны доставляться"
        for rejected in (third, fourth):
            assert rejected.status_code == 429, rejected.text[:120]
            assert rejected.json() == {"ok": False, "reason": "rate_limited"}
            assert rejected.headers.get("retry-after") == "60"
        assert "[api.content][create_lead][RATE] rate_limited" in h.log_text

        content_module._LEAD_TIMES.clear()
        content_module._LEAD_TIMES.extend([time.monotonic() - 4000.0, time.monotonic() - 3900.0])
        after_window = h.client.post("/leads", json={"message": "5"})
        assert after_window.status_code == 200 and after_window.json() == DELIVERED
        assert len(sent) == 3


def test_leads_rate_limit_ignores_invalid_requests(harness, monkeypatch) -> None:
    """@contract Битые/пустые заявки (400/413) не расходуют окно рейт-лимита: считаются только принятые."""
    with harness() as h:
        monkeypatch.setattr(content_module, "_LEAD_MAX_PER_WINDOW", 2)
        assert h.client.post("/leads", content=b"{bad", headers={"Content-Type": "application/json"}).status_code == 400
        assert h.client.post("/leads", json={"topic": "x"}).status_code == 400
        assert h.client.post("/leads", json={"message": "ok"}).status_code == 200
        assert h.client.post("/leads", json={"message": "ok"}).status_code == 200
        assert h.client.post("/leads", json={"message": "ok"}).status_code == 429


# --- 5. Allowlist и обрезка полей -------------------------------------------------------
def test_leads_allowlist_truncates_fields_and_drops_unknown(harness, monkeypatch) -> None:
    """
    @contract Только 5 полей: topic ≤100, message ≤1000, contact ≤200, name ≤100, org ≤200; длинные
              значения обрезаются (хвост не попадает в текст менеджеру); лишние ключи (password/token/
              admin/nested) молча отбрасываются и в сообщение не попадают.
    @belief [INVARIANT: lead_allowlist] произвольные поля JSON не уходят менеджеру и не логируются.
    """
    sent: list[dict] = []
    payload = {
        "topic": "T" * 150 + "TAILMARK",
        "message": "M" * 1200 + "TAILMARK",
        "contact": "C" * 300 + "TAILMARK",
        "name": "N" * 150 + "TAILMARK",
        "org": "O" * 300 + "TAILMARK",
        "password": "SECRET-EXTRA",
        "token": "SECRET-TOKEN",
        "admin": True,
        "nested": {"secret": "SECRET-NESTED"},
    }
    expected_text = (
        "Заявка из приложения ГАРАНТ\n"
        f"Тема: {'T' * 100}\n"
        f"Имя: {'N' * 100}\n"
        f"Организация: {'O' * 200}\n"
        f"Контакт: {'C' * 200}\n"
        f"Сообщение: {'M' * 1000}"
    )
    with harness(env={"LEADS_CHANNEL": "max", "LEADS_CHAT_ID": "555"}) as h:
        monkeypatch.setattr(h.app.state.max_client, "send_message", _recorder(sent))

        response = h.client.post("/leads", json=payload)

        assert response.status_code == 200 and response.json() == DELIVERED
        assert len(sent) == 1
        text = sent[0]["text"]
        assert text == expected_text
        assert "TAILMARK" not in text and "SECRET" not in text
        assert len(text) < 1700


def test_leads_non_string_fields_are_ignored_and_values_trimmed(harness, monkeypatch) -> None:
    """@contract Не-строки (число/None/список/bool/объект) считаются отсутствием; строки обрезаются по trim."""
    sent: list[dict] = []
    with harness(env={"LEADS_CHANNEL": "max", "LEADS_CHAT_ID": "555"}) as h:
        monkeypatch.setattr(h.app.state.max_client, "send_message", _recorder(sent))

        response = h.client.post(
            "/leads",
            json={"message": "  hi  ", "contact": "  c  ", "topic": 123, "name": None, "org": ["x"], "extra": "SECRET"},
        )

        assert response.status_code == 200 and response.json() == DELIVERED
        assert sent[0]["text"] == "Заявка из приложения ГАРАНТ\nКонтакт: c\nСообщение: hi"


# --- 6. Приватность и БД ----------------------------------------------------------------
def test_leads_no_db_writes_and_no_pii_in_logs(harness, monkeypatch, caplog) -> None:
    """
    @contract После серии заявок (доставленная, empty_lead, invalid_json, фолбэк) ни одна таблица БД
              не меняется; в логах (harness и caplog) есть только END с topic_len/has_contact/delivered/
              channel, но нет message, contact, name, org, topic-текста и e-mail.
    @belief [INVARIANT: lead_no_storage] заявка не хранится и не логируется — только метрики.
    """
    sent: list[dict] = []
    secret_lead = {
        "topic": "СЕКРЕТ-ТЕМА-7913",
        "message": "СЕКРЕТ-СООБЩЕНИЕ-7913",
        "contact": "secret-contact@example.test",
        "name": "Секретноеимя",
        "org": "Секретнаяорганизация",
    }
    with harness(env={"LEADS_CHANNEL": "max", "LEADS_CHAT_ID": "555"}) as h:
        monkeypatch.setattr(h.app.state.max_client, "send_message", _recorder(sent))
        before = _db_snapshot(h)
        root = _attach_caplog(caplog)
        try:
            with caplog.at_level(logging.DEBUG):
                delivered = h.client.post("/leads", json=secret_lead)
                empty = h.client.post("/leads", json={"topic": "СЕКРЕТ-ТЕМА-7913"})
                bad = h.client.post("/leads", content=b"{bad", headers={"Content-Type": "application/json"})
        finally:
            root.removeHandler(caplog.handler)

        assert delivered.status_code == 200 and delivered.json() == DELIVERED
        assert empty.status_code == 400 and empty.json() == {"ok": False, "reason": "empty_lead"}
        assert bad.status_code == 400 and bad.json() == {"ok": False, "reason": "invalid_json"}
        assert _db_snapshot(h) == before, "таблицы БД не должны меняться от /leads"
        logs = h.log_text + "\n" + caplog.text
        assert caplog.text, "caplog пуст: проверка логов была бы вакуумной"
        assert "[api.content][create_lead][END]" in h.log_text
        assert "topic_len=16 has_contact=True delivered=True channel=max" in h.log_text
        for secret in ("7913", "СЕКРЕТ", "secret-contact@example.test", "example.test", "Секретноеимя",
                       "Секретнаяорганизация"):
            assert secret not in logs, f"ПДн заявки в логах: {secret}"


# --- 7. Гейт модуля manager -------------------------------------------------------------
@pytest.mark.parametrize("env", [{"GARANT_MODULES": "all,-manager"}, {"GARANT_MODULES": "none"}])
def test_leads_gate_disabled_module_returns_503(harness, monkeypatch, env: dict) -> None:
    """
    @contract Выключенный модуль manager -> POST /leads 503 {"ok":false,"reason":"module_disabled"};
              клиент не вызывается, обработчик не логирует END create_lead, БД не меняется.
    """
    sent: list[dict] = []
    with harness(env=env) as h:
        monkeypatch.setattr(h.app.state.max_client, "send_message", _recorder(sent))
        before = _db_snapshot(h)

        response = h.client.post("/leads", json=LEAD)

        assert response.status_code == 503, response.text[:120]
        assert response.json() == {"ok": False, "reason": "module_disabled"}
        assert sent == []
        assert "[api.content][create_lead][END]" not in h.log_text
        assert _db_snapshot(h) == before


def test_leads_enabled_when_only_manager_module_on(harness) -> None:
    """@contract GARANT_MODULES=manager -> /leads работает (200 фолбэк), /map и /documents/build-direct -> 503."""
    with harness(env={"GARANT_MODULES": "manager"}) as h:
        response = h.client.post("/leads", json={"message": "ping"})

        assert response.status_code == 200 and response.json() == FALLBACK
        assert h.client.get("/map").status_code == 503
        assert h.client.post("/documents/build-direct", json={"org": {}, "answers": {}}).status_code == 503


# --- 8. CORS ----------------------------------------------------------------------------
def test_leads_cors_preflight_and_post(harness) -> None:
    """
    @contract Форма менеджера из WebView: OPTIONS /leads (Origin, ACRM POST, ACRH content-type) -> 200
              + ACAO *; POST с Origin -> 200 + ACAO *.
    """
    origin = "https://appassets.androidplatform.net"
    with harness() as h:
        preflight = h.client.options(
            "/leads",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert preflight.status_code == 200, preflight.text[:120]
        assert preflight.headers.get("access-control-allow-origin") == "*"
        assert "POST" in preflight.headers.get("access-control-allow-methods", "")
        assert "content-type" in preflight.headers.get("access-control-allow-headers", "").lower()

        response = h.client.post("/leads", json={"message": "ping"}, headers={"Origin": origin})
        assert response.status_code == 200 and response.json() == FALLBACK
        assert response.headers.get("access-control-allow-origin") == "*"
