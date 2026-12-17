# MODULE: tests.test_c1_build_direct
# PURPOSE: C1 (APK, APK_PLAN §2.2): POST /documents/build-direct — сборка ZIP по JSON из мобильного
#          приложения без БД/профиля/сессии: Bearer, лимит тела 16 КБ, allowlist org/answers,
#          заголовки Content-Disposition/Cache-Control/X-Garant-*, коды 200/400/401/413/422/503,
#          отсутствие записи в БД и реквизитов в логах.
# CONTRACT: 200 application/zip + X-Garant-Documents/Codes/Warnings/Has-Schema; school+win10 -> 9 docx
#           (11 записей ZIP), commercial -> 8, linux/astra -> D11 вместо D03, mixed -> 10;
#           422 {ok:false,reason:"build_failed",missing:[...]} при пустом org; 400 invalid_json/invalid_body;
#           413 too_big при теле >16 КБ; 401 без/с неверным Bearer; 503 docgen_unavailable/busy (Retry-After);
#           builds/audit_log не растут; в логах нет названия организации, ИНН, ОГРН, e-mail.
# DEPENDENCIES: tests.conftest.harness, app.api.documents, app.core.docgen.zip_builder
# GRACE-MARKUP: v21.0
"""HTTP-контракт build-direct. Сеть не используется: TestClient + tmp-БД из harness."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import zipfile
from datetime import UTC, datetime
from xml.etree import ElementTree

import pytest

from app.api import documents as documents_module
from app.core.docgen.zip_builder import DISCLAIMER, README_NAME, SCHEMA_NAME

API_TOKEN = "test-api-token-0123456789abcdef"  # >= 16 символов
ENDPOINT = "/documents/build-direct"
WIN_EDU = ("D01", "D02", "D03", "D04", "D05", "D06", "D07", "D08", "D09")
WIN_COMM = ("D01", "D02", "D03", "D04", "D05", "D06", "D07", "D08")
LINUX_EDU = ("D01", "D02", "D11", "D04", "D05", "D06", "D07", "D08", "D09")
MIXED_EDU = ("D01", "D02", "D03", "D11", "D04", "D05", "D06", "D07", "D08", "D09")
BODY_LIMIT = 16 * 1024
DISPOSITION_RE = re.compile(r'^attachment; filename="garant-docs-([a-z0-9-]+)-(\d{8})\.zip"$')

ORG = {
    "name_full": "ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ «РОМАШКА»",
    "name_short": "ООО «РОМАШКА»",
    "inn": "7736050003",
    "ogrn": "1027700132195",
    "kpp": "773601001",
    "address": "119034, г. Москва, ул. Пречистенка, д. 10",
    "city": "Москва",
    "region": "г. Москва",
}
ANSWERS = {
    "org_type": "school", "arm_count": "6_20", "arm_purpose": "education", "os": "win10",
    "szi": "vipnet", "fstek_license": "none", "uz_level": "uz3", "frdo": "no",
    "email_kp": "kp@example.test",
}


def _bearer(token: str = API_TOKEN) -> dict[str, str]:
    """@contract Заголовок Authorization: Bearer <token>."""
    return {"Authorization": f"Bearer {token}"}


def _answers(**overrides) -> dict[str, str]:
    """@contract Копия базы ответов school/win10 с переопределениями (os=None удаляет ключ)."""
    payload = dict(ANSWERS)
    for key, value in overrides.items():
        if value is None:
            payload.pop(key, None)
        else:
            payload[key] = value
    return payload


def _post(h, payload: dict, *, headers: dict[str, str] | None = None):
    """@contract POST build-direct с JSON-телом и (по умолчанию) валидным Bearer."""
    return h.client.post(ENDPOINT, json=payload, headers=_bearer() if headers is None else headers)


def _entries(content: bytes) -> dict[str, bytes]:
    """@contract Все записи ZIP (имя -> байты) с проверкой CRC."""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        assert archive.testzip() is None, "битая запись ZIP (CRC mismatch)"
        return {name: archive.read(name) for name in archive.namelist()}


def _docx_xml(content: bytes) -> str:
    """@contract Весь XML-текст DOCX (тело, колонтитулы, свойства) одной строкой."""
    with zipfile.ZipFile(io.BytesIO(content)) as inner:
        return "".join(
            inner.read(part).decode("utf-8", "ignore")
            for part in inner.namelist()
            if part.endswith(".xml")
        )


def _docx_codes(names) -> tuple[str, ...]:
    """@contract Коды документов из имён записей ZIP (D01_prikaz... -> D01) в порядке архива."""
    codes = [name.split("_", 1)[0] for name in names if name.endswith(".docx")]
    return tuple(codes)


def _db_counts(h) -> tuple[int, int]:
    """@contract (число строк builds, число строк audit_log) в тестовой БД."""
    return (
        int(h.rows("SELECT COUNT(*) FROM builds")[0][0]),
        int(h.rows("SELECT COUNT(*) FROM audit_log")[0][0]),
    )


# --- 1. Авторизация --------------------------------------------------------------------
def test_build_direct_requires_valid_bearer(harness) -> None:
    """
    @contract При заданном API_TOKEN: без заголовка/с неверным, укороченным, чужим токеном или
              не-Bearer схемой -> 401 + WWW-Authenticate: Bearer, тело не ZIP (нет 'PK'),
              токен не эхом в ответе; корректный Bearer (и схема в нижнем регистре) -> 200.
              Ни один запрос не пишет builds/audit_log.
    """
    payload = {"org": ORG, "answers": ANSWERS}
    rejected = [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer "},
        {"Authorization": f"Bearer {API_TOKEN[:-1]}"},
        {"Authorization": f"Bearer {API_TOKEN}x"},
        {"Authorization": API_TOKEN},
        {"Authorization": f"Basic {API_TOKEN}"},
        {"Authorization": "Token " + API_TOKEN},
        {"Authorization": "Bearer wrong-token-0123456789"},
    ]
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        for headers in rejected:
            response = _post(h, payload, headers=headers)
            assert response.status_code == 401, (headers, response.status_code, response.text)
            assert response.json()["detail"] == "unauthorized"
            assert response.headers.get("www-authenticate") == "Bearer"
            assert not response.content.startswith(b"PK"), "401 не должен отдавать ZIP"
            assert API_TOKEN not in response.text, "токен не должен эхом попадать в ответ"

        ok = _post(h, payload, headers={"Authorization": f"bearer {API_TOKEN}"})
        assert ok.status_code == 200, ok.text
        assert ok.content.startswith(b"PK")
        assert _db_counts(h) == (0, 0)


# --- 2. Успешная сборка: заголовки, ZIP, README, schema --------------------------------
def test_build_direct_school_win10_returns_zip_with_headers_and_readme(harness) -> None:
    """
    @contract school+win10 -> 200 application/zip; Content-Disposition attachment
              garant-docs-ooo-romashka-<YYYYMMDD>.zip (сегодняшний UTC-день), Cache-Control no-store,
              X-Garant-Documents: 9, X-Garant-Codes: D01..D09, X-Garant-Warnings пуст,
              X-Garant-Has-Schema: 1; тело начинается с 'PK' и > 1 МБ; в ZIP 11 записей:
              9 docx (D01–D09, без D11) + README.txt (дисклеймер, ОС: Windows 10) + schema.svg (корень svg);
              ни в одном docx нет '{{'; в БД ничего не записано (builds/audit_log = 0).
    """
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        day_before = datetime.now(UTC).strftime("%Y%m%d")
        response = _post(h, {"org": ORG, "answers": ANSWERS})
        day_after = datetime.now(UTC).strftime("%Y%m%d")

        assert response.status_code == 200, response.text[:300]
        assert response.headers["content-type"].startswith("application/zip")
        assert response.headers["cache-control"] == "no-store"
        disposition = response.headers["content-disposition"]
        match = DISPOSITION_RE.match(disposition)
        assert match, disposition
        assert match.group(1) == "ooo-romashka"
        assert match.group(2) in {day_before, day_after}, match.group(2)
        assert response.headers["x-garant-documents"] == "9"
        assert response.headers["x-garant-codes"] == ",".join(WIN_EDU)
        assert response.headers["x-garant-warnings"] == ""
        assert response.headers["x-garant-has-schema"] == "1"

        assert response.content.startswith(b"PK")
        assert len(response.content) > 1_000_000, f"ZIP подозрительно мал: {len(response.content)} байт"
        entries = _entries(response.content)
        names = list(entries)
        assert len(entries) == 11, names
        assert _docx_codes(names) == WIN_EDU
        assert not any(name.startswith("D11") for name in names), "D11 не входит в Windows-комплект"
        assert SCHEMA_NAME in entries and README_NAME in entries

        readme = entries[README_NAME].decode("utf-8")
        assert DISCLAIMER in readme
        assert "Тип комплекта: school" in readme
        assert "ОС: Windows 10" in readme
        assert "D09_prikaz_frdo.docx" in readme

        schema = entries[SCHEMA_NAME].decode("utf-8")
        assert ElementTree.fromstring(schema).tag.endswith("svg")
        assert "<script" not in schema.lower() and "{{" not in schema
        for name, content in entries.items():
            if name.endswith(".docx"):
                assert "{{" not in _docx_xml(content), f"остаток плейсхолдера в {name}"

        assert _db_counts(h) == (0, 0), "build-direct не должен писать builds/audit_log"
        builds_dir = h.app.state.docgen.builds_dir
        assert str(builds_dir).startswith(str(h.db_path.parent)), "каталог сборок должен быть в tmp"
        assert not builds_dir.exists() or list(builds_dir.iterdir()) == [], \
            "build-direct не должен создавать файлы в builds_path"


@pytest.mark.parametrize(
    ("org_type", "os_value", "expected_codes", "expected_entries"),
    [
        ("commercial", "win10", WIN_COMM, 10),
        ("commercial", "linux", ("D01", "D02", "D11", "D04", "D05", "D06", "D07", "D08"), 10),
        ("school", "linux", LINUX_EDU, 11),
        ("school", "astra", LINUX_EDU, 11),
        ("school", "win11", WIN_EDU, 11),
        ("school", "mixed", MIXED_EDU, 12),
        ("school", None, WIN_EDU, 11),
        ("university", "linux", LINUX_EDU, 11),
    ],
)
def test_build_direct_docsets_by_org_type_and_os(
    harness, org_type: str, os_value, expected_codes: tuple[str, ...], expected_entries: int
) -> None:
    """
    @contract Состав комплекта по org_type/os: commercial -> 8 docx без D09; linux/astra -> D11 вместо D03;
              mixed -> 10 docx (D03+D11); без os -> windows-набор; X-Garant-Documents/Codes и
              имена docx в ZIP совпадают с ожидаемым набором; X-Garant-Has-Schema: 1, warnings пуст.
    """
    answers = _answers(org_type=org_type, os=os_value)
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = _post(h, {"org": ORG, "answers": answers})

        assert response.status_code == 200, response.text[:300]
        assert response.headers["x-garant-documents"] == str(len(expected_codes))
        assert response.headers["x-garant-codes"] == ",".join(expected_codes)
        assert response.headers["x-garant-warnings"] == ""
        assert response.headers["x-garant-has-schema"] == "1"
        entries = _entries(response.content)
        assert len(entries) == expected_entries, list(entries)
        assert _docx_codes(list(entries)) == expected_codes
        assert _db_counts(h) == (0, 0)


# --- 3. Ошибки: 422 / 400 / 413 / 503 ---------------------------------------------------
def test_build_direct_empty_org_returns_422_and_releases_semaphore(harness) -> None:
    """
    @contract Пустой org -> 422 {ok:false,reason:"build_failed",missing:[...]} с '{{ORG}}' в missing,
              тело не ZIP; семафор освобождается (следующий валидный запрос -> 200); БД не растёт.
    """
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        failed = _post(h, {"org": {}, "answers": ANSWERS})

        assert failed.status_code == 422, failed.text
        body = failed.json()
        assert body["ok"] is False and body["reason"] == "build_failed"
        assert "{{ORG}}" in body["missing"], body["missing"]
        assert not failed.content.startswith(b"PK")

        again = _post(h, {"org": ORG, "answers": ANSWERS})
        assert again.status_code == 200, "после 422 семафор должен быть свободен"
        assert _db_counts(h) == (0, 0)


def test_build_direct_unknown_org_type_returns_422(harness) -> None:
    """@contract Неизвестный org_type -> 422 build_failed с 'docset:kindergarten' в missing (как /documents/build)."""
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = _post(h, {"org": ORG, "answers": _answers(org_type="kindergarten")})

        assert response.status_code == 422, response.text
        body = response.json()
        assert body["ok"] is False and body["reason"] == "build_failed"
        assert "docset:kindergarten" in body["missing"]
        assert _db_counts(h) == (0, 0)


@pytest.mark.parametrize("raw", [b"{not json", b"", b"[]", b'"text"', b"123", b"null", b"{'a': 1}"])
def test_build_direct_invalid_json_returns_400(harness, raw: bytes) -> None:
    """@contract Битый JSON или не-объект (массив/строка/число/null/пустое тело) -> 400 invalid_json."""
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        headers = {**_bearer(), "Content-Type": "application/json"}
        response = h.client.post(ENDPOINT, content=raw, headers=headers)

        assert response.status_code == 400, (raw, response.status_code, response.text)
        assert response.json() == {"ok": False, "reason": "invalid_json"}
        assert _db_counts(h) == (0, 0)


@pytest.mark.parametrize(
    "payload",
    [
        {"org": "x", "answers": {}},
        {"org": [], "answers": {}},
        {"org": None, "answers": {}},
        {"org": ORG, "answers": "x"},
        {"org": ORG, "answers": ["school"]},
        {"org": ORG, "answers": None},
        {"org": ORG},
        {"answers": ANSWERS},
        {"org": ORG, "answers": {"org_type": "school"}, "extra": "ignored"},
    ],
)
def test_build_direct_invalid_body_shape_returns_400(harness, payload: dict) -> None:
    """
    @contract org/answers должны быть JSON-объектами (словарями): отсутствие или не-объект -> 400 invalid_body.
              Лишний ключ верхнего уровня ('extra') не мешает сборке (читаются только org/answers) -> 200.
    """
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = _post(h, payload)

        if set(payload) >= {"org", "answers"} and "extra" in payload:
            assert response.status_code == 200, response.text[:200]
        else:
            assert response.status_code == 400, (payload, response.status_code, response.text)
            assert response.json() == {"ok": False, "reason": "invalid_body"}
        assert _db_counts(h) == (0, 0)


def test_build_direct_body_size_limit_16kb(harness) -> None:
    """
    @contract Тело ≤16 КБ проходит, > 16 КБ -> 413 too_big без запуска сборки (ни ZIP, ни строк БД).
              Граница проверяется по фактической длине JSON-байтов (16 384 Б).
    """
    base = {"org": ORG, "answers": ANSWERS}

    def build_body(total_bytes: int) -> bytes:
        probe = dict(base, pad="")
        overhead = len(json.dumps(probe, ensure_ascii=False).encode("utf-8"))
        payload = dict(base, pad="x" * (total_bytes - overhead))
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        assert len(body) == total_bytes, (len(body), total_bytes)
        return body

    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        headers = {**_bearer(), "Content-Type": "application/json"}
        inside = h.client.post(ENDPOINT, content=build_body(BODY_LIMIT - 84), headers=headers)
        assert inside.status_code == 200, inside.text[:200]

        over = h.client.post(ENDPOINT, content=build_body(BODY_LIMIT + 16), headers=headers)
        assert over.status_code == 413, over.text[:200]
        assert over.json() == {"ok": False, "reason": "too_big"}
        assert not over.content.startswith(b"PK")
        assert _db_counts(h) == (0, 0)


def test_build_direct_503_when_docgen_unavailable(harness) -> None:
    """
    @contract app.state.docgen отсутствует или None -> 503 {ok:false,reason:"docgen_unavailable"}
              и для build-direct, и для /documents/build (регресс); после восстановления сервиса -> 200.
    @belief [INVARIANT] сервис сборки не создаётся лениво: его отсутствие — 503, а не 500.
    """
    payload = {"org": ORG, "answers": ANSWERS}
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        saved = h.app.state.docgen
        h.app.state.docgen = None
        try:
            for path, body in ((ENDPOINT, payload), ("/documents/build", {"client_id": "x"})):
                response = h.client.post(path, json=body, headers=_bearer())
                assert response.status_code == 503, (path, response.status_code, response.text)
                assert response.json() == {"ok": False, "reason": "docgen_unavailable"}
            del h.app.state.docgen
            missing = _post(h, payload)
            assert missing.status_code == 503, missing.text
            assert missing.json()["reason"] == "docgen_unavailable"
        finally:
            h.app.state.docgen = saved

        restored = _post(h, payload)
        assert restored.status_code == 200, restored.text[:200]
        assert _db_counts(h) == (0, 0)


def test_build_direct_503_busy_when_semaphore_wait_times_out(harness, monkeypatch) -> None:
    """
    @contract Перегрузка (семафор 3 слота, ожидание 15 с) -> 503 {"ok":false,"reason":"busy"} + Retry-After: 1;
              сборка не запускается, ZIP не формируется, БД не растёт.
    @belief [INVARIANT: bounded_direct_builds] константы: _DIRECT_CONCURRENCY=3, _DIRECT_WAIT_S=15.0.
    """

    class _NeverSemaphore:
        """@contract Подмена семафора: acquire() не завершается (все слоты «заняты»)."""

        async def acquire(self) -> bool:
            await asyncio.sleep(30)
            return True

        def release(self) -> None:
            return None

    assert documents_module._DIRECT_CONCURRENCY == 3
    assert documents_module._DIRECT_WAIT_S == 15.0
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        monkeypatch.setattr(documents_module, "_DIRECT_WAIT_S", 0.05)
        monkeypatch.setattr(documents_module, "_direct_semaphore", lambda: _NeverSemaphore())

        response = _post(h, {"org": ORG, "answers": ANSWERS})

        assert response.status_code == 503, response.text[:200]
        assert response.json() == {"ok": False, "reason": "busy"}
        assert response.headers.get("retry-after") == "1"
        assert not response.content.startswith(b"PK")
        assert _db_counts(h) == (0, 0)


# --- 4. Allowlist и санитизация значений ------------------------------------------------
def test_build_direct_allowlist_drops_unknown_keys_and_skip_markers(harness) -> None:
    """
    @contract Неизвестные ключи org/answers (пароли, СНИЛС, «status», произвольные поля) отбрасываются;
              значения '', '   ', '-', '__ephemeral__', 'пропустить' (в любом регистре), bool/null/список/объект
              считаются отсутствием и не попадают в документы; сборка при этом успешна (200).
    @belief [INVARIANT: direct_allowlist] произвольные поля JSON не доходят до шаблонов.
    """
    org = {
        "name_full": ORG["name_full"], "name_short": ORG["name_short"], "inn": ORG["inn"],
        "city": "Москва",
        "password": "SECRET-VALUE-ORG", "snils": "123-456-789 00", "status": "SECRET-VALUE-STATUS",
        "unknown_nested": {"k": "SECRET-VALUE-NESTED"},
    }
    answers = {
        "org_type": "school", "arm_count": "6_20", "arm_purpose": "education", "os": "win10",
        "szi": "-", "szi_replace": "__ephemeral__", "fstek_license": "пропустить",
        "fstek_number": "__ephemeral__", "uz_level": "ПРОПУСТИТЬ", "frdo": "",
        "email_kp": "   ",
        "password": "SECRET-VALUE-ANS", "is_admin": True, "count": 5, "list": ["SECRET-VALUE-LIST"],
        "nested": {"a": 1}, "nothing": None,
    }
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = _post(h, {"org": org, "answers": answers})

        assert response.status_code == 200, response.text[:300]
        assert response.headers["x-garant-documents"] == "9"
        entries = _entries(response.content)
        all_xml = "\n".join(
            _docx_xml(content) for name, content in entries.items() if name.endswith(".docx")
        )
        for secret in ("SECRET-VALUE", "123-456-789", "is_admin"):
            assert secret not in all_xml, f"значение неизвестного ключа попало в документы: {secret}"
            assert secret.encode("utf-8") not in response.content, secret
        for marker in ("__ephemeral__", "пропустить", "ПРОПУСТИТЬ"):
            assert marker not in all_xml, f"маркер пропуска попал в документы: {marker}"
        assert "__ephemeral__".encode("utf-8") not in response.content
        assert "{{" not in all_xml, "после allowlist-санитизации в docx не должно остаться плейсхолдеров"

        readme = entries[README_NAME].decode("utf-8")
        assert "Поля без данных" in readme and "{{EMAIL}}" in readme, "email_kp='   ' = отсутствие"
        assert "{{ORG}}" not in readme
        assert _db_counts(h) == (0, 0)


def test_build_direct_truncates_values_to_200_chars(harness) -> None:
    """
    @contract Значения длиннее 200 символов обрезаются до 200 (сборка не падает, 422 не возникает):
              в договоре D06 остаётся ровно 200 символов наименования и e-mail, «хвост» отбрасывается;
              слаг имени файла ограничен 24 символами.
    """
    org = {"name_full": "B" * 250 + "TAILMARK", "name_short": "A" * 250 + "TAILMARK", "inn": "7736050003"}
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        response = _post(h, {"org": org, "answers": _answers(email_kp="e" * 200 + "TAILMARK")})

        assert response.status_code == 200, response.text[:300]
        disposition = response.headers["content-disposition"]
        match = DISPOSITION_RE.match(disposition)
        assert match and match.group(1) == "a" * 24, disposition
        entries = _entries(response.content)
        all_xml = "\n".join(
            _docx_xml(content) for name, content in entries.items() if name.endswith(".docx")
        )
        assert "B" * 200 in all_xml, "наименование организации (200 симв.) должно попасть в документ"
        assert "B" * 201 not in all_xml, "значение должно быть обрезано до 200 символов"
        assert "e" * 200 in all_xml, "e-mail (200 симв.) должен попасть в документ"
        assert "e" * 201 not in all_xml
        assert "TAILMARK" not in all_xml, "хвост значения за 200 символами не должен попадать в документы"
        assert "{{" not in all_xml
        assert _db_counts(h) == (0, 0)


# --- 5. Ничего не пишется в БД; в логах нет реквизитов ----------------------------------
def test_build_direct_no_db_writes_and_no_requisites_in_logs(harness, caplog) -> None:
    """
    @contract За серию запросов (2 успешных + 422) ни одна таблица БД не меняется (включая builds/audit_log);
              в логах (harness по логгеру garant.* и caplog по root) есть только факт сборки/счётчики,
              но нет названия организации, ИНН, ОГРН и e-mail.
    @belief [INVARIANT: no_pii_in_logs] build-direct логирует docs/warnings/codes/size/subject="direct".
    """
    secret_org = {
        "name_full": "УНИКАЛЬНАЯ РОМАШКА-7913",
        "name_short": "РОМАШКА-7913",
        "inn": "7736050003",
        "ogrn": "1027700132195",
        "email_kp": "secret-kp@example.test",
    }
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        counts_before = h.counts_all()
        root = logging.getLogger()
        root.addHandler(caplog.handler)
        try:
            with caplog.at_level(logging.DEBUG):
                first = _post(h, {"org": secret_org, "answers": _answers(email_kp="secret-kp@example.test")})
                second = _post(
                    h,
                    {"org": secret_org, "answers": _answers(org_type="commercial", email_kp="secret-kp@example.test")},
                )
                failed = _post(h, {"org": {}, "answers": ANSWERS})
        finally:
            root.removeHandler(caplog.handler)

        assert first.status_code == 200 and second.status_code == 200 and failed.status_code == 422
        assert h.counts_all() == counts_before, "build-direct не должен менять ни одну таблицу БД"
        assert _db_counts(h) == (0, 0)
        builds_dir = h.app.state.docgen.builds_dir
        assert not builds_dir.exists() or list(builds_dir.iterdir()) == [], \
            "build-direct не должен создавать файлы в builds_path"

        harness_text = h.log_text
        assert "[api.documents][build_documents_direct][END]" in harness_text
        assert "docs=9" in harness_text and "docs=8" in harness_text
        assert 'subject="direct"' in harness_text
        caplog_text = caplog.text
        assert caplog_text, "caplog пуст: проверка логов была бы вакуумной"
        for secret in ("РОМАШКА", "7913", "7736050003", "1027700132195", "secret-kp@example.test", "example.test"):
            assert secret not in harness_text, f"в логах harness найдено: {secret}"
            assert secret not in caplog_text, f"в caplog найдено: {secret}"
