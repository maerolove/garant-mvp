# MODULE: tests.test_c1_render_zip
# PURPOSE: C1 (APK, APK_PLAN §2.1): чистая сборка комплекта в память DocGenService.render_zip_bytes
#          (RenderResult), имя архива garant-docs-<slug>-<YYYYMMDD>.zip, состав комплектов по org_type/os,
#          BuildFailed без частичного ZIP, отсутствие побочных эффектов (БД/диск/токены) и переиспользование
#          этого же пути методом build().
# CONTRACT: render_zip_bytes -> RenderResult (zip_bytes, documents, codes, warnings, unfilled, os_text,
#           has_schema, archive_filename) без строк builds/audit_log, файлов в builds_path и токена;
#           school+win10 -> 9 (D01..D09); commercial -> 8 (без D09); linux -> 9 (D11 вместо D03);
#           mixed -> 10 (D03+D11); пустой org -> BuildFailed(['{{ORG}}', '{{ORG_SHORT}}']).
# DEPENDENCIES: app.core.docgen.zip_builder, app.core.docgen.render, tests.conftest.repo
# GRACE-MARKUP: v21.0
"""Чистая сборка ZIP (render_zip_bytes) и совместимость с build(). Сеть и живой var/ не используются."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import sqlite3
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree

import pytest

from app.config import PROJECT_ROOT, SCENARIO_FILE, Settings
from app.core.docgen.render import BuildFailed
from app.core.docgen.zip_builder import (
    ARCHIVE_NAME,
    DISCLAIMER,
    README_NAME,
    SCHEMA_NAME,
    DocGenService,
    RenderResult,
    build_artifact_filename,
)

TEMPLATES_DIR = PROJECT_ROOT / "templates_clean"
REGISTRY_PATH = TEMPLATES_DIR / "REGISTRY.yaml"
DOCSET_MAP_PATH = PROJECT_ROOT / "app" / "scenarios" / "docset_map.json"
TARIFFS_PATH = PROJECT_ROOT / "legal" / "tariffs.yaml"

WIN_EDU = ("D01", "D02", "D03", "D04", "D05", "D06", "D07", "D08", "D09")
LINUX_EDU = ("D01", "D02", "D11", "D04", "D05", "D06", "D07", "D08", "D09")
MIXED_EDU = ("D01", "D02", "D03", "D11", "D04", "D05", "D06", "D07", "D08", "D09")
WIN_COMM = ("D01", "D02", "D03", "D04", "D05", "D06", "D07", "D08")
D03_FILE = "D03_protokol_etk_arm.docx"
D11_FILE = "D11_protokol_etk_arm_linux.docx"
WINDOWS_FILES = (
    "D01_prikaz_etk_152fz.docx", "D02_prikaz_etk_yearly.docx", D03_FILE,
    "D04_ord_komplekt.docx", "D05_kp_etk.docx", "D06_dogovor_uslug.docx",
    "D07_pamyatka_npa.docx", "D08_protokol_period_kontrolya.docx", "D09_prikaz_frdo.docx",
)
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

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


def _answers(**overrides) -> dict[str, str]:
    """@contract Копия базы ответов school/win10 с переопределениями (os=None удаляет ключ)."""
    payload = dict(ANSWERS)
    for key, value in overrides.items():
        if value is None:
            payload.pop(key, None)
        else:
            payload[key] = value
    return payload


def _settings(tmp_path: Path) -> Settings:
    """@contract Настройки docgen в tmp: сборки в tmp_path, шаблоны/тарифы — реальные (только чтение)."""
    return Settings(
        app_env="dev",
        hash_salt="unit-salt-0123456789abcdef0123456789",
        db_path=tmp_path / "var" / "docgen.db",
        templates_dir=TEMPLATES_DIR,
        templates_registry=REGISTRY_PATH,
        docset_map_path=DOCSET_MAP_PATH,
        tariffs_path=TARIFFS_PATH,
        scenario_path=SCENARIO_FILE,
        public_base_url="https://mvp.garant-plus.pro",
        build_ttl_s=900,
    )


def _service(tmp_path: Path, repo) -> DocGenService:
    """@contract DocGenService на временной БД (repo) и реальных шаблонах templates_clean."""
    return DocGenService(_settings(tmp_path), repo)


def _entries(zip_bytes: bytes) -> dict[str, bytes]:
    """@contract Все записи ZIP (имя -> байты); проверяет целостность архива (CRC) чтением."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        assert archive.testzip() is None, "битая запись ZIP (CRC mismatch)"
        return {name: archive.read(name) for name in archive.namelist()}


def _docx_xml(name: str, content: bytes) -> str:
    """@contract Весь XML-текст DOCX (тело, колонтитулы, свойства) одной строкой."""
    with zipfile.ZipFile(io.BytesIO(content)) as inner:
        return "".join(
            inner.read(part).decode("utf-8", "ignore")
            for part in inner.namelist()
            if part.endswith(".xml")
        )


def _db_count(repo_path: Path, table: str) -> int:
    """@contract Число строк таблицы временной БД (только SELECT)."""
    conn = sqlite3.connect(str(repo_path))
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


def _db_rows(repo_path: Path, sql: str) -> list[dict[str, object]]:
    """@contract Строки выборки из временной БД (имена колонок как в SQLite)."""
    conn = sqlite3.connect(str(repo_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def _builds_dir_state(service: DocGenService) -> list[str]:
    """@contract Список файлов в builds_path (пустой, если каталог ещё не создан)."""
    path = service.builds_dir
    return sorted(item.name for item in path.iterdir()) if path.exists() else []


# --- 1. Имя архива (используется в Content-Disposition build-direct) --------------------
@pytest.mark.parametrize(
    ("org", "slug"),
    [
        ({"name_short": "ООО «РОМАШКА»"}, "ooo-romashka"),
        ({"name_full": "Школа № 15"}, "shkola-15"),
        ({"inn": "7736050003"}, "7736050003"),
        ({"ogrn": "1027700132195"}, "1027700132195"),
        ({}, "org"),
        (None, "org"),
        ({"name_short": "   "}, "org"),
    ],
)
def test_build_artifact_filename_slug_and_date(org, slug: str) -> None:
    """
    @contract Имя архива = garant-docs-<ascii-slug>-<YYYYMMDD>.zip: кириллица транслитерируется,
              пробелы/кавычки -> '-', fallback на ИНН/ОГРН, иначе 'org'; дата — UTC-день сборки.
    @belief [INVARIANT] имя файла только из [a-z0-9-], без пробелов/кавычек/кириллицы (безопасно для
            Content-Disposition и файловой системы Android).
    """
    name = build_artifact_filename(org, NOW)

    assert name == f"garant-docs-{slug}-20261217.zip", name
    assert name.isascii() and " " not in name and '"' not in name


def test_build_artifact_filename_truncates_long_slug_and_defaults_to_today() -> None:
    """@contract Слаг ограничен 24 символами без висящего дефиса; day=None -> сегодняшний UTC-день."""
    long_slug = build_artifact_filename({"name_short": "Очень Длинное Название Организации Тест"}, NOW)
    slug_part = long_slug[len("garant-docs-"):-len("-20261217.zip")]
    assert 1 <= len(slug_part) <= 24, long_slug
    assert not slug_part.startswith("-") and not slug_part.endswith("-")

    days = {
        datetime.now(UTC).strftime("%Y%m%d"),
    }
    default_name = build_artifact_filename({"name_short": "РОМАШКА"})
    days.add(datetime.now(UTC).strftime("%Y%m%d"))  # граница суток UTC во время вызова
    assert default_name.startswith("garant-docs-romashka-")
    assert default_name[len("garant-docs-romashka-"):-len(".zip")] in days


def test_render_result_contract_has_no_token_or_url_fields() -> None:
    """
    @contract RenderResult не содержит token/url/expires_at — чистая сборка не создаёт ссылку и не
              раскрывает одноразовый токен; поля ровно из APK_PLAN §2.1.
    """
    fields = {field.name for field in dataclasses.fields(RenderResult)}
    assert fields == {
        "zip_bytes", "documents", "codes", "warnings", "unfilled", "os_text", "has_schema",
        "archive_filename",
    }


# --- 2. Состав комплектов и содержимое ZIP ---------------------------------------------
def test_render_zip_bytes_school_win10_codes_zip_and_readme(tmp_path, repo, repo_path) -> None:
    """
    @contract school+win10 -> 9 docx (D01–D09, D03 Windows-протокол), archive_filename
              garant-docs-ooo-romashka-20261217.zip, has_schema=True, warnings пусты;
              ZIP валиден: 9 docx + schema.svg (корень svg, без script) + README.txt
              (дисклеймер, тип комплекта, ОС: Windows 10, пометка «(Windows-протокол)», дата сборки);
              ни в одном docx нет остатков '{{'.
    """
    service = _service(tmp_path, repo)
    assert str(service.builds_dir).startswith(str(tmp_path)), "сборки должны быть в tmp, не в живом var/"

    result = service.render_zip_bytes(ORG, _answers(), now=NOW)

    assert result.documents == 9
    assert result.codes == WIN_EDU
    assert result.warnings == ()
    assert result.has_schema is True
    assert result.os_text == "Windows 10"
    assert result.archive_filename == "garant-docs-ooo-romashka-20261217.zip"
    assert result.zip_bytes.startswith(b"PK")

    entries = _entries(result.zip_bytes)
    docx_names = {name for name in entries if name.endswith(".docx")}
    assert docx_names == set(WINDOWS_FILES), sorted(docx_names)
    assert D11_FILE not in entries, "D11 (Linux-протокол) не входит в Windows-комплект"
    assert set(entries) == docx_names | {SCHEMA_NAME, README_NAME}
    assert len(entries) == 11

    readme = entries[README_NAME].decode("utf-8")
    assert DISCLAIMER in readme
    assert "Тип комплекта: school" in readme
    assert "ОС: Windows 10" in readme
    assert "Сформировано: 17.12.2026 12:00 UTC" in readme
    assert "(Windows-протокол)" in readme and "(Linux-протокол)" not in readme
    assert "Не вошли в комплект" not in readme, "warnings пусты — секции пропущенных шаблонов нет"
    assert "D09_prikaz_frdo.docx" in readme
    assert "schema.svg" in readme

    schema = entries[SCHEMA_NAME].decode("utf-8")
    assert ElementTree.fromstring(schema).tag.endswith("svg")
    assert "<script" not in schema.lower() and "{{" not in schema

    for name in docx_names:
        xml_text = _docx_xml(name, entries[name])
        assert "{{" not in xml_text, f"остаток плейсхолдера в {name}"


def test_render_zip_bytes_commercial_has_8_docs_without_d09(tmp_path, repo) -> None:
    """@contract commercial+win10 -> 8 docx (D01–D08), без D09 (ФРДО только образовательным); ZIP из 10 записей."""
    service = _service(tmp_path, repo)

    result = service.render_zip_bytes(ORG, _answers(org_type="commercial"), now=NOW)

    assert result.documents == 8
    assert result.codes == WIN_COMM
    assert "D09" not in result.codes
    assert result.warnings == () and result.has_schema is True
    entries = _entries(result.zip_bytes)
    docx_names = {name for name in entries if name.endswith(".docx")}
    assert docx_names == set(WINDOWS_FILES[:8]), sorted(docx_names)
    assert not any("D09" in name for name in entries), "D09 не должен попадать в commercial-комплект"
    assert len(entries) == 10
    readme = entries[README_NAME].decode("utf-8")
    assert "Тип комплекта: commercial" in readme
    assert "D09" not in readme


@pytest.mark.parametrize(("os_value", "os_text"), [("linux", "Linux"), ("astra", "Astra Linux")])
def test_render_zip_bytes_linux_uses_d11_instead_of_d03(tmp_path, repo, os_value: str, os_text: str) -> None:
    """@contract linux/astra -> 9 docx: D11 (Linux-протокол) вместо D03; README «(Linux-протокол)» без Windows-метки."""
    service = _service(tmp_path, repo)

    result = service.render_zip_bytes(ORG, _answers(os=os_value), now=NOW)

    assert result.documents == 9
    assert result.codes == LINUX_EDU
    assert result.os_text == os_text
    entries = _entries(result.zip_bytes)
    docx_names = {name for name in entries if name.endswith(".docx")}
    assert D11_FILE in docx_names and D03_FILE not in docx_names
    assert len(entries) == 11
    readme = entries[README_NAME].decode("utf-8")
    assert f"ОС: {os_text}" in readme
    assert "(Linux-протокол)" in readme and "(Windows-протокол)" not in readme
    d11_xml = _docx_xml(D11_FILE, entries[D11_FILE])
    assert "{{" not in d11_xml
    assert "Linux" in d11_xml


def test_render_zip_bytes_mixed_has_10_docs_and_both_protocols(tmp_path, repo) -> None:
    """@contract mixed -> 10 docx (D03+D11+D04): 12 записей в ZIP, обе пометки протоколов в README."""
    service = _service(tmp_path, repo)

    result = service.render_zip_bytes(ORG, _answers(os="mixed"), now=NOW)

    assert result.documents == 10
    assert result.codes == MIXED_EDU
    assert result.os_text == "Windows / Linux (смешанно)"
    entries = _entries(result.zip_bytes)
    docx_names = {name for name in entries if name.endswith(".docx")}
    assert D03_FILE in docx_names and D11_FILE in docx_names
    assert len(entries) == 12
    readme = entries[README_NAME].decode("utf-8")
    assert "(Windows-протокол)" in readme and "(Linux-протокол)" in readme


def test_render_zip_bytes_without_os_defaults_to_windows_and_keeps_unfilled_os(tmp_path, repo) -> None:
    """
    @contract Без ответа os -> windows-набор (D03), os_text='', {{OS_LIST}} добавляется в unfilled
              (а не BuildFailed) к тем же прочеркам, что и в win10-сборке;
              README: «ОС: не указана» и секция «Поля без данных»; has_schema=True.
    """
    service = _service(tmp_path, repo)
    with_os = service.render_zip_bytes(ORG, _answers(), now=NOW)

    result = service.render_zip_bytes(ORG, _answers(os=None), now=NOW)

    assert result.documents == 9 and result.codes == WIN_EDU
    assert result.os_text == ""
    assert set(result.unfilled) == set(with_os.unfilled) | {"{{OS_LIST}}"}, result.unfilled
    assert result.warnings == () and result.has_schema is True
    entries = _entries(result.zip_bytes)
    assert D03_FILE in entries and D11_FILE not in entries
    readme = entries[README_NAME].decode("utf-8")
    assert "ОС: не указана" in readme
    assert "Поля без данных" in readme and "{{OS_LIST}}" in readme


# --- 3. Ошибки: BuildFailed без частичного ZIP -------------------------------------------
@pytest.mark.parametrize("org", [{}, {"inn": "7736050003"}, {"inn": "7736050003", "kpp": "773601001"}])
def test_render_zip_bytes_empty_or_incomplete_org_raises_build_failed(tmp_path, repo, repo_path, org) -> None:
    """
    @contract Нет наименования организации -> BuildFailed, в missing есть '{{ORG}}'; ZIP не собирается,
              строки builds нет, файлов в builds_path нет.
    @belief [INVARIANT: no_partial_zip] частичный архив без главного документа наружу не отдаётся.
    """
    service = _service(tmp_path, repo)

    with pytest.raises(BuildFailed) as captured:
        service.render_zip_bytes(org, _answers(), now=NOW)

    assert "{{ORG}}" in captured.value.missing, captured.value.missing
    assert _db_count(repo_path, "builds") == 0
    assert _builds_dir_state(service) == []


def test_render_zip_bytes_unknown_org_type_raises_build_failed(tmp_path, repo, repo_path) -> None:
    """@contract Неизвестный/пустой org_type -> BuildFailed(['docset:<тип>']) без строки builds и файлов."""
    service = _service(tmp_path, repo)

    with pytest.raises(BuildFailed) as captured:
        service.render_zip_bytes(ORG, _answers(org_type="kindergarten"), now=NOW)
    assert "docset:kindergarten" in captured.value.missing

    with pytest.raises(BuildFailed):
        service.render_zip_bytes(ORG, _answers(org_type=None), now=NOW)
    assert _db_count(repo_path, "builds") == 0
    assert _builds_dir_state(service) == []


# --- 4. Чистота: нет БД, диска, токенов --------------------------------------------------
def test_render_zip_bytes_is_pure_no_db_rows_no_files(tmp_path, repo, repo_path) -> None:
    """
    @contract Две сборки (school и commercial) не меняют число строк builds/audit_log (0 -> 0)
              и не создают файлов в builds_path (каталог даже не создаётся).
    @belief [INVARIANT: pure_render] render_zip_bytes — только вычисление: ни БД, ни диска, ни токенов.
    """
    service = _service(tmp_path, repo)
    assert _db_count(repo_path, "builds") == 0 and _db_count(repo_path, "audit_log") == 0
    db_before = Path(repo_path).stat().st_size
    wal = Path(f"{repo_path}-wal")
    wal_before = wal.stat().st_size if wal.exists() else 0

    first = service.render_zip_bytes(ORG, _answers(), now=NOW)
    second = service.render_zip_bytes(ORG, _answers(org_type="commercial", os="linux"), now=NOW)

    assert first.documents == 9 and second.documents == 8
    assert _db_count(repo_path, "builds") == 0, "render_zip_bytes не должен писать builds"
    assert _db_count(repo_path, "audit_log") == 0, "render_zip_bytes не должен писать audit_log"
    assert Path(repo_path).stat().st_size == db_before
    assert (wal.stat().st_size if wal.exists() else 0) == wal_before
    assert not service.builds_dir.exists(), "каталог сборок не должен создаваться"
    assert list(tmp_path.rglob("*.zip")) == [], "никаких ZIP-файлов на диске"


def test_render_zip_bytes_repeatable_readme_and_schema(tmp_path, repo) -> None:
    """@contract При одинаковом now README.txt и schema.svg совпадают байт-в-байт (сборка детерминирована)."""
    service = _service(tmp_path, repo)

    first = _entries(service.render_zip_bytes(ORG, _answers(), now=NOW).zip_bytes)
    second = _entries(service.render_zip_bytes(ORG, _answers(), now=NOW).zip_bytes)

    assert set(first) == set(second)
    assert first[README_NAME] == second[README_NAME]
    assert first[SCHEMA_NAME] == second[SCHEMA_NAME]


# --- 5. build() переиспользует render_zip_bytes (регресс B6) -----------------------------
def test_build_reuses_render_and_writes_single_build_row(tmp_path, repo, repo_path) -> None:
    """
    @contract build() = render_zip_bytes() + TTL-хранилище: те же documents/codes/warnings/unfilled/
              has_schema/os_text; имена записей ZIP, README.txt и schema.svg совпадают с render_zip_bytes();
              в каждом docx нет остатков '{{'; 1 строка builds (docs_count=9, sha256 файла),
              1 событие audit 'build_created', 1 файл <sha256(token)>.zip в builds_path.
    @belief [AUDIT] Сырые байты docx между двумя вызовами не сравниваются: python-docx пишет в упаковку
            текущее время, поэтому сверяются состав и текст записей, а не побайтовое равенство.
    """
    service = _service(tmp_path, repo)
    rendered = service.render_zip_bytes(ORG, _answers(), now=NOW)

    result = service.build(
        org=ORG, answers=_answers(), subject_kind="session", subject_id="ses_c1", now=NOW
    )

    assert result.documents == rendered.documents == 9
    assert result.codes == rendered.codes == WIN_EDU
    assert result.warnings == rendered.warnings
    assert result.unfilled == rendered.unfilled
    assert result.has_schema == rendered.has_schema is True
    assert result.os_text == rendered.os_text == "Windows 10"
    assert result.archive == ARCHIVE_NAME
    assert result.zip_content.startswith(b"PK")
    assert result.zip_sha256 == hashlib.sha256(result.zip_content).hexdigest()

    stored = service.builds_dir / f"{result.token_hash}.zip"
    assert stored.is_file()
    assert stored.read_bytes() == result.zip_content
    built = _entries(result.zip_content)
    direct = _entries(rendered.zip_bytes)
    assert sorted(built) == sorted(direct), "build() должен упаковать тот же состав, что render_zip_bytes()"
    assert built[README_NAME] == direct[README_NAME]
    assert built[SCHEMA_NAME] == direct[SCHEMA_NAME]
    for name, content in built.items():
        if name.endswith(".docx"):
            assert "{{" not in _docx_xml(name, content), f"остаток плейсхолдера в {name}"
    assert _builds_dir_state(service) == [f"{result.token_hash}.zip"]

    builds = _db_rows(repo_path, "SELECT * FROM builds")
    assert len(builds) == 1
    row = builds[0]
    assert row["token_hash"] == result.token_hash
    assert row["subject_kind"] == "session" and row["subject_id"] == "ses_c1"
    assert row["docs_count"] == 9 and row["used_at"] is None
    assert row["sha256"] == result.zip_sha256
    assert result.token not in str(row), "сырой токен не хранится в БД"
    audit = _db_rows(repo_path, "SELECT event, subject FROM audit_log")
    assert [(item["event"], item["subject"]) for item in audit] == [("build_created", result.token_hash)]
