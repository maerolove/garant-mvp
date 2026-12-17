# MODULE: channels.tg_client
# PURPOSE: Клиент Telegram Bot API (getMe/getUpdates/sendMessage/sendChatAction) на httpx.
# CONTRACT: токен передаётся только в URL запроса и никогда не логируется; тексты сообщений
#           и chat_id в логи не попадают. Long polling — timeout=25 c, общий таймаут 35 c,
#           одна повторная попытка при сетевой ошибке (5xx/таймаут).
# DEPENDENCIES: httpx, app.config
# GRACE-MARKUP: v21.0
"""Telegram Bot API: минимум методов для диалога. Без webhook — только long polling."""

from __future__ import annotations

import asyncio
import html
import json
import time
from typing import Any, Final

import httpx

from app.config import Settings
from app.core.hashing import hash_ref, short
from app.core.log import block, get_logger

_LOG = get_logger("tg_client")

_MAX_TEXT: Final[int] = 4000  # лимит Telegram 4096, оставляем запас
_RETRY_PAUSE_S: Final[float] = 1.0


class TgApiError(RuntimeError):
    """
    @class TgApiError
    @contract Ошибка Telegram API: метод, HTTP-статус и код описания, без токена и текста.
    @dependencies нет
    @grace-markup v21.0
    """

    def __init__(self, method: str, *, status: int | None = None, description: str = "") -> None:
        super().__init__(f"telegram {method} failed status={status} description={description[:80]}")
        self.method = method
        self.status = status
        self.description = description


class TgClient:
    """
    @class TgClient
    @contract Один httpx.AsyncClient на процесс; методы возвращают данные Telegram без обёрток.
    @dependencies httpx, Settings
    @grace-markup v21.0
    """

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        """
        @contract Лениво создаёт httpx.AsyncClient с таймаутом TG_HTTP_TIMEOUT_S.
        @pre Токен задан в ENV; base_url содержит токен (не логируется).
        @post Клиент переиспользуется до aclose().
        @return httpx.AsyncClient
        @belief [INVARIANT] в логи не попадает ни URL (содержит токен), ни тело запроса.
        """
        if self._client is None:
            timeout = httpx.Timeout(self._settings.tg_http_timeout_s, connect=10.0)
            self._client = httpx.AsyncClient(timeout=timeout, transport=self._transport)
        return self._client

    async def aclose(self) -> None:
        """@contract Закрывает HTTP-клиент; повторный вызов безопасен."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _call(self, method: str, payload: dict[str, Any], *, retry: bool = True) -> dict[str, Any]:
        """
        @contract Выполняет вызов метода Telegram Bot API (с одной повторной попыткой по умолчанию).
        @pre method — имя метода без слэшей; токен задан.
        @post Возвращает поле `result` ответа (dict); при ошибке API — TgApiError.
        @param method Метод API.
        @param payload JSON-тело запроса.
        @param retry Повторять ли запрос при сетевой ошибке (для long polling — False,
               иначе повтор дублирует уже зарегистрированный long-poll и Telegram отвечает 409).
        @return dict[str, Any]
        @throws TgApiError при 4xx/5xx после повтора.
        @belief [INVARIANT] в логах только имя метода, статус и длительность.
        @belief [INVARIANT: single_long_poll] getUpdates не ретраится: дубль запроса даёт 409 Conflict.
        """
        token = self._settings.telegram_bot_token.strip()
        if not token:
            raise TgApiError(method, description="token_absent")
        url = f"{self._settings.tg_api_base.rstrip('/')}/bot{token}/{method}"
        started = time.perf_counter()
        last_error = "unknown"
        attempts = 2 if retry else 1
        for attempt in range(1, attempts + 1):
            try:
                response = await self._http().post(url, json=payload)
            except httpx.HTTPError as exc:
                last_error = type(exc).__name__
                _LOG.warning(block("tg_client", "_call", "RETRY", f"method={method} attempt={attempt} {last_error}"))
                if attempt == attempts:
                    raise TgApiError(method, description=last_error) from None
                await asyncio.sleep(_RETRY_PAUSE_S)
                continue
            body = _json_or_empty(response)
            if response.status_code >= 400 or not body.get("ok", False):
                description = str(body.get("description", ""))
                _LOG.error(
                    block("tg_client", "_call", "ERROR", f"method={method} status={response.status_code}")
                )
                raise TgApiError(method, status=response.status_code, description=description)
            _LOG.debug(
                block(
                    "tg_client",
                    "_call",
                    "END",
                    f"method={method} elapsed_ms={int((time.perf_counter() - started) * 1000)}",
                )
            )
            result = body.get("result", {})
            return result if isinstance(result, dict) else {"value": result}
        raise TgApiError(method, description=last_error)

    async def get_me(self) -> dict[str, Any]:
        """
        @contract getMe — проверка токена и прав бота.
        @pre Токен задан.
        @post Побочных эффектов нет.
        @return dict с полями id/username/is_bot.
        @throws TgApiError при неверном токене/сети.
        @belief [AUDIT] используется как health-проба канала.
        """
        return await self._call("getMe", {})

    async def get_updates(self, offset: int = 0, *, timeout_s: int | None = None) -> list[dict[str, Any]]:
        """
        @contract getUpdates в режиме long polling.
        @pre offset >= 0 (0 — начать с первого доступного апдейта).
        @post Возвращает список апдейтов (пустой список, если новых нет); ошибки не глотаются.
        @param offset Подтверждённый offset (последний update_id + 1).
        @param timeout_s Таймаут long polling (по умолчанию TG_POLL_TIMEOUT_S).
        @return list[dict[str, Any]]
        @throws TgApiError при ошибке API/сети.
        @belief [INVARIANT] offset подтверждает предыдущие апдейты: повторной обработки нет.
        """
        payload: dict[str, Any] = {
            "offset": int(offset),
            "timeout": int(timeout_s if timeout_s is not None else self._settings.tg_poll_timeout_s),
            "allowed_updates": ["message", "callback_query"],
        }
        result = await self._call("getUpdates", payload, retry=False)
        updates = result.get("value") if isinstance(result, dict) else None
        if updates is None:
            updates = result if isinstance(result, list) else []
        return [item for item in updates if isinstance(item, dict)]

    async def delete_webhook(self, *, drop_pending: bool = False) -> dict[str, Any]:
        """
        @contract deleteWebhook — снимает webhook, чтобы long polling не получал 409 Conflict.
        @pre Токен задан; бот наш (не трогаем чужих ботов).
        @post Webhook снят; документированный побочный эффект — getUpdates становится доступен.
        @param drop_pending Удалять ли накопленные апдейты (по умолчанию нет).
        @return dict[str, Any]
        @throws TgApiError при ошибке API.
        @belief [INVARIANT: polling_mode] 409 Conflict от Telegram означает активный webhook/другой поллер.
        """
        return await self._call("deleteWebhook", {"drop_pending_updates": bool(drop_pending)})

    async def send_message(
        self,
        chat_id: int | str,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        @contract sendMessage — отправка текста; опционально inline-клавиатура (reply_markup).
        @pre chat_id валиден; text непустой.
        @post Сообщение отправлено; текст обрезан до 4000 символов; reply_markup ({"inline_keyboard": …})
              добавляется в тело только если передан (без кнопок тело прежнее).
        @param chat_id Идентификатор чата Telegram.
        @param text Текст сообщения (в лог не попадает).
        @param parse_mode "HTML"/"Markdown" либо None (без разметки).
        @param reply_markup Разметка inline-кнопок Telegram (callback_data ≤64 байт).
        @return dict[str, Any]
        @throws TgApiError при ошибке API.
        @belief [INVARIANT] при parse_mode=HTML весь текст экранируется (нет инъекций разметки).
        """
        if not str(text).strip():
            raise ValueError("text must be non-empty")
        body: dict[str, Any] = {"chat_id": chat_id, "text": str(text)[:_MAX_TEXT], "disable_web_page_preview": True}
        if parse_mode:
            body["parse_mode"] = parse_mode
            if parse_mode.upper() == "HTML":
                body["text"] = html.escape(body["text"])
        if reply_markup:
            body["reply_markup"] = reply_markup
        return await self._call("sendMessage", body)

    async def send_document(
        self,
        chat_id: int | str,
        filename: str,
        content: bytes,
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        @contract sendDocument — отправка файла multipart/form-data (chat_id, document, caption).
        @pre chat_id валиден; filename/content непустые; caption ≤1024; при MAX_DRY_RUN=1 сеть не используется.
        @post Документ отправлен в чат; reply_markup добавляется только если передан.
        @param chat_id Идентификатор чата Telegram.
        @param filename Имя файла (≤200 символов).
        @param content Байты файла.
        @param caption Подпись к документу (обрезается до 1024 символов).
        @param reply_markup Inline-клавиатура Telegram (опционально).
        @return dict[str, Any] результат API (Message) либо {"dry_run": True}.
        @throws ValueError если имя файла или содержимое пустые.
        @throws TgApiError при ошибке API/сети (вызывающий делает фолбэк на текст со ссылкой).
        @belief [INVARIANT] токен бота (в URL) и chat_id не логируются — только хеш чата и размер.
        @belief [INVARIANT] multipart-поле документа называется "document" (Telegram Bot API).
        """
        if not str(filename or "").strip():
            raise ValueError("filename must be non-empty")
        if not content:
            raise ValueError("content must be non-empty")
        chat_hash = short(hash_ref("tg", chat_id, self._settings.hash_key))
        if self._settings.max_dry_run:
            _LOG.info(
                block(
                    "tg_client",
                    "send_document",
                    "DRY_RUN",
                    f"chat={chat_hash} bytes={len(content)} (сеть не используется)",
                )
            )
            return {"dry_run": True}
        token = self._settings.telegram_bot_token.strip()
        if not token:
            raise TgApiError("sendDocument", description="token_absent")
        url = f"{self._settings.tg_api_base.rstrip('/')}/bot{token}/sendDocument"
        data: dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = str(caption)[:1024]
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        files = {"document": (str(filename)[:200], content, "application/octet-stream")}
        started = time.perf_counter()
        try:
            response = await self._http().post(url, data=data, files=files)
        except httpx.HTTPError as exc:
            _LOG.warning(block("tg_client", "send_document", "ERROR", f"network={type(exc).__name__}"))
            raise TgApiError("sendDocument", description=type(exc).__name__) from None
        body = _json_or_empty(response)
        if response.status_code >= 400 or not body.get("ok", False):
            description = str(body.get("description", ""))
            _LOG.error(
                block(
                    "tg_client",
                    "send_document",
                    "ERROR",
                    f"status={response.status_code} bytes={len(content)}",
                )
            )
            raise TgApiError("sendDocument", status=response.status_code, description=description)
        _LOG.info(
            block(
                "tg_client",
                "send_document",
                "END",
                f"chat={chat_hash} bytes={len(content)} elapsed_ms={int((time.perf_counter() - started) * 1000)}",
            )
        )
        result = body.get("result", {})
        return result if isinstance(result, dict) else {"value": result}

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> dict[str, Any]:
        """
        @contract answerCallbackQuery — обязательное подтверждение нажатия inline-кнопки Telegram.
        @pre callback_query_id непустой; text ≤200 символов.
        @post При ошибке API (400/сеть) возвращает {"ok": False} без исключения: диалог не падает.
        @param callback_query_id Идентификатор callback_query из апдейта.
        @param text Короткое всплывающее уведомление (опционально).
        @return dict[str, Any]
        @belief [INVARIANT: callback_no_crash] 400 «query is too old» не прерывает шаг диалога.
        @belief [AUDIT] в лог только статус ошибки, без callback_id и текста.
        """
        if not callback_query_id:
            return {"ok": False}
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = str(text)[:200]
        try:
            return await self._call("answerCallbackQuery", payload, retry=False)
        except TgApiError as exc:
            _LOG.warning(block("tg_client", "answer_callback_query", "WARN", f"status={exc.status}"))
            return {"ok": False, "status": exc.status}

    async def send_chat_action(self, chat_id: int | str, action: str = "typing") -> dict[str, Any]:
        """
        @contract sendChatAction — индикатор «печатает» (best effort).
        @pre chat_id валиден.
        @post Побочный эффект в UI Telegram; ошибка не ломает диалог (вызывающий ловит TgApiError).
        @param chat_id Идентификатор чата.
        @param action Тип действия (typing по умолчанию).
        @return dict[str, Any]
        @throws TgApiError при ошибке API.
        @belief [INVARIANT] короткий индикатор перед отправкой ответа улучшает UX.
        """
        return await self._call("sendChatAction", {"chat_id": chat_id, "action": action})


def _json_or_empty(response: httpx.Response) -> dict[str, Any]:
    """
    @contract Безопасно разбирает JSON-ответ Telegram.
    @pre response получен от API.
    @post Возвращает dict (пустой при битом теле).
    @param response Ответ HTTP.
    @return dict[str, Any]
    @belief [INVARIANT] битый JSON не приводит к исключению, а превращается в ошибку API.
    """
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
