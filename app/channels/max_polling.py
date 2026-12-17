# MODULE: channels.max_polling
# PURPOSE: Long polling MAX Bot API (GET /updates?marker=&timeout=) с передачей апдейтов в MaxUpdateRouter.
# CONTRACT: маркер живёт в памяти (при рестарте начинается с 0), дубли отсекает дедуп по update_id/mid;
#           backoff 2/5/10 с при ошибках; токен и тексты сообщений не логируются.
# DEPENDENCIES: httpx, app.channels.max_router, app.config
# GRACE-MARKUP: v21.0
"""Поллинг MAX для запуска без webhook. Формат ответа разбирается терпимо."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.channels.max_router import MaxUpdateRouter
from app.config import Settings
from app.core.log import block, get_logger

_LOG = get_logger("max_polling")

_BACKOFF_S: tuple[float, ...] = (2.0, 5.0, 10.0)


class MaxPoller:
    """
    @class MaxPoller
    @contract Цикл long polling MAX: получает апдейты и передаёт их в роутер.
    @dependencies httpx, MaxUpdateRouter, Settings
    @grace-markup v21.0
    """

    def __init__(self, settings: Settings, router: MaxUpdateRouter) -> None:
        self._settings = settings
        self._router = router
        self._client = httpx.AsyncClient(
            base_url=settings.api_base,
            timeout=httpx.Timeout(settings.max_poll_timeout_s + 10.0, connect=10.0),
            verify=self._verify(),
            headers={"Authorization": settings.max_bot_token},
        )
        self._marker = 0

    def _verify(self) -> bool | str:
        """
        @contract Определяет режим проверки TLS для поллинга.
        @pre Настройки загружены (возможен MAX_CA_BUNDLE/MAX_TLS_INSECURE).
        @post Возвращает путь к PEM-бандлу, False при insecure-режиме или True.
        @return bool | str
        @belief [INVARIANT] в dev допустим insecure, в prod — только бандл (гейт в конфиге).
        """
        bundle = self._settings.ca_bundle_path
        if bundle is not None:
            return str(bundle)
        return not self._settings.max_tls_insecure

    @property
    def marker(self) -> int:
        """@contract Текущий маркер (диагностика/логи без токена)."""
        return self._marker

    async def aclose(self) -> None:
        """@contract Закрывает HTTP-клиент поллинга."""
        await self._client.aclose()

    async def poll_forever(self) -> None:
        """
        @contract Бесконечный цикл long polling с backoff при ошибках.
        @pre Токен MAX задан; роутер инициализирован.
        @post Апдейты передаются в роутер; исключения не выходят наружу (кроме отмены).
        @belief [INVARIANT] cancel задачи останавливает цикл без «зависших» запросов.
        @belief [INVARIANT] при рестарте маркер начинается с 0, дубли отсекает БД.
        """
        attempt = 0
        while True:
            try:
                updates = await self._fetch()
                attempt = 0
                for update in updates:
                    await self._handle(update)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — поллинг не должен падать
                delay = _BACKOFF_S[min(attempt, len(_BACKOFF_S) - 1)]
                attempt += 1
                _LOG.warning(
                    block("max_polling", "poll_forever", "RETRY", f"{type(exc).__name__} backoff={delay}s")
                )
                await asyncio.sleep(delay)

    async def _fetch(self) -> list[dict[str, Any]]:
        """
        @contract Запрашивает пачку апдейтов по маркеру.
        @pre Клиент создан.
        @post Возвращает список апдейтов; маркер обновляется из ответа или по last update_id.
        @return list[dict[str, Any]]
        @throws httpx.HTTPError при сетевой ошибке/5xx.
        @belief [INVARIANT] маркер не теряется между итерациями (in-memory).
        """
        response = await self._client.get(
            "/updates",
            params={"marker": self._marker, "timeout": self._settings.max_poll_timeout_s},
        )
        if response.status_code >= 400:
            raise httpx.HTTPStatusError("max updates failed", request=response.request, response=response)
        payload = _json_or_empty(response)
        marker = payload.get("marker")
        if isinstance(marker, int):
            self._marker = marker
        updates = _pick_updates(payload)
        if not isinstance(marker, int) and updates:
            last = updates[-1]
            value = last.get("marker") or last.get("update_id")
            if isinstance(value, int):
                self._marker = value
        return updates

    async def _handle(self, update: dict[str, Any]) -> None:
        """
        @contract Передаёт апдейт в MaxUpdateRouter и логирует итог без содержимого.
        @pre update — объект апдейта MAX.
        @post Апдейт обработан (или помечен дубликатом) внутри роутера.
        @param update Апдейт MAX.
        @throws исключения роутера пробრасываются наверх (уходят в backoff/лог).
        """
        result = await self._router.handle_update(update)
        if result.get("duplicate"):
            return
        _LOG.info(block("max_polling", "_handle", "END", f"state={result.get('state', '-')}"))


def _pick_updates(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """
    @contract Извлекает список апдейтов из ответа /updates.
    @pre payload — JSON-объект ответа.
    @post Поддерживает ключи updates/result/items; иначе пустой список.
    @param payload Ответ API.
    @return list[dict[str, Any]]
    @belief [INVARIANT] неожиданный формат не роняет поллер.
    """
    for key in ("updates", "result", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _json_or_empty(response: httpx.Response) -> dict[str, Any]:
    """
    @contract Безопасно разбирает JSON-ответ MAX.
    @pre response получен от API.
    @post Возвращает dict (пустой при битом теле).
    @param response Ответ HTTP.
    @return dict[str, Any]
    @belief [INVARIANT] битый JSON не приводит к исключению разбора.
    """
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
