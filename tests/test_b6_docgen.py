# MODULE: tests.test_b6_docgen
# PURPOSE: B6 (docgen): реестр шаблонов, рендер DOCX (плейсхолдеры/маркеры/ошибки), сборка ZIP, честность,
#          производительность, приватность логов.
# CONTRACT: реестр fail-loud; missing-коды -> warnings, не в ZIP; известные плейсхолдеры без значения -> «—»
#           и unfilled; обязательные/неизвестные -> BuildFailed без частичного ZIP; 8 docx за ≤ 2.5 с.
# DEPENDENCIES: app.core.docgen.{registry,render,zip_builder}, app.core.tariffs, python-docx
# GRACE-MARKUP: v21.0
"""Реестр, рендер и сборка комплекта B6. Все файлы-фикстуры — в tmp_path."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import time
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import sqlite3

import docx
import pytest

from app.config import PROJECT_ROOT, SCENARIO_FILE, Settings
from app.core.docgen.registry import (
    DocsetError,
    RegistryError,
    STATUS_MISSING,
    STATUS_READY,
    TemplateRegistry,
    load_docset_config,
    load_docset_map,
)
from app.core.docgen.render import (
    EM_DASH,
    BuildFailed,
    load_labels,
    os_label,
    render_docx,
    resolve_values,
)
from app.core.docgen.zip_builder import DISCLAIMER, README_NAME, DocGenService
from app.core.tariffs import TariffBook, TariffError

TEMPLATES_DIR = PROJECT_ROOT / "templates_clean"
REGISTRY_PATH = TEMPLATES_DIR / "REGISTRY.yaml"
READY_FILES = (
    "D01_prikaz_etk_152fz.docx", "D02_prikaz_etk_yearly.docx", "D03_protokol_etk_arm.docx",
    "D04_ord_komplekt.docx", "D05_kp_etk.docx", "D06_dogovor_uslug.docx",
    "D07_pamyatka_npa.docx", "D08_protokol_period_kontrolya.docx", "D09_prikaz_frdo.docx",
    "D11_protokol_etk_arm_linux.docx",
)
# Windows-набор edu (win10): D03 (Windows-протокол), без D11.
WINDOWS_READY_FILES = READY_FILES[:9]
READY_CODES = ("D01", "D02", "D03", "D04", "D05", "D06", "D07", "D08", "D09")
# Полный реестр ready: D01–D09 + D11 (Linux-протокол); D10 — service.
REGISTRY_READY_CODES = READY_CODES + ("D11",)
DOCSET_MAP_PATH = PROJECT_ROOT / "app" / "scenarios" / "docset_map.json"
ORG = {
    "name_full": "ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ «РОМАШКА»",
    "name_short": "ООО «РОМАШКА»",
    "inn": "7736050003",
    "ogrn": "1027700132195",
    "kpp": "773601001",
    "address": "119034, г. Москва, ул. Пречистенка, д. 10",
    "status": "Действует",
    "region": "г. Москва",
}
ANSWERS = {
    "org_type": "university", "arm_count": "6_20", "arm_purpose": "education", "os": "win10",
    "szi": "vipnet", "fstek_license": "fstek", "fstek_number": "12345", "uz_level": "uz3",
    "frdo": "no", "email_kp": "__ephemeral__",
}
# Следы прежних «грязных» шаблонов и вымышленные реквизиты, которых не должно быть в готовых docx.
FORBIDDEN_MARKERS = (
    "{{", "}}", "77-АТ", "АТ-2026", "50500-", "4412-2024", "формы 209", "209/265",
    "ФСТЭК № 117", "ФСТЭК 117", "НАВИГАТО",
)
LABELS = load_labels(SCENARIO_FILE)


def _make_docx(
    path: Path,
    body_lines: list[str],
    *,
    split_runs: list[str] | None = None,
    header: str | None = None,
    footer: str | None = None,
    table_rows: list[list[str]] | None = None,
    core_title: str | None = None,
    app_company: str | None = None,
) -> Path:
    """@contract Создаёт фикстуру-DOCX в tmp со всеми способами размещения плейсхолдеров."""
    document = docx.Document()
    for line in body_lines:
        document.add_paragraph(line)
    if split_runs:
        paragraph = document.add_paragraph()
        for piece in split_runs:
            paragraph.add_run(piece)
    if table_rows:
        table = document.add_table(rows=0, cols=len(table_rows[0]))
        for row in table_rows:
            cells = table.add_row().cells
            for index, value in enumerate(row):
                cells[index].text = value
    if header:
        document.sections[0].header.paragraphs[0].text = header
    if footer:
        document.sections[0].footer.paragraphs[0].text = footer
    if core_title:
        document.core_properties.title = core_title
    buffer = io.BytesIO()
    document.save(buffer)
    data = buffer.getvalue()
    if app_company:
        data = _patch_app_company(data, app_company)
    path.write_bytes(data)
    return path


def _patch_app_company(docx_bytes: bytes, company_text: str) -> bytes:
    """@contract Подменяет <Company> в docProps/app.xml (python-docx не даёт к нему API)."""
    source = zipfile.ZipFile(io.BytesIO(docx_bytes))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            content = source.read(item.filename)
            if item.filename == "docProps/app.xml":
                text = content.decode("utf-8")
                text = re.sub(r"<Company>.*?</Company>|<Company/>", f"<Company>{company_text}</Company>", text)
                if company_text not in text:
                    text = text.replace("</Properties>", f"<Company>{company_text}</Company></Properties>")
                content = text.encode("utf-8")
            target.writestr(item, content)
    return out.getvalue()


def _docx_text(content: bytes) -> str:
    """@contract Весь видимый текст DOCX (тело, таблицы, колонтитулы)."""
    document = docx.Document(io.BytesIO(content))
    chunks = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                chunks.append(cell.text)
    for section in document.sections:
        chunks.extend(p.text for p in section.header.paragraphs)
        chunks.extend(p.text for p in section.footer.paragraphs)
    return "\n".join(chunks)


def _xml_parts(content: bytes) -> dict[str, str]:
    """@contract XML-части DOCX (для проверки колонтитулов/свойств/остатков)."""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {
            name: archive.read(name).decode("utf-8", "ignore")
            for name in archive.namelist()
            if name.endswith(".xml")
        }


def _rows(db_path: Path, sql: str, params: tuple = ()) -> list[dict]:
    """@contract Чтение временной БД docgen (отдельным соединением, только SELECT)."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _settings(tmp_path: Path, **overrides) -> Settings:
    """@contract Настройки docgen в tmp: сборки в tmp_path, шаблоны — реальные (только чтение)."""
    base: dict = {
        "app_env": "dev",
        "hash_salt": "unit-salt-0123456789abcdef0123456789",
        "db_path": tmp_path / "var" / "docgen.db",
        "templates_dir": TEMPLATES_DIR,
        "templates_registry": REGISTRY_PATH,
        "docset_map_path": PROJECT_ROOT / "app" / "scenarios" / "docset_map.json",
        "tariffs_path": PROJECT_ROOT / "legal" / "tariffs.yaml",
        "scenario_path": SCENARIO_FILE,
        "public_base_url": "https://mvp.garant-plus.pro",
        "build_ttl_s": 900,
    }
    base.update(overrides)
    return Settings(**base)


def _service(tmp_path: Path, repo, **overrides) -> DocGenService:
    """@contract DocGenService на временной БД и с реальными шаблонами templates_clean."""
    return DocGenService(_settings(tmp_path, **overrides), repo)


# --- 1. Реестр шаблонов -------------------------------------------------------
def test_registry_loads_ready_and_missing() -> None:
    """
    @contract REGISTRY.yaml: 10 ready (D01–D09 + D11 Linux-протокол) с существующими файлами;
              D10 — status service (сервисные юртексты в legal/, не клиентский документ и не в ZIP).
    @belief [INVARIANT] missing_codes() возвращает всё, что не ready (D10 service).
    """
    registry = TemplateRegistry.load(REGISTRY_PATH, templates_dir=TEMPLATES_DIR)

    assert registry.ready_codes() == REGISTRY_READY_CODES
    assert registry.get("D11") is not None and registry.get("D11").file == "D11_protokol_etk_arm_linux.docx"
    assert registry.missing_codes() == ("D10",)
    for code in registry.ready_codes():
        entry = registry.get(code)
        assert entry is not None and entry.status == STATUS_READY and entry.version >= 1
        assert (TEMPLATES_DIR / entry.file).is_file(), f"нет файла шаблона {entry.file}"
        assert entry.placeholders, f"у {code} не объявлены плейсхолдеры"
    d10 = registry.get("D10")
    assert d10 is not None
    assert d10.status == "service" and d10.file == "" and d10.is_ready is False
    # D11 — Linux-вариант протокола ЕТК с {{OS_LIST}} и {{ARM_LIST}}.
    d11 = registry.get("D11")
    assert "{{OS_LIST}}" in d11.placeholders and "{{ARM_LIST}}" in d11.placeholders


def test_registry_select_moves_missing_to_warnings() -> None:
    """
    @contract select(): ready -> документы; D10 (service) и неизвестные коды -> warnings (не в ZIP).
              Коды берутся по OS: win10 -> D03, linux -> D11 (без подмешивания обоих в один комплект).
    """
    registry = TemplateRegistry.load(REGISTRY_PATH, templates_dir=TEMPLATES_DIR)
    config = load_docset_config(DOCSET_MAP_PATH)

    entries, warnings = registry.select(config.codes_for("university", "win10"))
    assert [entry.code for entry in entries] == list(READY_CODES)
    assert warnings == (), "в windows-комплекте edu все 9 кодов готовы"
    assert "D11" not in [entry.code for entry in entries], "D11 не подмешивается в Windows-набор"

    linux_entries, linux_warnings = registry.select(config.codes_for("university", "linux"))
    assert [entry.code for entry in linux_entries] == ["D01", "D02", "D11", "D04", "D05", "D06", "D07", "D08", "D09"]
    assert linux_warnings == ()
    assert "D03" not in [entry.code for entry in linux_entries]
    entries2, warnings2 = registry.select(["D01", "D99"])
    assert [entry.code for entry in entries2] == ["D01"]
    assert warnings2 == ("D99",)
    entries3, warnings3 = registry.select(["D01", "D10"])
    assert [entry.code for entry in entries3] == ["D01"]
    assert warnings3 == ("D10",), "сервисный D10 не попадает в документы, а уходит в warnings"


def test_registry_missing_file_is_fail_loud(tmp_path) -> None:
    """@contract Отсутствующий REGISTRY.yaml -> RegistryError (сервис не стартует молча)."""
    with pytest.raises(RegistryError):
        TemplateRegistry.load(tmp_path / "absent_registry.yaml")


@pytest.mark.parametrize(
    "yaml_text",
    [
        "templates: [unclosed",
        "templates: []",
        "foo: bar",
        "- just a list",
    ],
)
def test_registry_broken_yaml_is_fail_loud(tmp_path, yaml_text: str) -> None:
    """@contract Битый/пустой YAML и отсутствие списка templates -> RegistryError."""
    path = tmp_path / "REGISTRY.yaml"
    path.write_text(yaml_text, encoding="utf-8")
    with pytest.raises(RegistryError):
        TemplateRegistry.load(path)


def test_registry_duplicate_codes_is_fail_loud(tmp_path) -> None:
    """@contract Дубль кода шаблона -> RegistryError (нельзя молча выбрать один из двух)."""
    path = tmp_path / "REGISTRY.yaml"
    path.write_text(
        "templates:\n"
        "- {code: D01, title: A, file: a.docx, status: ready}\n"
        "- {code: D01, title: B, file: b.docx, status: ready}\n",
        encoding="utf-8",
    )
    with pytest.raises(RegistryError, match="duplicate"):
        TemplateRegistry.load(path)


@pytest.mark.parametrize(
    "entry_yaml",
    [
        "{code: D01, title: A, file: a.docx, status: done}",       # неизвестный статус
        "{title: A, file: a.docx, status: ready}",                  # нет code
        "{code: D01, file: a.docx, status: ready}",                 # нет title
        "{code: D01, title: A, file: a.docx, status: ready, version: abc}",
        "{code: D01, title: A, file: a.docx, status: ready, placeholders: oops}",
        "- not-an-object",
    ],
)
def test_registry_invalid_entry_is_fail_loud(tmp_path, entry_yaml: str) -> None:
    """@contract Запись реестра без обязательных полей/с неизвестным статусом -> RegistryError."""
    path = tmp_path / "REGISTRY.yaml"
    path.write_text("templates:\n- " + entry_yaml + "\n", encoding="utf-8")
    with pytest.raises(RegistryError):
        TemplateRegistry.load(path)


def test_docset_map_loads_and_is_fail_loud(tmp_path) -> None:
    """@contract docset_map.json: 5 типов; edu = D01–D09, commercial = D01–D08; D10 не клиентский."""
    mapping = load_docset_map(PROJECT_ROOT / "app" / "scenarios" / "docset_map.json")
    assert set(mapping) == {"school", "college", "university", "dpo", "commercial"}
    edu = tuple(f"D0{index}" for index in range(1, 10))  # D01..D09 (D09 — приказ ФРДО)
    for edu_type in ("school", "college", "university", "dpo"):
        assert mapping[edu_type] == edu, edu_type
    assert mapping["commercial"] == tuple(f"D0{index}" for index in range(1, 9))  # D01..D08
    assert all("D10" not in codes for codes in mapping.values()), "D10 — сервисный текст (legal/), не документ"

    with pytest.raises(RegistryError):
        load_docset_map(tmp_path / "absent.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(RegistryError):
        load_docset_map(broken)
    empty = tmp_path / "empty.json"
    empty.write_text('{"map": {}}', encoding="utf-8")
    with pytest.raises(RegistryError):
        load_docset_map(empty)


def test_docset_error_is_defined_for_unknown_type() -> None:
    """@contract DocsetError — отдельный тип ошибки карты комплектов (наследник RuntimeError)."""
    assert issubclass(DocsetError, RuntimeError)
    assert issubclass(RegistryError, RuntimeError)
    registry = TemplateRegistry.load(REGISTRY_PATH, templates_dir=TEMPLATES_DIR)
    entries, warnings = registry.select(())
    assert entries == () and warnings == ()


# --- 2. Рендер DOCX -----------------------------------------------------------
def test_render_substitutes_all_known_placeholders(tmp_path) -> None:
    """@contract Все известные плейсхолдеры подставляются из org+answers+тарифов; остатков '{{' нет."""
    template = _make_docx(
        tmp_path / "t.docx",
        [
            "Орг: {{ORG}} / {{ORG_SHORT}}",
            "ИНН {{INN}}, ОГРН {{OGRN}}, КПП {{KPP}}",
            "Адрес: {{ADDR}}",
            "Дата {{DATE}}, документ № {{DOC_NO}}",
            "АРМ: {{ARM_LIST}}",
            "Лицензия: {{LICENSE_NO}}, почта: {{EMAIL}}",
            "Цена: {{PRICE}}",
        ],
    )
    values = resolve_values(
        ORG, ANSWERS, price="30000", today=date(2026, 1, 15), doc_no="7", labels=LABELS
    )

    outcome = render_docx(template, values)
    text = _docx_text(outcome.content)

    assert ORG["name_full"] in text
    assert ORG["name_short"] in text
    assert "ИНН 7736050003" in text
    assert "ОГРН 1027700132195" in text and "КПП 773601001" in text
    assert ORG["address"] in text
    assert "Дата 15.01.2026" in text and "№ 7" in text
    assert "АРМ: 6–20; назначение: учебный процесс; ОС: Windows 10" in text
    assert "Лицензия: 12345" in text
    assert "Цена: 30000" in text
    assert "{{" not in text
    assert outcome.unknown == () and outcome.missing_required == ()


def test_render_skip_markers_ephemeral_and_null_price_become_dash(tmp_path) -> None:
    """
    @contract Маркеры '-'/__ephemeral__ и null-цена -> прочерк «—» и попадают в unfilled;
              выдуманных значений не появляется.
    @belief [INVARIANT: price_source] package_once.price = null -> PRICE не подставляется.
    """
    Template = _make_docx(
        tmp_path / "m.docx",
        ["Лицензия: {{LICENSE_NO}}", "Почта: {{EMAIL}}", "Цена: {{PRICE}}", "ФИО: {{FIO}}"],
    )
    answers = dict(ANSWERS, fstek_number="-", email_kp="__ephemeral__")
    values = resolve_values(ORG, answers, price=None, today=date(2026, 1, 15), labels=LABELS)

    assert "LICENSE_NO" not in values and "EMAIL" not in values and "PRICE" not in values
    outcome = render_docx(Template, values)
    text = _docx_text(outcome.content)

    assert f"Лицензия: {EM_DASH}" in text
    assert f"Почта: {EM_DASH}" in text
    assert f"Цена: {EM_DASH}" in text
    assert f"ФИО: {EM_DASH}" in text
    assert set(outcome.unfilled) == {"{{LICENSE_NO}}", "{{EMAIL}}", "{{PRICE}}", "{{FIO}}"}
    assert outcome.unknown == () and outcome.missing_required == ()
    assert "__ephemeral__" not in text and "null" not in text.lower() and "None" not in text


def test_null_price_in_tariffs_is_none() -> None:
    """@contract tariffs.yaml: package_once.price = null -> price_for вернёт None (цифра не выдумывается)."""
    book = TariffBook.load(PROJECT_ROOT / "legal" / "tariffs.yaml")
    assert book.sku("package_once") is not None
    assert book.price_for("package_once") is None
    assert book.price_for("free") is None, "0 ₽ не подставляется как цена в КП"
    assert book.price_for("no_such_sku") is None
    assert book.billing_enabled is False
    with pytest.raises(TariffError):
        TariffBook.load(PROJECT_ROOT / "legal" / "absent_tariffs.yaml")


def test_missing_required_org_is_reported(tmp_path) -> None:
    """@contract Нет названия организации -> {{ORG}}/{{ORG_SHORT}} в missing_required (текст не тронут)."""
    template = _make_docx(tmp_path / "r.docx", ["Организация: {{ORG}} ({{ORG_SHORT}})"])
    values = resolve_values({}, ANSWERS, today=date(2026, 1, 15), labels=LABELS)

    outcome = render_docx(template, values)

    assert set(outcome.missing_required) == {"{{ORG}}", "{{ORG_SHORT}}"}
    assert set(outcome.unknown) <= {"{{ORG}}", "{{ORG_SHORT}}"}, "скан остатков видит те же токены"
    assert "{{ORG}}" in _docx_text(outcome.content)


def test_unknown_placeholder_is_reported(tmp_path) -> None:
    """@contract Неизвестный {{FOO}} -> unknown и остаётся в тексте (сборка упадёт громко)."""
    template = _make_docx(tmp_path / "u.docx", ["Значение: {{FOO}}"])
    values = resolve_values(ORG, ANSWERS, today=date(2026, 1, 15), labels=LABELS)

    outcome = render_docx(template, values)

    assert outcome.unknown == ("{{FOO}}",)
    assert outcome.missing_required == ()
    assert "{{FOO}}" in _docx_text(outcome.content)


def test_placeholder_split_across_runs_is_substituted(tmp_path) -> None:
    """
    @contract Плейсхолдер, разорванный между w:t (Word режет runs), склеивается по абзацу и подставляется.
    @belief [INVARIANT] разрыв {{DOC_NO}} на '{{DO' + 'C_NO}}' не оставляет мусора в документе.
    """
    template = _make_docx(
        tmp_path / "split.docx",
        [],
        split_runs=["Договор № ", "{{DO", "C_NO}}", " от ", "{{DA", "TE}}"],
    )
    values = resolve_values(ORG, ANSWERS, today=date(2026, 1, 15), doc_no="42", labels=LABELS)

    outcome = render_docx(template, values)
    text = _docx_text(outcome.content)

    assert "Договор № 42 от 15.01.2026" in text
    assert "{{" not in text and "}}" not in text
    assert outcome.unknown == () and outcome.missing_required == ()


def test_placeholders_in_header_footer_and_table(tmp_path) -> None:
    """@contract Плейсхолдеры в колонтитулах и таблицах подставляются наравне с телом."""
    template = _make_docx(
        tmp_path / "hdr.docx",
        ["Тело: {{ORG}}"],
        header="Организация: {{ORG_SHORT}}",
        footer="Документ № {{DOC_NO}} от {{DATE}}",
        table_rows=[["ИНН", "{{INN}}"], ["КПП", "{{KPP}}"], ["Почта", "{{EMAIL}}"]],
    )
    values = resolve_values(ORG, dict(ANSWERS, email_kp="-"), today=date(2026, 1, 15), doc_no="9", labels=LABELS)

    outcome = render_docx(template, values)

    assert outcome.unknown == () and outcome.missing_required == ()
    parts = _xml_parts(outcome.content)
    header_xml = "".join(v for k, v in parts.items() if "header" in k)
    footer_xml = "".join(v for k, v in parts.items() if "footer" in k)
    document_xml = parts["word/document.xml"]
    assert ORG["name_short"] in header_xml and "{{" not in header_xml
    assert "№ 9 от 15.01.2026" in footer_xml and "{{" not in footer_xml
    assert "7736050003" in document_xml and "773601001" in document_xml
    assert "{{" not in "".join(parts.values())
    assert f"<w:t>Почта</w:t>" in document_xml or "Почта" in document_xml


def test_docprops_company_and_core_title_are_substituted(tmp_path) -> None:
    """
    @contract <Company> в docProps/app.xml и core_properties.title подставляются; '{{' нет ни в одной XML-части.
    @belief [INVARIANT] grep по всему пакету DOCX не находит остатков плейсхолдеров.
    """
    template = _make_docx(
        tmp_path / "props.docx",
        ["Текст"],
        core_title="{{ORG_SHORT}} — приказ № {{DOC_NO}}",
        app_company="{{ORG_SHORT}}",
    )
    values = resolve_values(ORG, ANSWERS, today=date(2026, 1, 15), doc_no="5", labels=LABELS)

    outcome = render_docx(template, values)
    parts = _xml_parts(outcome.content)

    assert ORG["name_short"] in parts["docProps/app.xml"]
    assert ORG["name_short"] in parts["docProps/core.xml"]
    assert "№ 5" in parts["docProps/core.xml"]
    assert "{{" not in "".join(parts.values())
    assert outcome.unknown == () and outcome.missing_required == ()


def test_render_does_not_modify_template_on_disk(tmp_path) -> None:
    """@contract Рендер работает в памяти: sha256 файла шаблона до и после одинаков."""
    template = _make_docx(tmp_path / "ro.docx", ["Орг: {{ORG}}"])
    before = hashlib.sha256(template.read_bytes()).hexdigest()
    values = resolve_values(ORG, ANSWERS, today=date(2026, 1, 15), labels=LABELS)
    render_docx(template, values)
    assert hashlib.sha256(template.read_bytes()).hexdigest() == before


def test_missing_template_file_raises_file_not_found(tmp_path) -> None:
    """@contract Отсутствующий файл шаблона -> FileNotFoundError (сервис превращает в BuildFailed)."""
    with pytest.raises(FileNotFoundError):
        render_docx(tmp_path / "absent.docx", {})


# --- 3. Сборка: ZIP, README, идемпотентность токена ---------------------------
def test_build_full_set_zip_and_readme(tmp_path, repo, repo_path) -> None:
    """
    @contract Сборка university (os=win10): 9 docx (D01–D09, D03 Windows-протокол, без D11) +
              README.txt (ОС: Windows 10, пометка «(Windows-протокол)», дисклеймер, unfilled) без warnings;
              0 остатков '{{'; имя файла = sha256(token).zip; сырого токена в БД нет.
    @belief [INVARIANT: no_partial_zip] сервисные (D10) и отсутствующие шаблоны идут в warnings, а не в ZIP.
    """
    service = _service(tmp_path, repo)
    assert str(service.builds_dir).startswith(str(tmp_path)), "сборки должны быть в tmp, а не в живом var/"

    result = service.build(org=ORG, answers=ANSWERS, subject_kind="client", subject_id="cli_test")

    assert result.documents == 9
    assert result.codes == READY_CODES
    assert result.warnings == (), "в edu-комплекте все 9 клиентских шаблонов готовы, warnings пусты"
    assert result.url.endswith(f"/d/{result.token}")
    assert result.token_hash == hashlib.sha256(result.token.encode("utf-8")).hexdigest()

    on_disk = service.builds_dir / f"{result.token_hash}.zip"
    assert on_disk.is_file(), "ZIP должен лежать под именем sha256(token).zip"

    with zipfile.ZipFile(on_disk) as archive:
        names = archive.namelist()
        docx_names = [name for name in names if name.endswith(".docx")]
        assert len(docx_names) == 9
        assert set(WINDOWS_READY_FILES) <= set(docx_names)
        assert README_NAME in names
        assert not any("D10" in name for name in docx_names), "сервисный D10 не попадает в ZIP"
        assert not any("D11" in name for name in docx_names), "D11 (Linux-протокол) не входит в Windows-набор"

        readme = archive.read(README_NAME).decode("utf-8")
        assert DISCLAIMER in readme
        assert "Не вошли в комплект" not in readme, "warnings пусты — секции пропущенных шаблонов нет"
        assert "D09_prikaz_frdo.docx" in readme
        assert "ОС: Windows 10" in readme
        assert "(Windows-протокол)" in readme
        assert "(Linux-протокол)" not in readme
        assert "Поля без данных" in readme
        assert "{{FIO}}" in readme or "FIO" in readme

        for name in docx_names:
            inner = zipfile.ZipFile(io.BytesIO(archive.read(name)))
            for part in inner.namelist():
                if part.endswith(".xml"):
                    xml_text = inner.read(part).decode("utf-8", "ignore")
                    assert "{{" not in xml_text, f"остаток плейсхолдера в {name}:{part}"

    rows = _rows(repo_path, "SELECT token_hash, subject_kind, subject_id, docs_count, archive, sha256, size_bytes,"
                                " expires_at, used_at, warnings_json FROM builds")
    assert len(rows) == 1
    row = rows[0]
    assert row["token_hash"] == result.token_hash
    assert row["subject_kind"] == "client" and row["subject_id"] == "cli_test"
    assert row["docs_count"] == 9 and row["size_bytes"] == on_disk.stat().st_size
    assert row["sha256"] == result.zip_sha256 == hashlib.sha256(on_disk.read_bytes()).hexdigest()
    assert row["used_at"] is None
    assert json.loads(row["warnings_json"]) == []
    assert result.token not in json.dumps(dict(row)), "сырой токен не должен храниться в БД"


def test_build_unknown_org_type_raises_build_failed(tmp_path, repo, repo_path) -> None:
    """@contract Неизвестный org_type -> BuildFailed([docset:...]), без строки builds и без файлов."""
    service = _service(tmp_path, repo)
    with pytest.raises(BuildFailed) as captured:
        service.build(org=ORG, answers=dict(ANSWERS, org_type="kindergarten"))
    assert "docset:kindergarten" in captured.value.missing
    assert _rows(repo_path, "SELECT COUNT(*) AS n FROM builds")[0]["n"] == 0
    assert not service.builds_dir.exists() or list(service.builds_dir.iterdir()) == []


def test_build_without_org_name_raises_and_leaves_no_artifacts(tmp_path, repo, repo_path) -> None:
    """@contract Нет ORG -> BuildFailed без частичного ZIP: 0 строк builds, 0 файлов на диске."""
    service = _service(tmp_path, repo)
    with pytest.raises(BuildFailed) as captured:
        service.build(org={"inn": "7736050003"}, answers=ANSWERS)
    assert "{{ORG}}" in captured.value.missing
    assert _rows(repo_path, "SELECT COUNT(*) AS n FROM builds")[0]["n"] == 0
    assert not service.builds_dir.exists() or list(service.builds_dir.iterdir()) == []


def test_build_missing_template_file_gives_build_failed(tmp_path, repo, repo_path) -> None:
    """@contract Шаблон объявлен ready, но файла нет -> BuildFailed([код]) и никакого частичного ZIP."""
    registry_copy = tmp_path / "templates"
    registry_copy.mkdir()
    (registry_copy / "REGISTRY.yaml").write_text(
        "templates:\n"
        "- {code: D01, title: Ok, file: ok.docx, status: ready}\n"
        "- {code: D03, title: Gone, file: gone.docx, status: ready}\n",
        encoding="utf-8",
    )
    _make_docx(registry_copy / "ok.docx", ["Орг: {{ORG}}"])
    (tmp_path / "docset_map.json").write_text(
        '{"map": {"university": ["D01", "D03"]}}', encoding="utf-8"
    )
    service = DocGenService(
        _settings(
            tmp_path,
            templates_dir=registry_copy,
            templates_registry=registry_copy / "REGISTRY.yaml",
            docset_map_path=tmp_path / "docset_map.json",
        ),
        repo,
    )

    with pytest.raises(BuildFailed) as captured:
        service.build(org=ORG, answers=ANSWERS)

    assert captured.value.missing == ("D03",)
    assert _rows(repo_path, "SELECT COUNT(*) AS n FROM builds")[0]["n"] == 0
    assert not service.builds_dir.exists() or list(service.builds_dir.iterdir()) == []


# --- 5. Честность документов --------------------------------------------------
def test_built_documents_have_no_leftovers_or_fake_requisites(tmp_path, repo) -> None:
    """
    @contract Ни один docx комплекта не содержит '{{' и вымышленных реквизитов (77-АТ, 50500-, 4412-2024,
              форм 209/265, ФСТЭК 117, НАВИГАТО), реквизиты организации — из org.
    @belief [INVARIANT: de_fabrication] в документы попадают только значения из org/answers/тарифов.
    """
    service = _service(tmp_path, repo)
    result = service.build(org=ORG, answers=ANSWERS)
    with zipfile.ZipFile(service.builds_dir / f"{result.token_hash}.zip") as archive:
        for name in archive.namelist():
            if not name.endswith(".docx"):
                continue
            inner = zipfile.ZipFile(io.BytesIO(archive.read(name)))
            full_text = ""
            for part in inner.namelist():
                if part.endswith(".xml"):
                    full_text += inner.read(part).decode("utf-8", "ignore")
            for marker in FORBIDDEN_MARKERS:
                assert marker not in full_text, f"{name}: найден запрещённый маркер {marker!r}"

        d06 = zipfile.ZipFile(io.BytesIO(archive.read("D06_dogovor_uslug.docx")))
        xml_text = d06.read("word/document.xml").decode("utf-8", "ignore")
        assert "7736050003" in xml_text, "ИНН из org должен попасть в договор"
        assert "1027700132195" in xml_text, "ОГРН из org должен попасть в договор"
        assert ORG["name_short"] in xml_text or ORG["name_full"] in xml_text


def test_scenario_docset_labels_still_present_in_scenario() -> None:
    """@contract Метки комплекта остаются в сценарии 152_ord.json (документы кодов — в docset_map.json)."""
    data = json.loads(SCENARIO_FILE.read_text(encoding="utf-8"))
    docset = data["questions"]["docset"]
    assert docset["university"]["docs"] == "21 документ"
    assert data["texts"]["build_done"].startswith("Готово:")


# --- 7. Производительность ----------------------------------------------------
def test_build_full_set_fits_webhook_budget(tmp_path, repo) -> None:
    """
    @contract Сборка 9 docx (D01–D09) укладывается в бюджет webhook 2.5 с (замер с запасом).
    @belief [AUDIT] ориентир 0.3 с; порог 2.5 с даёт запас на медленной машине и не флакает.
    """
    service = _service(tmp_path, repo)
    service.build(org=ORG, answers=ANSWERS)  # прогрев импорта python-docx

    started = time.perf_counter()
    result = service.build(org=ORG, answers=ANSWERS)
    elapsed = time.perf_counter() - started

    assert result.documents == 9
    assert elapsed < 2.5, f"сборка 9 docx заняла {elapsed:.2f} с (бюджет webhook 2.5 с)"


# --- 6. Приватность логов -----------------------------------------------------
def test_build_logs_have_no_token_inn_or_content(tmp_path, repo) -> None:
    """@contract В логах сборки нет открытого токена, ИНН и значений из документов (только хеш-префикс)."""
    records: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:  # noqa: D102 — тестовый сборщик
            records.append(record.getMessage())

    handler = _Collect()
    logger = logging.getLogger("garant")
    logger.addHandler(handler)
    previous = logger.level
    logger.setLevel(logging.DEBUG)
    try:
        service = _service(tmp_path, repo)
        result = service.build(org=ORG, answers=ANSWERS)
        service.download(result.token)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)

    text = "\n".join(records)
    assert records, "перехват логов пуст"
    assert result.token not in text and result.token[:16] not in text
    assert "7736050003" not in text, "ИНН в логах"
    assert ORG["name_full"] not in text
    assert result.token_hash[:8] in text, "в логах должен быть префикс sha256(token)"
