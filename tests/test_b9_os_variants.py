# MODULE: tests.test_b9_os_variants
# PURPOSE: B9 (OS-варианты): docset_map v3 (os_rules/os_sets/os_default), codes_for(org_type, os),
#          подписи ОС (os_label/OS_LIST/ARM_LIST), сборка комплекта по ОС (Windows/Linux/Astra/mixed).
# CONTRACT: win* -> D03+D04 (D11 не в ZIP), linux/astra -> D11+D04 (D03 не в ZIP), mixed -> D03+D11+D04,
#           пустой/неизвестный os -> windows; битая OS-конфигурация -> RegistryError; нет os ->
#           OS_LIST в unfilled и «—» в документе (не BuildFailed).
# DEPENDENCIES: app.core.docgen.{registry,render,zip_builder}, tests.conftest.repo
# GRACE-MARKUP: v21.0
"""OS-варианты комплекта документов: выбор протокола ЕТК по ответу os. Сеть не используется."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import docx
import pytest

from app.config import PROJECT_ROOT, SCENARIO_FILE, Settings
from app.core.docgen.registry import (
    RegistryError,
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
from app.core.docgen.zip_builder import README_NAME, DocGenService

TEMPLATES_DIR = PROJECT_ROOT / "templates_clean"
REGISTRY_PATH = TEMPLATES_DIR / "REGISTRY.yaml"
DOCSET_MAP_PATH = PROJECT_ROOT / "app" / "scenarios" / "docset_map.json"
LABELS = load_labels(SCENARIO_FILE)

WIN_EDU = ("D01", "D02", "D03", "D04", "D05", "D06", "D07", "D08", "D09")
LINUX_EDU = ("D01", "D02", "D11", "D04", "D05", "D06", "D07", "D08", "D09")
MIXED_EDU = ("D01", "D02", "D03", "D11", "D04", "D05", "D06", "D07", "D08", "D09")
WIN_COMM = ("D01", "D02", "D03", "D04", "D05", "D06", "D07", "D08")
LINUX_COMM = ("D01", "D02", "D11", "D04", "D05", "D06", "D07", "D08")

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


# --- помощники ----------------------------------------------------------------
def _settings(tmp_path: Path, **overrides) -> Settings:
    """@contract Настройки docgen в tmp: сборки в tmp_path, шаблоны — реальные (только чтение)."""
    base: dict = {
        "app_env": "dev",
        "hash_salt": "unit-salt-0123456789abcdef0123456789",
        "db_path": tmp_path / "var" / "docgen.db",
        "templates_dir": TEMPLATES_DIR,
        "templates_registry": REGISTRY_PATH,
        "docset_map_path": DOCSET_MAP_PATH,
        "tariffs_path": PROJECT_ROOT / "legal" / "tariffs.yaml",
        "scenario_path": SCENARIO_FILE,
        "public_base_url": "https://mvp.garant-plus.pro",
        "build_ttl_s": 900,
    }
    base.update(overrides)
    return Settings(**base)


def _service(tmp_path: Path, repo, **overrides) -> DocGenService:
    """@contract DocGenService на временной БД и реальных шаблонах templates_clean."""
    return DocGenService(_settings(tmp_path, **overrides), repo)


def _build(service: DocGenService, *, org_type: str = "university", os_value: str | None = "win10",
           org: dict | None = None, answers: dict | None = None):
    """@contract Сборка комплекта с заданным типом организации и ответом os (None -> без os)."""
    payload = dict(ANSWERS, org_type=org_type)
    if answers:
        payload.update(answers)
    if os_value is None:
        payload.pop("os", None)
    else:
        payload["os"] = os_value
    return service.build(org=org or ORG, answers=payload)


def _docx_text(content: bytes) -> str:
    """@contract Видимый текст DOCX (тело, таблицы, колонтитулы)."""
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


def _zip_parts(service: DocGenService, result) -> dict[str, bytes]:
    """@contract Все записи ZIP сборки (имя -> байты)."""
    path = service.builds_dir / f"{result.token_hash}.zip"
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _assert_no_placeholders(parts: dict[str, bytes]) -> None:
    """@contract Ни в одном docx комплекта не осталось '{{' ни в одной XML-части."""
    for name, content in parts.items():
        if not name.endswith(".docx"):
            continue
        with zipfile.ZipFile(io.BytesIO(content)) as inner:
            for part in inner.namelist():
                if part.endswith(".xml"):
                    xml_text = inner.read(part).decode("utf-8", "ignore")
                    assert "{{" not in xml_text, f"остаток плейсхолдера в {name}:{part}"


def _codes(entry) -> tuple[str, ...]:
    """@contract Короткая обёртка codes_for над реальной OS-конфигурацией."""
    return load_docset_config(DOCSET_MAP_PATH).codes_for(entry[0], entry[1])


# --- 1. codes_for: выбор OS-набора ---------------------------------------------
@pytest.mark.parametrize(
    ("org_type", "os_value", "expected"),
    [
        ("university", "win7", WIN_EDU),
        ("university", "win10", WIN_EDU),
        ("university", "win11", WIN_EDU),
        ("university", "linux", LINUX_EDU),
        ("university", "astra", LINUX_EDU),
        ("university", "mixed", MIXED_EDU),
        ("school", "win10", WIN_EDU),
        ("school", "linux", LINUX_EDU),
        ("college", "astra", LINUX_EDU),
        ("dpo", "mixed", MIXED_EDU),
        ("commercial", "win10", WIN_COMM),
        ("commercial", "linux", LINUX_COMM),
        ("commercial", "astra", LINUX_COMM),
        ("commercial", "mixed", ("D01", "D02", "D03", "D11", "D04", "D05", "D06", "D07", "D08")),
        # Пустой/неизвестный os -> os_default (windows).
        ("university", "", WIN_EDU),
        ("university", "unknown-os", WIN_EDU),
        ("university", "-", WIN_EDU),
        ("university", "__ephemeral__", WIN_EDU),
        ("commercial", "", WIN_COMM),
    ],
)
def test_codes_for_selects_os_variant(org_type: str, os_value: str, expected: tuple[str, ...]) -> None:
    """@contract codes_for(org_type, os): win* -> D03+D04, linux/astra -> D11+D04, mixed -> оба; иначе windows."""
    assert _codes((org_type, os_value)) == expected


@pytest.mark.parametrize("org_type", ["kindergarten", "", "   ", "UNIVERSITY"])
def test_codes_for_unknown_org_type_is_empty(org_type: str) -> None:
    """@contract Неизвестный org_type -> пустой кортеж (сборка упадёт с docset:<type>, не молча)."""
    assert _codes((org_type, "win10")) == ()


def test_docset_map_is_v3_and_keeps_base_map_backward_compatible() -> None:
    """
    @contract docset_map.json: version 3, os_sets/os_rules/os_default заданы; load_docset_map
              возвращает базовый map (D03/D04) для обратной совместимости.
    """
    raw = json.loads(DOCSET_MAP_PATH.read_text(encoding="utf-8"))
    assert raw["version"] == 3
    assert raw["os_default"] == "windows"
    assert set(raw["os_sets"]) == {"windows", "linux", "mixed"}
    assert raw["os_sets"]["windows"] == ["D03", "D04"]
    assert raw["os_sets"]["linux"] == ["D11", "D04"]
    assert raw["os_sets"]["mixed"] == ["D03", "D11", "D04"]
    assert raw["os_rules"]["win10"] == "windows" and raw["os_rules"]["astra"] == "linux"

    mapping = load_docset_map(DOCSET_MAP_PATH)
    assert mapping["university"] == WIN_EDU
    assert mapping["commercial"] == WIN_COMM
    assert all("D10" not in codes and "D11" not in codes for codes in mapping.values())


def test_docset_config_without_os_sets_is_legacy_noop(tmp_path: Path) -> None:
    """@contract Конфиг без os_sets (legacy) -> codes_for возвращает map[org_type] без OS-замен."""
    legacy = tmp_path / "legacy_map.json"
    legacy.write_text(json.dumps({"map": {"university": ["D01", "D02", "D03", "D04", "D05"]}}), encoding="utf-8")
    config = load_docset_config(legacy)
    assert config.os_sets == {} and config.os_default == ""
    assert config.codes_for("university", "linux") == ("D01", "D02", "D03", "D04", "D05")


@pytest.mark.parametrize(
    "payload",
    [
        {"map": {"university": ["D01"]}, "os_sets": {}},
        {"map": {"university": ["D01"]}, "os_sets": "windows"},
        {"map": {"university": ["D01"]}, "os_sets": {"windows": []}},
        {"map": {"university": ["D01"]}, "os_sets": {"windows": ["  "]}},
        {"map": {"university": ["D01"]}, "os_sets": {"windows": ["D03", "D04"]}},  # нет os_rules
        {"map": {"university": ["D01"]}, "os_sets": {"windows": ["D03"]}, "os_rules": "windows"},
        {"map": {"university": ["D01"]}, "os_sets": {"windows": ["D03"]}, "os_rules": {"win10": "macos"},
         "os_default": "windows"},
        {"map": {"university": ["D01"]}, "os_sets": {"windows": ["D03"]}, "os_rules": {"win10": "windows"},
         "os_default": "macos"},
        {"map": {"university": ["D01"]}, "os_sets": {"windows": ["D03"]}, "os_rules": {"win10": "windows"}},
    ],
    ids=[
        "empty_sets", "sets_not_object", "empty_set", "blank_set", "no_rules",
        "rules_not_object", "unknown_variant_in_rules", "unknown_default", "missing_default",
    ],
)
def test_broken_os_config_is_fail_loud(tmp_path: Path, payload: dict) -> None:
    """@contract Битые os_sets/os_rules/os_default -> RegistryError (не подмена молча windows-набором)."""
    path = tmp_path / "broken_map.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RegistryError):
        load_docset_config(path)


# --- 2. Подписи ОС: os_label / OS_LIST / ARM_LIST ------------------------------
@pytest.mark.parametrize(
    ("os_value", "expected"),
    [
        ("win7", "Windows 7"),
        ("win10", "Windows 10"),
        ("win11", "Windows 11"),
        ("linux", "Linux"),
        ("astra", "Astra Linux"),
        ("mixed", "Windows / Linux (смешанно)"),
    ],
)
def test_os_label_uses_scenario_labels(os_value: str, expected: str) -> None:
    """@contract os_label: подписи из сценария (os:*), mixed -> «Windows / Linux (смешанно)»."""
    assert os_label(os_value, LABELS) == expected


@pytest.mark.parametrize("empty", ["", "   ", "-", "__ephemeral__", None])
def test_os_label_empty_and_skip_markers(empty: object) -> None:
    """@contract Пустой ответ/маркеры '-' и '__ephemeral__' -> '' (ОС не выдумывается)."""
    assert os_label(empty, LABELS) == ""


def test_os_label_mixed_is_stable_without_labels_and_unknown_falls_back_to_code() -> None:
    """@contract mixed читается одинаково без labels; неизвестный код возвращается как есть."""
    assert os_label("mixed", None) == "Windows / Linux (смешанно)"
    assert os_label("plan9", LABELS) == "plan9"


@pytest.mark.parametrize(
    ("os_value", "expected"),
    [
        ("win10", "Windows 10"),
        ("linux", "Linux"),
        ("astra", "Astra Linux"),
        ("mixed", "Windows / Linux (смешанно)"),
    ],
)
def test_resolve_values_os_list(os_value: str, expected: str) -> None:
    """@contract resolve_values: OS_LIST — подпись ОС из ответа os."""
    values = resolve_values(ORG, dict(ANSWERS, os=os_value), labels=LABELS)
    assert values["OS_LIST"] == expected


@pytest.mark.parametrize("os_value", ["", "-", "__ephemeral__"])
def test_resolve_values_without_os_omits_os_list(os_value: str) -> None:
    """@contract Без ответа os ключа OS_LIST нет (рендер даст «—» + unfilled, не BuildFailed)."""
    values = resolve_values(ORG, dict(ANSWERS, os=os_value), labels=LABELS)
    assert "OS_LIST" not in values


def test_arm_list_mixed_contains_os_label() -> None:
    """@contract ARM_LIST для mixed содержит «ОС: Windows / Linux (смешанно)»; win10 — «ОС: Windows 10»."""
    mixed = resolve_values(ORG, dict(ANSWERS, os="mixed"), labels=LABELS)["ARM_LIST"]
    assert "ОС: Windows / Linux (смешанно)" in mixed
    assert mixed.startswith("6–20; назначение: учебный процесс")
    win = resolve_values(ORG, dict(ANSWERS, os="win10"), labels=LABELS)["ARM_LIST"]
    assert "ОС: Windows 10" in win


def test_render_without_os_gives_dash_and_unfilled_not_build_failed(tmp_path: Path) -> None:
    """
    @contract {{OS_LIST}}/{{ARM_LIST}} без ответа os -> «—» и unfilled, unknown==(), missing_required==().
    @belief [INVARIANT] отсутствие ОС не роняет сборку: документ получает прочерк для ручного заполнения.
    """
    document = docx.Document()
    document.add_paragraph("ОС: {{OS_LIST}}; АРМ: {{ARM_LIST}}")
    template = tmp_path / "os.docx"
    document.save(str(template))
    values = resolve_values(ORG, dict(ANSWERS, os=""), labels=LABELS)

    outcome = render_docx(template, values)
    text = _docx_text(outcome.content)

    assert f"ОС: {EM_DASH}" in text, "без ответа os подпись ОС заменяется прочерком"
    assert "АРМ: 6–20; назначение: учебный процесс" in text, "число/назначение АРМ остаются, нет только ОС"
    assert set(outcome.unfilled) == {"{{OS_LIST}}"}
    assert outcome.unknown == () and outcome.missing_required == ()
    assert "{{" not in text


def test_unknown_placeholder_still_fails_build(tmp_path: Path, repo) -> None:
    """
    @contract Неизвестный {{FOO}} по-прежнему BuildFailed (без частичного ZIP) — OS-правки не ослабили fail-loud.
    """
    templates = tmp_path / "templates"
    templates.mkdir()
    document = docx.Document()
    document.add_paragraph("Организация: {{ORG}}; значение: {{FOO}}")
    document.save(str(templates / "T01_test.docx"))
    registry = tmp_path / "REGISTRY.yaml"
    registry.write_text(
        "templates:\n"
        "  - code: T01\n"
        "    title: Тестовый шаблон\n"
        "    file: T01_test.docx\n"
        "    version: 1\n"
        "    status: ready\n"
        "    placeholders: ['{{ORG}}', '{{FOO}}']\n",
        encoding="utf-8",
    )
    docset = tmp_path / "docset.json"
    docset.write_text(json.dumps({"map": {"university": ["T01"]}}), encoding="utf-8")
    service = _service(tmp_path, repo, templates_dir=templates, templates_registry=registry, docset_map_path=docset)

    with pytest.raises(BuildFailed) as captured:
        service.build(org=ORG, answers=ANSWERS)

    assert "{{FOO}}" in captured.value.missing
    assert not service.builds_dir.exists() or list(service.builds_dir.iterdir()) == []


# --- 3. Сборка комплекта по ОС -------------------------------------------------
def test_build_win10_university_uses_windows_protocol(tmp_path: Path, repo) -> None:
    """
    @contract university + win10: 9 docx (D03+D04, без D11), README «ОС: Windows 10» и
              пометка «(Windows-протокол)»; OS_LIST подставлен в D03.
    """
    service = _service(tmp_path, repo)
    result = _build(service, org_type="university", os_value="win10")
    parts = _zip_parts(service, result)
    readme = parts[README_NAME].decode("utf-8")

    assert result.documents == 9 and result.codes == WIN_EDU and result.warnings == ()
    names = set(parts)
    assert "D03_protokol_etk_arm.docx" in names and "D04_ord_komplekt.docx" in names
    assert "D11_protokol_etk_arm_linux.docx" not in names
    assert "ОС: Windows 10" in readme
    assert "(Windows-протокол)" in readme and "(Linux-протокол)" not in readme
    assert "D11_protokol_etk_arm_linux.docx" not in readme
    assert _docx_text(parts["D03_protokol_etk_arm.docx"]).count("Windows 10") >= 1
    assert "{{OS_LIST}}" not in result.unfilled
    _assert_no_placeholders(parts)


@pytest.mark.parametrize(
    ("os_value", "label"),
    [("linux", "Linux"), ("astra", "Astra Linux")],
)
def test_build_linux_and_astra_university_use_linux_protocol(tmp_path: Path, repo, os_value: str, label: str) -> None:
    """
    @contract university + linux/astra: 9 docx (D11+D04, без D03), README «ОС: <label>» и
              «(Linux-протокол)»; D11 без Windows-остатков, с подписью ОС и «Ред ОС».
    @belief [INVARIANT] Linux-протокол не подмешивает Windows-вариант D03 в тот же комплект.
    """
    service = _service(tmp_path, repo)
    result = _build(service, org_type="university", os_value=os_value)
    parts = _zip_parts(service, result)
    readme = parts[README_NAME].decode("utf-8")
    d11_text = _docx_text(parts["D11_protokol_etk_arm_linux.docx"])

    assert result.documents == 9 and result.codes == LINUX_EDU and result.warnings == ()
    names = set(parts)
    assert "D11_protokol_etk_arm_linux.docx" in names and "D04_ord_komplekt.docx" in names
    assert "D03_protokol_etk_arm.docx" not in names
    assert "D09_prikaz_frdo.docx" in names, "D09 остаётся в edu-комплекте при любой ОС"
    assert f"ОС: {label}" in readme
    assert "(Linux-протокол)" in readme and "(Windows-протокол)" not in readme
    assert "D03_protokol_etk_arm.docx" not in readme
    assert f"ОС: {label}" in d11_text or label in d11_text
    assert "Linux" in d11_text and "Ред ОС" in d11_text
    assert "Windows" not in d11_text, "в Linux-протоколе не должно быть Windows-остатков шаблона"
    _assert_no_placeholders(parts)


def test_build_mixed_university_contains_both_protocols(tmp_path: Path, repo) -> None:
    """
    @contract university + mixed: 10 docx (D03+D11+D04), README «ОС: Windows / Linux (смешанно)»
              и обе пометки протоколов; ARM_LIST содержит mixed-подпись ОС.
    """
    service = _service(tmp_path, repo)
    result = _build(service, org_type="university", os_value="mixed")
    parts = _zip_parts(service, result)
    readme = parts[README_NAME].decode("utf-8")

    assert result.documents == 10 and result.codes == MIXED_EDU and result.warnings == ()
    names = set(parts)
    assert {"D03_protokol_etk_arm.docx", "D11_protokol_etk_arm_linux.docx", "D04_ord_komplekt.docx"} <= names
    assert "ОС: Windows / Linux (смешанно)" in readme
    assert "(Windows-протокол)" in readme and "(Linux-протокол)" in readme
    assert "ОС: Windows / Linux (смешанно)" in _docx_text(parts["D11_protokol_etk_arm_linux.docx"])
    assert "ОС: Windows / Linux (смешанно)" in _docx_text(parts["D03_protokol_etk_arm.docx"])
    assert "{{ARM_LIST}}" not in result.unfilled and "{{OS_LIST}}" not in result.unfilled
    _assert_no_placeholders(parts)


def test_build_commercial_linux_has_no_d09(tmp_path: Path, repo) -> None:
    """@contract commercial + linux: 8 docx (D01, D02, D11, D04–D08), без D09 и без D03."""
    service = _service(tmp_path, repo)
    result = _build(service, org_type="commercial", os_value="linux")
    parts = _zip_parts(service, result)
    readme = parts[README_NAME].decode("utf-8")

    assert result.documents == 8 and result.codes == LINUX_COMM and result.warnings == ()
    names = set(parts)
    assert "D11_protokol_etk_arm_linux.docx" in names and "D04_ord_komplekt.docx" in names
    assert "D03_protokol_etk_arm.docx" not in names
    assert "D09_prikaz_frdo.docx" not in names
    assert "ОС: Linux" in readme and "(Linux-протокол)" in readme
    assert "D09_prikaz_frdo.docx" not in readme
    _assert_no_placeholders(parts)


def test_build_without_os_defaults_to_windows_and_os_list_is_unfilled(tmp_path: Path, repo) -> None:
    """
    @contract Сборка без ответа os -> windows-набор (D03+D04), без BuildFailed;
              {{OS_LIST}} в unfilled, в документе «—», README «ОС: не указана».
    @belief [INVARIANT] отсутствие ответа os не выбирает молча Linux и не роняет сборку.
    """
    service = _service(tmp_path, repo)
    result = _build(service, org_type="university", os_value=None)
    parts = _zip_parts(service, result)
    readme = parts[README_NAME].decode("utf-8")

    assert result.documents == 9 and result.codes == WIN_EDU and result.warnings == ()
    assert "{{OS_LIST}}" in result.unfilled
    assert "ОС: не указана" in readme
    assert "(Windows-протокол)" in readme
    assert "D11_protokol_etk_arm_linux.docx" not in parts
    d03_text = _docx_text(parts["D03_protokol_etk_arm.docx"])
    assert f"Лицензия на операционную систему {EM_DASH}" in d03_text
    _assert_no_placeholders(parts)
