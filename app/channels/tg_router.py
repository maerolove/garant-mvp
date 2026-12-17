# MODULE: channels.tg_router
# PURPOSE: Telegram update -> тот же DialogEngine (канал tg), ответы в чат; дедуп по update_id.
# CONTRACT: никакой отдельной бизнес-логики: шаги диалога, согласие, ИНН и анкета — из engine.
#           chat_id в БД/логах только как HMAC; тексты сообщений не логируются.
# DEPENDENCIES: app.core.dialog.engine, app.db.repositories, app.channels.tg_client, app.core.profile
# GRACE-MARKUP: v21.0
"""Адаптер Telegram: транспорт + персистентность, решения принимает DialogEngine."""

from __future__ import annotations

from typing import Any

from app.channels.build_flow import BuildOutcome, build_caption
from app.channels.channel_flow import PROFILE_COMMANDS, ProfileFlow, profile_command
from app.channels.tg_client import TgApiError, TgClient
from app.channels.ui import UiMessage, to_tg_markup
from app.channels.ui_flow import UiFlow
from app.config import Settings
from app.core.hashing import hash_ref, short
from app.core.log import block, get_logger
from app.core.profile.service import ProfileService
from app.db.repositories import Repository

_LOG = get_logger("tg_router")

_CHANNEL = "tg"


class TgUpdateRouter:
    """
    @class TgUpdateRouter
    @contract Обрабатывает один Telegram-update ровно один раз и отправляет ответы пользователю.
    @dependencies DialogEngine, Repository, TgClient, Settings, ProfileService
    @grace-markup v21.0
    """

    def __init__(
        self,
        *,
        engine: Any,
        repository: Repository,
        client: TgClient,
        settings: Settings,
        profiles: ProfileService | None = None,
        docgen: Any | None = None,
        assistant: Any | None = None,
    ) -> None:
        self._engine = engine
        self._repository = repository
        self._client = client
        self._settings = settings
        self._profiles = profiles
        self._docgen = docgen
        self._flow = ProfileFlow(
            engine=engine,
            repository=repository,
            settings=settings,
            send_replies=self._send,
            profiles=profiles,
            docgen=docgen,
            send_file=self._send_file_attachment,
        )
        self._ui = UiFlow(
            engine=engine,
            repository=repository,
            settings=settings,
            flow=self._flow,
            profiles=profiles,
            assistant=assistant,
        )

    async def handle_update(self, update: dict[str, Any]) -> dict[str, Any]:
        """
        @contract Обрабатывает один update Telegram.
        @pre update — объект из getUpdates.
        @post Новое текстовое сообщение даёт один шаг FSM и один ответ; повторный update_id — skip.
        @param update Апдейт Telegram.
        @return dict[str, Any]: {"ok": True, "duplicate"|"ignored"|"state"}.
        @throws ValueError если update не объект.
        @belief [INVARIANT: idempotency] побочные эффекты только после вставки update_id в events.
        """
        if not isinstance(update, dict):
            raise ValueError("update must be an object")
        update_id = update.get("update_id")
        key = f"tg:{update_id}" if update_id is not None else f"tg:{short(str(hash(str(update))))}"
        if not self._repository.register_update(key):
            _LOG.info(block("tg_router", "handle_update", "SKIP", f"duplicate update={short(key)}"))
            return {"ok": True, "duplicate": True}
        callback_parsed = self._parse_callback(update)
        if callback_parsed is not None:
            chat_id, data, callback_id = callback_parsed
            chat_hash = hash_ref(_CHANNEL, chat_id, self._settings.hash_key)
            _LOG.info(
                block(
                    "tg_router",
                    "handle_update",
                    "START",
                    f"update={short(key)} callback_len={len(data)}",
                )
            )
            state = await self._dispatch_callback(chat_id, data, callback_id, chat_hash)
            return {"ok": True, "state": state}
        parsed = self._parse(update)
        if parsed is None:
            return {"ok": True, "ignored": True}
        chat_id, text = parsed
        chat_hash = hash_ref(_CHANNEL, chat_id, self._settings.hash_key)
        _LOG.info(
            block("tg_router", "handle_update", "START", f"update={short(key)} chars={len(text)}")
        )
        state = await self._dispatch(chat_id, text, chat_hash)
        return {"ok": True, "state": state}

    async def _dispatch(self, chat_id: int, text: str, chat_hash: str) -> str:
        """
        @contract Выполняет шаг FSM и отправляет ответы в Telegram.
        @pre chat_id валиден; chat_hash получен из hash_ref.
        @post Состояние/согласие/организация/ответы сохранены; состояние возвращено.
        @param chat_id Идентификатор чата Telegram (в логи не попадает).
        @param text Текст сообщения пользователя.
        @param chat_hash HMAC-псевдоним чата.
        @return Итоговое состояние сессии.
        @throws ничего: ошибки отправки логируются и прерывают цепочку ответов.
        @belief [INVARIANT: same_engine] поведение совпадает с MAX-каналом (общий DialogEngine).
        """
        session = self._repository.get_or_create_session(_CHANNEL, chat_hash)
        has_consent = self._repository.has_consent(session.id, self._engine.consent_version)
        command = profile_command(text)
        if command in PROFILE_COMMANDS:
            return await self._flow.handle_profile_command(session, command, has_consent, chat_id, chat_hash)
        dialog = self._repository.get_dialog(session.id)
        sys_result = self._ui.handle_system_command(session, text, chat_hash, has_consent, dialog)
        if sys_result is not None:
            state, messages = sys_result
            await self._send_messages(chat_id, messages)
            _LOG.info(
                block(
                    "tg_router",
                    "_dispatch",
                    "CMD",
                    f"session={session.id[:12]} state={state} reply={len(messages)}",
                )
            )
            return state
        if dialog.get("import") or dialog.get("delete"):
            return await self._flow.handle_profile_dialog(session, text, chat_id, chat_hash, dialog)
        ai_messages = await self._ui.maybe_ai_messages(session, text, has_consent, dialog)
        if ai_messages is not None:
            await self._send_messages(chat_id, ai_messages)
            _LOG.info(block("tg_router", "_dispatch", "AI", f"session={session.id[:12]} state={session.state}"))
            return session.state
        org = self._repository.get_org_profile(session.id)
        answers = self._repository.get_answers(session.id)
        profile = self._profiles.by_chat_ref(chat_hash) if self._profiles is not None else None
        result = await self._engine.handle_text(
            session,
            text,
            has_consent=has_consent,
            org=org,
            answers=answers,
            profile=profile,
        )
        state, outcome = await self._apply(session, result, chat_hash)
        replies = list(result.replies)
        build_artifact: BuildOutcome | None = None
        if outcome:
            if replies:
                replies[-1] = f"{replies[-1]}\n\n{outcome.text}"
            else:
                replies.append(outcome.text)
            if outcome.ok and outcome.content:
                build_artifact = outcome
        messages = self._ui.decorate(session, state, replies, has_consent=has_consent)
        await self._send_messages(chat_id, messages)
        if build_artifact is not None:
            await self._send_file_attachment(
                chat_id,
                build_artifact.filename,
                build_artifact.content,
                build_caption(build_artifact),
            )
        _LOG.info(
            block("tg_router", "_dispatch", "END", f"session={session.id[:12]} state={session.state}->{state}")
        )
        return state

    async def _dispatch_callback(self, chat_id: int, data: str, callback_id: str, chat_hash: str) -> str:
        """
        @contract Обрабатывает callback_query Telegram (кнопки меню/анкеты).
        @pre chat_id валиден; data — callback_data (≤64 байт); callback_id может быть пустым.
        @post Ответ отправлен новым сообщением (с inline-кнопками), answerCallbackQuery вызван (ошибки
              глотаются); a:<qid>:<value> двигает FSM так же, как текстовый ответ.
        @param chat_id Идентификатор чата TG.
        @param data Callback-данные.
        @param callback_id Идентификатор callback_query.
        @param chat_hash HMAC чата.
        @return Итоговое состояние сессии.
        @belief [INVARIANT: callback_no_crash] 400 «query is too old» и ошибки edit/answer не роняют шаг.
        """
        session = self._repository.get_or_create_session(_CHANNEL, chat_hash)
        has_consent = self._repository.has_consent(session.id, self._engine.consent_version)
        if data.startswith("m:"):
            state, messages, notification = await self._ui.handle_menu_callback(
                session, data, chat_hash, has_consent
            )
            await self._send_messages(chat_id, messages)
            await self._answer_callback(callback_id, notification)
            _LOG.info(block("tg_router", "_dispatch_callback", "END", f"kind=m state={state}"))
            return state
        action_text, notification = self._ui.callback_to_text(session, data, has_consent)
        if action_text is None:
            await self._answer_callback(callback_id, notification)
            return session.state
        state = await self._dispatch(chat_id, action_text, chat_hash)
        await self._answer_callback(callback_id, notification)
        _LOG.info(block("tg_router", "_dispatch_callback", "END", f"kind=text state={state}"))
        return state

    async def _answer_callback(self, callback_id: str, notification: str | None) -> None:
        """@contract Безопасный answerCallbackQuery (метод может отсутствовать у фейков/старых клиентов)."""
        if not callback_id:
            return
        answer = getattr(self._client, "answer_callback_query", None)
        if not callable(answer):
            return
        try:
            await answer(callback_id, notification)
        except Exception as exc:  # noqa: BLE001 — ошибка ответа на callback не роняет диалог
            _LOG.warning(block("tg_router", "_answer_callback", "WARN", f"{type(exc).__name__}"))

    async def _send_file_attachment(
        self,
        chat_id: int,
        filename: str,
        content: bytes,
        caption: str,
    ) -> None:
        """
        @contract Отправляет документ в чат Telegram (ZIP комплекта / зашифрованный профиль).
        @pre chat_id валиден; filename/content непустые; caption — подпись.
        @post Документ отправлен; при ошибке API/сети или отсутствии метода — WARN без падения
              (фолбэк: текст со ссылкой уже отправлен).
        @param chat_id Чат Telegram.
        @param filename Имя файла.
        @param content Байты файла.
        @param caption Подпись к документу.
        @return None
        @belief [INVARIANT] ошибка отправки файла не роняет сборку/экспорт профиля.
        """
        send_document = getattr(self._client, "send_document", None)
        if not callable(send_document):
            return
        try:
            await send_document(chat_id, filename, content, caption=caption)
        except TgApiError as exc:
            _LOG.warning(
                block(
                    "tg_router",
                    "_send_file_attachment",
                    "WARN",
                    f"document send failed status={exc.status} bytes={len(content)}",
                )
            )
        except Exception as exc:  # noqa: BLE001 — фолбэк на текст со ссылкой
            _LOG.warning(
                block(
                    "tg_router",
                    "_send_file_attachment",
                    "WARN",
                    f"{type(exc).__name__} bytes={len(content)}",
                )
            )

    async def _send_messages(self, chat_id: int, messages: list[UiMessage]) -> None:
        """
        @contract Отправляет UiMessage в Telegram (inline-клавиатура через reply_markup).
        @pre chat_id валиден; без кнопок вызов send_message прежний (2 аргумента).
        @post Все сообщения отправлены либо цепочка оборвана на первой ошибке API.
        @param chat_id Идентификатор чата.
        @param messages Сообщения с кнопками.
        @return None
        @belief [INVARIANT] payload кнопок ≤64 байт (иначе кнопка пропускается в to_tg_markup).
        """
        if not messages:
            return
        try:
            await self._client.send_chat_action(chat_id)
        except TgApiError:
            pass
        for message in messages:
            try:
                markup = to_tg_markup(message.rows) if message.rows else None
                if markup:
                    await self._client.send_message(chat_id, message.text, reply_markup=markup)
                else:
                    await self._client.send_message(chat_id, message.text)
            except TgApiError as exc:
                _LOG.error(block("tg_router", "_send_messages", "ERROR", f"send failed status={exc.status}"))
                break

    @staticmethod
    def _parse_callback(update: dict[str, Any]) -> tuple[int, str, str] | None:
        """
        @contract Извлекает (chat_id, data, callback_id) из callback_query Telegram.
        @pre update — объект апдейта getUpdates.
        @post None, если callback_query отсутствует/без chat_id; иначе данные и id.
        @param update Апдейт Telegram.
        @return tuple[int, str, str] | None
        @belief [INVARIANT] chat_id берётся из message.chat.id, иначе из from.id.
        """
        callback = update.get("callback_query")
        if not isinstance(callback, dict):
            return None
        data = str(callback.get("data") or "")
        callback_id = str(callback.get("id") or "")
        message = callback.get("message")
        chat_id: Any = None
        if isinstance(message, dict) and isinstance(message.get("chat"), dict):
            chat_id = message["chat"].get("id")
        if chat_id is None and isinstance(callback.get("from"), dict):
            chat_id = callback["from"].get("id")
        if not isinstance(chat_id, int):
            return None
        return chat_id, data, callback_id

    async def _apply(self, session: Any, result: Any, chat_hash: str) -> tuple[str, BuildOutcome | None]:
        """
        @contract Применяет намерения движка к БД (состояние, согласие, организация, ответы, профиль).
        @pre result получен из engine.handle_text.
        @post БД отражает новое состояние; при profile_save сохраняется профиль клиента
              и выполняется сборка комплекта (B6) через общий ProfileFlow.
        @param session Снимок сессии.
        @param result DialogResult.
        @param chat_hash HMAC-псевдоним чата (ключ профиля).
        @return (итоговое состояние сессии, BuildOutcome сборки либо None).
        @belief [INVARIANT] порядок применения совпадает с MAX-роутером.
        @belief [INVARIANT: build_idempotent] повторное подтверждение не запускает вторую сборку.
        """
        if result.clear_answers or result.state != session.state:
            self._repository.set_state(session.id, result.state, clear_answers=result.clear_answers)
        if result.record_consent:
            self._repository.add_consent(session.id, self._engine.consent_version, "", "")
        self._apply_org(session.id, result.org_update)
        if result.answers_replace is not None:
            self._repository.replace_answers(session.id, result.answers_replace)
        elif result.answers_set or result.answers_unset:
            self._repository.merge_answers(session.id, result.answers_set, result.answers_unset)
        if not result.profile_save:
            return result.state, None
        self._flow.save_profile(session, chat_hash)
        return "build", await self._flow.build_after_profile(session)

    def _apply_org(self, session_id: str, update: Any) -> None:
        """
        @contract Применяет намерение движка по организации.
        @pre update — OrgUpdate | None.
        @post save/confirm/clear отражаются в org_profiles.
        @param session_id Идентификатор сессии.
        @param update Намерение движка.
        @belief [INVARIANT] ИНН хранится только как публичное поле организации + HMAC.
        """
        if update is None:
            return
        if update.action == "save" and update.org is not None:
            inn_hash = hash_ref("inn", update.org.inn, self._settings.hash_key) if update.org.inn else ""
            self._repository.save_org_profile(session_id, update.org, inn_hash=inn_hash, confirmed=False)
        elif update.action == "confirm":
            self._repository.confirm_org_profile(session_id)
        elif update.action == "clear":
            self._repository.clear_org_profile(session_id)

    async def _send(self, chat_id: int, replies: tuple[str, ...]) -> None:
        """
        @contract Отправляет ответы в Telegram, останавливаясь на первой ошибке API.
        @pre chat_id валиден.
        @post Индикатор «печатает» и все сообщения отправлены либо цепочка оборвана.
        @param chat_id Идентификатор чата.
        @param replies Тексты ответов.
        @belief [INVARIANT] текст в лог не пишется, только статус ошибки.
        """
        if not replies:
            return
        try:
            await self._client.send_chat_action(chat_id)
        except TgApiError:
            pass
        for reply in replies:
            try:
                await self._client.send_message(chat_id, reply)
            except TgApiError as exc:
                _LOG.error(block("tg_router", "_send", "ERROR", f"send failed status={exc.status}"))
                break

    @staticmethod
    def _parse(update: dict[str, Any]) -> tuple[int, str] | None:
        """
        @contract Извлекает (chat_id, text) из update Telegram.
        @pre update — объект апдейта.
        @post Поддерживаются message/edited_message с непустым text; прочее -> None.
        @param update Апдейт.
        @return tuple[int, str] | None
        @belief [INVARIANT] вложения и стикеры без text игнорируются (диалог — текстовый).
        """
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            return None
        chat = message.get("chat")
        text = message.get("text")
        if not isinstance(chat, dict) or not isinstance(text, str) or not text.strip():
            return None
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return None
        return chat_id, text.strip()
