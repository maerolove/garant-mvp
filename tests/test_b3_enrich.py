# MODULE: tests.test_b3_enrich
# PURPOSE: Пункт 2: клиент api-fns (успех/кэш/500/таймаут/нет ключа) и приватность логов обогащения.
# CONTRACT: lookup() ходит в api-fns ровно за нужными полями; повтор берётся из кэша;
#           3 сбоя открывают breaker (cooldown 300 с); без ключа сети нет; ИНН в логах не появляется.
# DEPENDENCIES: httpx.MockTransport, tests.conftest.repo
# GRACE-MARKUP: v21.0
"""api-fns через MockTransport: сеть не используется, все вызовы считаются."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import httpx
import pytest

from app.core.enrich import api_fns as api_fns_module
from app.core.enrich.api_fns import ApiFnsClient, CircuitBreaker, EnrichUnavailable
from app.core.enrich.inn import validate_inn
from app.core.enrich.models import PUBLIC_FIELDS, OrgPublic
from app.core.enrich.service import EnrichService
from app.core.hashing import hash_ref, short
from app.config import Settings

INN = "7736050003"
INN_IP = "500100732259"
ORG_PAYLOAD = {
    "items": [
        {
            "НаимПолнЮЛ": "ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ «РОМАШКА»",
            "НаимСокрЮЛ": "ООО «РОМАШКА»",
            "ОГРН": "1027700132195",
            "КПП": "773601001",
            "ИНН": INN,
            "Статус": "Действует",
            "РегионНаим": "г. Москва",
            "Город": "Москва",
            "АдресПолн": "119034, г. Москва, ул. Пречистенка, д. 10",
            "ОКВЭД": "62.01 Разработка компьютерного программного обеспечения",
        }
    ]
}
# Поля, которые api-fns может отдать, но мы обязаны не читать (ПДн).
PII_PAYLOAD = {
    "items": [
        {
            "НаимСокрЮЛ": "ООО «РОМАШКА»",
            "ИНН": INN,
            "ФИОРуководителя": "Иванов Иван Иванович",
            "Телефон": "+7 999 123-45-67",
            "Емейл": "ivanov@example.com",
            "Email": "ivanov@example.com",
        }
    ]
}


def _settings(**overrides: Any) -> Settings:
    """@contract Настройки обогащения без чтения реального `.env` (ключ и база подменены)."""
    base: dict[str, Any] = {
        "app_env": "dev",
        "log_level": "DEBUG",
        "hash_salt": "unit-test-salt",
        "max_bot_token": "tok",
        "api_fns_key": "test-key",
        "api_fns_base": "https://api-fns.invalid",
        "enrich_timeout_s": 1.0,
        "enrich_retries": 2,
        "enrich_breaker_failures": 3,
        "enrich_breaker_cooldown_s": 300.0,
        "inn_cache_ttl_days": 30,
    }
    base.update(overrides)
    return Settings(**base)


def _run(factory: Callable[[], Any]) -> Any:
    """@contract Выполняет корутину в отдельном цикле событий (без pytest-asyncio)."""
    return asyncio.run(factory())


def _fetch(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """@contract Чтение временной БД теста отдельным соединением (только SELECT)."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _count(db_path: Path, table: str) -> int:
    """@contract Число строк таблицы во временной БД теста."""
    return int(_fetch(db_path, f"SELECT COUNT(*) AS n FROM {table}")[0]["n"])


class _Calls:
    """@contract Счётчик HTTP-запросов и хранилище последних запросов."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    @property
    def count(self) -> int:
        return len(self.requests)


def _handler(
    calls: _Calls,
    *,
    status: int = 200,
    payload: dict[str, Any] | None = None,
    sleep_s: float = 0.0,
    raise_exc: Exception | None = None,
) -> Callable[[httpx.Request], Any]:
    """@contract Фабрика обработчиков MockTransport с учётом вызовов и задержки."""

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.requests.append(request)
        if sleep_s:
            await asyncio.sleep(sleep_s)
        if raise_exc is not None:
            raise raise_exc
        return httpx.Response(status, json=payload if payload is not None else ORG_PAYLOAD)

    return handler


def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """@contract Отключает реальные паузы ретраев api-fns, записывая их значения."""
    delays: list[float] = []

    async def fake_sleep(value: float) -> None:
        delays.append(value)

    monkeypatch.setattr(api_fns_module, "asyncio", SimpleNamespace(sleep=fake_sleep))
    return delays


# --- успешный ответ и кэш -----------------------------------------------------
def test_lookup_success_maps_public_fields() -> None:
    """@contract Успех -> OrgPublic с публичными полями и source='api_fns'; ИНН/ключ в query."""
    calls = _Calls()
    settings = _settings()

    async def scenario() -> OrgPublic | None:
        client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls)))
        try:
            return await client.lookup(INN)
        finally:
            await client.aclose()

    org = _run(scenario)

    assert org is not None
    assert org.source == "api_fns"
    assert org.name_short == "ООО «РОМАШКА»"
    assert org.name_full.startswith("ОБЩЕСТВО")
    assert org.ogrn == "1027700132195"
    assert org.kpp == "773601001"
    assert org.status == "Действует"
    assert org.region == "г. Москва"
    assert org.okved.startswith("62.01")
    assert calls.count == 1
    request = calls.requests[0]
    assert request.url.params["req"] == INN
    assert request.url.params["key"] == "test-key"
    assert set(org.to_dict()) <= set(PUBLIC_FIELDS) | {"source"}


def test_service_second_lookup_uses_cache(repo, repo_path) -> None:
    """@contract Повторный lookup берётся из кэша: ровно один HTTP-запрос, source='cache'."""
    calls = _Calls()
    settings = _settings()
    client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls)))
    service = EnrichService(settings, repo, client)

    async def scenario():
        first = await service.lookup(INN)
        second = await service.lookup(INN)
        await service.aclose()
        return first, second

    first, second = _run(scenario)

    assert calls.count == 1, "второй запрос должен обслуживаться кэшем"
    assert first.status == "ok" and first.reason == "api_fns"
    assert second.status == "ok" and second.reason == "cache"
    assert second.org is not None and second.org.source == "cache"
    assert _count(repo_path, "inn_cache") == 1


def test_cache_key_is_hmac_not_plain_inn(repo, repo_path) -> None:
    """@contract Ключ кэша — HMAC ИНН, а не открытое значение; в JSON только публичные поля."""
    calls = _Calls()
    settings = _settings()
    client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls)))
    service = EnrichService(settings, repo, client)

    _run(lambda: service.lookup(INN))

    rows = _fetch(repo_path, "SELECT inn_hash, org_json FROM inn_cache")
    assert len(rows) == 1
    inn_hash, org_json = rows[0]["inn_hash"], rows[0]["org_json"]
    assert inn_hash == hash_ref("inn", INN, settings.hash_key)
    assert inn_hash != INN
    assert "\"source\"" in org_json


def test_not_found_is_not_cached_negative(repo, repo_path) -> None:
    """@contract Пустой ответ -> status=not_found, в кэш ничего не пишется (нет негативного кэша)."""
    calls = _Calls()
    settings = _settings()
    client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls, payload={"items": []})))
    service = EnrichService(settings, repo, client)

    result = _run(lambda: service.lookup(INN))

    assert result.status == "not_found"
    assert result.ok is False
    assert _count(repo_path, "inn_cache") == 0


# --- ретраи, breaker, таймаут -------------------------------------------------
def test_5xx_retries_then_degrades(monkeypatch) -> None:
    """@contract 500 -> ENRICH_RETRIES=2 повтора (3 попытки) с backoff, затем EnrichUnavailable."""
    calls = _Calls()
    delays = _no_backoff(monkeypatch)
    settings = _settings()

    async def scenario() -> None:
        client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls, status=500)))
        try:
            with pytest.raises(EnrichUnavailable) as captured:
                await client.lookup(INN)
            assert str(captured.value) == "http:500"
        finally:
            await client.aclose()

    _run(scenario)

    assert calls.count == 3, "1 попытка + 2 повтора"
    assert delays == [0.5, 1.0], "backoff должен расти: 0.5 c, затем 1.0 c"


def test_retry_then_success_returns_org(monkeypatch) -> None:
    """@contract Первый 503, второй 200 -> успех без деградации, ровно 2 запроса."""
    calls = _Calls()
    delays = _no_backoff(monkeypatch)
    settings = _settings()
    inner = _handler(calls)

    async def handler(request: httpx.Request) -> httpx.Response:
        if calls.count == 0:
            calls.requests.append(request)
            return httpx.Response(503, json={"code": "internal"})
        return await inner(request)

    async def scenario() -> OrgPublic | None:
        client = ApiFnsClient(settings, transport=httpx.MockTransport(handler))
        try:
            return await client.lookup(INN)
        finally:
            await client.aclose()

    org = _run(scenario)

    assert org is not None and org.source == "api_fns"
    assert calls.count == 2
    assert delays == [0.5]


def test_three_failures_open_breaker_and_fourth_call_is_offline(monkeypatch) -> None:
    """
    @contract После 3 подряд сбоев breaker открыт на 300 с: 4-й вызов падает без HTTP.
    @belief [INVARIANT: breaker] предохранитель защищает квоту api-fns (≈800 запросов/год).
    """
    calls = _Calls()
    _no_backoff(monkeypatch)
    settings = _settings(enrich_retries=0)  # 1 попытка на lookup, чтобы считать сбои явно

    async def scenario() -> tuple[list[str], str, int]:
        client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls, status=500)))
        reasons: list[str] = []
        try:
            for _ in range(3):
                with pytest.raises(EnrichUnavailable) as captured:
                    await client.lookup(INN)
                reasons.append(str(captured.value))
            calls_before = calls.count
            with pytest.raises(EnrichUnavailable) as captured:
                await client.lookup(INN)
            return reasons, str(captured.value), calls_before
        finally:
            await client.aclose()

    reasons, fourth_reason, calls_before = _run(scenario)

    assert reasons == ["http:500", "http:500", "http:500"]
    assert calls_before == 3, "каждый сбой — один HTTP (retries=0)"
    assert fourth_reason == "breaker_open"
    assert calls.count == calls_before, "открытый breaker не должен ходить в сеть"


def test_auth_error_opens_breaker_immediately_after_three(monkeypatch) -> None:
    """@contract 401 считается сбоем breaker (не 500-повтором): 3 ответа -> breaker open."""
    calls = _Calls()
    _no_backoff(monkeypatch)
    settings = _settings(enrich_retries=2)

    async def scenario() -> None:
        client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls, status=401)))
        try:
            for expected in ("auth", "auth", "auth"):
                with pytest.raises(EnrichUnavailable) as captured:
                    await client.lookup(INN)
                assert str(captured.value) == expected
            assert client.breaker.is_open is True
            with pytest.raises(EnrichUnavailable, match="breaker_open"):
                await client.lookup(INN)
        finally:
            await client.aclose()

    _run(scenario)

    assert calls.count == 3, "401 не повторяется: по одному запросу на lookup"


def test_timeout_raises_unavailable(monkeypatch) -> None:
    """@contract Таймаут httpx -> EnrichUnavailable(network:...), а не «зависший» webhook."""
    calls = _Calls()
    _no_backoff(monkeypatch)
    settings = _settings(enrich_retries=0)

    async def scenario() -> None:
        transport = httpx.MockTransport(
            _handler(calls, raise_exc=httpx.ReadTimeout("timeout", request=httpx.Request("GET", "https://api-fns.invalid")))
        )
        client = ApiFnsClient(settings, transport=transport)
        try:
            with pytest.raises(EnrichUnavailable) as captured:
                await client.lookup(INN)
            assert str(captured.value).startswith("network:")
        finally:
            await client.aclose()

    _run(scenario)
    assert calls.count == 1


def test_breaker_half_open_after_cooldown(monkeypatch) -> None:
    """@contract После cooldown breaker пропускает вызов и сбрасывает счётчик ошибок."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        api_fns_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"], perf_counter=lambda: clock["now"]),
    )
    breaker = CircuitBreaker(threshold=2, cooldown_s=300)
    assert breaker.allow() is True
    breaker.record_failure()
    assert breaker.allow() is True
    breaker.record_failure()
    assert breaker.is_open is True
    assert breaker.allow() is False
    clock["now"] += 301
    assert breaker.allow() is True, "half-open после остывания"
    assert breaker.is_open is False
    breaker.record_success()
    assert breaker.allow() is True


# --- нет ключа: сети быть не должно ------------------------------------------
def test_no_key_means_no_network(monkeypatch, repo) -> None:
    """@contract Без API_FNS_KEY ни один HTTP-клиент не создаётся; статус disabled."""
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("httpx.AsyncClient создан без ключа api-fns")

    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    settings = _settings(api_fns_key="")
    service = EnrichService(settings, repo)

    result = _run(lambda: service.lookup(INN))

    assert result.status == "disabled"
    assert result.reason == "api_key_absent"
    assert result.ok is False
    assert settings.api_fns_enabled is False


def test_client_without_key_raises_before_http() -> None:
    """@contract Клиент без ключа поднимает EnrichUnavailable('api_key_absent') без запросов."""
    calls = _Calls()
    settings = _settings(api_fns_key="")

    async def scenario() -> None:
        client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls)))
        try:
            with pytest.raises(EnrichUnavailable) as captured:
                await client.lookup(INN)
            assert str(captured.value) == "api_key_absent"
        finally:
            await client.aclose()

    _run(scenario)
    assert calls.count == 0


# --- приватность --------------------------------------------------------------
def test_logs_contain_only_hmac_prefix(repo) -> None:
    """
    @contract В логах обогащения нет значения ИНН — только префикс HMAC.
    @belief [INVARIANT] hash_ref('inn', inn, key)[:12] — единственный идентификатор в логах.
    """
    records: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:  # noqa: D102 — тестовый сборщик
            records.append(record.getMessage())

    handler = _Collect()
    logger = logging.getLogger("garant")
    logger.addHandler(handler)
    previous = logger.level
    logger.setLevel(logging.DEBUG)
    settings = _settings()
    calls = _Calls()
    client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls)))
    service = EnrichService(settings, repo, client)
    try:
        _run(lambda: service.lookup(INN))
        _run(lambda: service.lookup(INN))
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)
        _run(lambda: service.aclose())

    text = "\n".join(records)
    assert records, "перехват логов пуст — проверка была бы тривиальной"
    assert INN not in text, "значение ИНН попало в лог"
    assert "test-key" not in text, "ключ api-fns попал в лог"
    marker = short(hash_ref("inn", INN, settings.hash_key))
    assert marker in text, f"в логах нет HMAC-префикса {marker}"


def test_parse_drops_pii_fields(monkeypatch) -> None:
    """@contract Поля ПДн (ФИО/телефон/e-mail) из ответа api-fns не читаются и не попадают в модель."""
    calls = _Calls()
    settings = _settings()

    async def scenario() -> OrgPublic | None:
        client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls, payload=PII_PAYLOAD)))
        try:
            return await client.lookup(INN)
        finally:
            await client.aclose()

    org = _run(scenario)

    assert org is not None
    data = org.to_dict()
    assert set(data) == set(PUBLIC_FIELDS) | {"source"}
    serialized = "\n".join(data.values())
    assert "Иванов" not in serialized
    assert "999" not in serialized
    assert "@" not in serialized


def test_org_public_whitelist_is_closed() -> None:
    """@contract Модель OrgPublic не расширяется: только 10 публичных полей + source."""
    assert PUBLIC_FIELDS == (
        "name_full", "name_short", "ogrn", "kpp", "inn",
        "status", "region", "city", "address", "okved",
    )
    assert OrgPublic(inn=INN).to_dict()["inn"] == INN
    assert set(OrgPublic().to_dict()) == set(PUBLIC_FIELDS) | {"source"}


def test_lookup_uses_normalized_inn(repo) -> None:
    """@contract ИНН с разделителями ищется по нормализованному значению (запрос = 10 цифр)."""
    calls = _Calls()
    settings = _settings()
    client = ApiFnsClient(settings, transport=httpx.MockTransport(_handler(calls)))
    service = EnrichService(settings, repo, client)

    result = _run(lambda: service.lookup("7736 050-003"))

    assert result.ok is True
    assert calls.requests[0].url.params["req"] == INN
    assert validate_inn("7736 050-003") is True
