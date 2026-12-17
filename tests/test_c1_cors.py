# MODULE: tests.test_c1_cors
# PURPOSE: C1 (APK, APK_PLAN §2.3): CORS для WebView Android (origin https://appassets.androidplatform.net)
#          и локальной отладки: preflight OPTIONS /documents/build-direct, простой GET /healthz,
#          фактические POST-ответы; allow_origins=["*"], GET/POST/OPTIONS, Authorization/Content-Type,
#          allow_credentials=False, max_age=600; CORS не отменяет Bearer-авторизацию.
# CONTRACT: preflight с Origin + Access-Control-Request-Method: POST + Access-Control-Request-Headers:
#           authorization,content-type -> 200 и access-control-allow-origin: *; allow-credentials не "true";
#           запрещённые метод (DELETE/PUT) или заголовок (X-Evil) -> 400 без разрешения метода/заголовка;
#           preflight не требует Bearer; простой GET /healthz с Origin содержит access-control-allow-origin;
#           фактические ответы с Origin содержат access-control-expose-headers со всеми пятью именами
#           (Content-Disposition + X-Garant-Documents/Codes/Warnings/Has-Schema) — D1.
# DEPENDENCIES: tests.conftest.harness, app.main.create_app (CORSMiddleware)
# GRACE-MARKUP: v21.0
"""CORS-контракт build-direct и /healthz. Сеть не используется: TestClient + tmp-БД из harness."""

from __future__ import annotations

import pytest

WEBVIEW_ORIGIN = "https://appassets.androidplatform.net"
API_TOKEN = "test-api-token-0123456789abcdef"

ORG = {
    "name_full": "ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ «РОМАШКА»",
    "name_short": "ООО «РОМАШКА»",
    "inn": "7736050003",
    "city": "Москва",
}
ANSWERS = {
    "org_type": "school", "arm_count": "6_20", "arm_purpose": "education", "os": "win10",
    "szi": "vipnet", "fstek_license": "none", "uz_level": "uz3", "frdo": "no",
}

PREFLIGHT_HEADERS = {
    "Origin": WEBVIEW_ORIGIN,
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "authorization,content-type",
}
# D1: без expose_headers кросс-доменный JS (WebView) не прочитает имя файла и X-Garant-*
# (эти заголовки не CORS-safelisted); имена сверяются без учёта регистра.
EXPOSED_HEADERS = (
    "Content-Disposition",
    "X-Garant-Documents",
    "X-Garant-Codes",
    "X-Garant-Warnings",
    "X-Garant-Has-Schema",
)


def _header_names(value: str) -> set[str]:
    """@contract Множество имён заголовков из значения Access-Control-Allow-Headers (нижний регистр)."""
    return {item.strip().lower() for item in (value or "").split(",") if item.strip()}


def _exposed_names(response) -> set[str]:
    """@contract Множество имён из Access-Control-Expose-Headers ответа (нижний регистр)."""
    return _header_names(response.headers.get("access-control-expose-headers", ""))


def _db_counts(h) -> tuple[int, int]:
    """@contract (число строк builds, число строк audit_log) в тестовой БД."""
    return (
        int(h.rows("SELECT COUNT(*) FROM builds")[0][0]),
        int(h.rows("SELECT COUNT(*) FROM audit_log")[0][0]),
    )


# --- 1. Preflight ----------------------------------------------------------------------
def test_cors_preflight_build_direct_from_webview_origin(harness) -> None:
    """
    @contract OPTIONS /documents/build-direct с Origin WebView + ACRM: POST + ACRH authorization,content-type
              -> 200, access-control-allow-origin: *, allow-methods содержит GET/POST/OPTIONS,
              allow-headers содержит authorization и content-type, max-age 600,
              allow-credentials не "true"; сборка не запускается (builds/audit_log пусты).
    @belief [INVARIANT] allow_origins=["*"] безопасен: доступ к данным даёт только Bearer-токен.
    """
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = h.client.options("/documents/build-direct", headers=PREFLIGHT_HEADERS)

        assert response.status_code == 200, response.text
        assert response.headers.get("access-control-allow-origin") == "*"
        methods = {item.strip().upper() for item in response.headers["access-control-allow-methods"].split(",")}
        assert {"GET", "POST", "OPTIONS"} <= methods, methods
        assert "DELETE" not in methods and "PUT" not in methods, methods
        allowed_headers = _header_names(response.headers.get("access-control-allow-headers", ""))
        assert {"authorization", "content-type"} <= allowed_headers, allowed_headers
        assert response.headers.get("access-control-max-age") == "600"
        assert response.headers.get("access-control-allow-credentials", "false").lower() != "true"
        assert _db_counts(h) == (0, 0)


def test_cors_preflight_does_not_require_bearer(harness) -> None:
    """@contract Preflight (OPTIONS) обрабатывается CORS-middleware до роутера: Bearer не нужен даже при API_TOKEN."""
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = h.client.options(
            "/documents/build-direct",
            headers={**PREFLIGHT_HEADERS, "Access-Control-Request-Headers": "authorization"},
        )

        assert response.status_code == 200, response.text
        assert response.headers.get("access-control-allow-origin") == "*"
        assert "authorization" in _header_names(response.headers.get("access-control-allow-headers", ""))


@pytest.mark.parametrize(
    "override",
    [
        {"Access-Control-Request-Method": "DELETE"},
        {"Access-Control-Request-Method": "PUT"},
        {"Access-Control-Request-Method": "PATCH"},
        {"Access-Control-Request-Headers": "x-evil-header"},
        {"Access-Control-Request-Headers": "authorization,x-evil-header"},
    ],
)
def test_cors_preflight_rejects_disallowed_method_or_header(harness, override: dict[str, str]) -> None:
    """
    @contract Метод вне allow_methods (DELETE/PUT/PATCH) или заголовок вне allow_headers (X-Evil)
              -> preflight 400 (браузер не отправит основной запрос).
    @belief [INVARIANT] allowlist CORS минимален: только GET/POST/OPTIONS и Authorization/Content-Type.
    """
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = h.client.options("/documents/build-direct", headers={**PREFLIGHT_HEADERS, **override})

        assert response.status_code == 400, (override, response.status_code, response.text)


# --- 2. Простые запросы (фактические) ---------------------------------------------------
def test_cors_simple_get_healthz_with_origin(harness) -> None:
    """
    @contract GET /healthz с Origin -> 200, access-control-allow-origin: *, allow-credentials не "true",
              access-control-expose-headers содержит все пять имён (Content-Disposition + X-Garant-*);
              /healthz по-прежнему не требует Bearer.
    """
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = h.client.get("/healthz", headers={"Origin": WEBVIEW_ORIGIN})

        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        assert response.headers.get("access-control-allow-origin") == "*"
        assert response.headers.get("access-control-allow-credentials", "false").lower() != "true"
        exposed = _exposed_names(response)
        assert {name.lower() for name in EXPOSED_HEADERS} <= exposed, exposed


def test_cors_actual_post_build_direct_returns_allow_origin(harness) -> None:
    """
    @contract Фактический POST /documents/build-direct с Origin + Bearer -> 200 application/zip,
              access-control-allow-origin: *, без allow-credentials; ответ по-прежнему ZIP (не JSON).
    """
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = h.client.post(
            "/documents/build-direct",
            json={"org": ORG, "answers": ANSWERS},
            headers={"Origin": WEBVIEW_ORIGIN, "Authorization": f"Bearer {API_TOKEN}"},
        )

        assert response.status_code == 200, response.text[:200]
        assert response.headers.get("access-control-allow-origin") == "*"
        assert response.headers.get("access-control-allow-credentials", "false").lower() != "true"
        assert response.headers["content-type"].startswith("application/zip")
        assert response.content.startswith(b"PK")
        assert _db_counts(h) == (0, 0)


def test_cors_expose_headers_cover_content_disposition_and_garant_headers(harness) -> None:
    """
    @contract D1 (закрыт): фактический POST build-direct с Origin отдаёт access-control-expose-headers,
              в котором есть все пять имён: Content-Disposition, X-Garant-Documents, X-Garant-Codes,
              X-Garant-Warnings, X-Garant-Has-Schema (разбор по запятой/trim, регистр не важен);
              эти же заголовки реально присутствуют в ответе (JS WebView сможет их прочитать).
    @belief [INVARIANT] без expose_headers chromium скрывает не-safelisted заголовки от JS
            (origin страницы APK != origin API), и имя файла/счётчики теряются на экране результата.
    """
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = h.client.post(
            "/documents/build-direct",
            json={"org": ORG, "answers": ANSWERS},
            headers={"Origin": WEBVIEW_ORIGIN, "Authorization": f"Bearer {API_TOKEN}"},
        )

        assert response.status_code == 200, response.text[:200]
        exposed = _exposed_names(response)
        missing = {name.lower() for name in EXPOSED_HEADERS} - exposed
        assert not missing, f"не экспонированы заголовки: {sorted(missing)} (есть: {sorted(exposed)})"
        for header in EXPOSED_HEADERS:
            assert header in response.headers, f"заголовок {header} отсутствует в самом ответе"
        assert response.headers.get("access-control-allow-credentials", "false").lower() != "true"
        assert "," in response.headers["access-control-expose-headers"], "список должен быть через запятую"
        assert _db_counts(h) == (0, 0)


def test_cors_star_origin_does_not_bypass_bearer_auth(harness) -> None:
    """
    @contract CORS с allow_origins=['*'] не отменяет авторизацию: POST с чужим Origin без Bearer -> 401
              (заголовки CORS на ошибке присутствуют, но ZIP/данные не отдаются).
    @belief [INVARIANT: api_auth] единственная защита данных build-direct — Bearer API_TOKEN.
    """
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = h.client.post(
            "/documents/build-direct",
            json={"org": ORG, "answers": ANSWERS},
            headers={"Origin": "https://evil.example"},
        )

        assert response.status_code == 401, response.text
        assert response.headers.get("access-control-allow-origin") == "*"
        assert not response.content.startswith(b"PK")
        assert _db_counts(h) == (0, 0)
