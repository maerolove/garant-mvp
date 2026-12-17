# MODULE: tests.test_c4_gates
# PURPOSE: C4 (REBUILD_MAP_PLAN §2): гейты включаемых модулей (GARANT_MODULES) для существующих роутов:
#          модуль docs -> /documents/{schema.svg,build,build-direct}; profile -> /profile/*;
#          always-on: /healthz, /readyz, /webhook/*, /legal/*, /d/{token}, /e/{token}; публичные /modules,
#          /map, /laws, /calendar, /leads (свои гейты map/laws/manager); порядок Bearer -> module_gate.
# CONTRACT: выключенный модуль -> 503 {"ok":false,"reason":"module_disabled"} (зависимость до обработчика,
#           через exception handler + SKIP-лог для docs/profile; inline-ответ для content-роутов);
#           всегда включённые роуты отвечают как раньше (200/404); пустой GARANT_MODULES = все включены.
# DEPENDENCIES: tests.conftest.harness, app.api.{documents,profile,content,system,legal,webhooks}, app.main
# GRACE-MARKUP: v21.0
"""Гейты модулей на живом приложении (harness): 503 module_disabled против прежнего поведения."""

from __future__ import annotations

import io
import zipfile

API_TOKEN = "test-api-token-0123456789abcdef"
ALL_IDS = ("map", "laws", "docs", "reporting", "kii", "audit", "methodist", "manager", "bots", "ai", "arm", "profile")
ORG = {
    "name_full": "ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ «РОМАШКА»",
    "name_short": "ООО «РОМАШКА»",
    "inn": "7736050003",
}
ANSWERS = {
    "org_type": "school", "arm_count": "6_20", "arm_purpose": "education", "os": "win10",
    "szi": "vipnet", "fstek_license": "none", "uz_level": "uz3", "frdo": "no",
}
BUILD_DIRECT_BODY = {"org": ORG, "answers": ANSWERS}
DISABLED = {"ok": False, "reason": "module_disabled"}
WEBHOOK_START = {
    "update_type": "message_created",
    "message": {
        "sender": {"user_id": 1001},
        "recipient": {"chat_id": 1001},
        "body": {"mid": "c4-gate-1", "text": "/start"},
    },
}


def _db_snapshot(h) -> tuple:
    """@contract Снимок всех таблиц БД для проверки «ничего не записано»."""
    tables = (
        "sessions", "events", "consents", "inn_cache", "org_profiles", "client_profiles",
        "profile_versions", "profile_files", "profile_exports", "builds", "audit_log",
    )
    return tuple(int(h.rows(f"SELECT COUNT(*) FROM {table}")[0][0]) for table in tables)


def _enabled_flags(h) -> dict[str, bool]:
    """@contract Флаги enabled из GET /modules (id -> bool)."""
    body = h.client.get("/modules").json()
    return {item["id"]: item["enabled"] for item in body["modules"]}


# --- 1. GARANT_MODULES=none -------------------------------------------------------------
def test_gates_none_disables_documents_and_profile_but_not_system(harness) -> None:
    """
    @contract GARANT_MODULES=none: /documents/build-direct|build|schema.svg и все /profile/* -> 503
              module_disabled (зависимость раньше обработчика и раньше валидации тела);
              /healthz, /readyz, /legal/{consent,notice,policy}, /policy, /d/<нет>, /e/<нет>, /webhook/max —
              работают как раньше (200/404, webhook создаёт сессию); /modules 200 (все enabled=False),
              /map,/laws,/calendar -> 503 module_disabled; в логе module_gate SKIP для docs и profile;
              БД до webhook не меняется.
    """
    with harness(env={"GARANT_MODULES": "none"}) as h:
        before = _db_snapshot(h)

        disabled_posts = [
            ("/documents/build-direct", {"json": BUILD_DIRECT_BODY}),
            ("/documents/build", {"json": {"client_id": "cli_x"}}),
            ("/profile/import", {"content": b"{}", "headers": {"Content-Type": "application/json"}}),
            ("/profile/cli_x/delete", {"json": {"confirm": True}}),
            ("/profile/cli_x/apply-import", {"json": {"token": "imp_x", "code": "AAAA-BBBB-CCCC-DDDD"}}),
        ]
        for path, kwargs in disabled_posts:
            response = h.client.post(path, **kwargs)
            assert response.status_code == 503, (path, response.status_code, response.text[:120])
            assert response.json() == DISABLED, path

        disabled_gets = [
            "/documents/schema.svg?client_id=cli_x",
            "/documents/schema.svg",
            "/profile/cli_x",
            "/profile/cli_x/export",
        ]
        for path in disabled_gets:
            response = h.client.get(path)
            assert response.status_code == 503, (path, response.status_code, response.text[:120])
            assert response.json() == DISABLED, path

        for path in ("/map", "/laws", "/calendar"):
            response = h.client.get(path)
            assert response.status_code == 503, path
            assert response.json() == DISABLED, path
        assert h.client.post("/leads", json={"message": "ping"}).status_code == 503

        modules = h.client.get("/modules")
        assert modules.status_code == 200
        assert [item["id"] for item in modules.json()["modules"]] == list(ALL_IDS)
        assert all(item["enabled"] is False for item in modules.json()["modules"])
        assert modules.json()["slogan"].startswith("Хочешь сделать хорошо")

        assert h.client.get("/healthz").json() == {"status": "ok", "service": "garant-mvp", "stage": "b1"}
        readyz = h.client.get("/readyz")
        assert readyz.status_code == 200 and readyz.json()["status"] == "ready"

        for path in ("/legal/consent", "/legal/notice", "/legal/policy", "/policy"):
            response = h.client.get(path)
            assert response.status_code == 200, (path, response.status_code)
            assert response.text.strip(), path

        for path in ("/d/nonexistent-token", "/e/nonexistent-token"):
            response = h.client.get(path)
            assert response.status_code == 404, (path, response.status_code)
            assert response.json() == {"ok": False, "reason": "not_found_or_expired"}

        assert _db_snapshot(h) == before, "выключенные модули не должны трогать БД"
        assert "[main][module_gate][SKIP] module=docs" in h.log_text
        assert "[main][module_gate][SKIP] module=profile" in h.log_text

        webhook = h.client.post("/webhook/max", json=WEBHOOK_START)
        assert webhook.status_code == 200, webhook.text[:200]
        assert webhook.json() == {"ok": True, "state": "consent"}
        assert int(h.rows("SELECT COUNT(*) FROM sessions")[0][0]) == 1


# --- 2. GARANT_MODULES=all,-docs --------------------------------------------------------
def test_gates_all_minus_docs_blocks_documents_only(harness) -> None:
    """
    @contract all,-docs: контент-API (map/laws/calendar/modules) и /leads работают; /documents/* -> 503
              module_disabled; /profile/* включён (несуществующий профиль -> 404, не 503);
              БД не растёт (build-direct не запускает сборку).
    """
    with harness(env={"GARANT_MODULES": "all,-docs"}) as h:
        before = _db_snapshot(h)

        assert h.client.get("/map").status_code == 200
        assert h.client.get("/laws").status_code == 200
        assert h.client.get("/calendar").status_code == 200
        assert h.client.get("/modules").status_code == 200
        assert h.client.post("/leads", json={"message": "ping"}).status_code == 200

        flags = _enabled_flags(h)
        assert flags["docs"] is False and sum(1 for value in flags.values() if value) == 11

        for method, path, kwargs in (
            ("post", "/documents/build-direct", {"json": BUILD_DIRECT_BODY}),
            ("post", "/documents/build", {"json": {"client_id": "cli_x"}}),
            ("get", "/documents/schema.svg?client_id=cli_x", {}),
        ):
            response = getattr(h.client, method)(path, **kwargs)
            assert response.status_code == 503, (path, response.status_code, response.text[:120])
            assert response.json() == DISABLED
            assert not response.content.startswith(b"PK"), "ZIP не должен собираться при выключенном docs"

        assert h.client.get("/profile/cli_x").status_code == 404
        assert h.client.get("/profile/cli_x/export").status_code == 404
        assert _db_snapshot(h) == before


# --- 3. Пустой GARANT_MODULES — всё как раньше -------------------------------------------
def test_gates_empty_env_keeps_full_service(harness) -> None:
    """
    @contract Пустой GARANT_MODULES (по умолчанию): все 12 модулей enabled; /documents/build-direct
              собирает ZIP (200, 'PK', X-Garant-Documents: 9); /documents/schema.svg без id -> 400;
              /profile/<нет> -> 404; /map -> 200; /leads -> 200 фолбэк; /healthz 200.
    @belief [INVARIANT: empty_means_all] без ENV поведение сервиса не изменилось.
    """
    with harness() as h:
        flags = _enabled_flags(h)
        assert flags == {module_id: True for module_id in ALL_IDS}

        build = h.client.post("/documents/build-direct", json=BUILD_DIRECT_BODY)
        assert build.status_code == 200, build.text[:200]
        assert build.content.startswith(b"PK")
        assert build.headers["x-garant-documents"] == "9"
        with zipfile.ZipFile(io.BytesIO(build.content)) as archive:
            assert len(archive.namelist()) == 11

        assert h.client.get("/documents/schema.svg").status_code == 400
        assert h.client.get("/profile/unknown-client").status_code == 404
        assert h.client.get("/map").status_code == 200
        assert h.client.post("/leads", json={"message": "ping"}).status_code == 200
        assert h.client.get("/healthz").status_code == 200


# --- 4. Неизвестный id в ENV ------------------------------------------------------------
def test_gates_unknown_module_id_in_env_disables_everything_with_warn(harness) -> None:
    """
    @contract GARANT_MODULES только из неизвестных id: все 12 модулей disabled, WARN
              '[core.modules][parse_enabled][WARN] unknown_module id=...', в логе старта modules=0;
              /map и /documents/build-direct -> 503 module_disabled; /modules -> 200 (все False).
    @belief [INVARIANT: unknown_ids_ignored] опечатка не включает несуществующий модуль и не даёт «все».
    """
    with harness(env={"GARANT_MODULES": "bogus-module"}) as h:
        flags = _enabled_flags(h)
        assert flags == {module_id: False for module_id in ALL_IDS}
        assert "[core.modules][parse_enabled][WARN] unknown_module id='bogus-module'" in h.log_text
        assert "modules=0" in h.log_text
        assert h.client.get("/map").status_code == 503
        build = h.client.post("/documents/build-direct", json=BUILD_DIRECT_BODY)
        assert build.status_code == 503 and build.json() == DISABLED
        assert h.client.get("/healthz").status_code == 200


# --- 5. Порядок: Bearer раньше module_gate ----------------------------------------------
def test_gates_api_token_checked_before_module_gate(harness) -> None:
    """
    @contract При GARANT_MODULES=none и заданном API_TOKEN: без Bearer /documents/* и /profile/* -> 401
              (авторизация раньше гейта модуля, факт выключенности модуля не раскрывается); с валидным
              Bearer -> 503 module_disabled; /healthz, /modules, /map — без Bearer (200/503 по модулю).
    @belief [INVARIANT: auth_before_gate] неаутентифицированный клиент не узнаёт состояние модулей.
    """
    env = {"GARANT_MODULES": "none", "API_TOKEN": API_TOKEN}
    with harness(env=env) as h:
        bearer = {"Authorization": f"Bearer {API_TOKEN}"}

        for method, path, kwargs in (
            ("post", "/documents/build-direct", {"json": BUILD_DIRECT_BODY}),
            ("post", "/documents/build", {"json": {"client_id": "cli_x"}}),
            ("get", "/documents/schema.svg?client_id=cli_x", {}),
            ("get", "/profile/cli_x", {}),
        ):
            anonymous = getattr(h.client, method)(path, **kwargs)
            assert anonymous.status_code == 401, (path, anonymous.status_code, anonymous.text[:120])
            assert anonymous.headers.get("www-authenticate") == "Bearer"
            assert anonymous.json()["detail"] == "unauthorized"
            assert "module_disabled" not in anonymous.text

            authorized = getattr(h.client, method)(path, headers=bearer, **kwargs)
            assert authorized.status_code == 503, (path, authorized.status_code, authorized.text[:120])
            assert authorized.json() == DISABLED

        assert h.client.get("/healthz").status_code == 200
        assert h.client.get("/modules").status_code == 200
        assert h.client.get("/map").status_code == 503


# --- 6. Только profile ----------------------------------------------------------------
def test_gates_profile_only_module(harness) -> None:
    """
    @contract GARANT_MODULES=profile: /profile/* работает (несуществующий профиль -> 404; битый файл
              импорта -> 400 bad_schema), а /documents/* и контент-API -> 503 module_disabled.
    """
    with harness(env={"GARANT_MODULES": "profile"}) as h:
        flags = _enabled_flags(h)
        assert [module_id for module_id, value in flags.items() if value] == ["profile"]

        assert h.client.get("/profile/cli_x").status_code == 404
        assert h.client.get("/profile/cli_x/export").status_code == 404
        imported = h.client.post("/profile/import", content=b"{}", headers={"Content-Type": "application/json"})
        assert imported.status_code == 400 and imported.json()["reason"] == "bad_schema"

        for path in ("/map", "/laws", "/calendar"):
            assert h.client.get(path).status_code == 503, path
        assert h.client.post("/documents/build-direct", json=BUILD_DIRECT_BODY).status_code == 503
        assert h.client.get("/documents/schema.svg?client_id=cli_x").status_code == 503
        assert h.client.post("/leads", json={"message": "x"}).status_code == 503
        assert h.client.get("/healthz").status_code == 200


# --- 7. Только docs -------------------------------------------------------------------
def test_gates_documents_only_module(harness) -> None:
    """
    @contract GARANT_MODULES=docs: /documents/build-direct собирает ZIP (200, 9 документов); /map, /leads,
              /profile/* -> 503 module_disabled; /modules -> 200 (enabled только docs); /healthz 200.
    """
    with harness(env={"GARANT_MODULES": "docs"}) as h:
        flags = _enabled_flags(h)
        assert [module_id for module_id, value in flags.items() if value] == ["docs"]

        build = h.client.post("/documents/build-direct", json=BUILD_DIRECT_BODY)
        assert build.status_code == 200, build.text[:200]
        assert build.content.startswith(b"PK")
        assert build.headers["x-garant-documents"] == "9"

        assert h.client.get("/map").status_code == 503
        assert h.client.post("/leads", json={"message": "x"}).status_code == 503
        assert h.client.get("/profile/cli_x").status_code == 503
        assert h.client.get("/healthz").status_code == 200


# --- 8. Выключенный модуль: обработчик не выполняется -----------------------------------
def test_gates_disabled_module_handler_is_not_executed(harness) -> None:
    """
    @contract Доказательство, что гейт срабатывает ДО обработчика: при docgen=None и выключенном docs
              ответ — module_disabled (а не docgen_unavailable); при включённом docs и docgen=None —
              docgen_unavailable, при выключенном profile — module_disabled (а не 404/500).
    """
    with harness(env={"GARANT_MODULES": "all,-docs"}) as h:
        saved = h.app.state.docgen
        h.app.state.docgen = None
        try:
            response = h.client.post("/documents/build-direct", json=BUILD_DIRECT_BODY)
            assert response.status_code == 503 and response.json() == DISABLED
        finally:
            h.app.state.docgen = saved

    with harness(env={"GARANT_MODULES": "docs"}) as h:
        assert h.client.get("/profile/cli_x").status_code == 503
        saved = h.app.state.docgen
        h.app.state.docgen = None
        try:
            response = h.client.post("/documents/build-direct", json=BUILD_DIRECT_BODY)
            assert response.status_code == 503
            assert response.json() == {"ok": False, "reason": "docgen_unavailable"}
        finally:
            h.app.state.docgen = saved
