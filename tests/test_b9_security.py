# MODULE: tests.test_b9_security
# PURPOSE: B9: партия 1+2 аудита — авторизация API (#1), apply-import (#2), секрет webhook (#3),
#          гонка одноразовой ссылки (#4), KDF-DoS (#5), лимит тела (#6), TG parity (#7), purge loop (#8),
#          graceful shutdown SIGTERM (#9), прод-гейты PUBLIC_BASE_URL/API_TOKEN (#10/#11), minor.
# CONTRACT: при заданном API_TOKEN все /profile/* и /documents/* требуют Bearer (401 без него),
#           /healthz, /readyz и /d/{token} остаются открытыми; привязка импорта — только серверная;
#           KDF-параметры файла не принимаются; тело >64 КБ -> 413; один токен /d -> один 200.
# DEPENDENCIES: tests.conftest, app.api.auth, app.channels.tg_router, app.config, app.run_bots
# GRACE-MARKUP: v21.0
"""Партия безопасности 1+2: тесты по факту кода B9. Сеть запрещена, всё в tmp_path."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.channels.tg_router import TgUpdateRouter
from app.config import DEFAULT_PUBLIC_BASE_URL, PROJECT_ROOT, Settings, ensure_prod_ready
from app.core.hashing import hash_ref

API_TOKEN = "test-api-token-0123456789abcdef"  # >= 16 символов
PROFILE_ENV = {
    "PROFILE_MASTER_KEY": "test-master-key-0123456789abcdef0123456789abcdef",
    "HASH_SALT": "test-salt-0123456789abcdef0123456789abcdef",
}
ROUTE = ["1_5", "accounting", "win10", "vipnet", "none", "uz3", "no", "пропустить"]
CODE_RE = re.compile(r"[A-Z2-7]{4}-[A-Z2-7]{4}-[A-Z2-7]{4}")
URL_CODE_RE = re.compile(r"/profile/(cli_[0-9a-f]+)/export")
CHAT_A = 1001
CHAT_B = 1002
CHAT_TG = 777001


# --- вспомогательное ----------------------------------------------------------
def _rows(h, sql: str, params: tuple = ()) -> list[dict]:
    """@contract Чтение тестовой БД (имена колонок как в SQLite)."""
    import sqlite3

    conn = sqlite3.connect(str(h.db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _bearer(token: str = API_TOKEN) -> dict[str, str]:
    """@contract Заголовок Authorization: Bearer <token>."""
    return {"Authorization": f"Bearer {token}"}


def _complete(h, wizard, chat: int = CHAT_A, org: str = "ООО Ромашка") -> None:
    """@contract Полный проход анкеты + «подтвердить» (профиль и сборка созданы)."""
    wizard.enter_questions(h, chat, org=org)
    wizard.send(h, chat, "commercial")
    for value in ROUTE:
        wizard.send(h, chat, value)
    response = wizard.send(h, chat, "подтвердить")
    assert response.json()["state"] == "build"


def _profile(h, chat: int = CHAT_A) -> dict:
    """@contract Строка профиля чата (client_id/chat_ref/profile_version)."""
    chat_ref = hash_ref("max", chat, h.settings.hash_key)
    rows = _rows(h, "SELECT client_id, chat_ref, profile_version FROM client_profiles WHERE chat_ref = ?", (chat_ref,))
    assert len(rows) == 1, rows
    return rows[0]


def _export_in_chat(h, wizard, chat: int = CHAT_A) -> tuple[str, str, str]:
    """@contract /profile_export в чате -> (код, client_id, текст файла профиля)."""
    wizard.send(h, chat, "/profile_export")
    match = CODE_RE.search(h.sends[-1]["text"])
    assert match, h.sends[-1]["text"]
    client_id = _profile(h, chat)["client_id"]
    response = h.client.get(f"/profile/{client_id}/export", headers=_bearer())
    # В чате API_TOKEN не задан (dev-открыто); заголовок не мешает.
    if response.status_code == 401:
        response = h.client.get(f"/profile/{client_id}/export")
    assert response.status_code == 200, response.text
    return match.group(0), client_id, response.text


def _pem(tmp_path: Path) -> str:
    """@contract Временный PEM-файл (для MAX_CA_BUNDLE в прод-гейтах)."""
    path = tmp_path / "bundle.pem"
    path.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    return str(path)


def _prod_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """@contract Полный валидный прод-ENV (переопределяется параметрами теста)."""
    env = {
        "APP_ENV": "prod",
        "HASH_SALT": "p" * 40,
        "MAX_WEBHOOK_SECRET": "prod-webhook-secret",
        "MAX_TLS_INSECURE": "0",
        "MAX_CA_BUNDLE": _pem(tmp_path),
        "API_TOKEN": API_TOKEN,
        "PROFILE_MASTER_KEY": "m" * 40,
        "PUBLIC_BASE_URL": "https://garant.example.ru",
        "PURGE_INTERVAL_S": "0",
        # Прод-гейты: dry-run и включённый TG без токена в prod запрещены.
        "MAX_DRY_RUN": "0",
        "TELEGRAM_BOT_TOKEN": "tg-token",
        "RUN_TG": "1",
        "RUN_MAX": "1",
    }
    env.update(overrides)
    return env


def _prod_settings(tmp_path: Path, **overrides) -> Settings:
    """@contract Settings для юнит-проверок ensure_prod_ready (валидная база, переопределения точечные)."""
    base: dict = {
        "app_env": "prod",
        "hash_salt": "p" * 40,
        "max_webhook_secret": "secret",
        "max_tls_insecure": False,
        "max_ca_bundle": _pem(tmp_path),
        "max_bot_token": "bot-token",
        "profile_master_key": "m" * 40,
        "api_token": API_TOKEN,
        "public_base_url": "https://garant.example.ru",
        "telegram_bot_token": "tg-token",
        "run_tg": True,
        "run_max": True,
        "max_dry_run": False,
    }
    base.update(overrides)
    return Settings(**base)


# --- 1. API auth ---------------------------------------------------------------
def test_api_endpoints_require_bearer_when_token_set(harness, wizard) -> None:
    """
    @contract При заданном API_TOKEN все /profile/* и /documents/* без заголовка -> 401 с WWW-Authenticate,
              ни одно действие (включая удаление) не выполняется.
    @belief [INVARIANT: api_auth] 401 приходит до обработки тела и обращений к БД.
    """
    with harness(env={**PROFILE_ENV, "API_TOKEN": API_TOKEN}) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id, file_text = _export_in_chat(h, wizard, CHAT_A)

        calls = [
            ("GET", f"/profile/{client_id}", {}),
            ("GET", f"/profile/{client_id}/export", {}),
            ("POST", f"/profile/{client_id}/delete", {"json": {"confirm": True}}),
            ("POST", "/documents/build", {"json": {"client_id": client_id}}),
            ("GET", "/documents/schema.svg", {"params": {"client_id": client_id}}),
            ("POST", "/profile/import", {"content": file_text.encode("utf-8")}),
            ("POST", f"/profile/{client_id}/apply-import", {"json": {"token": "imp_x", "code": code}}),
        ]
        for method, path, kwargs in calls:
            response = h.client.request(method, path, **kwargs)
            assert response.status_code == 401, f"{method} {path}: {response.status_code}"
            assert response.headers.get("www-authenticate") == "Bearer"
            assert response.json().get("detail") == "unauthorized"
            assert API_TOKEN not in response.text, "токен не должен эхом попадать в ответ"

        assert _rows(h, "SELECT COUNT(*) AS n FROM client_profiles")[0]["n"] == 1, "удаление без токена не прошло"
        assert _rows(h, "SELECT COUNT(*) AS n FROM profile_versions")[0]["n"] == 1


def test_api_endpoints_work_with_valid_bearer(harness, wizard) -> None:
    """@contract С валидным Bearer те же эндпоинты отвечают обычными кодами (200/400), а не 401."""
    with harness(env={**PROFILE_ENV, "API_TOKEN": API_TOKEN}) as h:
        _complete(h, wizard, CHAT_B)
        code, client_id, file_text = _export_in_chat(h, wizard, CHAT_B)
        headers = _bearer()

        card = h.client.get(f"/profile/{client_id}", headers=headers)
        assert card.status_code == 200 and card.json()["ok"] is True

        export = h.client.get(f"/profile/{client_id}/export", headers=headers)
        assert export.status_code == 200 and export.text == file_text

        schema = h.client.get("/documents/schema.svg", params={"client_id": client_id}, headers=headers)
        assert schema.status_code == 200 and schema.headers["content-type"].startswith("image/svg+xml")

        build = h.client.post("/documents/build", json={"client_id": client_id}, headers=headers)
        assert build.status_code == 200 and build.json()["documents"] == 8

        imported = h.client.post("/profile/import", content=file_text.encode("utf-8"), headers=headers)
        assert imported.status_code == 200
        ticket = imported.json()
        assert ticket["attempts_left"] == 3 and ticket["token"].startswith("imp_")

        applied = h.client.post(
            f"/profile/{client_id}/apply-import",
            json={"token": ticket["token"], "code": code},
            headers=headers,
        )
        assert applied.status_code == 200, applied.text
        assert applied.json()["ok"] is True and applied.json()["profile_version"] == 2

        no_confirm = h.client.post(f"/profile/{client_id}/delete", json={}, headers=headers)
        assert no_confirm.status_code == 400 and no_confirm.json()["reason"] == "confirmation_required"
        deleted = h.client.post(f"/profile/{client_id}/delete", json={"confirm": True}, headers=headers)
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True


def test_api_auth_rejects_wrong_and_malformed_tokens(harness, wizard) -> None:
    """@contract Неверный/укороченный/чужой токен и не-Bearer схемы -> 401; корректный Bearer -> 200."""
    bad_headers = [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer wrong-token-0123456789"},
        {"Authorization": f"Bearer {API_TOKEN[:-1]}"},
        {"Authorization": f"Bearer {API_TOKEN}x"},
        {"Authorization": API_TOKEN},
        {"Authorization": f"Basic {API_TOKEN}"},
        {"Authorization": f"Token {API_TOKEN}"},
        {"Authorization": f"Bearer{API_TOKEN}"},
    ]
    accepted_headers = [
        {"Authorization": f"Bearer {API_TOKEN}"},
        {"Authorization": f"bearer {API_TOKEN}"},
        {"Authorization": f"Bearer  {API_TOKEN} "},
    ]
    with harness(env={**PROFILE_ENV, "API_TOKEN": API_TOKEN}) as h:
        _complete(h, wizard, CHAT_A)
        client_id = _profile(h, CHAT_A)["client_id"]

        for headers in bad_headers:
            response = h.client.get(f"/profile/{client_id}", headers=headers)
            assert response.status_code == 401, f"{headers!r}: {response.status_code}"
            assert response.headers.get("www-authenticate") == "Bearer"

        for headers in accepted_headers:
            response = h.client.get(f"/profile/{client_id}", headers=headers)
            assert response.status_code == 200, f"{headers!r}: {response.status_code}"


def test_health_ready_and_download_link_do_not_require_token(harness, wizard) -> None:
    """@contract /healthz, /readyz и одноразовая /d/{token} работают без Bearer даже при заданном API_TOKEN."""
    with harness(env={**PROFILE_ENV, "API_TOKEN": API_TOKEN}) as h:
        _complete(h, wizard, CHAT_A)
        token = re.search(r"/d/([A-Za-z0-9_\-]+)", h.sends[-1]["text"]).group(1)

        assert h.client.get("/healthz").status_code == 200
        assert h.client.get("/readyz").status_code == 200

        download = h.client.get(f"/d/{token}")
        assert download.status_code == 200
        assert download.headers["content-type"].startswith("application/zip")
        assert h.client.get(f"/d/{token}").status_code == 404


def test_api_is_open_in_dev_without_token(harness, wizard) -> None:
    """@contract Без API_TOKEN (dev) эндпоинты открыты, а в лог пишется предупреждение."""
    with harness(env=PROFILE_ENV) as h:
        assert h.settings.api_auth_enabled is False
        _complete(h, wizard, CHAT_A)
        client_id = _profile(h, CHAT_A)["client_id"]

        response = h.client.get(f"/profile/{client_id}")
        assert response.status_code == 200
        assert "API_TOKEN is empty" in h.log_text
        assert "/profile/*" in h.log_text


def test_prod_startup_fails_without_api_token(harness, tmp_path) -> None:
    """@contract В prod пустой API_TOKEN -> RuntimeError на старте приложения (lifespan), не 200-ответы."""
    env = _prod_env(tmp_path, API_TOKEN="")
    with pytest.raises(RuntimeError) as captured:
        with harness(env=env, bot_token="prod-bot-token"):
            pass
    assert "API_TOKEN" in str(captured.value)


def test_docs_and_openapi_disabled_in_prod(harness, tmp_path) -> None:
    """@contract В prod /docs и /openapi.json отключены (404), в dev — доступны (200); /healthz жив."""
    with harness(env=_prod_env(tmp_path), bot_token="prod-bot-token") as h:
        assert h.app.openapi_url is None
        assert h.client.get("/healthz").status_code == 200
        assert h.client.get("/docs").status_code == 404
        assert h.client.get("/openapi.json").status_code == 404

    with harness() as dev:
        assert dev.client.get("/docs").status_code == 200
        assert dev.client.get("/openapi.json").status_code == 200


# --- 2. apply-import -----------------------------------------------------------
def test_apply_import_ignores_chat_ref_from_body(harness, wizard) -> None:
    """
    @contract Поле chat_ref из тела запроса игнорируется: привязка берётся только сервером
              (HMAC чата из профиля), чужой chat_ref не появляется ни в профиле, ни в БД.
    @belief [INVARIANT: server_side_binding] клиент не может перепривязать профиль запросом.
    """
    with harness(env={**PROFILE_ENV, "API_TOKEN": API_TOKEN}) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id, file_text = _export_in_chat(h, wizard, CHAT_A)
        chat_ref_before = _profile(h, CHAT_A)["chat_ref"]
        attacker_ref = hash_ref("max", 999999, h.settings.hash_key)

        ticket = h.client.post(
            "/profile/import", content=file_text.encode("utf-8"), headers=_bearer()
        ).json()
        applied = h.client.post(
            f"/profile/{client_id}/apply-import",
            json={"token": ticket["token"], "code": code, "chat_ref": attacker_ref, "bind": True},
            headers=_bearer(),
        )

        assert applied.status_code == 200, applied.text
        assert applied.json()["profile_version"] == 2
        row = _rows(h, "SELECT client_id, chat_ref, profile_version FROM client_profiles WHERE client_id = ?",
                    (client_id,))[0]
        assert row["chat_ref"] == chat_ref_before
        assert row["chat_ref"] != attacker_ref
        assert _rows(h, "SELECT COUNT(*) AS n FROM client_profiles WHERE chat_ref = ?", (attacker_ref,))[0]["n"] == 0
        assert len(_rows(h, "SELECT client_id FROM client_profiles")) == 1


def test_apply_import_client_id_mismatch_is_404(harness, wizard) -> None:
    """@contract client_id в пути не совпадает с client_id из расшифрованного тикета -> 404 client_mismatch."""
    with harness(env={**PROFILE_ENV, "API_TOKEN": API_TOKEN}) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id, file_text = _export_in_chat(h, wizard, CHAT_A)
        ticket = h.client.post(
            "/profile/import", content=file_text.encode("utf-8"), headers=_bearer()
        ).json()

        mismatch = h.client.post(
            "/profile/cli_someone_else/apply-import",
            json={"token": ticket["token"], "code": code},
            headers=_bearer(),
        )
        assert mismatch.status_code == 404
        assert mismatch.json() == {"ok": False, "reason": "client_mismatch"}
        assert _profile(h, CHAT_A)["profile_version"] == 1, "профиль не изменён при несовпадении"

        correct = h.client.post(
            f"/profile/{client_id}/apply-import",
            json={"token": ticket["token"], "code": code},
            headers=_bearer(),
        )
        assert correct.status_code == 200, correct.text


@pytest.mark.parametrize("raw", [b"[]", b'"x"', b"123", b"true", b"{bad"])
def test_non_object_json_is_400_not_500(harness, raw: bytes) -> None:
    """@contract Не-объектный/битый JSON в delete и apply-import -> 400 (не 500)."""
    with harness(env={**PROFILE_ENV, "API_TOKEN": API_TOKEN}) as h:
        headers = {**_bearer(), "Content-Type": "application/json"}
        deleted = h.client.post("/profile/cli_x/delete", content=raw, headers=headers)
        assert deleted.status_code == 400, deleted.text
        applied = h.client.post("/profile/cli_x/apply-import", content=raw, headers=headers)
        assert applied.status_code == 400, applied.text
        assert applied.json()["reason"] in {"invalid_json"}


# --- 3. Секрет webhook: заголовок X-Max-Secret ---------------------------------
def test_webhook_secret_header_and_path(harness, mk_update) -> None:
    """
    @contract Секрет принимается из X-Max-Secret (основной способ) и из path (легаси):
              верный заголовок -> 200, неверный/отсутствующий -> 403, заголовок приоритетнее path;
              значение секрета не попадает в логи.
    """
    secret = "s3cret-header-value-0123456789"
    with harness(secret=secret) as h:
        update = mk_update(3101, "/start", mid="hdr-1")

        wrong = h.client.post("/webhook/max", json=update, headers={"X-Max-Secret": "nope"})
        assert wrong.status_code == 403
        missing = h.client.post("/webhook/max", json=update)
        assert missing.status_code == 403

        path_only = h.client.post(f"/webhook/max/{secret}", json=update)
        assert path_only.status_code == 200 and path_only.json()["state"] == "consent"

        # Заголовок приоритетнее path: неверный заголовок при верном path -> 403.
        hdr_wins = h.client.post(f"/webhook/max/{secret}", json=update, headers={"X-Max-Secret": "nope"})
        assert hdr_wins.status_code == 403

        # Верный заголовок работает на обоих маршрутах (второй чат — новая сессия).
        second = mk_update(3102, "/start", mid="hdr-2")
        ok = h.client.post("/webhook/max", json=second, headers={"X-Max-Secret": secret})
        assert ok.status_code == 200 and ok.json()["state"] == "consent"
        ok_path = h.client.post(f"/webhook/max/ignored", json=mk_update(3103, "/start", mid="hdr-3"),
                                headers={"X-Max-Secret": secret})
        assert ok_path.status_code == 200

        assert secret not in h.log_text
        assert "nope" not in h.log_text


# --- 4. Гонка одноразовой ссылки /d/{token} ------------------------------------
def test_download_token_is_one_time_under_concurrency(harness, wizard) -> None:
    """
    @contract Два параллельных GET /d/{token} -> ровно один 200 и один 404; файл удалён;
              повторный GET -> 404.
    @belief [INVARIANT: one_time_link] claim_build атомарно выдаёт право на файл одному запросу.
    """
    with harness() as h:
        _complete(h, wizard, CHAT_A)
        token = re.search(r"/d/([A-Za-z0-9_\-]+)", h.sends[-1]["text"]).group(1)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        builds_dir = h.app.state.docgen.builds_dir

        codes: list[int] = []
        barrier = threading.Barrier(2)

        def hit() -> None:
            barrier.wait()
            codes.append(h.client.get(f"/d/{token}").status_code)

        threads = [threading.Thread(target=hit) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert sorted(codes) == [200, 404], codes
        assert not (builds_dir / f"{token_hash}.zip").exists(), "файл должен быть удалён после выдачи"
        assert h.client.get(f"/d/{token}").status_code == 404


def test_download_service_claim_is_atomic(harness) -> None:
    """@contract На уровне сервиса: 4 параллельных download(token) -> ровно один получает содержимое."""
    answers = {
        "org_type": "commercial", "arm_count": "1_5", "arm_purpose": "accounting", "os": "win10",
        "szi": "vipnet", "fstek_license": "none", "uz_level": "uz3", "frdo": "no", "email_kp": "-",
    }
    with harness() as h:
        service = h.app.state.docgen
        result = service.build(org={"name_short": "ООО Ромашка"}, answers=answers)
        barrier = threading.Barrier(4)

        def claim() -> bool:
            barrier.wait()
            return service.download(result.token) is not None

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda _: claim(), range(4)))

        assert outcomes.count(True) == 1, outcomes


# --- 5. KDF-параметры из недоверенного файла -----------------------------------
KDF_BAD_CASES = [
    ("r_huge", {"r": 99999}),
    ("n_huge", {"N": 2 ** 20}),
    ("p_huge", {"p": 99}),
    ("n_small_other", {"N": 2 ** 12}),
]


@pytest.mark.parametrize(("name", "override"), KDF_BAD_CASES, ids=[item[0] for item in KDF_BAD_CASES])
def test_kdf_params_from_untrusted_file_are_rejected_fast(harness, wizard, name, override) -> None:
    """
    @contract Файл с чужими kdf-параметрами (r=99999 / N=2^20 / p=99 / N≠2^15) -> 400 bad_kdf
              без расшифровки и без зависания (< 1 с); профиль не меняется.
    @belief [INVARIANT: kdf_fixed_params] параметры KDF берутся только из констант, не из файла.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        _, client_id, file_text = _export_in_chat(h, wizard, CHAT_A)
        payload = json.loads(file_text)
        payload["kdf"].update(override)

        started = time.perf_counter()
        response = h.client.post("/profile/import", content=json.dumps(payload).encode("utf-8"))
        elapsed = time.perf_counter() - started

        assert response.status_code == 400, response.text
        assert response.json()["reason"] == "bad_kdf"
        assert elapsed < 1.0, f"{name}: проверка заняла {elapsed:.2f} с (ожидалось < 1 с)"
        assert _profile(h, CHAT_A)["profile_version"] == 1


def test_kdf_bad_file_rejected_in_chat_and_normal_export_still_decrypts(harness, wizard) -> None:
    """
    @contract В чате файл с kdf.r=99999 -> «Файл не принят: bad_kdf»; обычный экспорт
              по-прежнему расшифровывается кодом и применяется импортом.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id, file_text = _export_in_chat(h, wizard, CHAT_A)
        bad = json.loads(file_text)
        bad["kdf"]["r"] = 99999

        wizard.send(h, CHAT_A, "/profile_import")
        wizard.send(h, CHAT_A, json.dumps(bad, ensure_ascii=False))
        assert "Файл не принят: bad_kdf" in h.sends[-1]["text"]

        # Нормальный файл расшифровывается кодом (реальный scrypt N=2^15).
        ticket = h.client.post("/profile/import", content=file_text.encode("utf-8")).json()
        applied = h.client.post(
            f"/profile/{client_id}/apply-import", json={"token": ticket["token"], "code": code}
        )
        assert applied.status_code == 200, applied.text
        assert applied.json()["profile_version"] == 2


# --- 6. Лимит тела импорта ------------------------------------------------------
def test_import_body_limit_413_and_64kb_boundary(harness, wizard, monkeypatch) -> None:
    """
    @contract Тело > PROFILE_MAX_FILE_BYTES (64 КБ) -> 413 too_big и begin_import не вызывается;
              ровно 64 КБ — обрабатывается (200 token); 64 КБ + 1 байт -> 413.
    @belief [INVARIANT: bounded_read] размер проверяется до разбора/расшифровки.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        _, _, file_text = _export_in_chat(h, wizard, CHAT_A)
        limit = h.settings.profile_max_file_bytes
        assert limit == 65536

        calls: list[int] = []
        original = h.app.state.profiles.begin_import

        def spy(raw: bytes):
            calls.append(len(raw))
            return original(raw)

        monkeypatch.setattr(h.app.state.profiles, "begin_import", spy)

        big = b'{"pad":"' + b"x" * 70000 + b'"}'
        too_big = h.client.post("/profile/import", content=big)
        assert too_big.status_code == 413, too_big.text
        assert too_big.json() == {"ok": False, "reason": "too_big"}
        assert calls == [], "при превышении лимита разбор файла не должен запускаться"

        exact = (file_text + " " * limit).encode("utf-8")[:limit]
        assert len(exact) == limit
        ok = h.client.post("/profile/import", content=exact)
        assert ok.status_code == 200, ok.text
        assert ok.json()["attempts_left"] == 3
        assert calls == [limit]

        over_by_one = exact + b" "
        assert len(over_by_one) == limit + 1
        rejected = h.client.post("/profile/import", content=over_by_one)
        assert rejected.status_code == 413
        assert calls == [limit], "граничный +1 байт тоже не доходит до разбора"


# --- 7. TG parity: команды профиля ----------------------------------------------
class _FakeTgClient:
    """@contract Заглушка Telegram-клиента: копит отправленные тексты, сети нет."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, chat_id: int, text: str, **kwargs) -> dict:
        self.sent.append(text)
        return {"ok": True}

    async def send_chat_action(self, chat_id: int, *args, **kwargs) -> None:
        return None


def _tg_update(update_id: int, chat_id: int, text: str) -> dict:
    """@contract Апдейт Telegram формата getUpdates с текстовым сообщением."""
    return {"update_id": update_id, "message": {"chat": {"id": chat_id}, "text": text}}


def test_tg_profile_commands_parity_with_max(harness, wizard) -> None:
    """
    @contract TgUpdateRouter на /profile, /profile_export, /profile_import, /delete_profile отвечает
              теми же текстами, что MAX (карточка, код+ссылка, приглашение импорта, подтверждение удаления);
              «да, удалить» в TG реально удаляет профиль и пишет аудит, профиль MAX не затронут.
    @belief [INVARIANT: channel_parity] оба канала используют общий ProfileFlow и один DialogEngine.
    """
    with harness(env=PROFILE_ENV) as h:
        # MAX-профиль (для сравнения текстов).
        _complete(h, wizard, CHAT_A)
        cid_max = _profile(h, CHAT_A)["client_id"]

        # TG-профиль: та же анкета через TgUpdateRouter.
        client = _FakeTgClient()
        router = TgUpdateRouter(
            engine=h.app.state.engine,
            repository=h.app.state.repo,
            client=client,
            settings=h.settings,
            profiles=h.app.state.profiles,
            docgen=h.app.state.docgen,
        )
        counter = {"id": 5000}

        async def tg(text: str) -> str:
            counter["id"] += 1
            before = len(client.sent)
            await router.handle_update(_tg_update(counter["id"], CHAT_TG, text))
            return client.sent[-1] if len(client.sent) > before else ""

        async def tg_flow() -> None:
            for text in ("/start", "принимаю", "ООО Ромашка", "верно", "commercial", *ROUTE, "подтвердить"):
                await router.handle_update(_tg_update(counter["id"] + 1, CHAT_TG, text))
                counter["id"] += 1

        asyncio.run(tg_flow())
        tg_ref = hash_ref("tg", CHAT_TG, h.settings.hash_key)
        rows = _rows(h, "SELECT client_id, chat_ref FROM client_profiles WHERE chat_ref = ?", (tg_ref,))
        assert len(rows) == 1
        cid_tg = rows[0]["client_id"]
        assert cid_tg != cid_max

        # /profile — одинаковый текст карточки.
        max_card = (wizard.send(h, CHAT_A, "/profile"), h.sends[-1]["text"])[1]
        tg_card = asyncio.run(tg("/profile"))
        assert tg_card == max_card, f"TG={tg_card!r} != MAX={max_card!r}"
        assert "Профиль: ООО Ромашка" in tg_card and "Версия: 1" in tg_card

        # /profile_export — одинаковый шаблон: одноразовая ссылка /e/<token> + одноразовый код.
        max_export = (wizard.send(h, CHAT_A, "/profile_export"), h.sends[-1]["text"])[1]
        tg_export = asyncio.run(tg("/profile_export"))
        link_re = re.compile(r"/e/[A-Za-z0-9_\-]+")
        assert link_re.search(max_export) and link_re.search(tg_export)
        assert "https://mvp.garant-plus.pro/e/" in tg_export
        assert "Ссылка одноразовая и действует 15 минут." in tg_export
        assert f"/profile/{cid_max}/export" not in max_export, "в сообщении только одноразовая ссылка /e/"
        assert CODE_RE.search(tg_export) and CODE_RE.search(max_export)
        assert "Код (показывается один раз, сохраните):" in tg_export
        assert CODE_RE.sub("CODE", link_re.sub("/e/TOKEN", tg_export)) == \
            CODE_RE.sub("CODE", link_re.sub("/e/TOKEN", max_export))

        # /profile_import — одинаковое приглашение.
        max_import = (wizard.send(h, CHAT_A, "/profile_import"), h.sends[-1]["text"])[1]
        tg_import = asyncio.run(tg("/profile_import"))
        assert tg_import == max_import == h.app.state.engine.text("import_prompt")

        # /delete_profile — одинаковый вопрос-подтверждение.
        max_delete = (wizard.send(h, CHAT_A, "/delete_profile"), h.sends[-1]["text"])[1]
        tg_delete = asyncio.run(tg("/delete_profile"))
        assert tg_delete == max_delete
        assert "Удалить профиль ООО Ромашка и историю версий?" in tg_delete

        # Подтверждение в TG реально удаляет TG-профиль и пишет аудит; MAX-профиль цел.
        tg_done = asyncio.run(tg("да, удалить"))
        assert tg_done == h.app.state.engine.text("delete_done")
        remaining = [r["client_id"] for r in _rows(h, "SELECT client_id FROM client_profiles")]
        assert remaining == [cid_max], remaining
        events = [(r["event"], r["subject"]) for r in _rows(h, "SELECT event, subject FROM audit_log ORDER BY id")]
        assert ("profile_deleted", cid_tg) in events


# --- 8. Purge loop ---------------------------------------------------------------
def _expired_build(h) -> str:
    """@contract Создаёт просроченную сборку (ZIP + строка builds) и возвращает token_hash."""
    answers = {
        "org_type": "commercial", "arm_count": "1_5", "arm_purpose": "accounting", "os": "win10",
        "szi": "vipnet", "fstek_license": "none", "uz_level": "uz3", "frdo": "no", "email_kp": "-",
    }
    old = datetime.now(UTC) - timedelta(seconds=h.settings.build_ttl_s + 60)
    result = h.app.state.docgen.build(org={"name_short": "ООО Ромашка"}, answers=answers, now=old)
    return result.token_hash


def test_purge_loop_removes_expired_builds_and_profiles(harness, wizard) -> None:
    """
    @contract При PURGE_INTERVAL_S=1 фоновый цикл сам удаляет просроченный build и протухший профиль
              (без нового /build или запроса) в пределах ~2 с; факт удаления профиля — в аудите.
    @belief [INVARIANT: ttl_cleanup] ZIP с данными клиента не лежит дольше TTL на простаивающем сервисе.
    """
    with harness(env={**PROFILE_ENV, "PURGE_INTERVAL_S": "1"}) as h:
        assert h.app.state.purge_task is not None
        _complete(h, wizard, CHAT_A)
        cid = _profile(h, CHAT_A)["client_id"]
        active_hashes = {r["token_hash"] for r in _rows(h, "SELECT token_hash FROM builds")}
        assert len(active_hashes) == 1, "обычная сборка из чата (TTL 15 мин)"
        h.execute("UPDATE client_profiles SET inactive_until = ? WHERE client_id = ?",
                  ("2020-01-01T00:00:00+00:00", cid))
        expired_hash = _expired_build(h)
        builds_dir = h.app.state.docgen.builds_dir
        assert (builds_dir / f"{expired_hash}.zip").is_file()
        assert expired_hash not in active_hashes

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            remaining = {r["token_hash"] for r in _rows(h, "SELECT token_hash FROM builds")}
            profiles = _rows(h, "SELECT COUNT(*) AS n FROM client_profiles")[0]["n"]
            if expired_hash not in remaining and profiles == 0:
                break
            time.sleep(0.1)

        remaining = {r["token_hash"] for r in _rows(h, "SELECT token_hash FROM builds")}
        assert expired_hash not in remaining, "просроченный build не убран фоновым циклом"
        assert remaining == active_hashes, "активная сборка (TTL 15 мин) должна остаться"
        assert _rows(h, "SELECT COUNT(*) AS n FROM client_profiles")[0]["n"] == 0, "протухший профиль не убран"
        assert not (builds_dir / f"{expired_hash}.zip").exists()
        assert (builds_dir / f"{next(iter(active_hashes))}.zip").is_file()
        events = [r["event"] for r in _rows(h, "SELECT event FROM audit_log ORDER BY id")]
        assert "profile_inactive" in events and "profile_purged" in events


def test_purge_loop_disabled_when_interval_zero(harness, wizard) -> None:
    """@contract При PURGE_INTERVAL_S=0 фоновая задача не создаётся и просроченные данные не удаляются."""
    with harness(env={**PROFILE_ENV, "PURGE_INTERVAL_S": "0"}) as h:
        assert h.app.state.purge_task is None
        _complete(h, wizard, CHAT_A)
        cid = _profile(h, CHAT_A)["client_id"]
        h.execute("UPDATE client_profiles SET inactive_until = ? WHERE client_id = ?",
                  ("2020-01-01T00:00:00+00:00", cid))
        expired_hash = _expired_build(h)
        builds_before = _rows(h, "SELECT COUNT(*) AS n FROM builds")[0]["n"]
        profiles_before = _rows(h, "SELECT COUNT(*) AS n FROM client_profiles")[0]["n"]

        time.sleep(1.3)

        assert _rows(h, "SELECT COUNT(*) AS n FROM builds")[0]["n"] == builds_before
        assert _rows(h, "SELECT COUNT(*) AS n FROM client_profiles")[0]["n"] == profiles_before
        assert any(r["token_hash"] == expired_hash for r in _rows(h, "SELECT token_hash FROM builds"))
        assert (h.app.state.docgen.builds_dir / f"{expired_hash}.zip").is_file()


# --- 9. Graceful shutdown SIGTERM ----------------------------------------------
def test_run_bots_graceful_shutdown_on_signal(tmp_path) -> None:
    """
    @contract `python -m app.run_bots` (каналы выключены) по сигналу завершается за ≤5 с,
              код возврата 0, в логе «resources released»; на Windows используется CTRL_BREAK.
    @belief [INVARIANT: graceful_shutdown] systemd stop не убивает процесс без runtime.stop().
    """
    env = dict(os.environ)
    env.update({
        "DB_PATH": str(tmp_path / "var" / "bots.db"),
        "RUN_TG": "0",
        "RUN_MAX": "0",
        "PURGE_INTERVAL_S": "0",
        "MAX_DRY_RUN": "1",
        "LOG_LEVEL": "INFO",
        "APP_ENV": "dev",
        "HASH_SALT": "shutdown-salt-0123456789abcdef0123456789",
        "PROFILE_MASTER_KEY": "",
        "API_TOKEN": "",
        "WORKER_COUNT": "1",
    })
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.run_bots"],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )
    chunks: list[str] = []

    def reader() -> None:
        for chunk in iter(lambda: proc.stdout.read(256), b""):
            chunks.append(chunk.decode("latin-1", errors="replace"))

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            output = "".join(chunks)
            if "run_bots" in output and "START" in output:
                break
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        output = "".join(chunks)
        if proc.poll() is not None:
            pytest.fail(f"run_bots завершился до старта (rc={proc.returncode}): {output[-800:]}")
        assert "run_bots" in output and "START" in output, f"нет строки старта: {output[-800:]}"

        started = time.monotonic()
        try:
            if os.name == "nt":
                proc.send_signal(getattr(signal_module(), "CTRL_BREAK_EVENT"))
            else:
                proc.send_signal(getattr(signal_module(), "SIGTERM"))
        except (OSError, AttributeError, ValueError) as exc:  # pragma: no cover — среда без сигналов
            proc.kill()
            pytest.skip(f"сигнал недоступен в этой среде: {exc}")

        try:
            returncode = proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail(f"процесс не завершился за 5 с по сигналу; лог: {''.join(chunks)[-800:]}")
        elapsed = time.monotonic() - started
        thread.join(timeout=2.0)
        output = "".join(chunks)

        assert returncode == 0, f"код возврата {returncode}: {output[-800:]}"
        assert elapsed <= 5.0, f"остановка заняла {elapsed:.2f} с"
        assert "resources released" in output, output[-800:]
        assert "graceful shutdown" in output or "SIGNAL" in output, output[-800:]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def signal_module():
    """@contract Модуль signal (импорт внутри функции — чтобы тест можно было скипнуть без него)."""
    import signal as signal_mod

    return signal_mod


# --- 10/#11. Прод-гейты: PUBLIC_BASE_URL и API_TOKEN ----------------------------
@pytest.mark.parametrize(
    ("url", "should_raise"),
    [
        (DEFAULT_PUBLIC_BASE_URL, True),          # дефолт указывает на чужой сервер
        ("http://evil.example.ru", True),         # http не на localhost
        ("https://", True),                       # пустой хост
        ("ftp://garant.example.ru", True),
        ("https://garant.example.ru", False),
        ("https://garant.example.ru/", False),
        ("http://127.0.0.1:8106", False),
        ("http://127.0.0.1:8106/", False),
    ],
)
def test_prod_gate_public_base_url(tmp_path, url: str, should_raise: bool) -> None:
    """
    @contract APP_ENV=prod: дефолтный/чужой http PUBLIC_BASE_URL -> RuntimeError;
              https://<домен> и http://127.0.0.1:<порт> — допустимы.
    @belief [INVARIANT: public_url_owned] ссылки в чате не должны вести на чужой сервер.
    """
    settings = _prod_settings(tmp_path, public_base_url=url)
    if should_raise:
        with pytest.raises(RuntimeError) as captured:
            ensure_prod_ready(settings)
        assert "PUBLIC_BASE_URL" in str(captured.value)
    else:
        ensure_prod_ready(settings)  # не должно поднимать


@pytest.mark.parametrize(
    ("token", "should_raise"),
    [
        ("", True),
        ("short", True),
        ("a" * 15, True),
        ("a" * 16, False),
        (API_TOKEN, False),
    ],
)
def test_prod_gate_api_token(tmp_path, token: str, should_raise: bool) -> None:
    """@contract APP_ENV=prod: пустой или короткий (<16) API_TOKEN -> RuntimeError; ≥16 — ок."""
    settings = _prod_settings(tmp_path, api_token=token)
    if should_raise:
        with pytest.raises(RuntimeError) as captured:
            ensure_prod_ready(settings)
        assert "API_TOKEN" in str(captured.value)
    else:
        ensure_prod_ready(settings)


def test_prod_gate_does_not_leak_token_values(tmp_path) -> None:
    """@contract Текст ошибки прод-гейта называет переменные, но не их значения."""
    settings = _prod_settings(tmp_path, api_token="short-token", public_base_url=DEFAULT_PUBLIC_BASE_URL)
    with pytest.raises(RuntimeError) as captured:
        ensure_prod_ready(settings)
    message = str(captured.value)
    assert "API_TOKEN" in message and "PUBLIC_BASE_URL" in message
    for value in ("short-token", settings.hash_salt, settings.profile_master_key, settings.max_webhook_secret):
        assert value not in message, f"значение секрета попало в текст ошибки: {value[:6]}…"


def test_dev_does_not_require_public_base_url_or_api_token() -> None:
    """@contract В dev дефолтный PUBLIC_BASE_URL и пустой API_TOKEN допустимы (только WARNING, без RuntimeError)."""
    settings = Settings(app_env="dev", hash_salt="", api_token="", public_base_url=DEFAULT_PUBLIC_BASE_URL)
    ensure_prod_ready(settings)  # не должно поднимать


# --- minor: токены в логах только хешем ----------------------------------------
def test_import_token_logged_only_as_hash_prefix(harness, wizard) -> None:
    """
    @contract Токен импорта (imp_…) в логах — только как sha256(token)[:8]; сырого токена imp_… нет;
              код экспорта/импорта в логах не появляется.
    @belief [INVARIANT] по логу нельзя восстановить действующий токен.
    """
    with harness(env={**PROFILE_ENV, "API_TOKEN": API_TOKEN}) as h:
        _complete(h, wizard, CHAT_A)
        code, _, file_text = _export_in_chat(h, wizard, CHAT_A)

        imported = h.client.post("/profile/import", content=file_text.encode("utf-8"), headers=_bearer())
        assert imported.status_code == 200
        token = imported.json()["token"]
        tag = hashlib.sha256(token.encode("utf-8")).hexdigest()[:8]

        text = h.log_text
        assert token not in text, "сырой токен импорта попал в лог"
        assert token[4:20] not in text, "фрагмент токена импорта попал в лог"
        assert f"token={tag}" in text, "в логе должен быть 8-символьный хеш-префикс токена"
        assert code not in text, "код экспорта не должен логироваться"

        # Завершаем импорт: код применяется, токен одноразовый.
        applied = h.client.post(
            f"/profile/{_profile(h, CHAT_A)['client_id']}/apply-import",
            json={"token": token, "code": code},
            headers=_bearer(),
        )
        assert applied.status_code == 200, applied.text
        assert token not in h.log_text


# --- #12. Новые прод-гейты: MAX_DRY_RUN и TELEGRAM_BOT_TOKEN --------------------
def test_prod_gate_forbids_dry_run(tmp_path) -> None:
    """@contract APP_ENV=prod + MAX_DRY_RUN=1 -> RuntimeError с именем переменной (клиентам ничего не уходит)."""
    settings = _prod_settings(tmp_path, max_dry_run=True)
    with pytest.raises(RuntimeError) as captured:
        ensure_prod_ready(settings)
    assert "MAX_DRY_RUN" in str(captured.value)


def test_prod_app_does_not_start_with_dry_run(harness, tmp_path) -> None:
    """@contract APP_ENV=prod + MAX_DRY_RUN=1 -> приложение не стартует (RuntimeError в lifespan)."""
    with pytest.raises(RuntimeError) as captured:
        with harness(env=_prod_env(tmp_path, MAX_DRY_RUN="1"), bot_token="prod-bot-token"):
            pass
    assert "MAX_DRY_RUN" in str(captured.value)


@pytest.mark.parametrize("token_value", ["", "   "])
def test_prod_gate_requires_tg_token_when_run_tg(tmp_path, token_value: str) -> None:
    """@contract APP_ENV=prod + RUN_TG=1 + пустой TELEGRAM_BOT_TOKEN -> RuntimeError с именем переменной."""
    settings = _prod_settings(tmp_path, run_tg=True, telegram_bot_token=token_value)
    with pytest.raises(RuntimeError) as captured:
        ensure_prod_ready(settings)
    assert "TELEGRAM_BOT_TOKEN" in str(captured.value)


def test_prod_gate_allows_no_tg_token_when_run_tg_disabled(tmp_path) -> None:
    """@contract APP_ENV=prod + RUN_TG=0: без TELEGRAM_BOT_TOKEN старт разрешён."""
    settings = _prod_settings(tmp_path, run_tg=False, telegram_bot_token="")
    ensure_prod_ready(settings)


def test_prod_gate_max_bot_token_is_unconditional(tmp_path) -> None:
    """
    @contract MAX_BOT_TOKEN обязателен в prod ВСЕГДА — даже при RUN_MAX=0 и RUN_TG=0
              (строже TG-правила: MAX — основной канал, вебхук и одноразовые ссылки).
    @belief [INVARIANT: max_token_always] проверка MAX_BOT_TOKEN не зависит от флагов запуска каналов.
    """
    settings = _prod_settings(tmp_path, max_bot_token="", run_max=False, run_tg=False, telegram_bot_token="")
    with pytest.raises(RuntimeError) as captured:
        ensure_prod_ready(settings)
    assert "MAX_BOT_TOKEN" in str(captured.value)


def test_dev_allows_dry_run_and_missing_tg_token() -> None:
    """@contract В dev MAX_DRY_RUN=1 и RUN_TG без TELEGRAM_BOT_TOKEN допустимы (RuntimeError не поднимается)."""
    settings = Settings(
        app_env="dev", hash_salt="", max_dry_run=True, run_tg=True, telegram_bot_token="", max_bot_token=""
    )
    ensure_prod_ready(settings)


# --- Major-1: одноразовая ссылка экспорта /e/{token} ---------------------------
def _export_link(h, wizard, chat: int = CHAT_A) -> tuple[str, str, str]:
    """@contract /profile_export в чате -> (токен ссылки /e/, код, client_id)."""
    wizard.send(h, chat, "/profile_export")
    message = h.sends[-1]["text"]
    link = re.search(r"/e/([A-Za-z0-9_\-]{20,})", message)
    assert link, f"в сообщении нет ссылки /e/<token>: {message}"
    code = CODE_RE.search(message)
    assert code, f"в сообщении нет кода: {message}"
    return link.group(1), code.group(0), _profile(h, chat)["client_id"]


def test_export_link_one_time_download_without_bearer(harness, wizard) -> None:
    """
    @contract GET /e/{token} без Authorization (при заданном API_TOKEN) -> 200 application/json,
              Cache-Control: no-store, Content-Disposition: attachment, валидный garant-profile/2;
              повтор -> 404, строка profile_exports удалена.
    @belief [INVARIANT: one_time_export] capability URL работает без Bearer, но только один раз.
    """
    with harness(env={**PROFILE_ENV, "API_TOKEN": API_TOKEN}) as h:
        _complete(h, wizard, CHAT_A)
        token, _code, client_id = _export_link(h, wizard, CHAT_A)
        message = h.sends[-1]["text"]
        assert f"https://mvp.garant-plus.pro/e/{token}" in message
        assert "Ссылка одноразовая и действует 15 минут." in message
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

        rows = _rows(h, "SELECT token_hash, client_id, expires_at, used_at FROM profile_exports")
        assert len(rows) == 1
        assert rows[0]["token_hash"] == token_hash
        assert rows[0]["client_id"] == client_id and rows[0]["used_at"] is None

        response = h.client.get(f"/e/{token}")
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("application/json")
        assert response.headers["cache-control"] == "no-store"
        assert "attachment" in response.headers["content-disposition"]
        assert "garant-profile-" in response.headers["content-disposition"]
        payload = json.loads(response.text)
        assert payload["schema"] == "garant-profile/2"
        assert set(payload) == {"schema", "kdf", "nonce", "ciphertext", "tag", "created_at"}
        assert payload["kdf"]["algo"] == "scrypt"
        assert (payload["kdf"]["N"], payload["kdf"]["r"], payload["kdf"]["p"]) == (2 ** 15, 8, 1)
        assert payload["kdf"]["salt"] and payload["nonce"] and payload["ciphertext"] and payload["tag"]

        again = h.client.get(f"/e/{token}")
        assert again.status_code == 404
        assert again.json()["reason"] == "not_found_or_expired"
        assert _rows(h, "SELECT COUNT(*) AS n FROM profile_exports")[0]["n"] == 0, "ссылка должна быть удалена"


def test_export_link_unknown_token_is_404(harness) -> None:
    """@contract Неизвестный токен /e/ -> 404 not_found_or_expired (без подробностей)."""
    with harness(env=PROFILE_ENV) as h:
        response = h.client.get("/e/unknown-token-value-0123456789")
        assert response.status_code == 404
        assert response.json()["reason"] == "not_found_or_expired"


def test_export_link_expired_404_and_purged(harness, wizard) -> None:
    """
    @contract Истёкшая ссылка (expires_at в прошлом) -> 404, строка удаляется;
              purge_expired_exports удаляет истёкшие строки без обращения к ссылке.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        token, _, _ = _export_link(h, wizard, CHAT_A)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        h.execute("UPDATE profile_exports SET expires_at = ? WHERE token_hash = ?",
                  ("2020-01-01T00:00:00+00:00", token_hash))

        expired = h.client.get(f"/e/{token}")
        assert expired.status_code == 404
        assert _rows(h, "SELECT COUNT(*) AS n FROM profile_exports")[0]["n"] == 0, "истёкшая ссылка вычищена"

        token2, _, _ = _export_link(h, wizard, CHAT_A)
        token2_hash = hashlib.sha256(token2.encode("utf-8")).hexdigest()
        h.execute("UPDATE profile_exports SET expires_at = ? WHERE token_hash = ?",
                  ("2020-01-01T00:00:00+00:00", token2_hash))
        removed = h.app.state.profiles.purge_expired_exports()
        assert removed >= 1
        left = _rows(h, "SELECT COUNT(*) AS n FROM profile_exports WHERE token_hash = ?", (token2_hash,))
        assert left[0]["n"] == 0


def test_export_link_token_not_in_db_or_logs(harness, wizard) -> None:
    """
    @contract Сырой токен /e/ не хранится в БД (только sha256) и не попадает в логи
              (только sha256(token)[:8]): ни при экспорте, ни при скачивании.
    @belief [INVARIANT] по БД и логам нельзя восстановить действующую ссылку.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        token, _, _ = _export_link(h, wizard, CHAT_A)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        tag = token_hash[:8]

        rows = _rows(h, "SELECT token_hash FROM profile_exports")
        assert [r["token_hash"] for r in rows] == [token_hash]
        for path in h.db_files():
            raw = path.read_bytes().decode("latin-1", errors="ignore")
            assert token not in raw, f"{path.name}: сырой токен ссылки в файлах БД"
        assert token not in h.log_text
        assert f"token={tag}" in h.log_text

        assert h.client.get(f"/e/{token}").status_code == 200
        assert token not in h.log_text
        assert f"token={tag}" in h.log_text
        for path in h.db_files():
            raw = path.read_bytes().decode("latin-1", errors="ignore")
            assert token not in raw, f"{path.name}: сырой токен ссылки после скачивания"


def test_export_link_concurrent_get_one_winner(harness, wizard) -> None:
    """@contract Два параллельных GET /e/{token} -> ровно один 200 и один 404; строка удалена."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        token, _, _ = _export_link(h, wizard, CHAT_A)
        codes: list[int] = []
        barrier = threading.Barrier(2)

        def hit() -> None:
            barrier.wait()
            codes.append(h.client.get(f"/e/{token}").status_code)

        threads = [threading.Thread(target=hit) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert sorted(codes) == [200, 404], codes
        assert _rows(h, "SELECT COUNT(*) AS n FROM profile_exports")[0]["n"] == 0


def test_legacy_profile_export_requires_bearer_with_token(harness, wizard) -> None:
    """@contract Legacy GET /profile/{id}/export при API_TOKEN: без Bearer -> 401, с Bearer -> 200."""
    with harness(env={**PROFILE_ENV, "API_TOKEN": API_TOKEN}) as h:
        _complete(h, wizard, CHAT_A)
        _token, _code, client_id = _export_link(h, wizard, CHAT_A)

        without = h.client.get(f"/profile/{client_id}/export")
        assert without.status_code == 401
        assert without.headers.get("www-authenticate") == "Bearer"

        with_token = h.client.get(f"/profile/{client_id}/export", headers=_bearer())
        assert with_token.status_code == 200
        assert json.loads(with_token.text)["schema"] == "garant-profile/2"


def test_export_link_busy_returns_503(harness, wizard, monkeypatch) -> None:
    """@contract RepositoryBusy при claim ссылки /e -> 503 busy с Retry-After (не 500)."""
    from app.db.repositories import RepositoryBusy

    def busy(*args, **kwargs):
        raise RepositoryBusy("database is busy")

    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        token, _, _ = _export_link(h, wizard, CHAT_A)
        monkeypatch.setattr(h.app.state.repo, "claim_profile_export", busy)

        response = h.client.get(f"/e/{token}")
        assert response.status_code == 503
        assert response.json() == {"ok": False, "reason": "busy"}
        assert response.headers.get("retry-after") == "1"


# --- purge_inactive: идемпотентность и отсутствие дублей аудита ------------------
def _audit_events(h) -> list[tuple[str, str]]:
    """@contract Пары (event, subject) из audit_log в порядке записи."""
    return [(str(r["event"]), str(r["subject"])) for r in _rows(h, "SELECT event, subject FROM audit_log ORDER BY id")]


def test_purge_inactive_is_idempotent(harness, wizard) -> None:
    """
    @contract Первый purge_inactive() удаляет протухший профиль и пишет profile_inactive/profile_purged
              ровно один раз; второй вызов -> removed=0 и новых записей аудита нет (dup-free).
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        cid = _profile(h, CHAT_A)["client_id"]
        h.execute("UPDATE client_profiles SET inactive_until = ? WHERE client_id = ?",
                  ("2020-01-01T00:00:00+00:00", cid))

        first = h.app.state.profiles.purge_inactive()
        events_after_first = _audit_events(h)

        assert first == 1
        assert _rows(h, "SELECT COUNT(*) AS n FROM client_profiles")[0]["n"] == 0
        assert events_after_first.count(("profile_inactive", cid)) == 1
        assert events_after_first.count(("profile_purged", cid)) == 1

        second = h.app.state.profiles.purge_inactive()
        assert second == 0
        assert _audit_events(h) == events_after_first, "повторный purge не должен писать аудит"


def test_purge_inactive_concurrent_no_duplicate_audit(harness, wizard) -> None:
    """@contract Два одновременных purge_inactive(): профиль удаляется один раз, аудит без дублей."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        cid = _profile(h, CHAT_A)["client_id"]
        h.execute("UPDATE client_profiles SET inactive_until = ? WHERE client_id = ?",
                  ("2020-01-01T00:00:00+00:00", cid))
        barrier = threading.Barrier(2)

        def purge() -> int:
            barrier.wait()
            return h.app.state.profiles.purge_inactive()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: purge(), range(2)))

        assert sum(results) == 1, results
        events = _audit_events(h)
        assert events.count(("profile_inactive", cid)) == 1
        assert events.count(("profile_purged", cid)) == 1


# --- claim_build busy: 503 вместо 500, короткие ретраи --------------------------
class _FlakyConnection:
    """
    @class _FlakyConnection
    @contract Прокси sqlite3-соединения: первые `fail_times` вызовов claim-а бросают
              OperationalError('database is locked'), остальные уходят в реальное соединение.
    @dependencies sqlite3.Connection
    @grace-markup v21.0
    """

    def __init__(self, real, *, fail_times: int, sql_prefix: str) -> None:
        self._real = real
        self._fail_left = fail_times
        self._prefix = sql_prefix
        self.claim_attempts = 0
        self._lock = threading.Lock()

    def execute(self, sql: str, params=()):
        if str(sql).lstrip().startswith(self._prefix):
            with self._lock:
                self.claim_attempts += 1
                if self._fail_left > 0:
                    self._fail_left -= 1
                    raise sqlite3.OperationalError("database is locked")
        return self._real.execute(sql, params)

    def commit(self) -> None:
        self._real.commit()

    def close(self) -> None:
        self._real.close()


def _install_flaky_claim(h, monkeypatch, *, fail_times: int) -> tuple[_FlakyConnection, list[float]]:
    """@contract Подменяет соединение репозитория прокси с busy-сбоями claim_build + записывает бэкофф."""
    from types import SimpleNamespace

    from app.db import repositories as repo_module

    proxy = _FlakyConnection(h.app.state.repo._conn, fail_times=fail_times, sql_prefix="UPDATE builds SET used_at")
    delays: list[float] = []
    monkeypatch.setattr(repo_module, "time", SimpleNamespace(sleep=lambda seconds: delays.append(seconds)))
    monkeypatch.setattr(h.app.state.repo, "_conn", proxy)
    return proxy, delays


def test_download_build_busy_retries_then_503(harness, wizard, monkeypatch) -> None:
    """
    @contract sqlite3.OperationalError('database is locked') в claim_build -> короткие ретраи
              (бэкофф ≤200 мс суммарно) и 503 busy с Retry-After (не 500); ссылка не погашена.
    @belief [INVARIANT: busy_not_500] занятость БД — временная деградация (503), а не 500.
    """
    import sqlite3

    with harness() as h:
        _complete(h, wizard, CHAT_A)
        token = re.search(r"/d/([A-Za-z0-9_\-]+)", h.sends[-1]["text"]).group(1)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        proxy, delays = _install_flaky_claim(h, monkeypatch, fail_times=99)

        started = time.perf_counter()
        response = h.client.get(f"/d/{token}")
        elapsed = time.perf_counter() - started

        from app.db import repositories as repo_module

        assert response.status_code == 503, response.text
        assert response.json() == {"ok": False, "reason": "busy"}
        assert response.headers.get("retry-after") == "1"
        assert proxy.claim_attempts == 1 + repo_module._BUSY_RETRIES, "1 попытка + ретраи"
        assert delays == list(repo_module._BUSY_BACKOFF_S[: repo_module._BUSY_RETRIES])
        assert sum(delays) <= 0.2, f"бэкофф ретраев дольше 200 мс: {sum(delays)}"
        assert elapsed < 1.0
        used = _rows(h, "SELECT used_at FROM builds WHERE token_hash = ?", (token_hash,))
        assert used[0]["used_at"] is None, "при busy ссылка не должна быть погашена"


def test_download_build_busy_then_success_after_retries(harness, wizard, monkeypatch) -> None:
    """@contract Два «database is locked» подряд, третий claim проходит -> 200 (ретраи реально работают)."""
    import sqlite3  # noqa: F401 — используется в _FlakyConnection

    with harness() as h:
        _complete(h, wizard, CHAT_A)
        token = re.search(r"/d/([A-Za-z0-9_\-]+)", h.sends[-1]["text"]).group(1)
        proxy, delays = _install_flaky_claim(h, monkeypatch, fail_times=2)

        started = time.perf_counter()
        response = h.client.get(f"/d/{token}")
        elapsed = time.perf_counter() - started

        assert response.status_code == 200, response.text
        assert proxy.claim_attempts == 3, "2 сбоя + успешный claim"
        assert delays == [0.05, 0.1]
        assert elapsed < 1.0, f"3 попытки с бэкоффом заняли {elapsed:.2f} с"
        assert _rows(h, "SELECT used_at FROM builds")[0]["used_at"] is not None
