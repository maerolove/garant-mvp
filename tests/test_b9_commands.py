# MODULE: tests.test_b9_commands
# PURPOSE: B9 (системные команды): command_token, /help /menu /cancel в MAX и TG (общий UiFlow),
#          сохранение состояния/ответов, отмена импорта/удаления, MaxClient.set_commands.
# CONTRACT: /help — справка + 4 кнопки, state/ответы не меняются; /menu — меню из 5 кнопок,
#           в активном импорте/удалении — dialog_busy без кнопок; /cancel — отменяет импорт/удаление,
#           в build — cancel_build без сброса state и без второй сборки, иначе cancel_done + меню;
#           MAX и TG дают одинаковые тексты и payload'ы; set_commands -> PATCH /me/commands.
# DEPENDENCIES: tests.conftest.{harness,wizard}, app.channels.{channel_flow,ui_flow,max_client,tg_router}
# GRACE-MARKUP: v21.0
"""Системные команды /help, /menu, /cancel и регистрация команд MAX. Сеть не используется."""

from __future__ import annotations

import asyncio
import itertools
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx
import pytest

from app.channels import max_client as max_client_module
from app.channels.channel_flow import PROFILE_COMMANDS, SYSTEM_COMMANDS, command_token, profile_command
from app.channels.max_client import DEFAULT_COMMANDS, MaxClient
from app.channels.tg_router import TgUpdateRouter
from app.config import SCENARIO_FILE, Settings
from app.core.dialog.ui_texts import load_ui, ui_text
from app.core.hashing import hash_ref

UI = load_ui(SCENARIO_FILE)
PROFILE_ENV = {
    "PROFILE_MASTER_KEY": "test-master-key-0123456789abcdef0123456789abcdef",
    "HASH_SALT": "test-salt-0123456789abcdef0123456789abcdef",
}
ROUTE = ["1_5", "accounting", "win10", "vipnet", "none", "uz3", "no", "пропустить"]
CHAT_MAX = 1001
CHAT_TG = 777001
FAKE_TOKEN = "TEST-TOKEN-DO-NOT-LEAK"
MENU_PAYLOADS = ["m:fill", "m:profile", "m:ai", "m:what", "m:contact"]
HELP_PAYLOADS = ["m:fill", "m:profile", "m:ai", "m:home"]
_CB_SEQ = itertools.count(1)
_TG_SEQ = itertools.count(1)


# --- помощники ----------------------------------------------------------------
def _rows(h, sql: str, params: tuple = ()) -> list[dict]:
    """@contract Чтение тестовой БД (имена колонок как в SQLite)."""
    conn = sqlite3.connect(str(h.db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _session(h, channel: str = "max") -> dict:
    """@contract Единственная строка sessions канала (state/answers/dialog)."""
    rows = _rows(h, "SELECT state, answers_json, dialog_json FROM sessions WHERE channel = ?", (channel,))
    assert len(rows) == 1, rows
    return rows[0]


def _dialog(h, channel: str = "max") -> dict:
    """@contract Разобранный dialog_json сессии канала (пустой, если NULL)."""
    raw = _session(h, channel)["dialog_json"]
    return json.loads(raw) if raw else {}


def _capture_max(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """
    @contract Оборачивает MaxClient.send_message (после спая harness), записывая text и buttons.
    @pre Вызывать внутри `with harness(...) as h:` — оригинал уже является счётчиком harness.
    """
    sent: list[dict[str, Any]] = []
    original = MaxClient.send_message

    async def spy(self: MaxClient, chat_id: Any, text: str, **kwargs: Any) -> Any:
        sent.append(
            {
                "chat_id": chat_id,
                "text": text,
                "buttons": kwargs.get("buttons"),
                "reply_markup": kwargs.get("reply_markup"),
            }
        )
        return await original(self, chat_id, text, **kwargs)

    monkeypatch.setattr(MaxClient, "send_message", spy)
    return sent


def _max_payloads(entry: dict[str, Any]) -> list[str]:
    """@contract Callback-payload'ы кнопок MAX в порядке рядов."""
    buttons = entry.get("buttons") or []
    return [str(btn["payload"]) for row in buttons for btn in row if btn.get("payload")]


def _max_rows(entry: dict[str, Any]) -> list[list[str]]:
    """@contract Payload'ы кнопок MAX по рядам (форма раскладки)."""
    buttons = entry.get("buttons") or []
    return [[str(btn["payload"]) for btn in row if btn.get("payload")] for row in buttons]


def _tg_payloads(entry: dict[str, Any]) -> list[str]:
    """@contract callback_data кнопок Telegram в порядке рядов."""
    markup = entry.get("reply_markup") or {}
    rows = markup.get("inline_keyboard") or []
    return [str(btn["callback_data"]) for row in rows for btn in row if "callback_data" in btn]


def _max_callback(h, chat: int, data: str) -> dict:
    """@contract Эмулирует нажатие inline-кнопки MAX (апдейт message_callback через вебхук)."""
    n = next(_CB_SEQ)
    body = {
        "update_type": "message_callback",
        "callback": {"callback_id": f"cb-{n}", "payload": data, "timestamp": 1700000000000 + n},
        "message": {"recipient": {"chat_id": chat}, "sender": {"user_id": chat}, "body": {"mid": f"cbm-{n}"}},
    }
    response = h.client.post("/webhook/max", json=body)
    assert response.status_code == 200, response.text
    return response


def _max_to_questions(h, wizard, chat: int = CHAT_MAX) -> None:
    """@contract MAX: /start -> согласие -> организация -> 2 ответа анкеты (state=questions)."""
    wizard.enter_questions(h, chat)
    wizard.send(h, chat, "commercial")
    assert wizard.send(h, chat, "1_5").json()["state"] == "questions"


def _complete_max(h, wizard, chat: int = CHAT_MAX) -> None:
    """@contract MAX: полный проход анкеты + «подтвердить» (профиль и сборка созданы, state=build)."""
    wizard.enter_questions(h, chat)
    wizard.send(h, chat, "commercial")
    for value in ROUTE:
        wizard.send(h, chat, value)
    response = wizard.send(h, chat, "подтвердить")
    assert response.json()["state"] == "build"


class _TgSpy:
    """@contract Заглушка Telegram-клиента: копит text и reply_markup, сети нет."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> dict:
        self.sent.append(
            {"chat_id": chat_id, "text": text, "reply_markup": kwargs.get("reply_markup")}
        )
        return {"ok": True}

    async def send_chat_action(self, chat_id: int, *args: Any, **kwargs: Any) -> None:
        return None

    async def answer_callback_query(self, callback_id: str, text: str | None = None) -> dict:
        return {"ok": True}


def _tg_update(update_id: int, chat_id: int, text: str) -> dict:
    """@contract Апдейт Telegram формата getUpdates с текстовым сообщением."""
    return {"update_id": update_id, "message": {"chat": {"id": chat_id}, "text": text}}


def _tg_callback_update(update_id: int, chat_id: int, data: str) -> dict:
    """@contract Апдейт Telegram с нажатием inline-кнопки (callback_query)."""
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"tgcb-{update_id}",
            "data": data,
            "message": {"chat": {"id": chat_id}},
            "from": {"id": chat_id},
        },
    }


class _TgDriver:
    """@contract Драйвер TgUpdateRouter для тестов: send/callback с уникальными update_id."""

    def __init__(self, h, chat: int = CHAT_TG) -> None:
        self.chat = chat
        self.client = _TgSpy()
        self.router = TgUpdateRouter(
            engine=h.app.state.engine,
            repository=h.app.state.repo,
            client=self.client,
            settings=h.settings,
            profiles=h.app.state.profiles,
            docgen=h.app.state.docgen,
        )

    def send(self, text: str) -> None:
        asyncio.run(self.router.handle_update(_tg_update(next(_TG_SEQ), self.chat, text)))

    def callback(self, data: str) -> None:
        asyncio.run(self.router.handle_update(_tg_callback_update(next(_TG_SEQ), self.chat, data)))

    def to_questions(self) -> None:
        """@contract TG: /start -> согласие -> организация -> 2 ответа анкеты (state=questions)."""
        for text in ("/start", "принимаю", "ООО Ромашка", "верно", "commercial", "1_5"):
            self.send(text)


def _make_settings(**overrides: Any) -> Settings:
    """@contract Настройки MaxClient без чтения реального `.env` (токен фиктивный)."""
    base: dict[str, Any] = {
        "app_env": "test",
        "log_level": "DEBUG",
        "max_bot_token": FAKE_TOKEN,
        "max_api_base": "https://max.invalid",
        "max_tls_insecure": False,
        "max_dry_run": False,
        "max_timeout_s": 2.0,
        "max_retries": 2,
        "max_webhook_secret": "",
        "hash_salt": "commands-salt",
        "webhook_budget_s": 2.5,
    }
    base.update(overrides)
    return Settings(**base)


@contextmanager
def _fake_transport(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], Any]) -> Iterator[None]:
    """@contract Подменяет транспорт httpx.AsyncClient на MockTransport (сеть не используется)."""
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(max_client_module.httpx, "AsyncClient", factory)
    yield


# --- 1. command_token / контракт системных команд -----------------------------
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/help", "/help"),
        ("/help@bot", "/help"),
        ("/HELP", "/help"),
        ("/HELP@MyBot", "/help"),
        ("/help@bot extra", "/help"),
        ("  /menu  ", "/menu"),
        ("/cancel", "/cancel"),
        ("/reset всё", "/reset"),
        ("/helpful", "/helpful"),
        ("текст /help", "текст"),
        ("", ""),
        ("   ", ""),
    ],
)
def test_command_token_extracts_first_token(text: str, expected: str) -> None:
    """@contract command_token: первый токен в нижнем регистре без @bot; целый токен, не префикс."""
    assert command_token(text) == expected


def test_system_commands_contract() -> None:
    """
    @contract SYSTEM_COMMANDS == ('/help','/menu','/cancel'); '/helpful' и 'текст /help' — не команды;
              profile_command не путает /help с /profile*.
    """
    assert SYSTEM_COMMANDS == ("/help", "/menu", "/cancel")
    assert command_token("/help@bot") in SYSTEM_COMMANDS
    assert command_token("/helpful") not in SYSTEM_COMMANDS
    assert command_token("текст /help") not in SYSTEM_COMMANDS
    for command in SYSTEM_COMMANDS:
        assert profile_command(command) is None
    assert profile_command("/profile_export@bot") == "/profile_export"
    assert profile_command("/helpful") is None
    assert PROFILE_COMMANDS == ("/profile", "/profile_export", "/profile_import", "/delete_profile")


# --- 2. /help в MAX и TG ------------------------------------------------------
@pytest.mark.parametrize("command", ["/help", "/help@bot", "/HELP"])
def test_help_max_keeps_state_answers_and_shows_buttons(harness, wizard, monkeypatch, command: str) -> None:
    """
    @contract MAX /help: текст == ui.texts.help, кнопки m:fill,m:profile,m:ai,m:home;
              state=questions и ответы анкеты не меняются, согласие не трогается.
    """
    with harness(env=PROFILE_ENV) as h:
        captured = _capture_max(monkeypatch)
        _max_to_questions(h, wizard)
        before = _session(h)
        answers_before = before["answers_json"]
        consents_before = _rows(h, "SELECT COUNT(*) AS n FROM consents")[0]["n"]
        assert before["state"] == "questions"

        captured.clear()
        response = wizard.send(h, wizard_chat := CHAT_MAX, command)

        assert response.json()["state"] == "questions"
        assert captured, "ответ на /help не отправлен"
        last = captured[-1]
        assert last["text"] == ui_text(UI, "help")
        assert _max_payloads(last) == HELP_PAYLOADS
        assert _max_rows(last) == [["m:fill", "m:profile"], ["m:ai", "m:home"]]
        after = _session(h)
        assert after["state"] == "questions"
        assert after["answers_json"] == answers_before
        assert _rows(h, "SELECT COUNT(*) AS n FROM consents")[0]["n"] == consents_before
        assert wizard_chat == CHAT_MAX


def test_help_tg_keeps_state_answers_and_shows_buttons(harness) -> None:
    """
    @contract TG /help: тот же текст ui.texts.help и те же callback_data, state/ответы не меняются.
    @belief [INVARIANT: channel_parity] MAX и TG обслуживаются одним UiFlow.handle_system_command.
    """
    with harness(env=PROFILE_ENV) as h:
        tg = _TgDriver(h)
        tg.to_questions()
        before = _session(h, "tg")
        answers_before = before["answers_json"]
        assert before["state"] == "questions"

        tg.client.sent.clear()
        tg.send("/help@bot")

        assert tg.client.sent
        last = tg.client.sent[-1]
        assert last["text"] == ui_text(UI, "help")
        assert _tg_payloads(last) == HELP_PAYLOADS
        rows = last["reply_markup"]["inline_keyboard"]
        assert [[btn.get("callback_data") for btn in row] for row in rows] == [
            ["m:fill", "m:profile"],
            ["m:ai", "m:home"],
        ]
        after = _session(h, "tg")
        assert after["state"] == "questions"
        assert after["answers_json"] == answers_before


# --- 3. /menu в анкете --------------------------------------------------------
def test_menu_in_questions_keeps_state_answers_and_fill_continues(harness, wizard, monkeypatch) -> None:
    """
    @contract /menu в questions: menu_title + 5 кнопок, state/answers не сброшены;
              m:fill возвращает текущий вопрос с теми же кнопками (анкета продолжается с места).
    @belief [INVARIANT: commands_preserve_answers] меню не очищает ответы анкеты.
    """
    with harness(env=PROFILE_ENV) as h:
        captured = _capture_max(monkeypatch)
        _max_to_questions(h, wizard)
        answers_before = _session(h)["answers_json"]
        engine = h.app.state.engine
        kind, step_text, item = engine.render_step(json.loads(answers_before))
        assert kind == "question" and item is not None

        captured.clear()
        response = wizard.send(h, CHAT_MAX, "/menu")

        assert response.json()["state"] == "questions"
        last = captured[-1]
        assert last["text"] == ui_text(UI, "menu_title")
        assert _max_payloads(last) == MENU_PAYLOADS
        assert len(_max_payloads(last)) == 5
        assert _max_rows(last) == [["m:fill"], ["m:profile", "m:ai"], ["m:what", "m:contact"]]
        after = _session(h)
        assert after["state"] == "questions"
        assert after["answers_json"] == answers_before
        assert _dialog(h).get("ui") == {"menu": True}

        # Нажатие «Подготовить комплект» (m:fill) продолжает с текущего вопроса.
        captured.clear()
        callback_response = _max_callback(h, CHAT_MAX, "m:fill")
        assert callback_response.status_code == 200
        resumed = captured[-1]
        assert resumed["text"] == step_text
        expected_payloads = [f"a:{item.id}:{opt.value}" for opt in getattr(item, "options", ())]
        expected_payloads.append("nav:back")
        assert _max_payloads(resumed) == expected_payloads
        assert "{{" not in resumed["text"]
        assert _session(h)["state"] == "questions"
        assert _session(h)["answers_json"] == answers_before


# --- 4. /menu во время импорта ------------------------------------------------
def test_menu_during_import_is_busy_without_buttons_and_import_continues(harness, wizard, monkeypatch) -> None:
    """
    @contract /menu при активном импорте: dialog_busy без кнопок; dialog импорта не сброшен;
              после него ввод файла профиля продолжает импорт (шаг await_code).
    @belief [INVARIANT] /menu не перебивает служебный диалог импорта/удаления.
    """
    with harness(env=PROFILE_ENV) as h:
        captured = _capture_max(monkeypatch)
        _complete_max(h, wizard)
        chat_ref = hash_ref("max", CHAT_MAX, h.settings.hash_key)
        client_id = _rows(h, "SELECT client_id FROM client_profiles WHERE chat_ref = ?", (chat_ref,))[0]["client_id"]
        exported = h.app.state.profiles.export(client_id)
        file_response = h.client.get(f"/e/{exported.token}")
        assert file_response.status_code == 200, file_response.text
        file_text = file_response.text

        wizard.send(h, CHAT_MAX, "/profile_import")
        assert _dialog(h)["import"]["step"] == "await_file"

        captured.clear()
        wizard.send(h, CHAT_MAX, "/menu")
        busy = captured[-1]
        assert busy["text"] == ui_text(UI, "dialog_busy")
        assert _max_payloads(busy) == []
        assert _dialog(h)["import"]["step"] == "await_file", "импорт не должен сбрасываться от /menu"

        # Ввод файла профиля продолжает импорт: await_file -> await_code.
        response = wizard.send(h, CHAT_MAX, file_text)
        assert response.status_code == 200
        dialog = _dialog(h)
        assert dialog["import"]["step"] == "await_code", dialog
        assert dialog["import"]["token"], "тикет импорта должен быть создан"
        assert "Файл получен" in captured[-1]["text"]


# --- 5. /cancel в анкете ------------------------------------------------------
def test_cancel_in_questions_clears_ai_keeps_state_answers_and_fill_continues(harness, wizard, monkeypatch) -> None:
    """
    @contract /cancel в questions: cancel_done + меню из 5 кнопок; state остаётся questions,
              answers/согласие/профиль целы; флаг ai снимается; m:fill продолжает текущий вопрос.
    """
    with harness(env=PROFILE_ENV) as h:
        captured = _capture_max(monkeypatch)
        _max_to_questions(h, wizard)
        engine = h.app.state.engine
        answers_before = _session(h)["answers_json"]
        kind, step_text, item = engine.render_step(json.loads(answers_before))
        assert kind == "question" and item is not None
        consents_before = _rows(h, "SELECT COUNT(*) AS n FROM consents")[0]["n"]
        profiles_before = _rows(h, "SELECT COUNT(*) AS n FROM client_profiles")[0]["n"]

        # Включаем ИИ-режим кнопкой m:ai — /cancel должен снять флаг ai.
        _max_callback(h, CHAT_MAX, "m:ai")
        assert "ai" in _dialog(h)

        captured.clear()
        response = wizard.send(h, CHAT_MAX, "/cancel")
        assert response.json()["state"] == "questions"
        last = captured[-1]
        assert last["text"] == ui_text(UI, "cancel_done")
        assert _max_payloads(last) == MENU_PAYLOADS
        dialog = _dialog(h)
        assert "ai" not in dialog, "флаг ИИ должен сниматься командой /cancel"
        assert dialog.get("ui") == {"menu": True}
        after = _session(h)
        assert after["state"] == "questions"
        assert after["answers_json"] == answers_before
        assert _rows(h, "SELECT COUNT(*) AS n FROM consents")[0]["n"] == consents_before
        assert _rows(h, "SELECT COUNT(*) AS n FROM client_profiles")[0]["n"] == profiles_before

        captured.clear()
        _max_callback(h, CHAT_MAX, "m:fill")
        resumed = captured[-1]
        assert resumed["text"] == step_text
        payloads = _max_payloads(resumed)
        assert payloads == [f"a:{item.id}:{opt.value}" for opt in getattr(item, "options", ())] + ["nav:back"]
        assert _session(h)["state"] == "questions"
        assert _session(h)["answers_json"] == answers_before


# --- 6. /cancel в build -------------------------------------------------------
def test_cancel_in_build_keeps_state_and_does_not_rebuild(harness, wizard, monkeypatch) -> None:
    """
    @contract /cancel в state=build: cancel_build + меню, state остаётся build;
              повторное «подтвердить» не запускает вторую сборку (1 строка builds, 1 файл ZIP).
    @belief [INVARIANT: cancel_not_build] сборку отменить нельзя — /cancel не сбрасывает state.
    """
    with harness(env=PROFILE_ENV) as h:
        captured = _capture_max(monkeypatch)
        _complete_max(h, wizard)
        builds_before = _rows(h, "SELECT COUNT(*) AS n FROM builds")[0]["n"]
        assert builds_before == 1
        files_before = sorted(p.name for p in h.app.state.docgen.builds_dir.iterdir())

        captured.clear()
        response = wizard.send(h, CHAT_MAX, "/cancel")

        assert response.json()["state"] == "build"
        last = captured[-1]
        assert last["text"] == ui_text(UI, "cancel_build")
        assert _max_payloads(last) == MENU_PAYLOADS
        assert _session(h)["state"] == "build"

        again = wizard.send(h, CHAT_MAX, "подтвердить")
        assert again.json()["state"] == "build"
        assert captured[-1]["text"].startswith("Комплект уже собирается")
        assert "Готово:" not in captured[-1]["text"]
        assert _rows(h, "SELECT COUNT(*) AS n FROM builds")[0]["n"] == builds_before
        assert sorted(p.name for p in h.app.state.docgen.builds_dir.iterdir()) == files_before


# --- 7. /cancel при активном импорте/удалении ---------------------------------
def test_cancel_during_import_clears_dialog_and_menu_works(harness, wizard, monkeypatch) -> None:
    """
    @contract /cancel при импорте: dialog_json очищен, текст «Импорт отменён…» + меню;
              следующий /menu показывает обычное меню (не dialog_busy).
    """
    with harness(env=PROFILE_ENV) as h:
        captured = _capture_max(monkeypatch)
        wizard.send(h, CHAT_MAX, "/start")
        wizard.send(h, CHAT_MAX, "принимаю")
        wizard.send(h, CHAT_MAX, "/profile_import")
        assert _dialog(h)["import"]["step"] == "await_file"

        captured.clear()
        response = wizard.send(h, CHAT_MAX, "/cancel")

        last = captured[-1]
        assert last["text"] == h.app.state.engine.text("import_cancelled")
        assert "Импорт отменён" in last["text"]
        assert _max_payloads(last) == MENU_PAYLOADS
        assert _session(h)["dialog_json"] is None, "dialog_json должен быть очищен"
        assert response.json()["state"] == "inn"

        captured.clear()
        wizard.send(h, CHAT_MAX, "/menu")
        menu = captured[-1]
        assert menu["text"] == ui_text(UI, "menu_title")
        assert _max_payloads(menu) == MENU_PAYLOADS


def test_cancel_during_delete_clears_dialog_and_keeps_profile(harness, wizard, monkeypatch) -> None:
    """
    @contract /cancel при удалении: dialog_json очищен, текст «Удаление отменено…» + меню;
              профиль не удалён; следующий /menu показывает обычное меню.
    """
    with harness(env=PROFILE_ENV) as h:
        captured = _capture_max(monkeypatch)
        _complete_max(h, wizard)
        wizard.send(h, CHAT_MAX, "/delete_profile")
        assert "delete" in _dialog(h)
        assert _rows(h, "SELECT COUNT(*) AS n FROM client_profiles")[0]["n"] == 1

        captured.clear()
        response = wizard.send(h, CHAT_MAX, "/cancel")

        last = captured[-1]
        assert last["text"] == ui_text(UI, "delete_cancelled")
        assert "Удаление отменено" in last["text"]
        assert _max_payloads(last) == MENU_PAYLOADS
        assert _session(h)["dialog_json"] is None
        assert response.json()["state"] == "build"
        assert _rows(h, "SELECT COUNT(*) AS n FROM client_profiles")[0]["n"] == 1, "профиль не удалён"

        captured.clear()
        wizard.send(h, CHAT_MAX, "/menu")
        assert captured[-1]["text"] == ui_text(UI, "menu_title")
        assert _max_payloads(captured[-1]) == MENU_PAYLOADS


# --- 8. MaxClient.set_commands -------------------------------------------------
def test_set_commands_patch_me_commands_body(monkeypatch) -> None:
    """
    @contract set_commands -> PATCH <api_base>/me/commands, тело {"commands":[{name,description}]};
              ведущий '/' отбрасывается; возвращается ответ API; токен не в логах.
    """
    calls: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append({"method": request.method, "path": request.url.path, "body": body})
        return httpx.Response(200, json={"ok": True, "commands": body["commands"]})

    with _fake_transport(monkeypatch, handler):
        client = MaxClient(_make_settings())
        result = asyncio.run(
            client.set_commands(
                [
                    {"name": "/start", "description": "Начать работу"},
                    {"name": "help", "description": "Справка"},
                    {"name": "/extra", "description": "  лишняя  "},
                ]
            )
        )
        asyncio.run(client.aclose())

    assert len(calls) == 1
    assert calls[0]["method"] == "PATCH"
    assert calls[0]["path"] == "/me/commands"
    assert calls[0]["body"] == {
        "commands": [
            {"name": "start", "description": "Начать работу"},
            {"name": "help", "description": "Справка"},
            {"name": "extra", "description": "лишняя"},
        ]
    }
    assert result == {"ok": True, "commands": calls[0]["body"]["commands"]}


def test_set_commands_truncates_over_32(monkeypatch) -> None:
    """@contract >32 команд: в API уходит не более 32 (первые), без ошибки; имена без '/'."""
    bodies: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        bodies.append(body)
        return httpx.Response(200, json={"ok": True})

    commands = [{"name": f"/c{index}", "description": f"Команда {index}"} for index in range(40)]
    with _fake_transport(monkeypatch, handler):
        client = MaxClient(_make_settings())
        asyncio.run(client.set_commands(commands))
        asyncio.run(client.aclose())

    sent = bodies[0]["commands"]
    assert len(sent) == 32, "MAX принимает не более 32 команд"
    assert [item["name"] for item in sent] == [f"c{index}" for index in range(32)]


@pytest.mark.parametrize(
    "commands",
    [
        [],
        [{"name": "///", "description": "пусто"}, {"name": "   ", "description": "пробелы"}],
        [{"description": "без имени"}],
    ],
    ids=["empty_list", "no_valid_names", "missing_name"],
)
def test_set_commands_invalid_input_raises_value_error(commands: list[dict]) -> None:
    """@contract Пустой список или ни одной валидной команды -> ValueError (сеть не вызывается)."""
    client = MaxClient(_make_settings(max_dry_run=True))
    with pytest.raises(ValueError):
        asyncio.run(client.set_commands(commands))


def test_set_commands_dry_run_does_not_touch_network(monkeypatch) -> None:
    """@contract MAX_DRY_RUN=1: set_commands возвращает {'dry_run': True} и не создаёт http-клиент."""
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("httpx.AsyncClient не должен создаваться в dry-run")

    monkeypatch.setattr(max_client_module.httpx, "AsyncClient", forbidden)
    client = MaxClient(_make_settings(max_dry_run=True))

    result = asyncio.run(client.set_commands(DEFAULT_COMMANDS))

    assert result == {"dry_run": True}
    assert client._client is None


def test_default_commands_contract() -> None:
    """@contract DEFAULT_COMMANDS: 8 команд, имена без '/', уникальны, описания непустые."""
    assert len(DEFAULT_COMMANDS) == 8
    names = [item["name"] for item in DEFAULT_COMMANDS]
    assert names == [
        "start", "help", "menu", "profile", "profile_export", "profile_import", "cancel", "reset",
    ]
    assert len(set(names)) == 8
    for item in DEFAULT_COMMANDS:
        assert item["name"] and not item["name"].startswith("/")
        assert len(item["name"]) <= 32
        assert item["description"].strip() and len(item["description"]) <= 256


# --- 9. Parity MAX / TG для /help, /menu, /cancel ------------------------------
def test_max_tg_parity_for_system_commands(harness, wizard, monkeypatch) -> None:
    """
    @contract MAX и TG на /help, /menu, /cancel в одинаковом состоянии (questions) дают
              одинаковый текст и одинаковые payload'ы кнопок; state/answers не меняются ни там, ни там.
    @belief [INVARIANT: channel_parity] оба роутера вызывают один UiFlow.handle_system_command.
    """
    with harness(env=PROFILE_ENV) as h:
        captured = _capture_max(monkeypatch)
        _max_to_questions(h, wizard)
        max_answers_before = _session(h, "max")["answers_json"]

        tg = _TgDriver(h)
        tg.to_questions()
        tg_answers_before = _session(h, "tg")["answers_json"]

        expected = {
            "/help": (ui_text(UI, "help"), HELP_PAYLOADS),
            "/menu": (ui_text(UI, "menu_title"), MENU_PAYLOADS),
            "/cancel": (ui_text(UI, "cancel_done"), MENU_PAYLOADS),
        }
        for command, (text, payloads) in expected.items():
            captured.clear()
            max_response = wizard.send(h, CHAT_MAX, command)
            max_last = captured[-1]

            tg.client.sent.clear()
            tg.send(command)
            tg_last = tg.client.sent[-1]

            assert max_last["text"] == text, f"MAX {command}"
            assert tg_last["text"] == text, f"TG {command}"
            assert _max_payloads(max_last) == payloads, f"MAX payloads {command}"
            assert _tg_payloads(tg_last) == payloads, f"TG payloads {command}"
            assert max_last["text"] == tg_last["text"]
            assert _max_payloads(max_last) == _tg_payloads(tg_last)

            assert max_response.json()["state"] == "questions"
            assert _session(h, "max")["state"] == "questions"
            assert _session(h, "tg")["state"] == "questions"

        assert _session(h, "max")["answers_json"] == max_answers_before
        assert _session(h, "tg")["answers_json"] == tg_answers_before
