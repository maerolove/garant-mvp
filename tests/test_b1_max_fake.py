# MODULE: tests.test_b1_max_fake
# PURPOSE: Проверка клиента MAX и вебхука на подменённом httpx-транспорте: ретраи, backoff, ACK, утечки.
# CONTRACT: 5xx/сеть -> не более MAX_RETRIES повторов с backoff; 200 -> один вызов; 4xx -> без ретраев;
#           таймаут MAX не вешает вебхук (ACK <= 3 c); токен и chat_id не попадают в логи.
# DEPENDENCIES: httpx.MockTransport, tests.conftest.harness
# GRACE-MARKUP: v21.0
"""Пункт 9 обязательного набора: fake-MAX без сети. Все вызовы идут через httpx.MockTransport."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import httpx
import pytest

from app.channels import max_client as max_client_module
from app.channels.max_client import MaxApiError, MaxClient
from app.config import Settings

FAKE_TOKEN = "TEST-TOKEN-DO-NOT-LEAK"


def make_settings(**overrides: Any) -> Settings:
    """@contract Настройки клиента без чтения реального `.env` (токен подменён фиктивным)."""
    base: dict[str, Any] = {
        "app_env": "test",
        "log_level": "DEBUG",
        "max_bot_token": FAKE_TOKEN,
        "max_api_base": "https://max.invalid",
        "max_tls_insecure": False,
        "max_dry_run": False,
        "max_timeout_s": 2.0,
        "max_retries": 3,
        "max_webhook_secret": "",
        "hash_salt": "fake-salt",
        "webhook_budget_s": 2.5,
    }
    base.update(overrides)
    return Settings(**base)


@contextmanager
def fake_transport(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], Any]) -> Iterator[None]:
    """
    @contract Подменяет транспорт httpx.AsyncClient на MockTransport (сеть не используется).
    @pre max_client создаёт клиент сам (внутри `_http`), поэтому патчится класс, а не экземпляр.
    @post После выхода атрибут восстановлен monkeypatch.
    """
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(max_client_module.httpx, "AsyncClient", factory)
    yield


def _run(coro_factory: Callable[[], Any]) -> Any:
    """@contract Выполняет корутину в отдельном цикле событий (без pytest-asyncio)."""
    return asyncio.run(coro_factory())


class _RootCapture(logging.Handler):
    """@contract Собирает записи логгеров, прошедшие через root (включая сторонние библиотеки)."""

    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102 — тестовый сборщик
        self.lines.append(f"{record.levelname} {record.name} {record.getMessage()}")


@contextmanager
def _capture_root(level: int = logging.INFO) -> Iterator[_RootCapture]:
    """@contract Перехват root-логов на заданном уровне (httpx пишет по INFO)."""
    capture = _RootCapture()
    root = logging.getLogger()
    previous = root.level
    root.addHandler(capture)
    root.setLevel(level)
    try:
        yield capture
    finally:
        root.removeHandler(capture)
        root.setLevel(previous)


# --- ретраи -------------------------------------------------------------------
def test_5xx_triggers_three_retries_with_backoff(monkeypatch) -> None:
    """@contract 5xx -> 4 попытки (1 + MAX_RETRIES=3) с backoff 0.25/0.5/0.75 и MaxApiError."""
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503, json={"code": "internal"})

    delays: list[float] = []

    async def fake_sleep(value: float) -> None:
        delays.append(value)

    monkeypatch.setattr(max_client_module, "asyncio", SimpleNamespace(sleep=fake_sleep, run=asyncio.run))

    async def scenario() -> MaxApiError:
        client = MaxClient(make_settings())
        try:
            with pytest.raises(MaxApiError) as captured:
                await client.send_message(4242, "текст")
            return captured.value
        finally:
            await client.aclose()

    with fake_transport(monkeypatch, handler):
        error = _run(scenario)

    assert len(calls) == 4, "ожидалось 3 повтора после первой попытки"
    assert delays == [0.25, 0.5, 0.75], "backoff должен расти линейно до 2 c"
    assert error.status is None
    assert "failed after 4 attempts" in str(error)


def test_network_error_is_retried(monkeypatch) -> None:
    """@contract Сетевое исключение httpx трактуется как повторяемая ошибка (4 попытки)."""
    calls: list[int] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("boom", request=request)

    async def fake_sleep(value: float) -> None:
        return None

    monkeypatch.setattr(max_client_module, "asyncio", SimpleNamespace(sleep=fake_sleep, run=asyncio.run))

    async def scenario() -> None:
        client = MaxClient(make_settings(max_retries=1))
        try:
            with pytest.raises(MaxApiError):
                await client.send_message(4242, "текст")
        finally:
            await client.aclose()

    with fake_transport(monkeypatch, handler):
        _run(scenario)

    assert len(calls) == 2  # 1 попытка + 1 повтор


def test_200_is_single_call(monkeypatch) -> None:
    """@contract Успешный ответ -> ровно один HTTP-вызов, без ретраев."""
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"message": {"body": {"mid": "x"}}})

    async def scenario() -> dict[str, Any]:
        client = MaxClient(make_settings())
        try:
            return await client.send_message(4242, "привет")
        finally:
            await client.aclose()

    with fake_transport(monkeypatch, handler):
        result = _run(scenario)

    assert len(calls) == 1
    assert result["message"]["body"]["mid"] == "x"
    request = calls[0]
    assert request.headers["authorization"] == FAKE_TOKEN, "токен передаётся без префикса Bot"
    assert request.url.params["chat_id"] == "4242"
    assert json.loads(request.read()) == {"text": "привет"}


def test_4xx_is_not_retried(monkeypatch) -> None:
    """@contract 401 -> MaxApiError(status=401) с единственной попыткой."""
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(401, json={"code": "verify.token"})

    async def scenario() -> MaxApiError:
        client = MaxClient(make_settings())
        try:
            with pytest.raises(MaxApiError) as captured:
                await client.send_message(4242, "текст")
            return captured.value
        finally:
            await client.aclose()

    with fake_transport(monkeypatch, handler):
        error = _run(scenario)

    assert len(calls) == 1
    assert error.status == 401


def test_empty_body_204_is_tolerated(monkeypatch) -> None:
    """@contract Пустое тело ответа (204) не роняет клиент: возвращается {}."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204)

    async def scenario() -> dict[str, Any]:
        client = MaxClient(make_settings())
        try:
            return await client.send_message(4242, "текст")
        finally:
            await client.aclose()

    with fake_transport(monkeypatch, handler):
        assert _run(scenario) == {}


# --- утечки в логах -----------------------------------------------------------
def test_token_never_appears_in_logs(monkeypatch) -> None:
    """@contract Ни одна строка логов (включая сторонние логгеры) не содержит токен."""
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True})

    async def scenario() -> None:
        client = MaxClient(make_settings())
        try:
            await client.send_message(4242, "привет")
            await client.get_me()
        finally:
            await client.aclose()

    with _capture_root() as capture, fake_transport(monkeypatch, handler):
        _run(scenario)

    text = "\n".join(capture.lines)
    assert calls, "вызовы должны были произойти"
    assert FAKE_TOKEN not in text
    assert FAKE_TOKEN[:16] not in text


def test_open_chat_id_absent_from_logs_on_real_send(monkeypatch) -> None:
    """
    @contract На боевом пути (MAX_DRY_RUN=0) открытый chat_id не попадает в логи.
    @belief [REGRESSION: D1] Ранее httpx на уровне INFO писал `POST .../messages?chat_id=...`;
           контракт «chat_id логируется только хешем» нарушался на реальном транспорте.
           Закрыто глушением httpx/httpcore (WARNING) + QueryRedactionFilter; тест держит это в силе.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    async def scenario() -> None:
        client = MaxClient(make_settings())
        try:
            await client.send_message(777666555, "привет")
        finally:
            await client.aclose()

    with _capture_root(logging.INFO) as capture, fake_transport(monkeypatch, handler):
        _run(scenario)

    text = "\n".join(capture.lines)
    assert "777666555" not in text, "открытый chat_id попал в логи через сторонний логгер"


# --- вебхук под нагрузкой/сбоем MAX ------------------------------------------
def test_webhook_ack_within_budget_on_slow_max(harness, mk_update, monkeypatch) -> None:
    """
    @contract Медленный MAX (10 c) не вешает вебхук: ACK <= 3 c, ответ 200 deferred.
    @belief [INVARIANT: always_200] деградация важнее обработки: MAX повторяет доставку на любой не-200.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(10)
        return httpx.Response(200, json={"ok": True})

    with fake_transport(monkeypatch, handler), harness(dry_run="0") as h:
        slow_client = MaxClient(h.settings)
        h.app.state.max_client = slow_client
        h.app.state.router._client = slow_client

        started = time.perf_counter()
        response = h.client.post("/webhook/max", json=mk_update(4243, "/start", mid="slow-1"))
        elapsed = time.perf_counter() - started

        assert response.status_code == 200
        assert elapsed < 3.0, f"ACK занял {elapsed:.2f} c (бюджет 3 c)"
        assert response.json() == {"ok": True, "deferred": True, "reason": "budget_exceeded"}
        # Сессия уже в БД: апдейт не теряется, даже если ответ отложен.
        assert h.counts() == {"sessions": 1, "events": 1, "consents": 0}
        assert h.rows("SELECT state FROM sessions")[0][0] == "consent"


def test_webhook_stays_200_when_max_returns_500(harness, mk_update, monkeypatch) -> None:
    """@contract Исчерпание ретраев MAX не превращает вебхук в 5xx: ответ 200."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"code": "internal"})

    with fake_transport(monkeypatch, handler), harness(dry_run="0") as h:
        client = MaxClient(h.settings)
        h.app.state.max_client = client
        h.app.state.router._client = client

        started = time.perf_counter()
        response = h.client.post("/webhook/max", json=mk_update(4244, "/start", mid="fail-1"))
        elapsed = time.perf_counter() - started

        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert response.json().get("state") == "consent", "ошибка отправки не должна отменять шаг FSM"
        assert elapsed < 3.0
        assert h.counts() == {"sessions": 1, "events": 1, "consents": 0}


def test_dry_run_never_constructs_http_client(harness, mk_update, monkeypatch) -> None:
    """@contract MAX_DRY_RUN=1: httpx.AsyncClient не создаётся вовсе (сетевых вызовов нет)."""

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("httpx.AsyncClient создан при MAX_DRY_RUN=1")

    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    with harness(dry_run="1") as h:
        assert h.client.post("/webhook/max", json=mk_update(4245, "/start", mid="dry-1")).status_code == 200
        assert h.client.post("/webhook/max", json=mk_update(4245, "принимаю", mid="dry-2")).status_code == 200
        assert len(h.sends) == 3
        assert all(item["dry_run"] is True for item in h.sends)
        assert h.counts()["consents"] == 1


# --- контракты клиента без сети ----------------------------------------------
def test_set_webhook_requires_https() -> None:
    """@contract set_webhook(http://...) -> ValueError до любого сетевого вызова."""
    client = MaxClient(make_settings())
    with pytest.raises(ValueError):
        _run(lambda: client.set_webhook("http://mvp.garant-plus.pro/webhook/max"))


def test_send_message_rejects_empty_text() -> None:
    """@contract Пустой текст -> ValueError (в сеть не уходит)."""
    client = MaxClient(make_settings())
    with pytest.raises(ValueError):
        _run(lambda: client.send_message(1, "   "))


def test_tls_verify_follows_settings_and_warns_in_insecure_mode(monkeypatch) -> None:
    """@contract MAX_TLS_INSECURE=1 -> verify=False + WARNING; 0 -> verify=True без WARNING."""
    seen: list[object] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"user": {"user_id": 1}})

    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        seen.append(kwargs.get("verify"))
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(max_client_module.httpx, "AsyncClient", factory)

    async def scenario(insecure: bool) -> None:
        client = MaxClient(make_settings(max_tls_insecure=insecure))
        try:
            await client.get_me()
        finally:
            await client.aclose()

    with _capture_root() as capture:
        _run(lambda: scenario(False))
        _run(lambda: scenario(True))

    assert seen == [True, False], "verify должен отражать MAX_TLS_INSECURE"
    insecure_logs = [line for line in capture.lines if "TLS_INSECURE" in line]
    assert len(insecure_logs) == 1, "предупреждение об отключённой проверке TLS печатается один раз"


def test_ca_bundle_path_wins_over_insecure_flag(monkeypatch, tmp_path) -> None:
    """
    @contract Заданный MAX_CA_BUNDLE -> verify = путь к PEM (не bool), даже при MAX_TLS_INSECURE=1.
    @belief [INVARIANT: ca_bundle_wins] доверенный бандл Минцифры предпочтительнее отключения проверки.
    """
    seen: list[object] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"user": {"user_id": 1}})

    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        seen.append(kwargs.get("verify"))
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(max_client_module.httpx, "AsyncClient", factory)
    bundle = tmp_path / "russian_trusted.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")

    async def scenario() -> None:
        client = MaxClient(make_settings(max_ca_bundle=str(bundle), max_tls_insecure=True))
        try:
            await client.get_me()
        finally:
            await client.aclose()

    _run(scenario)

    assert seen == [str(bundle)], "verify должен стать путём к CA-бандлу"


def test_ca_bundle_setting_resolution() -> None:
    """@contract Относительный MAX_CA_BUNDLE разрешается от корня проекта; пустой -> None."""
    empty = make_settings(max_ca_bundle="")
    assert empty.ca_bundle_path is None

    relative = make_settings(max_ca_bundle="certs/root.pem")
    resolved = relative.ca_bundle_path
    assert resolved is not None
    assert resolved.is_absolute()
    assert resolved.name == "root.pem"
    assert resolved.parent.name == "certs"
