# MODULE: channels.max_router
# PURPOSE: Приём update из MAX -> выбор сессии -> шаг FSM -> ответы в чат (только транспорт).
# CONTRACT: handle_update(payload) обрабатывает апдейт РОВНО ОДИН РАЗ (идемпотентность по update_id);
#           нетекстовые и служебные апдейты игнорируются; chat_id сохраняется/логируется только хешем.
#           Команды профиля/импорт/удаление/сборка — в общем channels.channel_flow (один код для MAX и TG).
# DEPENDENCIES: app.core.dialog.engine, app.db.repositories, app.channels.max_client,
#               app.channels.channel_flow, app.core.hashing
# GRACE-MARKUP: v21.0
"""Маршрутизатор апдейтов MAX. Транспорт и дедупликация; бизнес-логика — в DialogEngine/ProfileFlow."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from app.channels.build_flow import BuildOutcome, build_caption
from app.channels.channel_flow import PROFILE_COMMANDS, ProfileFlow, profile_command
from app.channels.max_client import MaxApiError, MaxClient
from app.channels.ui import UiMessage, to_max_buttons
from app.channels.ui_flow import UiFlow
from app.config import Settings
from app.core.dialog.engine import DialogEngine, OrgUpdate
from app.core.hashing import hash_ref, short
from app.core.log import block, get_logger
from app.core.profile.service import ProfileService
from app.db.repositories import Repository

_LOG = get_logger("max_router")

_CHANNEL = "max"


class MaxUpdateRouter:
    """
    @class MaxUpdateRouter
    @contract Связывает MAX-транспорт с FSM: дедуплицирует апдейт, применяет состояние,
              отправляет тексты ответов. Не хранит состояние между вызовами.
    @dependencies DialogEngine, Repository, MaxClient, Settings, ProfileFlow
    @grace-markup v21.0
    """

    def __init__(
        self,
        *,
        engine: DialogEngine,
        repository: Repository,
        client: MaxClient,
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
            send_replies=self._send_replies,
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

    async def handle_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        """
        @contract Обрабатывает один апдейт MAX и возвращает краткий итог для лога/ответа webhook.
        @pre payload — JSON-объект апдейта; Repository подключён.
        @post Новый message-апдейт приводит к одному шагу FSM и <=2 отправкам;
              повторный апдейт с тем же update_id возвращает {"duplicate": True} без действий.
        @param payload Тело апдейта MAX.
        @return dict[str, Any]: {"ok": True, "duplicate"|"ignored"|"state", ...}
        @throws ValueError если payload не является объектом.
        @belief [INVARIANT: idempotency] побочные эффекты возможны только после успешной вставки update_id.
        """
        if not isinstance(payload, dict):
            raise ValueError("update payload must be an object")
        update_id = self._extract_update_id(payload)
        if not self._repository.register_update(update_id):
            _LOG.info(block("max_router", "handle_update", "SKIP", f"duplicate update={short(update_id)}"))
            return {"ok": True, "duplicate": True}

        if str(payload.get("update_type") or payload.get("type") or "") == "message_callback":
            return await self._handle_callback_update(payload, update_id)

        parsed = self._parse_message(payload)
        if parsed is None:
            _LOG.info(block("max_router", "handle_update", "SKIP", "not a text message"))
            return {"ok": True, "ignored": True}

        chat_ref, text = parsed
        chat_hash = hash_ref(_CHANNEL, chat_ref, self._settings.hash_key)
        _LOG.info(
            block(
                "max_router",
                "handle_update",
                "START",
                f"update={short(update_id)} chat={short(chat_hash, 8)} chars={len(text)}",
            )
        )
        state = await self._dispatch_message(chat_ref, text, chat_hash)
        return {"ok": True, "state": state}

    async def _handle_callback_update(self, payload: dict[str, Any], update_id: str) -> dict[str, Any]:
        """
        @contract Обрабатывает message_callback MAX (нажатие inline-кнопки).
        @pre payload содержит callback {callback_id,payload,timestamp}; message может быть null.
        @post Если чат не извлечён из message — апдейт игнорируется (200, без действий);
              иначе callback обрабатывается и сообщение/уведомление отправляется через answer_callback.
        @param payload Тело апдейта MAX.
        @param update_id Ключ дедупликации (callback_id+timestamp).
        @return dict[str, Any] {"ok": True, "state"|"ignored"}
        @belief [INVARIANT] message=null не роняет обработчик: логируем и отвечаем 200 ignored.
        """
        message = payload.get("message")
        chat_ref = self._chat_ref(message) if isinstance(message, dict) else None
        if chat_ref is None:
            _LOG.info(block("max_router", "_handle_callback_update", "SKIP", "callback without chat"))
            return {"ok": True, "ignored": True}
        chat_hash = hash_ref(_CHANNEL, chat_ref, self._settings.hash_key)
        callback = payload.get("callback") if isinstance(payload.get("callback"), dict) else {}
        data = str(callback.get("payload") or "")
        _LOG.info(
            block(
                "max_router",
                "handle_update",
                "START",
                f"update={short(update_id)} chat={short(chat_hash, 8)} callback_len={len(data)}",
            )
        )
        state = await self._dispatch_callback(chat_ref, payload, chat_hash)
        return {"ok": True, "state": state}

    async def _dispatch_callback(self, chat_ref: str | int, payload: dict[str, Any], chat_hash: str) -> str:
        """
        @contract Обрабатывает нажатие кнопки MAX: m:* — меню/ИИ, прочие — текст для движка.
        @pre chat_ref валиден; callback.payload — короткая строка; callback_id может быть пустым.
        @post Ответ отправлен новым сообщением с кнопками; answer_callback вызван (ошибки глотаются).
        @param chat_ref Чат для ответа.
        @param payload Апдейт message_callback.
        @param chat_hash HMAC чата.
        @return Итоговое состояние сессии.
        @belief [INVARIANT] a:<qid>:<value> двигает FSM так же, как текстовый ответ value.
        """
        callback = payload.get("callback") if isinstance(payload.get("callback"), dict) else {}
        callback_id = str(callback.get("callback_id") or "")
        data = str(callback.get("payload") or "")
        session = self._repository.get_or_create_session(_CHANNEL, chat_hash)
        has_consent = self._repository.has_consent(session.id, self._engine.consent_version)
        if data.startswith("m:"):
            state, messages, notification = await self._ui.handle_menu_callback(
                session, data, chat_hash, has_consent
            )
            await self._send_ui(chat_ref, messages)
            await self._answer_callback(callback_id, notification)
            self._log_callback(chat_hash, data, state)
            return state
        action_text, notification = self._ui.callback_to_text(session, data, has_consent)
        if action_text is None:
            await self._answer_callback(callback_id, notification)
            self._log_callback(chat_hash, data, session.state)
            return session.state
        state = await self._dispatch_message(chat_ref, action_text, chat_hash)
        await self._answer_callback(callback_id, notification)
        self._log_callback(chat_hash, data, state)
        return state

    @staticmethod
    def _log_callback(chat_hash: str, data: str, state: str) -> None:
        """@contract Лог итога callback: префикс payload и состояние (без текста и id)."""
        prefix = data.split(":", 1)[0][:8]
        _LOG.info(
            block(
                "max_router",
                "_dispatch_callback",
                "END",
                f"chat={short(chat_hash, 8)} kind={prefix} state={state}",
            )
        )

    async def _answer_callback(self, callback_id: str, notification: str | None) -> None:
        """@contract Безопасный ответ на callback MAX (ошибка не прерывает шаг)."""
        if not callback_id:
            return
        try:
            await self._client.answer_callback(callback_id, notification=notification)
        except Exception as exc:  # noqa: BLE001 — answer_callback не должен ронять диалог
            _LOG.warning(block("max_router", "_answer_callback", "WARN", f"{type(exc).__name__}"))

    async def _send_ui(self, chat_ref: str | int, messages: list[UiMessage]) -> None:
        """
        @contract Отправляет UiMessage по порядку (кнопки → attachments MAX), останавливаясь на ошибке.
        @pre chat_ref валиден; messages получены из UiFlow.
        @post Без кнопок вызов send_message прежний (2 аргумента) — совместимо со старыми моками.
        @param chat_ref Чат MAX.
        @param messages Сообщения с кнопками.
        @return None
        """
        for message in messages:
            try:
                if message.rows:
                    await self._client.send_message(chat_ref, message.text, buttons=to_max_buttons(message.rows))
                else:
                    await self._client.send_message(chat_ref, message.text)
            except MaxApiError as exc:
                _LOG.error(block("max_router", "_send_ui", "ERROR", f"send failed status={exc.status}"))
                break

    async def _dispatch_message(self, chat_ref: str | int, text: str, chat_hash: str) -> str:
        """
        @contract Выполняет один шаг FSM, применяет намерения движка и отправляет ответы.
        @pre chat_ref валиден; chat_hash получен из hash_ref (открытый chat_id в БД не пишется).
        @post Состояние сессии, согласие и организация сохранены; при ошибке отправки
              остальные ответы не отправляются.
        @param chat_ref Идентификатор чата для API (в логи не попадает).
        @param text Текст сообщения пользователя.
        @param chat_hash HMAC-псевдоним чата.
        @return Итоговое состояние сессии.
        @throws MaxApiError не пробрасывается: ошибка отправки логируется и обрывает цепочку ответов.
        @belief [INVARIANT: consent_gate] согласие проверяется по таблице consents, а не по тексту.
        @belief [INVARIANT] ИНН в ответы/логи не попадает: в БД — org_profiles.org_json и inn_hash.
        """
        session = self._repository.get_or_create_session(_CHANNEL, chat_hash)
        has_consent = self._repository.has_consent(session.id, self._engine.consent_version)
        command = profile_command(text)
        if command in PROFILE_COMMANDS:
            return await self._flow.handle_profile_command(session, command, has_consent, chat_ref, chat_hash)

        dialog = self._repository.get_dialog(session.id)
        sys_result = self._ui.handle_system_command(session, text, chat_hash, has_consent, dialog)
        if sys_result is not None:
            state, messages = sys_result
            await self._send_ui(chat_ref, messages)
            _LOG.info(
                block(
                    "max_router",
                    "_dispatch_message",
                    "CMD",
                    f"session={session.id[:12]} state={state} reply={len(messages)}",
                )
            )
            return state
        if dialog.get("import") or dialog.get("delete"):
            return await self._flow.handle_profile_dialog(session, text, chat_ref, chat_hash, dialog)

        ai_messages = await self._ui.maybe_ai_messages(session, text, has_consent, dialog)
        if ai_messages is not None:
            await self._send_ui(chat_ref, ai_messages)
            _LOG.info(
                block("max_router", "_dispatch_message", "AI", f"session={session.id[:12]} state={session.state}")
            )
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

        if result.clear_answers or result.state != session.state:
            self._repository.set_state(
                session.id,
                result.state,
                clear_answers=result.clear_answers,
            )
        if result.record_consent:
            # Канал MAX не передаёт IP/UA клиента: в consents допустимы только пустые значения.
            self._repository.add_consent(session.id, self._engine.consent_version, "", "")
        self._apply_org_update(session.id, result.org_update)
        if result.answers_replace is not None:
            self._repository.replace_answers(session.id, result.answers_replace)
        elif result.answers_set or result.answers_unset:
            self._repository.merge_answers(session.id, result.answers_set, result.answers_unset)
        replies = list(result.replies)
        build_artifact: BuildOutcome | None = None
        if result.profile_save:
            self._flow.save_profile(session, chat_hash)
            state = "build"
            outcome = await self._flow.build_after_profile(session)
            if outcome:
                if replies:
                    replies[-1] = f"{replies[-1]}\n\n{outcome.text}"
                else:
                    replies = [outcome.text]
                if outcome.ok and outcome.content:
                    build_artifact = outcome
        else:
            state = result.state

        messages = self._ui.decorate(session, state, replies, has_consent=has_consent)
        await self._send_ui(chat_ref, messages)
        if build_artifact is not None:
            await self._send_file_attachment(
                chat_ref,
                build_artifact.filename,
                build_artifact.content,
                build_caption(build_artifact),
            )
        _LOG.info(
            block(
                "max_router",
                "_dispatch_message",
                "END",
                f"session={session.id[:12]} state={session.state}->{state} replies={len(messages)}",
            )
        )
        return state

    def _apply_org_update(self, session_id: str, update: OrgUpdate | None) -> None:
        """
        @contract Применяет намерение движка по организации сессии.
        @pre session_id существует; update получен из DialogResult.
        @post save -> upsert org_profiles (confirmed=0), confirm -> confirmed=1, clear -> строка удалена.
        @param session_id Идентификатор сессии.
        @param update Намерение движка или None (шаг не связан с организацией).
        @return None
        @throws sqlite3.Error при сбое записи (пробрасывается, чтобы не терять состояние молча).
        @belief [INVARIANT] inn_hash считается ключом сервиса и хранится рядом с публичными полями.
        """
        if update is None:
            return
        if update.action == "save" and update.org is not None:
            org = update.org
            inn_hash = hash_ref("inn", org.inn, self._settings.hash_key) if org.inn else ""
            self._repository.save_org_profile(session_id, org, inn_hash=inn_hash, confirmed=False)
        elif update.action == "confirm":
            self._repository.confirm_org_profile(session_id)
        elif update.action == "clear":
            self._repository.clear_org_profile(session_id)
        _LOG.info(block("max_router", "_apply_org_update", "END", f"action={update.action}"))

    async def _send_file_attachment(
        self,
        chat_ref: str | int,
        filename: str,
        content: bytes,
        caption: str,
    ) -> None:
        """
        @contract Отправляет файл в чат MAX (ZIP комплекта / зашифрованный профиль).
        @pre chat_ref валиден; filename/content непустые; caption — подпись.
        @post Файл отправлен; при ошибке API/сети или отсутствии метода — WARN без падения
              (фолбэк: текст со ссылкой уже отправлен отдельным сообщением).
        @param chat_ref Чат MAX.
        @param filename Имя файла.
        @param content Байты файла.
        @param caption Подпись к файлу.
        @return None
        @belief [INVARIANT] ошибка отправки файла не роняет сборку/экспорт профиля.
        """
        send_file = getattr(self._client, "send_file", None)
        if not callable(send_file):
            return
        try:
            await send_file(chat_ref, filename, content, caption=caption)
        except MaxApiError as exc:
            _LOG.warning(
                block(
                    "max_router",
                    "_send_file_attachment",
                    "WARN",
                    f"file send failed status={exc.status} bytes={len(content)}",
                )
            )
        except Exception as exc:  # noqa: BLE001 — фолбэк на текст со ссылкой
            _LOG.warning(
                block(
                    "max_router",
                    "_send_file_attachment",
                    "WARN",
                    f"{type(exc).__name__} bytes={len(content)}",
                )
            )

    async def _send_replies(self, chat_ref: str | int, replies: tuple[str, ...]) -> None:
        """
        @contract Отправляет тексты ответов по порядку, останавливаясь на первой ошибке API.
        @pre chat_ref валиден; replies — тексты из сценария/сервиса профиля.
        @post Все сообщения отправлены либо цепочка оборвана с ERROR в логе.
        @param chat_ref Идентификатор чата для API.
        @param replies Тексты ответов.
        @return None
        @belief [INVARIANT] в лог попадает только статус ошибки, без текста и chat_id.
        """
        for reply in replies:
            try:
                await self._client.send_message(chat_ref, reply)
            except MaxApiError as exc:
                _LOG.error(block("max_router", "_send_replies", "ERROR", f"send failed status={exc.status}"))
                break

    # --- разбор апдейта ---------------------------------------------------
    def update_key(self, payload: dict[str, Any]) -> str:
        """
        @contract Публичный идентификатор апдейта для дедупликации в очереди.
        @pre payload — объект апдейта MAX.
        @post Значение совпадает с тем, что будет записано в events при обработке.
        @param payload Тело апдейта.
        @return str
        @throws ValueError если payload не является объектом.
        @belief [INVARIANT] ключ очереди и ключ идемпотентности БД — одно и то же значение.
        """
        if not isinstance(payload, dict):
            raise ValueError("update payload must be an object")
        return self._extract_update_id(payload)

    @staticmethod
    def _extract_update_id(payload: dict[str, Any]) -> str:
        """
        @contract Возвращает устойчивый идентификатор апдейта для дедупликации.
        @pre payload — объект апдейта.
        @post Значение детерминировано для одного и того же тела запроса.
        @param payload Тело апдейта.
        @return строка вида `max:<id>`, `max:mid:<mid>` или `max:sha256:<digest>`.
        @belief [INVARIANT] разные апдейты не должны давать одинаковый id — иначе потеряем сообщение.
        @todo B2: использовать `update_id` из API, если он появится в контракте.
        """
        explicit = payload.get("update_id")
        if explicit not in (None, ""):
            return f"max:{explicit}"
        if str(payload.get("update_type") or payload.get("type") or "") == "message_callback":
            callback = payload.get("callback") if isinstance(payload.get("callback"), dict) else {}
            callback_id = str(callback.get("callback_id") or "")
            if callback_id:
                stamp = str(callback.get("timestamp") or "")
                return f"max:cb:{callback_id}:{stamp}"
        message = payload.get("message")
        if isinstance(message, dict):
            body = message.get("body")
            if isinstance(body, dict) and body.get("mid"):
                return f"max:mid:{body['mid']}"
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return f"max:sha256:{digest}"

    @staticmethod
    def _parse_message(payload: dict[str, Any]) -> tuple[str | int, str] | None:
        """
        @contract Извлекает (chat_ref, text) из апдейта MAX либо возвращает None.
        @pre payload — объект апдейта.
        @post bot_started трактуется как /start; вложения без текста считаются неинформативными (None).
        @param payload Тело апдейта.
        @return (chat_ref, text) или None.
        @belief [PRECONDITION] chat_ref берётся из recipient.chat_id, иначе sender.user_id (личный диалог).
        @belief [INVARIANT] bot_started по доке MAX не содержит message: chat_id и user — на верхнем уровне,
                  поэтому update_type проверяется ДО требования message.
        """
        update_type = str(payload.get("update_type") or payload.get("type") or "")
        message = payload.get("message")
        if update_type == "bot_started":
            # Нажатие «Начать» в MAX: chat_id/user лежат в корне апдейта, message отсутствует.
            chat_ref: Any = payload.get("chat_id")
            if chat_ref in (None, ""):
                user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
                chat_ref = user.get("user_id") if user else None
            if chat_ref in (None, "") and isinstance(message, dict):
                # Обратная совместимость: bot_started с вложенным message (старый формат/моки).
                chat_ref = MaxUpdateRouter._chat_ref(message)
            if chat_ref in (None, ""):
                return None
            return chat_ref, "/start"
        if not isinstance(message, dict):
            return None
        chat_ref = MaxUpdateRouter._chat_ref(message)
        if chat_ref is None:
            return None
        body = message.get("body") if isinstance(message.get("body"), dict) else {}
        text = str(body.get("text") or "").strip()
        if not text:
            return None
        return chat_ref, text

    @staticmethod
    def _chat_ref(message: dict[str, Any]) -> str | int | None:
        """
        @contract Вычисляет идентификатор чата для ответа.
        @pre message — объект сообщения MAX.
        @post Возвращает recipient.chat_id, иначе sender.user_id, иначе None.
        @param message Объект сообщения из апдейта.
        @return str | int | None
        @belief [INVARIANT] идентификатор нужен только для отправки, в БД он не сохраняется.
        """
        recipient = message.get("recipient") if isinstance(message.get("recipient"), dict) else {}
        sender = message.get("sender") if isinstance(message.get("sender"), dict) else {}
        chat_ref = recipient.get("chat_id") if recipient else None
        if chat_ref in (None, ""):
            chat_ref = sender.get("user_id") if sender else None
        if chat_ref in (None, ""):
            return None
        return chat_ref
