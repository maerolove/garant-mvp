# MODULE: core.enrich.service
# PURPOSE: Слой обогащения по ИНН: кэш (30 дней) -> api-fns -> деградация в ручной ввод.
# CONTRACT: lookup() никогда не поднимает исключений: любой сбой превращается в статус
#           (disabled/unavailable/not_found), чтобы сценарий не рвался; ИНН в логи не пишется.
# DEPENDENCIES: app.config, app.db.repositories, app.core.enrich.{api_fns,inn,models}
# GRACE-MARKUP: v21.0
"""Обогащение по ИНН с кэшем и предохранителем. Не знает про каналы и про FSM."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from app.config import Settings
from app.core.enrich.api_fns import ApiFnsClient, EnrichUnavailable
from app.core.enrich.inn import normalize_inn
from app.core.enrich.models import (
    STATUS_DISABLED,
    STATUS_NOT_FOUND,
    STATUS_OK,
    STATUS_UNAVAILABLE,
    EnrichResult,
    OrgPublic,
)
from app.core.hashing import hash_ref, short
from app.core.log import block, get_logger
from app.db.repositories import Repository

_LOG = get_logger("enrich.service")


@runtime_checkable
class Enricher(Protocol):
    """
    @class Enricher
    @contract Контракт обогащения для движка диалога (движок не знает про HTTP и кэш).
    @dependencies нет
    @grace-markup v21.0
    """

    async def lookup(self, inn: str) -> EnrichResult:
        """@contract Возвращает EnrichResult по ИНН; исключения наружу не пробрасывает."""
        ...


class EnrichService:
    """
    @class EnrichService
    @contract Кэш -> api-fns -> деградация; хеширует ИНН ключом процесса для логов и кэша.
    @dependencies Settings, Repository, ApiFnsClient
    @grace-markup v21.0
    """

    def __init__(
        self,
        settings: Settings,
        repository: Repository,
        client: ApiFnsClient | None = None,
    ) -> None:
        self._settings = settings
        self._repository = repository
        self._client = client or ApiFnsClient(settings)

    async def aclose(self) -> None:
        """@contract Закрывает HTTP-клиент api-fns (в lifespan при остановке)."""
        await self._client.aclose()

    async def lookup(self, inn: str) -> EnrichResult:
        """
        @contract Ищет организацию по ИНН: свежий кэш -> api-fns -> деградация.
        @pre inn нормализуем; вызывающий уже проверил контрольную сумму.
        @post Положительный результат кэшируется на INN_CACHE_TTL_DAYS; негативные не кэшируются.
        @param inn ИНН (10/12 цифр, допускаются разделители).
        @return EnrichResult со статусом ok | not_found | unavailable | disabled.
        @throws ничего: сбои api-fns/БД деградируют в статус, чтобы диалог продолжался.
        @belief [INVARIANT] в логах только префикс inn_hash; значение ИНН не пишется.
        @belief [INVARIANT: no_negative_cache] отрицательный ответ не блокирует повторный ввод.
        """
        value = normalize_inn(inn)
        inn_hash = hash_ref("inn", value, self._settings.hash_key)
        marker = short(inn_hash)

        cached = self._repository.get_cached_org(inn_hash, self._settings.inn_cache_ttl_days)
        if cached is not None:
            _LOG.info(block("enrich.service", "lookup", "CACHE_HIT", f"inn={marker}"))
            return EnrichResult(status=STATUS_OK, org=cached, inn_hash=inn_hash, reason="cache")

        if not self._settings.api_fns_enabled:
            _LOG.info(block("enrich.service", "lookup", "SKIP", f"inn={marker} api key absent"))
            return EnrichResult(
                status=STATUS_DISABLED,
                inn_hash=inn_hash,
                reason="api_key_absent",
            )

        try:
            org = await self._client.lookup(value)
        except EnrichUnavailable as exc:
            _LOG.warning(block("enrich.service", "lookup", "DEGRADE", f"inn={marker} reason={exc}"))
            return EnrichResult(status=STATUS_UNAVAILABLE, inn_hash=inn_hash, reason=str(exc))

        if org is None:
            _LOG.info(block("enrich.service", "lookup", "NOT_FOUND", f"inn={marker}"))
            return EnrichResult(status=STATUS_NOT_FOUND, inn_hash=inn_hash, reason="not_found")

        self._save_to_cache(inn_hash, org)
        _LOG.info(block("enrich.service", "lookup", "END", f"inn={marker} source=api_fns"))
        return EnrichResult(status=STATUS_OK, org=org, inn_hash=inn_hash, reason="api_fns")

    def _save_to_cache(self, inn_hash: str, org: OrgPublic) -> None:
        """
        @contract Пишет положительный результат в кэш, не ломая диалог при сбое БД.
        @pre inn_hash/org валидны.
        @post Ошибка sqlite3 логируется как WARNING и не поднимается наружу.
        @param inn_hash HMAC ИНН.
        @param org Публичные реквизиты.
        @belief [INVARIANT] кэш — оптимизация: его недоступность не должна рвать шаг ИНН.
        """
        try:
            self._repository.save_cached_org(inn_hash, org)
        except Exception as exc:  # noqa: BLE001 — кэш не критичен для пути пользователя
            _LOG.warning(
                block("enrich.service", "_save_to_cache", "ERROR", f"cache write failed: {type(exc).__name__}")
            )
