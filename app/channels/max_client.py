# MODULE: channels.max_client
# PURPOSE: Клиент MAX Bot API v2 (httpx): /me, /messages, /subscriptions. Ретраи, таймауты, безопасные логи.
# CONTRACT: Все вызовы идут с заголовком `Authorization: <token>` (без префикса «Bot»);
#           методы возвращают dict ответа API либо поднимают MaxApiError;
#           логи не содержат токена и тел сообщений, chat_id логируется только хешем.
# DEPENDENCIES: httpx, app.config, app.core.log, app.core.hashing
# GRACE-MARKUP: v21.0
"""Клиент MAX Bot API v2. Эндпоинты подтверждены для платформы platform-api2.max.ru."""

from __future__ import annotations

import argparse
import asyncio
import time
from typing import Any, Final

import httpx

from app.config import Settings, get_settings
from app.core.hashing import hash_ref, short
from app.core.log import block, configure_logging, get_logger, silence_third_party_loggers

_LOG = get_logger("max_client")

_MAX_BACKOFF_S: Final[float] = 2.0
_MAX_COMMANDS: Final[int] = 32
_MAX_COMMAND_NAME: Final[int] = 32
_MAX_COMMAND_DESC: Final[int] = 256
DEFAULT_COMMANDS: Final[tuple[dict[str, str], ...]] = (
    {"name": "start", "description": "Начать работу и открыть меню"},
    {"name": "help", "description": "Справка: что умеет бот"},
    {"name": "menu", "description": "Главное меню"},
    {"name": "profile", "description": "Мой профиль"},
    {"name": "profile_export", "description": "Экспорт профиля (код и ссылка)"},
    {"name": "profile_import", "description": "Импорт профиля из файла"},
    {"name": "cancel", "description": "Отменить текущий шаг"},
    {"name": "reset", "description": "Сбросить сессию и ответы анкеты"},
)


class MaxApiError(RuntimeError):
    """
    @class MaxApiError
    @contract Ошибка обращения к MAX API: содержит метод/путь/статус, но не тело сообщения.
    @dependencies нет
    @grace-markup v21.0
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class MaxClient:
    """
    @class MaxClient
    @contract Один httpx.AsyncClient на процесс; при MAX_DRY_RUN=1 отправка сообщений
              не выполняется (только лог), остальные методы работают как обычно.
    @dependencies httpx, Settings
    @grace-markup v21.0
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: httpx.AsyncClient | None = None
        self._warned_insecure = False
        self._warned_ca_priority = False

    # --- транспорт -------------------------------------------------------
    def _http(self) -> httpx.AsyncClient:
        """
        @contract Лениво создаёт и переиспользует httpx.AsyncClient.
        @pre Settings загружены; токен может отсутствовать (тогда запросы вернут 401).
        @post Заголовок Authorization содержит токен без префикса «Bot».
              При заданном MAX_CA_BUNDLE проверка идёт по этому PEM-бандлу (приоритет);
              иначе при MAX_TLS_INSECURE=1 проверка сертификата отключена (dev-only, пишется WARNING).
        @return httpx.AsyncClient
        @throws httpx.HTTPError при ошибке создания клиента.
        @belief [INVARIANT] токен никогда не попадает в лог — только флаг token_present.
        """
        if self._client is not None:
            return self._client
        # httpx/httpcore на INFO печатают полный URL с query (chat_id) — глушим их и вешаем
        # редактирующий фильтр, чтобы контракт «внешний id только хешем» не зависел от точки входа.
        silence_third_party_loggers()
        verify: bool | str = True
        ca_bundle = self._settings.ca_bundle_path
        if ca_bundle is not None:
            # Основной путь для MAX: платформа подписана Russian Trusted Sub CA (Минцифры),
            # корневого CA в системном хранилище нет — доверяем явному бандлу.
            verify = str(ca_bundle)
            if self._settings.max_tls_insecure and not self._warned_ca_priority:
                _LOG.warning(
                    block(
                        "max_client",
                        "_http",
                        "WARN",
                        "MAX_CA_BUNDLE задан вместе с MAX_TLS_INSECURE=1: "
                        "приоритет у бандла CA, проверка сертификата включена",
                    )
                )
                self._warned_ca_priority = True
        elif self._settings.max_tls_insecure:
            verify = False
            if not self._warned_insecure:
                _LOG.warning(
                    block(
                        "max_client",
                        "_http",
                        "WARN",
                        "MAX_TLS_INSECURE=1: проверка TLS отключена (допустимо только в dev)",
                    )
                )
                self._warned_insecure = True
        timeout = httpx.Timeout(self._settings.max_timeout_s, connect=min(5.0, self._settings.max_timeout_s))
        self._client = httpx.AsyncClient(
            base_url=self._settings.api_base,
            timeout=timeout,
            verify=verify,
            headers={
                "Authorization": self._settings.max_bot_token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        return self._client

    async def aclose(self) -> None:
        """
        @contract Закрывает HTTP-клиент, если он был создан. Повторный вызов безопасен.
        @pre нет
        @post self._client is None
        @return None
        @throws httpx.HTTPError при ошибке закрытия (не глотаем).
        @belief [INVARIANT] вызывается в lifespan при остановке приложения.
        """
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        @contract Выполняет запрос с ретраями на 5xx и сетевые ошибки.
        @pre method/path валидны; токен задан (иначе API вернёт 401 и MaxApiError).
        @post Возвращает разобранный JSON (пустой dict при пустом/невалидном теле);
              на 4xx — MaxApiError без ретрая; на 5xx — не более max_retries повторов с backoff.
        @param method HTTP-метод ("GET"/"POST"/"DELETE"/"PATCH").
        @param path Путь относительно base_url (без query-строки).
        @param params Query-параметры (могут содержать chat_id — в лог не пишутся).
        @param json_body Тело запроса.
        @return dict[str, Any]
        @throws MaxApiError при 4xx или исчерпании ретраев на 5xx/сети.
        @belief [INVARIANT] в логах только method/path/status/attempt/elapsed — без params и body.
        """
        client = self._http()
        attempts = max(1, int(self._settings.max_retries) + 1)
        last_reason = "unknown"
        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            try:
                response = await client.request(method, path, params=params, json=json_body)
            except httpx.HTTPError as exc:
                last_reason = f"network:{type(exc).__name__}"
                _LOG.warning(
                    block(
                        "max_client",
                        "_request",
                        "RETRY",
                        f"{method} {path} attempt={attempt}/{attempts} reason={last_reason}",
                    )
                )
                if attempt == attempts:
                    break
                await asyncio.sleep(min(_MAX_BACKOFF_S, 0.25 * attempt))
                continue

            elapsed_ms = int((time.perf_counter() - started) * 1000)
            if response.status_code >= 500:
                last_reason = f"http:{response.status_code}"
                _LOG.warning(
                    block(
                        "max_client",
                        "_request",
                        "RETRY",
                        f"{method} {path} status={response.status_code} attempt={attempt}/{attempts}",
                    )
                )
                if attempt == attempts:
                    break
                await asyncio.sleep(min(_MAX_BACKOFF_S, 0.25 * attempt))
                continue

            if response.status_code >= 400:
                _LOG.error(
                    block(
                        "max_client",
                        "_request",
                        "ERROR",
                        f"{method} {path} status={response.status_code} elapsed_ms={elapsed_ms}",
                    )
                )
                raise MaxApiError(
                    f"MAX API {method} {path} -> HTTP {response.status_code}",
                    status=response.status_code,
                )

            payload = self._parse_json(response)
            _LOG.info(
                block(
                    "max_client",
                    "_request",
                    "END",
                    f"{method} {path} status={response.status_code} attempt={attempt} elapsed_ms={elapsed_ms}",
                )
            )
            return payload

        _LOG.error(
            block("max_client", "_request", "FAIL", f"{method} {path} attempts={attempts} reason={last_reason}")
        )
        raise MaxApiError(f"MAX API {method} {path} failed after {attempts} attempts: {last_reason}")

    @staticmethod
    def _parse_json(response: httpx.Response) -> dict[str, Any]:
        """
        @contract Возвращает JSON-объект ответа либо пустой dict.
        @pre response.status_code < 400.
        @post Никогда не поднимает исключение из-за формата тела.
        @param response Ответ httpx.
        @return dict[str, Any]
        @belief [INVARIANT] пустое тело (204) — нормальный случай для MAX API.
        """
        if not response.content:
            return {}
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {"result": data}

    # --- API v2 ----------------------------------------------------------
    async def get_me(self) -> dict[str, Any]:
        """
        @contract GET /me — проверка токена и прав бота.
        @pre Токен задан.
        @post Побочных эффектов нет.
        @return dict[str, Any] с описанием бота.
        @throws MaxApiError при 401/403/5xx после ретраев.
        @belief [AUDIT] используется в /readyz и CLI `me` как health-проба канала.
        """
        return await self._request("GET", "/me")

    async def send_message(
        self,
        chat_id: str | int,
        text: str,
        *,
        buttons: list[list[dict[str, Any]]] | None = None,
        keyboard: dict[str, Any] | None = None,
        parse_mode: str | None = None,
    ) -> dict[str, Any]:
        """
        @contract POST /messages — отправка текста в чат (опционально с inline-кнопками MAX).
        @pre chat_id — идентификатор чата MAX; text непустой; при MAX_DRY_RUN=1 сеть не используется.
        @post Сообщение отправлено (или залогировано в dry-run) ровно один раз на вызов.
              buttons — list[list[dict]] в формате MAX (callback/link) → attachments inline_keyboard;
              без кнопок тело запроса прежнее: {"text": ...}.
        @param chat_id Идентификатор чата (в логи попадает только sha256-префикс).
        @param text Текст сообщения (в логи НЕ попадает).
        @param buttons Ряды кнопок MAX: [[{"type":"callback","text","payload"} | {"type":"link","text","url"}]].
        @param keyboard Легаси-форма attachments (dict) — сохранена для совместимости.
        @param parse_mode Не используется MAX (оставлен для совместимости сигнатуры с TG).
        @return dict[str, Any] ответ API либо {"dry_run": True}.
        @throws ValueError если text пустой.
        @throws MaxApiError при 4xx/исчерпании ретраев.
        @belief [INVARIANT] тела сообщений и payload'ы кнопок не логируются; только длина текста и число кнопок.
        """
        del parse_mode
        if not text.strip():
            raise ValueError("text must be non-empty")
        chat_hash = short(hash_ref("max", chat_id, self._settings.hash_key))
        button_count = sum(len(row) for row in (buttons or []))
        if self._settings.max_dry_run:
            suffix = f" buttons={button_count}" if button_count else ""
            _LOG.info(
                block(
                    "max_client",
                    "send_message",
                    "DRY_RUN",
                    f"chat={chat_hash} chars={len(text)}{suffix} (сеть не используется)",
                )
            )
            return {"dry_run": True}
        body: dict[str, Any] = {"text": text}
        if buttons:
            body["attachments"] = [{"type": "inline_keyboard", "payload": {"buttons": buttons}}]
        elif keyboard is not None:
            body["attachments"] = keyboard
        result = await self._request("POST", "/messages", params={"chat_id": chat_id}, json_body=body)
        suffix = f" buttons={button_count}" if button_count else ""
        _LOG.info(block("max_client", "send_message", "END", f"chat={chat_hash} chars={len(text)}{suffix}"))
        return result

    async def answer_callback(
        self,
        callback_id: str,
        text: str | None = None,
        notification: str | None = None,
    ) -> dict[str, Any]:
        """
        @contract POST /answers?callback_id=<id> — ответ на нажатие inline-кнопки MAX.
        @pre callback_id непустой; text — новый текст сообщения (обновление), notification — всплывающее.
              При MAX_DRY_RUN=1 сеть не используется (только лог).
        @post При text отправляется {"message": {"text": text}}; иначе {"notification": notification}.
              4xx/5xx и сетевые ошибки НЕ роняют диалог: логируется WARN и возвращается {"ok": False}.
        @param callback_id Идентификатор callback из апдейта.
        @param text Новый текст сообщения (вариант «обновить сообщение»).
        @param notification Короткое уведомление (вариант «одноразовое уведомление»).
        @return dict[str, Any] (ответ API, {"dry_run": True} или {"ok": False})
        @belief [INVARIANT: callback_no_crash] ошибка answer_callback не прерывает обработку шага.
        @belief [AUDIT] в лог попадают только статус/тип ошибки, без текста и callback_id.
        """
        if not callback_id:
            return {"ok": False}
        if self._settings.max_dry_run:
            mode = "message" if text is not None else "notification"
            _LOG.info(
                block(
                    "max_client",
                    "answer_callback",
                    "DRY_RUN",
                    f"mode={mode} chars={len(text or notification or '')} (сеть не используется)",
                )
            )
            return {"dry_run": True}
        if text is not None:
            body: dict[str, Any] = {"message": {"text": text}}
        else:
            body = {"notification": str(notification or "")}
        try:
            return await self._request("POST", "/answers", params={"callback_id": callback_id}, json_body=body)
        except MaxApiError as exc:
            _LOG.warning(block("max_client", "answer_callback", "WARN", f"status={exc.status}"))
            return {"ok": False, "status": exc.status}

    async def set_commands(self, commands: list[dict[str, str]] | tuple[dict[str, str], ...]) -> dict[str, Any]:
        """
        @contract PATCH /me/commands — регистрирует список команд бота в меню MAX.
        @pre commands — список объектов {name, description}; имена без ведущего «/» (он отбрасывается);
              не более 32 команд, имя ≤32 символов; при MAX_DRY_RUN=1 сеть не используется.
        @post Команды бота обновлены (или залогированы в dry-run); пустой список — ValueError.
        @param commands Команды бота: [{"name": "start", "description": "Начать работу"}, ...].
        @return dict[str, Any] ответ API либо {"dry_run": True}.
        @throws ValueError если список пуст или ни одна команда не валидна.
        @throws MaxApiError при 4xx/исчерпании ретраев.
        @belief [INVARIANT] описания команд не содержат секретов и ПДн; в логах только число команд.
        """
        normalized: list[dict[str, str]] = []
        for item in list(commands)[:_MAX_COMMANDS]:
            name = str(item.get("name", "")).strip().lstrip("/")[:_MAX_COMMAND_NAME]
            description = str(item.get("description", "")).strip()[:_MAX_COMMAND_DESC]
            if name:
                normalized.append({"name": name, "description": description})
        if not normalized:
            raise ValueError("commands must contain at least one named command")
        if self._settings.max_dry_run:
            _LOG.info(
                block(
                    "max_client",
                    "set_commands",
                    "DRY_RUN",
                    f"commands={len(normalized)} (сеть не используется)",
                )
            )
            return {"dry_run": True}
        result = await self._request("PATCH", "/me/commands", json_body={"commands": normalized})
        _LOG.info(block("max_client", "set_commands", "END", f"commands={len(normalized)}"))
        return result

    async def get_subscriptions(self) -> dict[str, Any]:
        """
        @contract GET /subscriptions — список подписок (webhook-URL) бота.
        @pre Токен задан.
        @post Побочных эффектов нет.
        @return dict[str, Any] вида {"subscriptions": [...]}.
        @throws MaxApiError при ошибке API.
        @belief [AUDIT] список нужен для проверки, что webhook реально указывает на наш домен.
        """
        return await self._request("GET", "/subscriptions")

    async def set_webhook(self, url: str) -> dict[str, Any]:
        """
        @contract POST /subscriptions — подписывает бота на HTTPS-URL вебхука.
        @pre url начинается с https:// (MAX не принимает http); токен задан.
        @post Подписка создана (или возвращена существующая — поведение API).
        @param url Публичный HTTPS-адрес, например https://mvp.garant-plus.pro/webhook/max.
        @return dict[str, Any] ответ API.
        @throws ValueError если схема не https.
        @throws MaxApiError при ошибке API.
        @belief [PRECONDITION] сертификат должен быть доверенным для MAX (см. риск R1).
        """
        if not url.startswith("https://"):
            raise ValueError("webhook url must be https")
        _LOG.info(block("max_client", "set_webhook", "START", f"url_host={url.split('/')[2]}"))
        return await self._request("POST", "/subscriptions", json_body={"url": url})

    async def delete_webhook(self, url: str) -> dict[str, Any]:
        """
        @contract Отписывает бота от вебхука по URL.
        @pre url непустой; токен задан.
        @post Если подписка найдена — удалена; если нет — {"deleted": False}.
        @param url Ранее установленный webhook-URL.
        @return dict[str, Any] с ключом "deleted".
        @throws MaxApiError при ошибке API, кроме 404 при удалении.
        @belief [INVARIANT: webhook_unsubscribe] удаление выполняется через найденный id подписки,
                т.к. DELETE /subscriptions/{id} не входит в подтверждённый список эндпоинтов.
        @todo B2: сверить фактический контракт удаления подписки с документацией MAX.
        """
        if not url:
            raise ValueError("url must be non-empty")
        subscriptions = self._as_list(await self.get_subscriptions())
        for item in subscriptions:
            if str(item.get("url", "")).rstrip("/") == url.rstrip("/"):
                subscription_id = item.get("subscription_id") or item.get("id")
                if subscription_id is None:
                    continue
                try:
                    await self._request("DELETE", f"/subscriptions/{subscription_id}")
                except MaxApiError as exc:
                    if exc.status == 404:
                        break
                    raise
                _LOG.info(block("max_client", "delete_webhook", "END", "subscription removed"))
                return {"deleted": True, "subscription_id": subscription_id}
        _LOG.info(block("max_client", "delete_webhook", "SKIP", "subscription not found"))
        return {"deleted": False}

    @staticmethod
    def _as_list(payload: dict[str, Any]) -> list[dict[str, Any]]:
        """
        @contract Нормализует ответ /subscriptions к списку объектов.
        @pre payload — ответ API (dict).
        @post Возвращает [] для неожиданных форматов вместо исключения.
        @param payload Ответ API.
        @return list[dict[str, Any]]
        @belief [INVARIANT] разбор терпим к формам {"subscriptions": [...]} и [...].
        """
        raw = payload.get("subscriptions", payload.get("result", []))
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, dict)]


async def _cli(argv: list[str] | None = None) -> int:
    """
    @contract Операторский CLI: me | subscriptions | subscribe <url> | unsubscribe <url> | set-commands.
    @pre Настройки доступны (`.env` прочитан).
    @post Выполняет один вызов API и печатает результат без токена.
    @return Код возврата: 0 при успехе, 2 при ошибке API.
    @throws SystemExit при неверных аргументах argparse.
    @belief [AUDIT] те же методы использует сервис — CLI не дублирует логику.
    """
    parser = argparse.ArgumentParser(prog="python -m app.channels.max_client")
    parser.add_argument("command", choices=("me", "subscriptions", "subscribe", "unsubscribe", "set-commands"))
    parser.add_argument("url", nargs="?")
    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    client = MaxClient(settings)
    try:
        if args.command == "me":
            print(await client.get_me())
        elif args.command == "subscriptions":
            print(await client.get_subscriptions())
        elif args.command == "subscribe" and args.url:
            print(await client.set_webhook(args.url))
        elif args.command == "unsubscribe" and args.url:
            print(await client.delete_webhook(args.url))
        elif args.command == "set-commands":
            print(await client.set_commands(DEFAULT_COMMANDS))
        else:
            parser.error("для subscribe/unsubscribe требуется URL")
        return 0
    except MaxApiError as exc:
        print(f"ERROR: {exc}")
        return 2
    finally:
        await client.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_cli()))
