# MODULE: core.enrich.api_fns
# PURPOSE: Клиент api-fns.ru (ЕГРЮЛ/ЕГРИП): запрос по ИНН, ретраи, таймауты, circuit breaker.
# CONTRACT: lookup() возвращает OrgPublic | None (None = организация не найдена) либо поднимает
#           EnrichUnavailable (нет ключа/сеть/5xx/breaker). ИНН никогда не пишется в логи —
#           только его HMAC-префикс. Поля ПДн (ФИО предпринимателя, телефоны, e-mail) не читаются.
# DEPENDENCIES: httpx, app.config, app.core.hashing, app.core.enrich.{models,inn}
# GRACE-MARKUP: v21.0
"""Клиент api-fns.ru. Формат ответа разбирается терпимо: `items[]` либо плоский объект."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Final

import httpx

from app.config import Settings
from app.core.enrich.inn import normalize_inn
from app.core.enrich.models import OrgPublic
from app.core.hashing import hash_ref, short
from app.core.log import block, get_logger

_LOG = get_logger("enrich.api_fns")

_MAX_BACKOFF_S: Final[float] = 2.0
_CONNECT_TIMEOUT_CAP_S: Final[float] = 3.0

# Соответствие «наше поле -> возможные ключи ответа api-fns/ЕГРЮЛ».
# ВАЖНО: сюда осознанно НЕ входят ФИО/руководители/телефоны/e-mail — это ПДн.
_FIELD_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "name_full": ("НаимПолнЮЛ", "НаименованиеПолное", "name_full", "full_name"),
    "name_short": ("НаимСокрЮЛ", "НаименованиеСокр", "name_short", "short_name"),
    "ogrn": ("ОГРН", "ОГРНИП", "ogrn"),
    "kpp": ("КПП", "kpp"),
    "inn": ("ИНН", "inn"),
    "status": ("Статус", "СтатусЮЛ", "status"),
    "region": ("РегионНаим", "Регион", "region"),
    "city": ("Город", "city"),
    "address": ("АдресПолн", "Адрес", "address"),
    "okved": ("ОКВЭД", "ОКВЭДОсн", "okved"),
}


class EnrichUnavailable(RuntimeError):
    """
    @class EnrichUnavailable
    @contract Обогащение невозможно (нет ключа, сеть, 5xx, breaker, авторизация).
    @dependencies нет
    @grace-markup v21.0
    """


class CircuitBreaker:
    """
    @class CircuitBreaker
    @contract Простой предохранитель: после `threshold` подряд ошибок запрещает вызовы на `cooldown_s`.
    @dependencies time.monotonic
    @grace-markup v21.0
    """

    def __init__(self, threshold: int = 3, cooldown_s: float = 300.0) -> None:
        self._threshold = max(1, int(threshold))
        self._cooldown_s = max(1.0, float(cooldown_s))
        self._failures = 0
        self._opened_at: float | None = None

    def allow(self) -> bool:
        """
        @contract Разрешает вызов, если предохранитель закрыт или остывание истекло.
        @post При истечении cooldown счётчик ошибок сбрасывается (half-open).
        @return bool
        @belief [INVARIANT] открытый breaker не пропускает вызовы раньше cooldown.
        """
        if self._opened_at is None:
            return True
        if (time.monotonic() - self._opened_at) < self._cooldown_s:
            return False
        self._opened_at = None
        self._failures = 0
        return True

    def record_success(self) -> None:
        """@contract Сбрасывает счётчик ошибок и закрывает breaker."""
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        """@contract Увеличивает счётчик ошибок; при достижении порога открывает breaker."""
        self._failures += 1
        if self._failures >= self._threshold and self._opened_at is None:
            self._opened_at = time.monotonic()
            _LOG.warning(
                block(
                    "enrich.api_fns",
                    "CircuitBreaker",
                    "OPEN",
                    f"failures={self._failures} cooldown_s={int(self._cooldown_s)}",
                )
            )

    @property
    def is_open(self) -> bool:
        """@contract True, если breaker сейчас блокирует вызовы."""
        return self._opened_at is not None and (time.monotonic() - self._opened_at) < self._cooldown_s


class ApiFnsClient:
    """
    @class ApiFnsClient
    @contract http-клиент api-fns.ru: таймаут ENRICH_TIMEOUT_S, ENRICH_RETRIES повторов на 5xx/сеть,
              circuit breaker после ENRICH_BREAKER_FAILURES ошибок на ENRICH_BREAKER_COOLDOWN_S.
    @dependencies httpx, Settings
    @grace-markup v21.0
    """

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._breaker = CircuitBreaker(
            threshold=settings.enrich_breaker_failures,
            cooldown_s=settings.enrich_breaker_cooldown_s,
        )

    @property
    def breaker(self) -> CircuitBreaker:
        """@contract Доступ к предохранителю (для тестов и диагностики)."""
        return self._breaker

    def _http(self) -> httpx.AsyncClient:
        """
        @contract Лениво создаёт httpx.AsyncClient с таймаутом ENRICH_TIMEOUT_S.
        @pre Settings загружены.
        @post Клиент переиспользуется; ключ API передаётся только в query конкретного запроса.
        @return httpx.AsyncClient
        @belief [INVARIANT] ключ api-fns не попадает в заголовки по умолчанию и в логи.
        """
        if self._client is not None:
            return self._client
        timeout = httpx.Timeout(
            self._settings.enrich_timeout_s,
            connect=min(_CONNECT_TIMEOUT_CAP_S, self._settings.enrich_timeout_s),
        )
        self._client = httpx.AsyncClient(
            base_url=self._settings.api_fns_base,
            timeout=timeout,
            headers={"Accept": "application/json"},
            transport=self._transport,
        )
        return self._client

    async def aclose(self) -> None:
        """@contract Закрывает HTTP-клиент, если он создан; повторный вызов безопасен."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def lookup(self, inn: str) -> OrgPublic | None:
        """
        @contract Ищет организацию по ИНН в api-fns.ru.
        @pre ИНН нормализован и прошёл validate_inn; ключ API задан в настройках.
        @post Возвращает OrgPublic (source='api_fns') либо None, если запись не найдена;
              breaker учитывает только реальные сбои (сеть/5xx/429), а не «не найдено».
        @param inn ИНН (10/12 цифр).
        @return OrgPublic | None
        @throws EnrichUnavailable если breaker открыт, ключа нет, сеть/5xx/авторизация не дали результата.
        @belief [INVARIANT] в логах только inn_hash-префикс и статусы, без значения ИНН.
        """
        value = normalize_inn(inn)
        inn_hash = hash_ref("inn", value, self._settings.hash_key)
        if not self._settings.api_fns_key.strip():
            _LOG.info(block("enrich.api_fns", "lookup", "SKIP", "api key absent -> disabled"))
            raise EnrichUnavailable("api_key_absent")
        if not self._breaker.allow():
            _LOG.warning(block("enrich.api_fns", "lookup", "SKIP", f"breaker open inn={short(inn_hash)}"))
            raise EnrichUnavailable("breaker_open")

        attempts = max(1, int(self._settings.enrich_retries) + 1)
        last_reason = "unknown"
        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            try:
                response = await self._http().get(
                    "",
                    params={"req": value, "key": self._settings.api_fns_key},
                )
            except httpx.HTTPError as exc:
                last_reason = f"network:{type(exc).__name__}"
                _LOG.warning(
                    block(
                        "enrich.api_fns",
                        "lookup",
                        "RETRY",
                        f"inn={short(inn_hash)} attempt={attempt}/{attempts} reason={last_reason}",
                    )
                )
                if attempt == attempts:
                    break
                await asyncio.sleep(min(_MAX_BACKOFF_S, 0.5 * attempt))
                continue

            elapsed_ms = int((time.perf_counter() - started) * 1000)
            if response.status_code in (401, 403):
                self._breaker.record_failure()
                _LOG.error(
                    block("enrich.api_fns", "lookup", "ERROR", f"auth rejected status={response.status_code}")
                )
                raise EnrichUnavailable("auth")
            if response.status_code == 429 or response.status_code >= 500:
                last_reason = f"http:{response.status_code}"
                _LOG.warning(
                    block(
                        "enrich.api_fns",
                        "lookup",
                        "RETRY",
                        f"inn={short(inn_hash)} attempt={attempt}/{attempts} status={response.status_code}",
                    )
                )
                if attempt == attempts:
                    break
                await asyncio.sleep(min(_MAX_BACKOFF_S, 0.5 * attempt))
                continue
            if response.status_code >= 400:
                _LOG.error(
                    block(
                        "enrich.api_fns",
                        "lookup",
                        "ERROR",
                        f"inn={short(inn_hash)} status={response.status_code} elapsed_ms={elapsed_ms}",
                    )
                )
                raise EnrichUnavailable(f"http:{response.status_code}")

            self._breaker.record_success()
            org = self._parse(response, value)
            _LOG.info(
                block(
                    "enrich.api_fns",
                    "lookup",
                    "END",
                    f"inn={short(inn_hash)} status={response.status_code} found={org is not None} "
                    f"attempt={attempt} elapsed_ms={elapsed_ms}",
                )
            )
            return org

        self._breaker.record_failure()
        _LOG.error(
            block(
                "enrich.api_fns",
                "lookup",
                "FAIL",
                f"inn={short(inn_hash)} attempts={attempts} reason={last_reason}",
            )
        )
        raise EnrichUnavailable(last_reason)

    @staticmethod
    def _parse(response: httpx.Response, inn: str) -> OrgPublic | None:
        """
        @contract Разбирает ответ api-fns в OrgPublic, отбрасывая всё вне белого списка.
        @pre response.status_code < 400.
        @post Пустой/неожиданный ответ -> None (организация не найдена), без исключений.
        @param response Ответ HTTP.
        @param inn Искомый ИНН (используется как fallback-значение поля inn).
        @return OrgPublic | None
        @belief [INVARIANT] поля ПДн (ФИО, руководители, телефоны, e-mail) не читаются вообще.
        """
        try:
            payload: Any = response.json()
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        items = payload.get("items")
        candidates = items if isinstance(items, list) else [payload]
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            values = {
                field: _pick(candidate, aliases)
                for field, aliases in _FIELD_ALIASES.items()
            }
            if not any(values.values()):
                continue
            values["inn"] = values["inn"] or inn
            return OrgPublic(**values, source="api_fns")
        return None


def _pick(item: dict[str, Any], aliases: tuple[str, ...]) -> str:
    """
    @contract Возвращает первое непустое строковое значение по списку ключей.
    @pre item — объект ответа api-fns.
    @post Значение обрезается по краям; вложенные структуры игнорируются.
    @param item Объект организации.
    @param aliases Возможные имена поля.
    @return str (пустая строка, если ничего не найдено)
    @belief [INVARIANT] dict/list значения не приводятся к строке (иначе можно затащить ПДн-блок).
    """
    for alias in aliases:
        raw = item.get(alias)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        if isinstance(raw, int) and not isinstance(raw, bool):
            return str(raw)
    return ""
