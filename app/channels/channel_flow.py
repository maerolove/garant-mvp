# MODULE: channels.channel_flow
# PURPOSE: Канал-агностичная логика команд профиля (/profile, /profile_export, /profile_import,
#          /delete_profile), диалога импорта/удаления, сохранения профиля и сборки комплекта (B6).
# CONTRACT: Один код для MAX и Telegram: роутеры — только транспорт (парсинг апдейта, отправка ответа).
#           Профиль/докген необязательны: без них команды отвечают «профиля нет»/пропускают сборку.
#           Код экспорта/импорта не логируется; chat_ref — только HMAC; тексты берутся из engine.text().
# DEPENDENCIES: asyncio, app.core.profile.service, app.channels.build_flow, app.db.repositories
# GRACE-MARKUP: v21.0
"""Общий слой «один State — два канала»: команды профиля и служебные диалоги для MAX и TG."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable, Final

from app.channels.build_flow import BuildOutcome, build_outcome
from app.config import Settings
from app.core.log import block, get_logger
from app.core.profile.service import ProfileError, ProfileService
from app.db.repositories import Repository

_LOG = get_logger("channel_flow")

PROFILE_COMMANDS: Final[tuple[str, ...]] = ("/profile", "/profile_export", "/profile_import", "/delete_profile")
SYSTEM_COMMANDS: Final[tuple[str, ...]] = ("/help", "/menu", "/cancel")

Sender = Callable[[Any, tuple[str, ...]], Awaitable[None]]
SenderFile = Callable[[Any, str, bytes, str], Awaitable[None]]


class _SafeVars(dict):
    """@contract Словарь подстановок: отсутствующий плейсхолдер превращается в пустую строку."""

    def __missing__(self, key: str) -> str:  # noqa: D105 — тривиальная реализация
        return ""


def plain(text: str) -> str:
    """@contract Нижний регистр + схлопнутые пробелы для сравнения с токенами сценария."""
    return " ".join(str(text or "").lower().split())


def command_token(text: str) -> str:
    """
    @contract Выделяет командный токен из текста сообщения (первый токен, нижний регистр, без `@bot`).
    @pre text — произвольный текст (может быть пустым).
    @post Возвращает точный первый токен (например `/help`) либо '' для пустого текста.
    @param text Текст сообщения.
    @return str
    @belief [INVARIANT] `/helpful` не считается `/help`: сравнение идёт по целому токену.
    """
    stripped = str(text or "").strip()
    if not stripped:
        return ""
    return stripped.split()[0].lower().split("@", 1)[0]


def profile_command(text: str) -> str | None:
    """
    @contract Распознаёт команду профиля в сообщении (одинаково для MAX и TG).
    @pre text — произвольный текст (может быть пустым).
    @post Возвращает точную команду из PROFILE_COMMANDS (суффикс `@bot` отбрасывается) или None.
    @param text Текст сообщения.
    @return str | None
    @belief [INVARIANT] `/profile_export_more` не считается командой: сравнение по целому токену.
    """
    token = command_token(text)
    return token if token in PROFILE_COMMANDS else None


def _now_ts() -> str:
    """@contract Текущее UTC-время ISO-8601 (для служебного состояния диалога)."""
    return datetime.now(UTC).isoformat(timespec="seconds")


class ProfileFlow:
    """
    @class ProfileFlow
    @contract Канал-агностичный обработчик команд профиля, импорта/удаления и пост-сборочных шагов.
    @dependencies DialogEngine (тексты), Repository, ProfileService, DocGenService, sender-колбэк роутера
    @grace-markup v21.0
    """

    def __init__(
        self,
        *,
        engine: Any,
        repository: Repository,
        settings: Settings,
        send_replies: Sender,
        profiles: ProfileService | None = None,
        docgen: Any | None = None,
        send_file: SenderFile | None = None,
    ) -> None:
        self._engine = engine
        self._repository = repository
        self._settings = settings
        self._send = send_replies
        self._profiles = profiles
        self._docgen = docgen
        self._send_file = send_file

    # --- команды профиля --------------------------------------------------
    async def handle_profile_command(
        self,
        session: Any,
        command: str,
        has_consent: bool,
        chat_ref: str | int,
        chat_hash: str,
    ) -> str:
        """
        @contract Обрабатывает команды /profile, /profile_export, /profile_import, /delete_profile.
        @pre command входит в PROFILE_COMMANDS; сессия существует.
        @post Для каждой команды отправлен ответ; импорт/удаление переводят сессию в ожидание.
        @param session Снимок сессии.
        @param command Команда профиля.
        @param has_consent Принято ли согласие.
        @param chat_ref Чат для отправки ответов.
        @param chat_hash HMAC чата (ключ профиля).
        @return Текущее состояние сессии (не меняется).
        @throws ничего: ошибки сервиса превращаются в тексты сценария.
        @belief [INVARIANT: consent_gate] команды профиля без согласия не выполняются.
        @belief [INVARIANT] код экспорта живёт только в одном сообщении чата.
        """
        if not has_consent:
            await self._send(chat_ref, (self._engine.text("consent_repeat"),))
            return session.state
        if self._profiles is None:
            await self._send(chat_ref, (self._engine.text("profile_absent"),))
            return session.state

        card = self._profiles.by_chat_ref(chat_hash)
        if command == "/profile":
            await self._send(chat_ref, (self._profile_card_text(card),))
            return session.state
        if command == "/profile_export":
            text, filename, content = self._export_bundle(card)
            await self._send(chat_ref, (text,))
            if filename and content:
                await self._send_profile_file(chat_ref, filename, content)
            return session.state
        if command == "/profile_import":
            self._repository.set_dialog(session.id, {"import": {"step": "await_file", "at": _now_ts()}})
            await self._send(chat_ref, (self._engine.text("import_prompt"),))
            return session.state
        if command == "/delete_profile":
            await self._handle_delete_command(session, card, chat_ref)
            return session.state
        await self._send(chat_ref, (self._engine.text("profile_absent"),))
        return session.state

    def card_text(self, card: Any) -> str:
        """@contract Публичная обёртка над текстом карточки профиля (для UI-меню)."""
        return self._profile_card_text(card)

    def _profile_card_text(self, card: Any) -> str:
        """
        @contract Текст карточки профиля (или «профиля нет»).
        @pre card — ProfileCard | None.
        @post Возвращает текст сценария с публичными полями; ПДн не подставляются.
        @param card Карточка профиля.
        @return str
        @belief [INVARIANT] в карточке только название/ИНН/версия/дата/комплект.
        """
        if card is None:
            return self._engine.text("profile_absent")
        return self._engine.text("profile_card").format_map(
            _SafeVars(
                name=card.name,
                inn=card.inn or "________",
                version=str(card.version),
                date=card.updated_at[:10],
                docs=", ".join(card.docset) if card.docset else "________",
            )
        )

    def _export_bundle(self, card: Any) -> tuple[str, str, bytes]:
        """
        @contract Готовит текст экспорта (код + ссылка) и зашифрованный файл профиля для вложения.
        @pre card — ProfileCard | None; профиль существует.
        @post Возвращает (текст, имя файла, байты JSON); при отсутствии профиля/ошибке — (текст, '', b'').
        @param card Карточка профиля.
        @return tuple[str, str, bytes]
        @belief [INVARIANT] код не сохраняется ни в БД, ни в логах — только в тексте сообщения.
        @belief [INVARIANT] файл содержит только зашифрованный payload (schema/kdf/nonce/ciphertext/tag).
        """
        if card is None or self._profiles is None:
            return self._engine.text("profile_absent"), "", b""
        try:
            exported = self._profiles.export(card.client_id)
        except ProfileError as exc:
            _LOG.warning(block("channel_flow", "_export_bundle", "ERROR", f"export failed: {exc.code}"))
            return self._engine.text("export_failed").format_map(_SafeVars(reason=exc.code)), "", b""
        base = (self._settings.public_base_url or "").strip().rstrip("/")
        if exported.token:
            # Одноразовая ссылка /e/{token} без Bearer (B9): в чате не нужен API_TOKEN.
            url = f"{base}/e/{exported.token}" if base else f"/e/{exported.token}"
        else:
            url = f"{base}/profile/{card.client_id}/export" if base else f"/profile/{card.client_id}/export"
        text = self._engine.text("export_ready").format_map(
            _SafeVars(url=url, code=exported.code, filename=exported.filename)
        )
        content = json.dumps(dict(exported.payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        _LOG.info(
            block("channel_flow", "_export_bundle", "END", f"client={card.client_id[:12]} bytes={len(content)}")
        )
        return text, exported.filename, content

    def _export_text(self, card: Any) -> str:
        """@contract Совместимая обёртка: только текст экспорта (код + ссылка)."""
        return self._export_bundle(card)[0]

    async def _send_profile_file(self, chat_ref: str | int, filename: str, content: bytes) -> None:
        """
        @contract Отправляет зашифрованный файл профиля документом в чат (если канал это умеет).
        @pre filename/content непустые; self._send_file может быть None (тогда пропуск).
        @post Файл отправлен; ошибка канала не роняет команду — остаётся текст со ссылкой.
        @param chat_ref Чат для отправки.
        @param filename Имя файла garant-profile-*.json.
        @param content Зашифрованный JSON-файл профиля.
        @return None
        @belief [INVARIANT] код импорта в файл и подпись не попадают (он только в тексте сообщения).
        """
        if self._send_file is None:
            return
        caption = "Зашифрованный профиль ГАРАНТ. Код для импорта — в предыдущем сообщении."
        try:
            await self._send_file(chat_ref, filename, content, caption)
        except Exception as exc:  # noqa: BLE001 — фолбэк на ссылку: ошибка файла не ломает экспорт
            _LOG.warning(block("channel_flow", "_send_profile_file", "WARN", f"{type(exc).__name__}"))

    async def _handle_delete_command(self, session: Any, card: Any, chat_ref: str | int) -> None:
        """
        @contract Запрашивает подтверждение удаления профиля.
        @pre card — ProfileCard | None.
        @post Если профиля нет — сообщение «удалять нечего»; иначе сессия ждёт «да/нет».
        @param session Снимок сессии.
        @param card Карточка профиля.
        @param chat_ref Чат для ответа.
        @belief [INVARIANT: delete_needs_confirm] удаление без явного подтверждения невозможно.
        """
        if card is None:
            await self._send(chat_ref, (self._engine.text("delete_absent"),))
            return
        self._repository.set_dialog(session.id, {"delete": {"client_id": card.client_id}})
        await self._send(
            chat_ref,
            (self._engine.text("delete_confirm").format_map(_SafeVars(name=card.name)),),
        )

    # --- служебный диалог профиля -----------------------------------------
    async def handle_profile_dialog(
        self,
        session: Any,
        text: str,
        chat_ref: str | int,
        chat_hash: str,
        dialog: dict[str, Any],
    ) -> str:
        """
        @contract Ведёт служебный диалог профиля (импорт файла с кодом, подтверждение удаления).
        @pre dialog содержит секцию import или delete; сессия существует.
        @post Состояние диалога обновляется или очищается; ответы отправлены в чат.
        @param session Снимок сессии.
        @param text Ввод пользователя.
        @param chat_ref Чат для ответов (в БД не сохраняется).
        @param chat_hash HMAC чата.
        @param dialog Служебное состояние диалога.
        @return Текущее состояние FSM (служебный диалог его не меняет).
        @throws ничего: ошибки сервиса превращаются в тексты.
        @belief [INVARIANT] код импорта не хранится в dialog_json и не логируется.
        """
        if self._profiles is None:
            self._repository.set_dialog(session.id, None)
            return session.state
        delete_section = dialog.get("delete")
        if isinstance(delete_section, dict):
            return await self._finish_delete(session, text, chat_ref, delete_section)
        import_section = dialog.get("import")
        if not isinstance(import_section, dict):
            self._repository.set_dialog(session.id, None)
            return session.state
        step = str(import_section.get("step", ""))
        if step == "await_file":
            return await self._import_accept_file(session, text, chat_ref, import_section)
        if step == "await_code":
            return await self._import_submit_code(session, text, chat_ref, chat_hash, import_section)
        if step == "confirm":
            return await self._import_finish(session, text, chat_ref, chat_hash, import_section)
        self._repository.set_dialog(session.id, None)
        return session.state

    async def _finish_delete(
        self,
        session: Any,
        text: str,
        chat_ref: str | int,
        section: dict[str, Any],
    ) -> str:
        """
        @contract Завершает удаление профиля по подтверждению «да/нет».
        @pre section содержит client_id.
        @post «да» -> профиль удалён, аудит записан; «нет» -> отмена; иное -> повторный вопрос.
        @param session Снимок сессии.
        @param text Ввод пользователя.
        @param chat_ref Чат для ответа.
        @param section Состояние удаления.
        @return Состояние FSM.
        @belief [INVARIANT: audit_delete] факт удаления фиксируется в audit_log сервисом.
        """
        tokens = self._engine.profile_tokens
        normalized = plain(text)
        client_id = str(section.get("client_id", ""))
        if normalized in tokens.yes_tokens:
            deleted = self._profiles.delete(client_id) if self._profiles is not None else False
            self._repository.set_dialog(session.id, None)
            _LOG.info(block("channel_flow", "_finish_delete", "END", f"client={client_id[:12]} deleted={deleted}"))
            await self._send(chat_ref, (self._engine.text("delete_done" if deleted else "delete_absent"),))
            return session.state
        if normalized in tokens.no_tokens:
            self._repository.set_dialog(session.id, None)
            await self._send(chat_ref, (self._engine.text("import_cancelled"),))
            return session.state
        await self._send(chat_ref, (self._engine.text("delete_confirm"),))
        return session.state

    async def _import_accept_file(
        self,
        session: Any,
        text: str,
        chat_ref: str | int,
        section: dict[str, Any],
    ) -> str:
        """
        @contract Принимает JSON-файл профиля и создаёт тикет импорта.
        @pre Состояние диалога — await_file; text содержит JSON (вставка файла).
        @post Успех -> диалог ждёт код; иначе сообщение об ошибке, режим сохраняется.
        @param session Снимок сессии.
        @param text Ввод пользователя (JSON-текст).
        @param chat_ref Чат для ответа.
        @param section Состояние импорта.
        @return Состояние FSM.
        @throws ничего: ошибки валидации файла превращаются в текст.
        @belief [INVARIANT] файл больше PROFILE_MAX_FILE_BYTES не принимается даже в чате.
        """
        raw = text.strip()
        if not raw.startswith("{"):
            await self._send(chat_ref, (self._engine.text("import_prompt"),))
            return session.state
        try:
            ticket = self._profiles.begin_import(raw.encode("utf-8")) if self._profiles else None
        except ProfileError as exc:
            _LOG.warning(block("channel_flow", "_import_accept_file", "ERROR", f"import rejected: {exc.code}"))
            await self._send(
                chat_ref,
                (self._engine.text("import_error").format_map(_SafeVars(reason=exc.code)),),
            )
            return session.state
        self._repository.set_dialog(
            session.id,
            {"import": {"step": "await_code", "token": ticket.token if ticket else "", "at": _now_ts()}},
        )
        attempts = ticket.attempts_left if ticket else 0
        await self._send(
            chat_ref,
            (self._engine.text("import_code_prompt").format_map(_SafeVars(attempts=str(attempts))),),
        )
        return session.state

    async def _import_submit_code(
        self,
        session: Any,
        text: str,
        chat_ref: str | int,
        chat_hash: str,
        section: dict[str, Any],
    ) -> str:
        """
        @contract Проверяет код импорта и показывает diff (или остаток попыток).
        @pre Состояние диалога — await_code; ticket активен.
        @post Верный код -> шаг confirm с diff/конфликтом; неверный -> остаток попыток; иначе отказ.
        @param session Снимок сессии.
        @param text Введённый код (в логи не попадает).
        @param chat_ref Чат для ответа.
        @param chat_hash HMAC чата (для diff и конфликта привязки).
        @param section Состояние импорта.
        @return Состояние FSM.
        @belief [INVARIANT: code_not_logged] код нигде не сохраняется и не пишется в лог.
        """
        token = str(section.get("token", ""))
        if self._profiles is None:
            self._repository.set_dialog(session.id, None)
            return session.state
        try:
            ticket = await asyncio.to_thread(self._profiles.submit_code, token, text, chat_ref=chat_hash)
        except ProfileError as exc:
            return await self._import_code_error(session, chat_ref, exc)
        self._repository.set_dialog(
            session.id,
            {
                "import": {
                    "step": "confirm",
                    "token": token,
                    "conflict": ticket.conflict,
                    "at": _now_ts(),
                }
            },
        )
        await self._send(chat_ref, (self._import_diff_text(ticket),))
        return session.state

    async def _import_code_error(self, session: Any, chat_ref: str | int, exc: ProfileError) -> str:
        """
        @contract Сообщает об ошибке кода и обновляет/сбрасывает режим импорта.
        @pre exc получен из ProfileService.submit_code.
        @post bad_code -> режим сохраняется с остатком попыток; иначе режим очищается.
        @param session Снимок сессии.
        @param chat_ref Чат для ответа.
        @param exc Ошибка сервиса.
        @return Состояние FSM.
        @belief [INVARIANT] после исчерпания попыток требуется новый экспорт.
        """
        if exc.code == "bad_code":
            await self._send(
                chat_ref,
                (self._engine.text("import_bad_code").format_map(_SafeVars(attempts=str(exc.attempts_left))),),
            )
            return session.state
        self._repository.set_dialog(session.id, None)
        if exc.code == "attempts_exhausted":
            await self._send(chat_ref, (self._engine.text("import_exhausted"),))
            return session.state
        await self._send(
            chat_ref, (self._engine.text("import_error").format_map(_SafeVars(reason=exc.code)),)
        )
        return session.state

    def _import_diff_text(self, ticket: Any) -> str:
        """
        @contract Формирует текст показа diff после успешной проверки кода.
        @pre ticket.decoded заполнен сервисом.
        @post Возвращает текст с изменениями, «изменений нет» либо вопрос о привязке.
        @param ticket Тикет импорта.
        @return str
        @belief [INVARIANT] в diff показываются только ключи вопросов и значения allowlist.
        """
        inner = ticket.decoded or {}
        org = inner.get("org") or {}
        name = str(org.get("name_short") or org.get("name_full") or "________")
        version = str(ticket.profile_version)
        date = str(inner.get("created_at", ""))[:10] or "________"
        if ticket.conflict:
            return self._engine.text("import_conflict").format_map(_SafeVars(name=name))
        if not ticket.diff:
            return self._engine.text("import_no_changes")
        lines = "\n".join(f"- {key}: {old} → {new}" for key, (old, new) in ticket.diff.items())
        return self._engine.text("import_diff").format_map(
            _SafeVars(date=date, name=name, version=version, count=str(len(ticket.diff)), lines=lines)
        )

    async def _import_finish(
        self,
        session: Any,
        text: str,
        chat_ref: str | int,
        chat_hash: str,
        section: dict[str, Any],
    ) -> str:
        """
        @contract Применяет импорт как новую версию профиля по подтверждению «да/нет».
        @pre Состояние диалога — confirm; ticket активен.
        @post «да» -> версия +1 (с привязкой при конфликте), «нет» -> отмена, иное -> повтор вопроса.
        @param session Снимок сессии.
        @param text Ввод пользователя.
        @param chat_ref Чат для ответа.
        @param chat_hash HMAC чата.
        @param section Состояние импорта.
        @return Состояние FSM.
        @belief [INVARIANT: import_needs_confirm] без подтверждения содержимое не применяется.
        """
        tokens = self._engine.profile_tokens
        normalized = plain(text)
        token = str(section.get("token", ""))
        bind = bool(section.get("conflict"))
        if normalized in tokens.yes_tokens:
            if self._profiles is None:
                self._repository.set_dialog(session.id, None)
                return session.state
            try:
                card = await asyncio.to_thread(self._profiles.apply_import, token, chat_ref=chat_hash, bind=bind)
            except ProfileError as exc:
                self._repository.set_dialog(session.id, None)
                await self._send(
                    chat_ref, (self._engine.text("import_error").format_map(_SafeVars(reason=exc.code)),)
                )
                return session.state
            self._repository.set_dialog(session.id, None)
            _LOG.info(block("channel_flow", "_import_finish", "END", f"v={card.version}"))
            await self._send(
                chat_ref,
                (self._engine.text("import_applied").format_map(_SafeVars(version=str(card.version))),),
            )
            return session.state
        if normalized in tokens.no_tokens:
            self._repository.set_dialog(session.id, None)
            await self._send(chat_ref, (self._engine.text("import_cancelled"),))
            return session.state
        try:
            ticket = self._profiles.ticket(token) if self._profiles is not None else None
        except ProfileError as exc:
            self._repository.set_dialog(session.id, None)
            await self._send(
                chat_ref, (self._engine.text("import_error").format_map(_SafeVars(reason=exc.code)),)
            )
            return session.state
        await self._send(chat_ref, (self._import_diff_text(ticket),))
        return session.state

    # --- профиль/сборка после подтверждения анкеты ------------------------
    def save_profile(self, session: Any, chat_hash: str) -> None:
        """
        @contract Сохраняет профиль клиента после подтверждения анкеты.
        @pre Анкета подтверждена (все ответы есть), организация подтверждена.
        @post Профиль создан/обновлён; версия растёт только при изменении answers_hash.
        @param session Снимок сессии.
        @param chat_hash HMAC чата.
        @return None
        @throws ничего: сбой сохранения логируется и не ломает ответ пользователю.
        @belief [INVARIANT: version_on_change] повторное «подтвердить» не создаёт версию.
        @belief [INVARIANT] в профиль попадают только публичные поля и allowlist-ответы.
        """
        if self._profiles is None:
            return
        org = self._repository.get_org_profile(session.id)
        if org is None:
            _LOG.warning(block("channel_flow", "save_profile", "SKIP", "no confirmed org"))
            return
        answers = self._repository.get_answers(session.id)
        try:
            card = self._profiles.save(
                chat_ref=chat_hash,
                org=org.to_dict(),
                answers=answers,
                docset=list(self._engine.docset_snapshot(answers)),
                templates_version=self._settings.templates_version,
            )
        except Exception as exc:  # noqa: BLE001 — профиль не должен ломать выдачу
            _LOG.error(block("channel_flow", "save_profile", "ERROR", f"{type(exc).__name__}"))
            return
        _LOG.info(block("channel_flow", "save_profile", "END", f"client={card.client_id[:12]} v={card.version}"))

    async def build_after_profile(self, session: Any) -> BuildOutcome | None:
        """
        @contract Собирает комплект документов после подтверждения анкеты (B6) и возвращает BuildOutcome.
        @pre Профиль сохранён; сессия только что перешла в состояние build.
        @post При наличии docgen запускается ровно одна сборка (в threadpool, не блокируя loop);
              в dialog_json пишется метка {"build": {"at": ..., "ok": bool}}; повторный вызов с меткой
              сборку не запускает. BuildOutcome несёт текст, ZIP-байты и имя файла для вложения.
        @param session Снимок сессии.
        @return BuildOutcome | None (None — docgen не настроен/уже собирали).
        @throws ничего: ошибки сборки превращаются в BuildOutcome(ok=False), сбой метки — в лог.
        @belief [INVARIANT: build_idempotent] повторное «подтвердить» не создаёт второй ZIP.
        @belief [INVARIANT: link_not_consumed] ZIP-байты берутся из BuildResult, одноразовая ссылка жива.
        """
        if self._docgen is None:
            return None
        dialog = self._repository.get_dialog(session.id)
        if isinstance(dialog.get("build"), dict):
            return None
        org = self._repository.get_org_profile(session.id)
        answers = self._repository.get_answers(session.id)
        outcome = await asyncio.to_thread(
            build_outcome,
            self._docgen,
            self._engine,
            org.to_dict() if org is not None else {},
            answers,
            subject_kind="session",
            subject_id=session.id,
        )
        if outcome is None:
            return None
        dialog["build"] = {"at": _now_ts(), "ok": outcome.ok}
        try:
            self._repository.set_dialog(session.id, dialog)
        except Exception as exc:  # noqa: BLE001 — метка не должна ломать выдачу ссылки
            _LOG.error(block("channel_flow", "build_after_profile", "ERROR", f"{type(exc).__name__}"))
        return outcome
