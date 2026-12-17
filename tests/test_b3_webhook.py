# MODULE: tests.test_b3_webhook
# PURPOSE: Пункты 5 (секрет: constant-time, fail-closed) и 6 (deferred на медленном ИНН) + FSM-карточка ИНН.
# CONTRACT: верный секрет 200, неверный/отсутствующий 403, пустой секрет в prod 503;
#           медленный api-fns не вешает вебхук (deferred 200) и не создаёт вторую обработку.
# DEPENDENCIES: httpx.MockTransport, tests.conftest.{harness,mk_update}
# GRACE-MARKUP: v21.0
"""Вебхук MAX в B3: секрет, fail-closed, карточка организации и деградация по бюджету."""

from __future__ import annotations

import time
from typing import Any, Callable
from urllib.parse import quote

import httpx
import pytest

from app.config import Settings
from app.core.enrich.api_fns import ApiFnsClient
from app.core.hashing import hash_ref

ORG_PAYLOAD = {
    "items": [
        {
            "НаимПолнЮЛ": "ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ «РОМАШКА»",
            "НаимСокрЮЛ": "ООО «РОМАШКА»",
            "ОГРН": "1027700132195",
            "КПП": "773601001",
            "ИНН": "7736050003",
            "Статус": "Действует",
            "РегионНаим": "г. Москва",
            "Город": "Москва",
            "АдресПолн": "119034, г. Москва, ул. Пречистенка, д. 10",
            "ОКВЭД": "62.01 Разработка ПО",
        }
    ]
}
INN = "7736050003"
API_ENV = {"API_FNS_KEY": "test-key", "API_FNS_BASE": "https://api-fns.invalid"}


def _inject(h, handler: Callable[[httpx.Request], Any]) -> None:
    """@contract Подменяет HTTP-клиент обогащения живого приложения на MockTransport."""
    h.set_enrich_client(ApiFnsClient(h.settings, transport=httpx.MockTransport(handler)))


def _fast_handler(calls: list[httpx.Request], *, sleep_s: float = 0.0) -> Callable[[httpx.Request], Any]:
    """@contract Обработчик api-fns: фиксируем вызовы и (опционально) тормозим ответ."""

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if sleep_s:
            import asyncio

            await asyncio.sleep(sleep_s)
        return httpx.Response(200, json=ORG_PAYLOAD)

    return handler


def _begin(h, mk_update, chat_id: int = 6000, prefix: str = "w") -> None:
    """@contract Доводит сессию до шага ИНН (/start -> принимаю)."""
    assert h.client.post("/webhook/max", json=mk_update(chat_id, "/start", mid=f"{prefix}-1")).json()["state"] == "consent"
    assert h.client.post("/webhook/max", json=mk_update(chat_id, "принимаю", mid=f"{prefix}-2")).json()["state"] == "inn"


# --- 5. секрет ----------------------------------------------------------------
def test_correct_secret_200(harness, mk_update) -> None:
    """@contract Верный секрет в пути -> 200 и обработка апдейта."""
    with harness(secret="s3cret") as h:
        response = h.client.post("/webhook/max/s3cret", json=mk_update(6100, "/start", mid="s-1"))
        assert response.status_code == 200
        assert response.json() == {"ok": True, "state": "consent"}
        assert h.counts()["sessions"] == 1


def test_wrong_secret_403_without_side_effects(harness, mk_update) -> None:
    """@contract Неверный секрет -> 403, ни записи, ни отправки."""
    with harness(secret="s3cret") as h:
        response = h.client.post("/webhook/max/nope", json=mk_update(6101, "/start", mid="s-2"))
        assert response.status_code == 403
        assert h.counts() == {"sessions": 0, "events": 0, "consents": 0}
        assert h.sends == []


def test_missing_secret_segment_is_403_when_configured(harness, mk_update) -> None:
    """@contract Задан секрет -> `/webhook/max` без сегмента тоже 403 (нет «тихого» обхода)."""
    with harness(secret="s3cret") as h:
        response = h.client.post("/webhook/max", json=mk_update(6102, "/start", mid="s-3"))
        assert response.status_code == 403
        assert h.counts() == {"sessions": 0, "events": 0, "consents": 0}


@pytest.mark.parametrize(
    "provided",
    ["S3CRET", "s3cret ", "s3cre", "s3cretx", "s" * 500, "短", "🔑", "s3cret\u0000trick"],
)
def test_foreign_secrets_are_rejected_without_500(harness, mk_update, provided: str) -> None:
    """
    @contract Любой чужой секрет (регистр, длина, unicode, NUL) -> 403, а не 500.
    @belief [INVARIANT: constant_time] hmac.compare_digest по байтам не падает на не-ASCII.
    """
    with harness(secret="s3cret") as h:
        response = h.client.post(f"/webhook/max/{quote(provided, safe='')}", json=mk_update(6103, "/start", mid="s-4"))
        assert response.status_code == 403
        assert response.json()["reason"] == "forbidden"
        assert h.counts()["events"] == 0


def test_unicode_secret_matches_when_configured(harness, mk_update) -> None:
    """@contract Не-ASCII секрет работает: совпадение даёт 200, несовпадение — 403."""
    secret = "пароль-секрет"
    with harness(secret=secret) as h:
        ok = h.client.post(f"/webhook/max/{quote(secret)}", json=mk_update(6104, "/start", mid="s-5"))
        assert ok.status_code == 200
        bad = h.client.post("/webhook/max/пароль-другой", json=mk_update(6105, "/start", mid="s-6"))
        assert bad.status_code == 403


def test_empty_secret_in_prod_is_503_fail_closed(harness, mk_update) -> None:
    """
    @contract В prod без секрета вебхук отвечает 503 и НЕ обрабатывает апдейт (fail-closed).
    @belief [INVARIANT: fail_closed_prod] ветка недостижима при штатном старте (гейт),
           поэтому настройки прод-режима подставляются в поднятое приложение.
    """
    with harness(secret="") as h:
        h.app.state.settings = Settings(app_env="prod", hash_salt="p" * 40, max_webhook_secret="")
        response = h.client.post("/webhook/max", json=mk_update(6106, "/start", mid="s-7"))
        assert response.status_code == 503
        assert response.json() == {"ok": False, "reason": "webhook_secret_missing"}
        assert h.counts() == {"sessions": 0, "events": 0, "consents": 0}


def test_webhook_secret_is_not_logged(harness, mk_update) -> None:
    """@contract Значение секрета не попадает в логи даже при несовпадении."""
    with harness(secret="top-secret-value") as h:
        h.client.post("/webhook/max/wrong", json=mk_update(6107, "/start", mid="s-8"))
        h.client.post("/webhook/max/top-secret-value", json=mk_update(6107, "/start", mid="s-9"))
        assert "top-secret-value" not in h.log_text


# --- карточка организации (FSM B3) -------------------------------------------
def test_valid_inn_shows_card_and_confirm_moves_to_questions(harness, mk_update) -> None:
    """
    @contract Валидный ИНН -> карточка (название/ОГРН/статус/регион) без эха ИНН;
              «верно» -> questions, организация помечена подтверждённой.
    """
    with harness(env=API_ENV) as h:
        calls: list[httpx.Request] = []
        _inject(h, _fast_handler(calls))
        _begin(h, mk_update, 6200, "card")

        response = h.client.post("/webhook/max", json=mk_update(6200, INN, mid="card-3"))
        assert response.json() == {"ok": True, "state": "inn"}
        card = h.sends[-1]["text"]
        assert "ООО «РОМАШКА»" in card
        assert "1027700132195" in card
        assert "Действует" in card
        assert INN not in card, "ИНН не должен попадать в текст ответа"

        assert h.counts_all()["org_profiles"] == 1
        row = h.rows("SELECT confirmed, inn_hash, source FROM org_profiles")[0]
        assert row[0] == 0, "до подтверждения организация ожидает"
        assert row[1] == hash_ref("inn", INN, h.settings.hash_key)
        assert row[2] == "api_fns"

        confirmed = h.client.post("/webhook/max", json=mk_update(6200, "верно", mid="card-4"))
        assert confirmed.json() == {"ok": True, "state": "questions"}
        assert h.rows("SELECT confirmed FROM org_profiles")[0][0] == 1
        assert "Шаг вопросов" in h.sends[-1]["text"]
        assert len(calls) == 1, "кэш должен был отдать данные повторно без HTTP"


def test_change_org_clears_profile_and_allows_manual(harness, mk_update) -> None:
    """@contract «изменить» очищает организацию; ручное название -> карточка -> подтверждение."""
    with harness(env=API_ENV) as h:
        _inject(h, _fast_handler([]))
        _begin(h, mk_update, 6300, "chg")
        h.client.post("/webhook/max", json=mk_update(6300, INN, mid="chg-3"))
        assert h.counts_all()["org_profiles"] == 1

        changed = h.client.post("/webhook/max", json=mk_update(6300, "изменить", mid="chg-4"))
        assert changed.json() == {"ok": True, "state": "inn"}
        assert h.counts_all()["org_profiles"] == 0, "организация должна быть удалена"
        assert "Пришлите ИНН" in h.sends[-1]["text"]

        manual = h.client.post("/webhook/max", json=mk_update(6300, "ООО Тестовое", mid="chg-5"))
        assert manual.json() == {"ok": True, "state": "inn"}
        assert "ООО Тестовое" in h.sends[-1]["text"]
        source = h.rows("SELECT source, inn_hash FROM org_profiles")[0]
        assert source[0] == "manual"
        assert source[1] == "", "для ручного ввода ИНН нет"

        done = h.client.post("/webhook/max", json=mk_update(6300, "верно", mid="chg-6"))
        assert done.json() == {"ok": True, "state": "questions"}


def test_manual_token_shows_prompt(harness, mk_update) -> None:
    """@contract «вручную» -> подсказка про название, состояние остаётся inn."""
    with harness() as h:
        _begin(h, mk_update, 6400, "man")
        response = h.client.post("/webhook/max", json=mk_update(6400, "вручную", mid="man-3"))
        assert response.json() == {"ok": True, "state": "inn"}
        assert "название организации" in h.sends[-1]["text"]
        assert h.counts_all()["org_profiles"] == 0


def test_not_found_and_disabled_degrade_to_manual(harness, mk_update) -> None:
    """
    @contract not_found -> предложение ввести название; без ключа api-fns -> деградация без сети.
    @belief [INVARIANT] обогащение необязательно: шаг ИНН всегда можно пройти вручную.
    """
    with harness(env=API_ENV) as h:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"items": []})

        _inject(h, handler)
        _begin(h, mk_update, 6500, "nf")
        response = h.client.post("/webhook/max", json=mk_update(6500, INN, mid="nf-3"))
        assert response.json() == {"ok": True, "state": "inn"}
        assert "данных в реестре нет" in h.sends[-1]["text"]
        assert h.counts_all()["org_profiles"] == 0

    with harness() as h:  # ключа нет вовсе
        _begin(h, mk_update, 6501, "nokey")
        response = h.client.post("/webhook/max", json=mk_update(6501, INN, mid="nokey-3"))
        assert response.json() == {"ok": True, "state": "inn"}
        assert "недоступен" in h.sends[-1]["text"]
        assert "название организации" in h.sends[-1]["text"]

        name = h.client.post("/webhook/max", json=mk_update(6501, "Ромашка", mid="nokey-4"))
        assert name.json() == {"ok": True, "state": "inn"}
        assert h.rows("SELECT source FROM org_profiles")[0][0] == "manual"


# --- 6. deferred на медленном ИНН --------------------------------------------
def test_slow_inn_returns_deferred_without_duplication(harness, mk_update) -> None:
    """
    @contract Медленный api-fns (> бюджета 2.5 с) -> 200 deferred; повтор того же update — duplicate;
              состояние сессии не портится, организация не сохраняется частично.
    @belief [INVARIANT: always_200] MAX не должен получать 5xx и повторять доставку бесконечно.
    """
    with harness(env=API_ENV, budget="1.0") as h:
        calls: list[httpx.Request] = []
        _inject(h, _fast_handler(calls, sleep_s=5.0))
        _begin(h, mk_update, 6600, "slow")

        payload = mk_update(6600, INN, mid="slow-3")
        started = time.perf_counter()
        response = h.client.post("/webhook/max", json=payload)
        elapsed = time.perf_counter() - started

        assert response.status_code == 200
        assert response.json() == {"ok": True, "deferred": True, "reason": "budget_exceeded"}
        assert elapsed < 3.0, f"ACK занял {elapsed:.2f} c"
        assert h.counts_all()["org_profiles"] == 0, "таймаут не должен оставлять половину состояния"
        assert h.rows("SELECT state FROM sessions")[0][0] == "inn"

        repeat = h.client.post("/webhook/max", json=payload)
        assert repeat.status_code == 200
        assert repeat.json() == {"ok": True, "duplicate": True}
        assert h.counts() == {"sessions": 1, "events": 3, "consents": 1}
        assert len(calls) <= 2, "повторная доставка не должна запускать второй lookup"


def test_after_deferred_session_continues_normally(harness, mk_update) -> None:
    """@contract После deferred диалог продолжается: тот же ИНН с быстрым ответом даёт карточку."""
    with harness(env=API_ENV, budget="1.0") as h:
        _inject(h, _fast_handler([], sleep_s=5.0))
        _begin(h, mk_update, 6700, "rec")
        assert h.client.post("/webhook/max", json=mk_update(6700, INN, mid="rec-3")).json().get("deferred") is True

        _inject(h, _fast_handler([]))  # «сеть ожила»
        card = h.client.post("/webhook/max", json=mk_update(6700, INN, mid="rec-4"))
        assert card.json() == {"ok": True, "state": "inn"}
        assert "ООО «РОМАШКА»" in h.sends[-1]["text"]
        assert h.rows("SELECT confirmed FROM org_profiles")[0][0] == 0
