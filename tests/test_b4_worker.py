# MODULE: tests.test_b4_worker
# PURPOSE: Пункт 5: очередь-воркер (deferred на медленном ИНН, отсутствие второй задачи,
#          живучесть воркера при ошибке, освобождение in-flight и продолжение сессии).
# CONTRACT: медленный шаг -> 200 deferred; повтор того же update не создаёт вторую задачу;
#           ошибка шага возвращает 200 {ok:false,reason:internal} и не убивает воркер.
# DEPENDENCIES: httpx.MockTransport, tests.conftest.{harness,wizard}
# GRACE-MARKUP: v21.0
"""Очередь диалога. Сеть запрещена: api-fns подменён MockTransport с задержкой."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

import httpx
import pytest

from app.core.enrich.api_fns import ApiFnsClient

INN = "7736050003"
API_ENV = {"API_FNS_KEY": "test-key", "API_FNS_BASE": "https://api-fns.invalid"}
ORG_PAYLOAD = {
    "items": [
        {
            "НаимСокрЮЛ": "ООО «РОМАШКА»",
            "ОГРН": "1027700132195",
            "КПП": "773601001",
            "ИНН": INN,
            "Статус": "Действует",
            "РегионНаим": "г. Москва",
        }
    ]
}
SLOW_S = 2.0
BUDGET_S = 0.5


def _handler(calls: list[httpx.Request], *, sleep_s: float = 0.0) -> Callable[[httpx.Request], Any]:
    """@contract Обработчик api-fns с фиксацией вызовов и опциональной задержкой."""

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if sleep_s:
            await asyncio.sleep(sleep_s)
        return httpx.Response(200, json=ORG_PAYLOAD)

    return handler


def _inject(h, handler: Callable[[httpx.Request], Any]) -> None:
    """@contract Подменяет HTTP-клиент обогащения живого приложения на MockTransport."""
    h.set_enrich_client(ApiFnsClient(h.settings, transport=httpx.MockTransport(handler)))


def _to_inn_step(h, wizard, chat: int) -> None:
    """@contract Доводит сессию до шага ИНН (/start -> принимаю)."""
    assert wizard.send(h, chat, "/start").json()["state"] == "consent"
    assert wizard.send(h, chat, "принимаю").json()["state"] == "inn"


def _worker(h):
    """@contract Живой DialogWorker приложения."""
    return h.app.state.worker


def _events_of(h, mid: str) -> int:
    """@contract Число строк events для конкретного update_id."""
    return int(h.rows("SELECT COUNT(*) FROM events WHERE update_id = ?", (f"max:mid:{mid}",))[0][0])


def test_slow_inn_returns_deferred_within_budget(harness, wizard) -> None:
    """
    @contract Медленный api-fns (2 c при бюджете 0.5 c) -> 200 deferred, ACK укладывается в бюджет.
    @belief [INVARIANT: always_200] MAX не получает 5xx и не повторяет доставку бесконечно.
    """
    chat = 9000
    with harness(env=API_ENV, budget=str(BUDGET_S)) as h:
        _inject(h, _handler([], sleep_s=SLOW_S))
        _to_inn_step(h, wizard, chat)

        started = time.perf_counter()
        response = h.client.post("/webhook/max", json={
            "update_type": "message_created",
            "message": {"sender": {"user_id": chat}, "recipient": {"chat_id": chat},
                        "body": {"mid": "slow-1", "text": INN}},
        })
        elapsed = time.perf_counter() - started

        assert response.status_code == 200
        assert response.json() == {"ok": True, "deferred": True, "reason": "budget_exceeded"}
        assert elapsed < BUDGET_S + 0.7, f"ACK занял {elapsed:.2f} c при бюджете {BUDGET_S} c"
        assert _worker(h).workers == h.settings.worker_count


def test_repeat_update_does_not_create_second_job(harness, wizard) -> None:
    """
    @contract Повтор того же update во время обработки -> duplicate, вторая задача не ставится.
    @belief [INVARIANT: no_second_task] in-flight дедуп очереди + дедуп events в роутере.
    """
    chat = 9001
    with harness(env=API_ENV, budget=str(BUDGET_S)) as h:
        _inject(h, _handler([], sleep_s=SLOW_S))
        _to_inn_step(h, wizard, chat)
        payload = {
            "update_type": "message_created",
            "message": {"sender": {"user_id": chat}, "recipient": {"chat_id": chat},
                        "body": {"mid": "dup-1", "text": INN}},
        }

        assert h.client.post("/webhook/max", json=payload).json()["deferred"] is True
        inflight_during = _worker(h).inflight
        repeat = h.client.post("/webhook/max", json=payload)

        assert repeat.status_code == 200
        assert repeat.json() == {"ok": True, "duplicate": True}
        assert inflight_during >= 1, "задача должна ещё выполняться (иначе тест ничего не проверяет)"
        assert _worker(h).pending == 0, "повтор не должен попасть в очередь"

        time.sleep(SLOW_S + 0.3)
        assert _events_of(h, "dup-1") == 1, "апдейт должен быть обработан ровно один раз"


def test_after_deferred_job_finishes_worker_is_free(harness, wizard) -> None:
    """
    @contract После завершения отложенной задачи in-flight пуст, а сессия продолжается.
    @belief [INVARIANT: slow_ok] таймаут не отменяет обработку (asyncio.shield на future).
    """
    chat = 9002
    with harness(env=API_ENV, budget=str(BUDGET_S)) as h:
        calls: list[httpx.Request] = []
        _inject(h, _handler(calls, sleep_s=SLOW_S))
        _to_inn_step(h, wizard, chat)
        assert h.client.post("/webhook/max", json={
            "update_type": "message_created",
            "message": {"sender": {"user_id": chat}, "recipient": {"chat_id": chat},
                        "body": {"mid": "fin-1", "text": INN}},
        }).json()["deferred"] is True

        time.sleep(SLOW_S + 0.3)
        assert _worker(h).inflight == 0, "in-flight не освободился — задача «залипла»"
        assert _worker(h).pending == 0
        assert _events_of(h, "fin-1") == 1
        assert h.counts_all()["org_profiles"] == 1, "отложенная задача должна была сохранить карточку"
        assert len(calls) == 1, "кэш/одна задача: повторный HTTP не нужен"

        # Сессия жива: подтверждение карточки уводит на анкету.
        done = h.client.post("/webhook/max", json={
            "update_type": "message_created",
            "message": {"sender": {"user_id": chat}, "recipient": {"chat_id": chat},
                        "body": {"mid": "fin-2", "text": "верно"}},
        })
        assert done.json() == {"ok": True, "state": "questions"}


def test_worker_error_does_not_kill_webhook(harness, wizard, monkeypatch) -> None:
    """
    @contract Ошибка шага -> 200 {ok:false, reason:internal}; следующий апдейт обрабатывается.
    @belief [INVARIANT] исключение уходит в future, воркер продолжает цикл.
    """
    chat = 9003
    with harness() as h:
        original = h.app.state.router.handle_update
        state = {"fail": True}

        async def flaky(payload: dict[str, Any]) -> dict[str, Any]:
            if state["fail"]:
                raise RuntimeError("worker boom")
            return await original(payload)

        monkeypatch.setattr(h.app.state.router, "handle_update", flaky)

        broken = h.client.post("/webhook/max", json={
            "update_type": "message_created",
            "message": {"sender": {"user_id": chat}, "recipient": {"chat_id": chat},
                        "body": {"mid": "err-1", "text": "/start"}},
        })
        assert broken.status_code == 200
        assert broken.json() == {"ok": False, "reason": "internal"}

        state["fail"] = False
        healthy = h.client.post("/webhook/max", json={
            "update_type": "message_created",
            "message": {"sender": {"user_id": chat}, "recipient": {"chat_id": chat},
                        "body": {"mid": "err-2", "text": "/start"}},
        })
        assert healthy.status_code == 200
        assert healthy.json() == {"ok": True, "state": "consent"}
        assert _worker(h).workers == h.settings.worker_count, "воркеры должны остаться живыми"


def test_worker_survives_series_of_errors(harness, monkeypatch) -> None:
    """@contract Серия ошибок не останавливает воркер: после трёх сбоев апдейт проходит."""
    chat = 9004
    with harness() as h:
        original = h.app.state.router.handle_update
        counter = {"n": 0}

        async def flaky(payload: dict[str, Any]) -> dict[str, Any]:
            counter["n"] += 1
            if counter["n"] <= 3:
                raise RuntimeError("boom")
            return await original(payload)

        monkeypatch.setattr(h.app.state.router, "handle_update", flaky)

        def post(mid: str):
            return h.client.post("/webhook/max", json={
                "update_type": "message_created",
                "message": {"sender": {"user_id": chat}, "recipient": {"chat_id": chat},
                            "body": {"mid": mid, "text": "/start"}},
            })

        for index in range(3):
            assert post(f"series-{index}").json() == {"ok": False, "reason": "internal"}
        assert post("series-ok").json() == {"ok": True, "state": "consent"}
        assert _worker(h).inflight == 0


def test_fast_update_is_processed_inline(harness, wizard) -> None:
    """@contract Быстрый шаг не деградирует: ответ приходит сразу (state, а не deferred)."""
    chat = 9005
    with harness() as h:
        response = wizard.send(h, chat, "/start")
        assert response.json() == {"ok": True, "state": "consent"}
        assert _worker(h).inflight == 0
        assert _worker(h).pending == 0
