# MODULE: channels.ui_flow
# PURPOSE: Канал-агностичный UI-слой (B9): меню, кнопки, callback-действия, ИИ-ответы в чате.
# CONTRACT: decorate() добавляет кнопки к сообщениям шага FSM; callback_to_text() переводит
#           a:/nav:/c:/p: в текст для DialogEngine; handle_menu_callback() обслуживает m:* (меню,
#           профиль, что входит, связаться, ИИ-режим); maybe_ai_messages() — свободный текст в меню/ИИ.
#           Тексты/подписи — из секции ui сценария; ПДн не логируются и не отправляются в LLM.
# DEPENDENCIES: app.channels.ui, app.core.ai.assistant, app.channels.channel_flow, app.db.repositories
# GRACE-MARKUP: v21.0
"""UI-поток для MAX и Telegram: меню, кнопки, callback'и, ИИ-помощник."""

from __future__ import annotations

from typing import Any

from app.channels.channel_flow import SYSTEM_COMMANDS, ProfileFlow, command_token
from app.channels.ui import (
    UiMessage,
    build_failed_rows,
    build_rows,
    btn,
    consent_rows,
    extract_zip_url,
    help_rows,
    home_rows,
    main_menu_rows,
    profile_menu_rows,
    question_rows,
    summary_rows,
)
from app.config import Settings
from app.core.ai.assistant import Assistant
from app.core.dialog.ui_texts import load_ui, ui_text
from app.core.log import block, get_logger
from app.db.repositories import Repository

_LOG = get_logger("channels.ui_flow")


class UiFlow:
    """
    @class UiFlow
    @contract Общий UI-слой каналов: декорирование сообщений кнопками, callback-роутинг, меню и ИИ.
    @dependencies DialogEngine, Repository, ProfileFlow, Assistant
    @grace-markup v21.0
    """

    def __init__(
        self,
        *,
        engine: Any,
        repository: Repository,
        settings: Settings,
        flow: ProfileFlow,
        profiles: Any | None = None,
        assistant: Assistant | None = None,
    ) -> None:
        self._engine = engine
        self._repository = repository
        self._settings = settings
        self._flow = flow
        self._profiles = profiles
        self._ui = load_ui(settings.scenario_path)
        self._assistant = assistant or Assistant(settings)

    # --- декорирование исходящих сообщений --------------------------------
    def decorate(
        self,
        session: Any,
        state: str,
        replies: list[str] | tuple[str, ...],
        *,
        has_consent: bool,
    ) -> list[UiMessage]:
        """
        @contract Превращает тексты шага FSM в UiMessage с кнопками для последнего сообщения.
        @pre state — состояние сессии после шага; replies — тексты ответа движка/сборки.
        @post Кнопки выбираются по state: consent — «Принимаю», inn — главное меню, profile_menu —
              Продолжить/Обновить/Заново, questions — варианты/навигация/сводка, build — Скачать ZIP/меню.
        @param session Снимок сессии.
        @param state Итоговое состояние сессии.
        @param replies Тексты ответов.
        @param has_consent Принято ли согласие.
        @return list[UiMessage]
        @belief [INVARIANT: buttons_do_not_replace_text] текст сообщений не меняется, кнопки дополняют его.
        """
        messages = [UiMessage(text=str(reply)) for reply in replies if str(reply).strip()]
        if not messages:
            return []
        ui = self._ui
        rows: tuple[tuple[dict[str, str], ...], ...] = ()
        if state == "consent" and not has_consent:
            rows = consent_rows(ui)
        elif state == "profile_menu":
            rows = profile_menu_rows(ui)
        elif state == "inn":
            rows = main_menu_rows(ui)
        elif state == "questions":
            answers = self._repository.get_answers(session.id)
            kind, _step_text, item = self._engine.render_step(answers)
            rows = question_rows(ui, item) if kind == "question" and item is not None else summary_rows(ui)
        elif state == "build":
            url = extract_zip_url(messages[-1].text)
            rows = build_rows(ui, url) if url else build_failed_rows(ui)
        elif state == "done":
            rows = main_menu_rows(ui)
        if rows:
            last = messages[-1]
            messages[-1] = UiMessage(text=last.text, rows=rows)
        return messages

    # --- callback'и, ведущие в движок --------------------------------------
    def callback_to_text(self, session: Any, data: str, has_consent: bool) -> tuple[str | None, str]:
        """
        @contract Переводит callback-payload в текст для DialogEngine (a:/nav:/c:/p:*).
        @pre data — строка payload из callback; сессия существует.
        @post Возвращает (текст для движка | None, короткое уведомление для answer_callback).
              None означает «действие не применимо» (устаревшая кнопка/обязательный вопрос/PII-гейт).
        @param session Снимок сессии.
        @param data Callback-payload.
        @param has_consent Принято ли согласие.
        @return tuple[str | None, str]
        @belief [INVARIANT: callback_equals_text] нажатие a:<qid>:<value> даёт тот же шаг FSM, что ввод value.
        """
        stale = ui_text(self._ui, "stale_button")
        if data == "c:accept":
            return "принимаю", "Согласие принято"
        if data == "c:ok":
            return "подтвердить", "Собираю комплект…"
        if data == "c:edit":
            return "назад", "К вопросам"
        if data == "nav:back":
            return "назад", "Назад"
        if data == "nav:skip":
            answers = self._repository.get_answers(session.id)
            item, _items = self._engine.current_item(answers)
            if item is not None and getattr(item, "optional", False):
                return "пропустить", "Пропущено"
            return None, "Этот вопрос обязателен"
        if data.startswith("a:"):
            parts = data.split(":", 2)
            if len(parts) != 3 or not has_consent:
                return None, stale
            qid, value = parts[1], parts[2]
            answers = self._repository.get_answers(session.id)
            item, _items = self._engine.current_item(answers)
            if item is None or item.id != qid:
                return None, "Вопрос уже другой"
            allowed = {opt.value for opt in getattr(item, "options", ())}
            if value not in allowed:
                return None, stale
            return value, "Выбрано"
        mapping = {
            "p:continue": "1",
            "p:update": "2",
            "p:restart": "3",
            "p:export": "/profile_export",
            "p:import": "/profile_import",
            "p:delete": "/delete_profile",
        }
        if data in mapping:
            return mapping[data], "Готово"
        return None, stale

    # --- меню (m:*) --------------------------------------------------------
    async def handle_menu_callback(
        self,
        session: Any,
        data: str,
        chat_hash: str,
        has_consent: bool,
    ) -> tuple[str, list[UiMessage], str]:
        """
        @contract Обслуживает кнопки меню m:*: главное меню, профиль, что входит, связаться, ИИ, анкета.
        @pre data начинается с "m:"; сессия существует; chat_hash — HMAC чата.
        @post Возвращает (состояние, сообщения с кнопками, уведомление answer_callback).
        @param session Снимок сессии.
        @param data Callback-payload (m:fill/m:profile/m:ai/m:what/m:contact/m:home).
        @param chat_hash HMAC чата (поиск профиля).
        @param has_consent Принято ли согласие.
        @return tuple[str, list[UiMessage], str]
        @belief [INVARIANT] m:* не раскрывает ПДн и не выдумывает контакты/цены.
        """
        ui = self._ui
        state = session.state
        if data == "m:home":
            self._merge_dialog(session.id, {"ui": {"menu": True}}, drop=("ai",))
            title = str(ui.get("menu_title", ""))
            return state, [UiMessage(title, main_menu_rows(ui))], "Меню"
        if data == "m:ai":
            self._merge_dialog(session.id, {"ai": {"requested": True}})
            prompt = ui_text(ui, "ai_prompt")
            return state, [UiMessage(prompt, home_rows(ui))], "Задайте вопрос"
        if data == "m:what":
            answers = self._repository.get_answers(session.id)
            text = self._assistant.docs_answer(answers.get("org_type"))
            rows = ((btn(ui, "fill", "m:fill"), btn(ui, "home", "m:home")),)
            return state, [UiMessage(text, rows)], "Состав комплекта"
        if data == "m:contact":
            rows = ((btn(ui, "fill", "m:fill"), btn(ui, "home", "m:home")),)
            return state, [UiMessage(self._assistant.contact_answer(), rows)], "Контакт"
        if data == "m:profile":
            card = self._profiles.by_chat_ref(chat_hash) if self._profiles is not None else None
            if card is None:
                rows = ((btn(ui, "fill", "m:fill"), btn(ui, "home", "m:home")),)
                return state, [UiMessage(self._engine.text("profile_absent"), rows)], "Профиль"
            rows = (
                (btn(ui, "export", "p:export"), btn(ui, "import", "p:import")),
                (btn(ui, "delete", "p:delete"), btn(ui, "home", "m:home")),
            )
            return state, [UiMessage(self._flow.card_text(card), rows)], "Профиль"
        if data == "m:fill":
            return self._menu_fill(session, has_consent)
        return state, [UiMessage(ui_text(ui, "stale_button"), home_rows(ui))], ui_text(ui, "stale_button")

    def _menu_fill(self, session: Any, has_consent: bool) -> tuple[str, list[UiMessage], str]:
        """@contract «Подготовить комплект»: согласие → инн → текущий вопрос или сводка."""
        ui = self._ui
        if not has_consent:
            self._repository.set_state(session.id, "consent")
            return "consent", [UiMessage(self._engine.text("consent"), consent_rows(ui))], "Согласие"
        if session.state == "questions":
            answers = self._repository.get_answers(session.id)
            kind, text_step, item = self._engine.render_step(answers)
            rows = question_rows(ui, item) if kind == "question" and item is not None else summary_rows(ui)
            return session.state, [UiMessage(text_step, rows)], "Продолжаем"
        if session.state == "inn":
            return "inn", [UiMessage(self._engine.text("inn_prompt"), main_menu_rows(ui))], "Анкета"
        self._repository.set_state(session.id, "inn", clear_answers=True)
        return "inn", [UiMessage(self._engine.text("inn_prompt"), main_menu_rows(ui))], "Анкета"

    # --- системные команды (/help, /menu, /cancel) -------------------------
    def _menu_title(self) -> str:
        """@contract Заголовок меню из ui.menu_title (фолбэк — ui.texts.menu_title)."""
        title = str(self._ui.get("menu_title") or "").strip()
        return title or ui_text(self._ui, "menu_title")

    def handle_system_command(
        self,
        session: Any,
        text: str,
        chat_hash: str,
        has_consent: bool,
        dialog: dict[str, Any],
    ) -> tuple[str, list[UiMessage]] | None:
        """
        @contract Обрабатывает системные команды /help, /menu, /cancel (одинаково для MAX и TG).
        @pre text — сообщение пользователя; dialog — служебное состояние сессии; session существует.
        @post /help — справка + кнопки меню, состояние не меняется; /menu — меню без сброса ответов
              (кроме активного импорта/удаления — там не перебивает); /cancel — отменяет диалог
              импорта/удаления либо показывает меню (на build сборка не отменяется).
              Возвращает None, если текст не является одной из системных команд.
        @param session Снимок сессии.
        @param text Текст сообщения.
        @param chat_hash HMAC чата (не используется в тексте, оставлен для симметрии вызовов).
        @param has_consent Принято ли согласие (команды доступны в любом состоянии).
        @param dialog Служебное состояние сессии (import/delete/ui/ai).
        @return (state, messages) | None
        @belief [INVARIANT: commands_preserve_answers] /menu и /cancel не очищают ответы анкеты:
                m:fill продолжает с текущего вопроса, согласие и профиль не затрагиваются.
        @belief [INVARIANT: cancel_not_build] в состоянии build /cancel не сбрасывает состояние.
        """
        del chat_hash, has_consent
        token = command_token(text)
        if token not in SYSTEM_COMMANDS:
            return None
        ui = self._ui
        state = session.state
        busy = bool(dialog.get("import") or dialog.get("delete"))
        if token == "/help":
            rows = () if busy else help_rows(ui)
            return state, [UiMessage(ui_text(ui, "help"), rows)]
        if token == "/menu":
            if busy:
                return state, [UiMessage(ui_text(ui, "dialog_busy"))]
            self._merge_dialog(session.id, {"ui": {"menu": True}}, drop=("ai",))
            return state, [UiMessage(self._menu_title(), main_menu_rows(ui))]
        if busy:
            was_import = bool(dialog.get("import"))
            self._repository.set_dialog(session.id, None)
            notice = self._engine.text("import_cancelled") if was_import else ui_text(ui, "delete_cancelled")
            kind = "import" if was_import else "delete"
            _LOG.info(block("channels.ui_flow", "handle_system_command", "END", f"cancel={kind}"))
            return state, [UiMessage(notice, main_menu_rows(ui))]
        if state == "build":
            return state, [UiMessage(ui_text(ui, "cancel_build"), main_menu_rows(ui))]
        self._merge_dialog(session.id, {"ui": {"menu": True}}, drop=("ai",))
        return state, [UiMessage(ui_text(ui, "cancel_done"), main_menu_rows(ui))]

    # --- ИИ-режим ----------------------------------------------------------
    async def maybe_ai_messages(
        self,
        session: Any,
        text: str,
        has_consent: bool,
        dialog: dict[str, Any],
    ) -> list[UiMessage] | None:
        """
        @contract Свободный текст в режиме ИИ/меню → ответ ассистента; в анкете/ИНН — None (идёт в движок).
        @pre text — сообщение пользователя; dialog — служебное состояние сессии.
        @post Триггер: флаг dialog.ai, либо state in (done, profile_menu), либо открыто меню (ui.menu)
              и state не questions/inn. Команды («/…») и режимы import/delete не перехватываются.
        @param session Снимок сессии.
        @param text Текст пользователя.
        @param has_consent Принято ли согласие.
        @param dialog Служебное состояние сессии.
        @return list[UiMessage] | None
        @belief [INVARIANT: answer_flow_untouched] в questions/inn свободный текст идёт в текущий вопрос/ИНН.
        @belief [INVARIANT: pii_filtered] ассистент сам фильтрует ПДн до вызова LLM.
        """
        if not has_consent:
            return None
        stripped = str(text or "").strip()
        if not stripped or stripped.startswith("/"):
            return None
        if dialog.get("import") or dialog.get("delete"):
            return None
        state = session.state
        ai_flag = bool(dialog.get("ai"))
        ui_section = dialog.get("ui") if isinstance(dialog.get("ui"), dict) else {}
        menu_flag = bool(ui_section.get("menu"))
        if not (ai_flag or state in ("done", "profile_menu") or (menu_flag and state not in ("questions", "inn"))):
            return None
        answers = self._repository.get_answers(session.id)
        answer = await self._assistant.answer(
            stripped,
            chat_hash=session.chat_id_hash,
            org_type=answers.get("org_type"),
        )
        if ai_flag:
            cleaned = {key: value for key, value in dialog.items() if key != "ai"}
            try:
                self._repository.set_dialog(session.id, cleaned or None)
            except Exception as exc:  # noqa: BLE001 — сброс флага не должен ломать ответ
                _LOG.warning(block("channels.ui_flow", "maybe_ai_messages", "WARN", f"{type(exc).__name__}"))
        rows = ((btn(self._ui, "fill", "m:fill"), btn(self._ui, "home", "m:home")),)
        return [UiMessage(answer, rows)]

    def _merge_dialog(self, session_id: str, patch: dict[str, Any], *, drop: tuple[str, ...] = ()) -> None:
        """
        @contract Аккуратно обновляет dialog_json (без падения диалога при сбое БД).
        @pre session_id существует; patch — небольшие служебные флаги UI (без ПДн).
        @post Флаги drop удалены, patch добавлен; ошибка записи только логируется.
        @param session_id Идентификатор сессии.
        @param patch Новые ключи состояния.
        @param drop Ключи, которые нужно удалить.
        @return None
        """
        try:
            dialog = dict(self._repository.get_dialog(session_id))
            for key in drop:
                dialog.pop(key, None)
            dialog.update(patch)
            self._repository.set_dialog(session_id, dialog or None)
        except Exception as exc:  # noqa: BLE001 — UI-флаг не должен ронять диалог
            _LOG.warning(block("channels.ui_flow", "_merge_dialog", "WARN", f"{type(exc).__name__}"))
