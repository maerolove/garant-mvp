# MODULE: tests.test_c4_content_api
# PURPOSE: C4 (REBUILD_MAP_PLAN §2): публичные эндпоинты карты требований без Bearer и без записи в БД:
#          GET /modules, /map, /laws, /calendar; загрузчик контента load_map_content(); гейты модулей
#          map/laws; деградация 503 content_unavailable при отсутствии/битом контенте; Cache-Control.
# CONTRACT: /modules -> 200 no-store, 12 модулей, slogan «Хочешь сделать хорошо — сделай сам!», as_of
#           2026-12-17, работает и без контента; /map -> 200 public,max-age=300 {ok:true,...файл}: 4 домена,
#           30 узлов, 20 laws, 15 calendar, 7 checklists; /laws -> {ok,as_of,disclaimer,laws}; /calendar ->
#           {ok,as_of,calendar,checklists}; выключенный модуль -> 503 module_disabled; нет контента ->
#           503 content_unavailable; ответы детерминированы и согласованы между эндпоинтами.
# DEPENDENCIES: tests.conftest.harness, app.api.content, app.core.content, app/content/map_2027.json
# GRACE-MARKUP: v21.0
"""Контент-API карты 2027: /modules, /map, /laws, /calendar. Сеть не используется: TestClient + tmp-БД."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path

import pytest

from app.config import PROJECT_ROOT
from app.core.content import load_map_content

CONTENT_PATH = PROJECT_ROOT / "app" / "content" / "map_2027.json"
CONTENT = json.loads(CONTENT_PATH.read_text(encoding="utf-8-sig"))
SLOGAN = "Хочешь сделать хорошо — сделай сам!"
AS_OF = "2026-12-17"
API_TOKEN = "test-api-token-0123456789abcdef"
ALL_IDS = ("map", "laws", "docs", "reporting", "kii", "audit", "methodist", "manager", "bots", "ai", "arm", "profile")
DOMAIN_IDS = ("152fz", "kii", "reporting", "audit")
DATE_RE = re.compile(r"^2027-\d{2}-\d{2}$")
URL_RE = re.compile(r"^https?://[^\s]+$")


def _db_snapshot(h) -> tuple[dict[str, int], int, int]:
    """@contract Снимок БД для проверки «ничего не записано»: counts_all + builds + audit_log."""
    return (
        h.counts_all(),
        int(h.rows("SELECT COUNT(*) FROM builds")[0][0]),
        int(h.rows("SELECT COUNT(*) FROM audit_log")[0][0]),
    )


def _nodes(map_json: dict) -> list[dict]:
    """@contract Все узлы карты (по всем доменам)."""
    return [node for domain in map_json["domains"] for node in domain["nodes"]]


def _write_json(path: Path, text: str) -> Path:
    """@contract Пишет файл контента в tmp (utf-8, без BOM) и возвращает путь."""
    path.write_text(text, encoding="utf-8")
    return path


# --- 1. load_map_content (unit) ---------------------------------------------------------
def test_load_map_content_reads_real_file() -> None:
    """
    @contract load_map_content(реальный map_2027.json) -> dict с ключами meta/slogan/laws/domains/
              calendar_2027/checklists; слоган и as_of из файла; 4 домена / 30 узлов / 20 НПА / 15 дат / 7 чек-листов.
    """
    content = load_map_content(CONTENT_PATH)

    assert isinstance(content, dict)
    assert set(content) >= {"meta", "slogan", "laws", "domains", "calendar_2027", "checklists"}
    assert content["slogan"] == SLOGAN
    assert content["meta"]["as_of"] == AS_OF
    assert [domain["id"] for domain in content["domains"]] == list(DOMAIN_IDS)
    assert [len(domain["nodes"]) for domain in content["domains"]] == [8, 8, 8, 6]
    assert len(_nodes(content)) == 30
    assert len(content["laws"]) == 20
    assert len(content["calendar_2027"]) == 15
    assert len(content["checklists"]) == 7


def test_load_map_content_accepts_utf8_and_bom(tmp_path) -> None:
    """@contract UTF-8 без BOM и UTF-8 с BOM (utf-8-sig) читаются одинаково."""
    payload = {"meta": {"as_of": "2026-12-17"}, "slogan": "Тест", "laws": [], "domains": [], "calendar_2027": [],
               "checklists": []}
    plain = _write_json(tmp_path / "plain.json", json.dumps(payload, ensure_ascii=False))
    bom = tmp_path / "bom.json"
    bom.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    assert load_map_content(plain) == payload
    assert load_map_content(bom) == payload


@pytest.mark.parametrize("kind", ["absent", "directory"])
def test_load_map_content_missing_file_or_directory_returns_none_with_warn(tmp_path, caplog, kind: str) -> None:
    """
    @contract Отсутствующий файл (OSError) -> None + WARN "[core.content][load_map_content][WARN]
              content_unavailable file=<имя> error=<тип>"; каталог вместо файла — то же самое.
    @belief [INVARIANT: fail_soft] битый/отсутствующий контент не роняет старт сервиса.
    """
    path = tmp_path / "absent.json" if kind == "absent" else tmp_path
    with caplog.at_level(logging.WARNING, logger="garant.core.content"):
        assert load_map_content(path) is None

    warns = [r.getMessage() for r in caplog.records if r.name == "garant.core.content"]
    assert len(warns) == 1, warns
    assert warns[0].startswith("[core.content][load_map_content][WARN] content_unavailable file=")
    assert f"file={path.name}" in warns[0]
    if kind == "absent":
        assert "FileNotFoundError" in warns[0], warns[0]
    else:
        assert "IsADirectoryError" in warns[0] or "PermissionError" in warns[0], warns[0]


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b"{not json", "JSONDecodeError"),
        (b"", "JSONDecodeError"),
        (b"[1, 2, 3]", "not_object"),
        (b"123", "not_object"),
        (b"null", "not_object"),
        (b'"string"', "not_object"),
        (b"\xff\xfe\x00", "UnicodeDecodeError"),
    ],
)
def test_load_map_content_broken_or_non_object_returns_none_with_warn(tmp_path, caplog, raw: bytes, error: str) -> None:
    """
    @contract Битый JSON/нечитаемая кодировка -> None + WARN content_invalid ... error=JSONDecodeError|
              UnicodeDecodeError; валидный JSON не-объект (массив/число/null/строка) -> error=not_object.
    """
    path = tmp_path / "broken.json"
    path.write_bytes(raw)
    with caplog.at_level(logging.WARNING, logger="garant.core.content"):
        assert load_map_content(path) is None

    warns = [r.getMessage() for r in caplog.records if r.name == "garant.core.content"]
    assert len(warns) == 1, warns
    assert warns[0].startswith("[core.content][load_map_content][WARN] content_invalid file=broken.json")
    assert f"error={error}" in warns[0], warns[0]


def test_load_map_content_does_not_log_file_body_and_silent_on_success(tmp_path, caplog) -> None:
    """
    @contract В логе только имя файла и тип ошибки, без содержимого (пароль/секрет из файла не утекает);
              успешная загрузка не пишет WARN/ERROR.
    """
    secret = "SECRET-CONTENT-777"
    broken = _write_json(tmp_path / "broken.json", '{"secret": "' + secret + '"')
    with caplog.at_level(logging.WARNING, logger="garant.core.content"):
        assert load_map_content(broken) is None
    assert secret not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="garant.core.content"):
        assert isinstance(load_map_content(CONTENT_PATH), dict)
    assert [r for r in caplog.records if r.name == "garant.core.content"] == []


# --- 2. GET /modules -------------------------------------------------------------------
def test_modules_endpoint_returns_12_modules_slogan_and_as_of(harness) -> None:
    """
    @contract GET /modules (без Bearer) -> 200, Cache-Control: no-store, ключи ровно {ok, slogan, as_of,
              modules}; ok=True; slogan «Хочешь сделать хорошо — сделай сам!»; as_of=2026-12-17;
              12 модулей в порядке MODULES, все enabled=True, поля id/title/description/enabled;
              БД не меняется.
    """
    with harness() as h:
        before = _db_snapshot(h)
        response = h.client.get("/modules")

        assert response.status_code == 200, response.text[:200]
        assert response.headers.get("cache-control") == "no-store"
        body = response.json()
        assert set(body) == {"ok", "slogan", "as_of", "modules"}
        assert body["ok"] is True
        assert body["slogan"] == SLOGAN
        assert body["as_of"] == AS_OF
        assert [item["id"] for item in body["modules"]] == list(ALL_IDS)
        assert all(set(item) == {"id", "title", "description", "enabled"} for item in body["modules"])
        assert all(item["enabled"] is True for item in body["modules"])
        assert _db_snapshot(h) == before


def test_modules_endpoint_is_public_even_with_api_token(harness) -> None:
    """@contract При заданном API_TOKEN /modules, /map, /laws, /calendar отдаются без Bearer (публичный контент)."""
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        for path in ("/modules", "/map", "/laws", "/calendar"):
            response = h.client.get(path)
            assert response.status_code == 200, (path, response.status_code, response.text[:120])


def test_modules_endpoint_works_without_content(harness) -> None:
    """
    @contract Без файла контента /modules всё равно 200: 12 модулей (enabled=True), slogan='' и as_of='';
              в логах WARN загрузчика контента и lifespan «map content unavailable»; /map -> 503 content_unavailable.
    """
    with harness(env={"MAP_CONTENT_PATH": str(PROJECT_ROOT / "app" / "content" / "absent_zzz.json")}) as h:
        response = h.client.get("/modules")

        assert response.status_code == 200, response.text[:200]
        body = response.json()
        assert body["ok"] is True and body["slogan"] == "" and body["as_of"] == ""
        assert len(body["modules"]) == 12 and all(item["enabled"] is True for item in body["modules"])
        assert "[core.content][load_map_content][WARN] content_unavailable file=absent_zzz.json" in h.log_text
        assert "[main][lifespan][WARN] map content unavailable" in h.log_text
        assert h.client.get("/map").status_code == 503


@pytest.mark.parametrize(
    ("raw", "expected_enabled", "expected_disabled"),
    [
        ("all,-docs,-manager", 10, ("docs", "manager")),
        ("none", 0, ALL_IDS),
        ("map,laws", 2, tuple(i for i in ALL_IDS if i not in ("map", "laws"))),
    ],
)
def test_modules_endpoint_reflects_garant_modules_env(harness, raw: str, expected_enabled: int,
                                                      expected_disabled: tuple[str, ...]) -> None:
    """@contract Флаги enabled в /modules соответствуют GARANT_MODULES (список всегда из 12 модулей)."""
    with harness(env={"GARANT_MODULES": raw}) as h:
        body = h.client.get("/modules").json()

        flags = {item["id"]: item["enabled"] for item in body["modules"]}
        assert len(flags) == 12
        assert sum(1 for value in flags.values() if value) == expected_enabled, flags
        assert all(flags[module_id] is False for module_id in expected_disabled), flags
        assert h.client.get("/modules").headers.get("cache-control") == "no-store"


# --- 3. GET /map -----------------------------------------------------------------------
def test_map_endpoint_returns_full_content_with_public_cache(harness) -> None:
    """
    @contract GET /map (без Bearer) -> 200, Cache-Control: public, max-age=300, тело == {"ok": true} + файл
              map_2027.json: 4 домена (152fz/kii/reporting/audit, узлов 8/8/8/6=30, id узлов уникальны),
              20 НПА, 15 дат, 7 чек-листов, слоган, meta.as_of; файл на диске не меняется; БД не меняется.
    """
    original_hash = hashlib.sha256(CONTENT_PATH.read_bytes()).hexdigest()
    original_mtime = CONTENT_PATH.stat().st_mtime_ns
    with harness() as h:
        before = _db_snapshot(h)
        response = h.client.get("/map")

        assert response.status_code == 200, response.text[:200]
        assert response.headers.get("cache-control") == "public, max-age=300"
        body = response.json()
        assert body == {"ok": True, **CONTENT}, "ответ /map = ok:true + содержимое файла без изменений"
        assert body["ok"] is True
        assert body["slogan"] == SLOGAN
        assert body["meta"]["as_of"] == AS_OF
        domains = body["domains"]
        assert [domain["id"] for domain in domains] == list(DOMAIN_IDS)
        assert [len(domain["nodes"]) for domain in domains] == [8, 8, 8, 6]
        nodes = _nodes(body)
        assert len(nodes) == 30 and len({node["id"] for node in nodes}) == 30
        for domain in domains:
            assert domain["title"] and domain["summary"]
        for node in nodes:
            for key in ("id", "title", "short", "what", "who", "when", "importance", "status_hint"):
                assert isinstance(node[key], str) and node[key].strip(), (node["id"], key)
            for key in ("actions", "risks", "docs", "law_ids"):
                assert isinstance(node[key], list), (node["id"], key)
        assert len(body["laws"]) == 20 and len({law["id"] for law in body["laws"]}) == 20
        assert len(body["calendar_2027"]) == 15
        assert len(body["checklists"]) == 7
        assert _db_snapshot(h) == before

    assert hashlib.sha256(CONTENT_PATH.read_bytes()).hexdigest() == original_hash
    assert CONTENT_PATH.stat().st_mtime_ns == original_mtime


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("map", {"/map": 200, "/laws": 503, "/calendar": 200, "/modules": 200}),
        ("all,-map", {"/map": 503, "/laws": 200, "/calendar": 503, "/modules": 200}),
        ("none", {"/map": 503, "/laws": 503, "/calendar": 503, "/modules": 200}),
        ("laws", {"/map": 503, "/laws": 200, "/calendar": 503, "/modules": 200}),
        ("map,laws", {"/map": 200, "/laws": 200, "/calendar": 200, "/modules": 200}),
    ],
)
def test_content_endpoints_gated_by_modules(harness, raw: str, expected: dict[str, int]) -> None:
    """
    @contract Гейты контент-API: /map и /calendar — модуль map; /laws — модуль laws; /modules — всегда 200.
              Выключенный модуль -> 503 {"ok":false,"reason":"module_disabled"}; БД не меняется.
    """
    with harness(env={"GARANT_MODULES": raw}) as h:
        before = _db_snapshot(h)
        for path, status in expected.items():
            response = h.client.get(path)
            assert response.status_code == status, (raw, path, response.status_code, response.text[:120])
            if status == 503:
                assert response.json() == {"ok": False, "reason": "module_disabled"}
        assert _db_snapshot(h) == before


def test_map_endpoint_cors_public(harness) -> None:
    """@contract Публичный /map доступен из WebView: GET с Origin -> ACAO *, preflight OPTIONS -> 200."""
    origin = "https://appassets.androidplatform.net"
    with harness() as h:
        simple = h.client.get("/map", headers={"Origin": origin})
        assert simple.status_code == 200
        assert simple.headers.get("access-control-allow-origin") == "*"
        assert simple.headers.get("cache-control") == "public, max-age=300"

        preflight = h.client.options(
            "/map",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
        )
        assert preflight.status_code == 200
        assert preflight.headers.get("access-control-allow-origin") == "*"


def test_content_unavailable_variants(harness, tmp_path) -> None:
    """
    @contract Нет/битый/не-объектный контент -> 503 {"ok":false,"reason":"content_unavailable"} на /map, /laws,
              /calendar (если модуль включён), а /modules отвечает 200; подмена app.state.content на
              None/строку/список — тоже 503; после восстановления словаря — снова 200.
    @belief [INVARIANT: fail_soft] сбой контента — честный 503, не 500 и не пустой 200.
    """
    broken = _write_json(tmp_path / "broken.json", "{not json")
    array_file = _write_json(tmp_path / "array.json", "[1, 2, 3]")
    cases = [
        {"MAP_CONTENT_PATH": str(tmp_path / "absent.json")},
        {"MAP_CONTENT_PATH": str(broken)},
        {"MAP_CONTENT_PATH": str(array_file)},
    ]
    for env in cases:
        with harness(env=env) as h:
            for path in ("/map", "/laws", "/calendar"):
                response = h.client.get(path)
                assert response.status_code == 503, (env, path, response.status_code)
                assert response.json() == {"ok": False, "reason": "content_unavailable"}
            assert h.client.get("/modules").status_code == 200
            assert "[core.content][load_map_content][WARN]" in h.log_text

    with harness() as h:
        saved = h.app.state.content
        for wrong in (None, "text", [], 42):
            h.app.state.content = wrong
            for path in ("/map", "/laws", "/calendar"):
                response = h.client.get(path)
                assert response.status_code == 503, (wrong, path)
                assert response.json() == {"ok": False, "reason": "content_unavailable"}
            assert h.client.get("/modules").status_code == 200
        h.app.state.content = saved
        assert h.client.get("/map").status_code == 200


# --- 4. GET /laws ----------------------------------------------------------------------
def test_laws_endpoint_schema_and_content(harness) -> None:
    """
    @contract GET /laws (публичный, даже при заданном API_TOKEN) -> 200, Cache-Control: public, max-age=300,
              ключи ровно {ok, as_of, disclaimer, laws}; ok=True; as_of=2026-12-17; 20 НПА == content.laws
              (id уникальны, поля id/title/number/date/status/url/note — строки, url http(s)://);
              disclaimer == meta.disclaimer; БД не меняется.
    """
    with harness(env={"API_TOKEN": API_TOKEN}) as h:
        before = _db_snapshot(h)
        response = h.client.get("/laws")

        assert response.status_code == 200, response.text[:200]
        assert response.headers.get("cache-control") == "public, max-age=300"
        body = response.json()
        assert set(body) == {"ok", "as_of", "disclaimer", "laws"}
        assert body["ok"] is True
        assert body["as_of"] == AS_OF
        assert body["disclaimer"] == CONTENT["meta"]["disclaimer"] and body["disclaimer"].strip()
        assert body["laws"] == CONTENT["laws"]
        assert len(body["laws"]) == 20 and len({law["id"] for law in body["laws"]}) == 20
        for law in body["laws"]:
            assert set(law) >= {"id", "title", "number", "date", "status", "url", "note"}
            for key in ("id", "title", "number", "date", "status", "url", "note"):
                assert isinstance(law[key], str), (law["id"], key)
            assert law["title"].strip() and law["number"].strip()
            assert URL_RE.match(law["url"]), (law["id"], law["url"])
            assert law["status"] in {"active", "проверить", "draft", "archived"}, (law["id"], law["status"])
        assert _db_snapshot(h) == before


@pytest.mark.parametrize(
    ("raw", "status"),
    [("laws", 200), ("all,-laws", 503), ("map", 503), ("none", 503), ("all", 200)],
)
def test_laws_endpoint_gated_by_laws_module(harness, raw: str, status: int) -> None:
    """@contract /laws гейтится модулем laws: выключен -> 503 module_disabled, включён -> 200."""
    with harness(env={"GARANT_MODULES": raw}) as h:
        response = h.client.get("/laws")

        assert response.status_code == status, (raw, response.status_code, response.text[:120])
        if status == 503:
            assert response.json() == {"ok": False, "reason": "module_disabled"}
        else:
            assert response.json()["ok"] is True and len(response.json()["laws"]) == 20


# --- 5. GET /calendar ------------------------------------------------------------------
def test_calendar_endpoint_schema_and_content(harness) -> None:
    """
    @contract GET /calendar -> 200, Cache-Control: public, max-age=300, ключи ровно {ok, as_of, calendar,
              checklists}; ok=True; as_of=2026-12-17; 15 дат == content.calendar_2027 (date вида
              2027-MM-DD, domain из доменов карты, title/who/source непустые); 7 чек-листов ==
              content.checklists (id уникальны, items — непустой список); БД не меняется.
    """
    with harness() as h:
        before = _db_snapshot(h)
        response = h.client.get("/calendar")

        assert response.status_code == 200, response.text[:200]
        assert response.headers.get("cache-control") == "public, max-age=300"
        body = response.json()
        assert set(body) == {"ok", "as_of", "calendar", "checklists"}
        assert body["ok"] is True and body["as_of"] == AS_OF
        assert body["calendar"] == CONTENT["calendar_2027"]
        assert body["checklists"] == CONTENT["checklists"]
        assert len(body["calendar"]) == 15
        for item in body["calendar"]:
            assert set(item) >= {"date", "domain", "title", "who", "source"}
            assert DATE_RE.match(item["date"]), item
            assert item["domain"] in DOMAIN_IDS, item
            assert item["title"].strip() and item["who"].strip() and item["source"].strip()
        assert len(body["checklists"]) == 7 and len({c["id"] for c in body["checklists"]}) == 7
        for checklist in body["checklists"]:
            assert checklist["domain"] in DOMAIN_IDS, checklist["id"]
            assert checklist["title"].strip()
            assert isinstance(checklist["items"], list) and checklist["items"], checklist["id"]
            assert all(isinstance(text, str) and text.strip() for text in checklist["items"])
        assert _db_snapshot(h) == before


@pytest.mark.parametrize(
    ("raw", "status"),
    [("map", 200), ("all,-map", 503), ("laws", 503), ("none", 503), ("all", 200)],
)
def test_calendar_endpoint_gated_by_map_module(harness, raw: str, status: int) -> None:
    """@contract /calendar гейтится модулем map (не reporting): выключен map -> 503 module_disabled."""
    with harness(env={"GARANT_MODULES": raw}) as h:
        response = h.client.get("/calendar")

        assert response.status_code == status, (raw, response.status_code, response.text[:120])
        if status == 503:
            assert response.json() == {"ok": False, "reason": "module_disabled"}
        else:
            body = response.json()
            assert body["ok"] is True and len(body["calendar"]) == 15 and len(body["checklists"]) == 7


# --- 6. Стабильность и согласованность --------------------------------------------------
def test_content_endpoints_are_stable_and_consistent(harness) -> None:
    """
    @contract Повторные GET дают тот же JSON (и те же байты); эндпоинты согласованы между собой:
              /laws.laws == /map.laws, /calendar.calendar == /map.calendar_2027, /calendar.checklists ==
              /map.checklists, as_of одинаков у /modules, /map.meta, /laws, /calendar; ссылки узлов
              law_ids ⊆ id НПА; домены календаря/чек-листов ⊆ домены карты; БД не меняется.
    """
    with harness() as h:
        before = _db_snapshot(h)

        map_first = h.client.get("/map")
        map_second = h.client.get("/map")
        assert map_first.content == map_second.content, "два запроса /map должны совпадать байт-в-байт"
        assert map_first.json() == map_second.json()

        laws_a = h.client.get("/laws").json()
        laws_b = h.client.get("/laws").json()
        assert laws_a == laws_b

        cal_a = h.client.get("/calendar").json()
        cal_b = h.client.get("/calendar").json()
        assert cal_a == cal_b

        modules = h.client.get("/modules").json()
        map_json = map_first.json()

        assert laws_a["laws"] == map_json["laws"]
        assert cal_a["calendar"] == map_json["calendar_2027"]
        assert cal_a["checklists"] == map_json["checklists"]
        assert modules["as_of"] == map_json["meta"]["as_of"] == laws_a["as_of"] == cal_a["as_of"] == AS_OF
        assert modules["slogan"] == map_json["slogan"] == SLOGAN

        law_ids = {law["id"] for law in map_json["laws"]}
        for node in _nodes(map_json):
            assert set(node["law_ids"]) <= law_ids, (node["id"], set(node["law_ids"]) - law_ids)
        domain_ids = {domain["id"] for domain in map_json["domains"]}
        assert {item["domain"] for item in map_json["calendar_2027"]} <= domain_ids
        assert {item["domain"] for item in map_json["checklists"]} <= domain_ids

        assert _db_snapshot(h) == before
