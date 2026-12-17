# MODULE: tests.test_c1_render_grouping
# PURPOSE: D2-регресс (APK C1): группировка w:t по абзацу в render.py::_replace_in_element не должна
#          склеивать абзацы. Раньше ключом был id(owner) — прокси lxml освобождался, адрес
#          переиспользовался, и w:t РАЗНЫХ абзацев попадали в одну группу (текст уходил в первый w:t,
#          второй абзац терял текст). Теперь ключ — сам элемент абзаца.
# CONTRACT: соседние абзацы с плейсхолдерами не склеиваются (текст остаётся в своём абзаце);
#           многократные рендеры D04/D06/D09 и синтетического документа из 120 абзацев дают одинаковый
#           word/document.xml (sha256) и одинаковый список абзацев; '{{' не остаётся; unfilled/unknown пусты.
# DEPENDENCIES: app.core.docgen.render, docx (python-docx), templates_clean (только чтение)
# GRACE-MARKUP: v21.0
"""Регресс на склейку абзацев при подстановке плейсхолдеров (дефект D2). Сеть и живой var/ не нужны."""

from __future__ import annotations

import hashlib
import io
import zipfile
from datetime import date
from pathlib import Path
from xml.etree import ElementTree

import docx
import pytest

from app.config import PROJECT_ROOT, SCENARIO_FILE
from app.core.docgen.render import load_labels, render_docx, resolve_values

TEMPLATES_DIR = PROJECT_ROOT / "templates_clean"
W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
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
LABELS = load_labels(SCENARIO_FILE)
VALUES = resolve_values(ORG, ANSWERS, price="0", today=date(2026, 12, 17), labels=LABELS)
TODAY_TEXT = "17.12.2026"
# Число абзацев шаблона с плейсхолдерами (замер 17.12.2026): D04=99, D06=50, D09=11.
PLACEHOLDER_PARAGRAPHS_MIN = {
    "D04_ord_komplekt.docx": 50,
    "D06_dogovor_uslug.docx": 30,
    "D09_prikaz_frdo.docx": 8,
}


def _document_xml(content: bytes) -> bytes:
    """@contract Сырые байты word/document.xml из DOCX."""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return archive.read("word/document.xml")


def _xml_part_hashes(content: bytes) -> dict[str, str]:
    """@contract sha256 каждой XML-части DOCX (внутренняя ZIP-упаковка python-docx не сравнивается)."""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {
            name: hashlib.sha256(archive.read(name)).hexdigest()[:16]
            for name in archive.namelist()
            if name.endswith(".xml")
        }


def _paragraph_texts(xml_bytes: bytes) -> list[str]:
    """@contract Тексты всех w:p части document.xml в порядке документа (склеенные w:t абзаца)."""
    root = ElementTree.fromstring(xml_bytes)
    return [
        "".join(node.text or "" for node in paragraph.iter(W_NS + "t"))
        for paragraph in root.iter(W_NS + "p")
    ]


def _make_docx(path: Path, items: list) -> Path:
    """
    @contract Создаёт DOCX в tmp: элемент str -> абзац, list[str] -> абзац из нескольких runs
              (для проверки разрыва плейсхолдера между run'ами).
    """
    document = docx.Document()
    for item in items:
        paragraph = document.add_paragraph()
        for piece in [item] if isinstance(item, str) else item:
            paragraph.add_run(piece)
    document.save(str(path))
    return path


def _expected(item: str) -> str:
    """@contract Ожидаемый текст абзаца после подстановки известных значений."""
    text = item
    for name, value in VALUES.items():
        text = text.replace("{{" + name + "}}", value)
    return text


# --- 1. Синтетика: соседние абзацы с плейсхолдерами не склеиваются ----------------------
def test_adjacent_paragraphs_with_placeholders_do_not_merge(tmp_path) -> None:
    """
    @contract Четыре абзаца с плейсхолдерами (в т.ч. разорванный между run'ами '{{OR'+'G}}')
              рендерятся каждый в свой абзац: ['A …', 'B …', 'C …', 'D …'], число абзацев не меняется,
              '{{' не остаётся, unfilled/unknown/missing_required пусты.
    @belief [INVARIANT: stable_group_keys] ключ группы w:t — элемент абзаца, а не его id().
    """
    source = [
        "A {{ORG}}",
        "B {{ORG}}",
        ["C {{OR", "G}}"],
        "D {{DATE}} / {{ORG_SHORT}}",
    ]
    expected = [
        "A " + VALUES["ORG"],
        "B " + VALUES["ORG"],
        "C " + VALUES["ORG"],
        "D " + TODAY_TEXT + " / " + VALUES["ORG_SHORT"],
    ]
    path = _make_docx(tmp_path / "two_paragraphs.docx", source)

    outcome = render_docx(path, VALUES)

    xml = _document_xml(outcome.content)
    texts = _paragraph_texts(xml)
    assert texts == expected, texts
    assert len(texts) == len(expected), "текст одного абзаца не должен утекать в другой"
    assert b"{{" not in xml
    assert outcome.unfilled == () and outcome.unknown == () and outcome.missing_required == ()


# --- 2. Синтетика: 120 абзацев с плейсхолдерами × 40 рендеров => один и тот же document.xml
def test_many_placeholder_paragraphs_are_stable_over_repeated_renders(tmp_path) -> None:
    """
    @contract Документ из 120 абзацев, половина с {{ORG}}/{{ORG_SHORT}}, половина с {{DATE}}/{{DOC_NO}}:
              за 40 рендеров подряд word/document.xml (sha256) не меняется, список абзацев каждый раз
              совпадает с ожидаемым (никакой склейки/перестановки текста между абзацами).
    @belief [INVARIANT] при старом ключе id(owner) 120 абзацев давали коллизии почти на каждом рендере.
    """
    items: list[str] = []
    for index in range(120):
        if index % 2 == 0:
            items.append(f"Пункт {index}: {{{{ORG}}}} / {{{{ORG_SHORT}}}}")
        else:
            items.append(f"Пункт {index}: {{{{DATE}}}} № {{{{DOC_NO}}}}")
    expected = [_expected(item) for item in items]
    path = _make_docx(tmp_path / "many_paragraphs.docx", items)

    baseline_hash = hashlib.sha256(_document_xml(render_docx(path, VALUES).content)).hexdigest()
    for iteration in range(40):
        outcome = render_docx(path, VALUES)
        xml = _document_xml(outcome.content)
        digest = hashlib.sha256(xml).hexdigest()
        assert digest == baseline_hash, f"document.xml изменился на итерации {iteration}"
        texts = _paragraph_texts(xml)
        assert texts == expected, f"склейка/потеря абзацев на итерации {iteration}"
        assert b"{{" not in xml
        assert outcome.unfilled == () and outcome.unknown == () and outcome.missing_required == ()


# --- 3. Реальные шаблоны: 99/50/11 абзацев с плейсхолдерами, стабильность XML -------------
@pytest.mark.parametrize(
    ("filename", "iterations"),
    [
        ("D04_ord_komplekt.docx", 15),
        ("D06_dogovor_uslug.docx", 25),
        ("D09_prikaz_frdo.docx", 40),
    ],
)
def test_real_templates_document_xml_is_stable_across_renders(filename: str, iterations: int) -> None:
    """
    @contract Для реальных D04/D06/D09: N рендеров подряд дают одинаковый sha256 word/document.xml
              и одинаковый список абзацев (эталон — первый рендер); '{{' не остаётся; число абзацев
              и число непустых абзацев не меняются (при склейке непустых абзацев становится меньше).
    @belief [INVARIANT] python-docx пишет текущее время только в ZIP-упаковку DOCX, поэтому
            сравниваются XML-части (document.xml), а не сырые байты .docx.
    """
    template = TEMPLATES_DIR / filename
    baseline_outcome = render_docx(template, VALUES)
    baseline_xml = _document_xml(baseline_outcome.content)
    baseline_hash = hashlib.sha256(baseline_xml).hexdigest()
    baseline_texts = _paragraph_texts(baseline_xml)
    non_empty = [text for text in baseline_texts if text.strip()]
    assert len(non_empty) > 50, f"{filename}: слишком мало непустых абзацев ({len(non_empty)})"
    assert b"{{" not in baseline_xml

    for iteration in range(iterations):
        xml = _document_xml(render_docx(template, VALUES).content)
        digest = hashlib.sha256(xml).hexdigest()
        assert digest == baseline_hash, f"{filename}: document.xml изменился на итерации {iteration}"
        texts = _paragraph_texts(xml)
        assert texts == baseline_texts, f"{filename}: состав абзацев изменился на итерации {iteration}"
        assert sum(1 for text in texts if text.strip()) == len(non_empty)


def test_real_templates_placeholder_paragraph_counts_are_meaningful() -> None:
    """
    @contract Проверка не вакуумна: в сырых шаблонах D04/D06/D09 достаточно много абзацев с '{{'
              (D04 — 99, D06 — 50, D09 — 11 на 17.12.2026; порог — с запасом вниз), т.е. тест
              стабильности действительно прогоняет подстановку в десятках абзацев на документ.
    """
    for filename, minimum in PLACEHOLDER_PARAGRAPHS_MIN.items():
        with zipfile.ZipFile(TEMPLATES_DIR / filename) as archive:
            texts = _paragraph_texts(archive.read("word/document.xml"))
        with_placeholders = [text for text in texts if "{{" in text]
        assert len(with_placeholders) >= minimum, (
            filename, len(with_placeholders), minimum
        )


def test_real_template_all_xml_parts_are_stable_across_renders() -> None:
    """
    @contract D06 (тело + колонтитулы + docProps): три рендера подряд дают одинаковые sha256
              ВСЕХ XML-частей DOCX (document.xml, header/footer, docProps/*), т.е. подстановка
              в колонтитулах и свойствах тоже детерминирована и не зависит от порядка обхода.
    """
    template = TEMPLATES_DIR / "D06_dogovor_uslug.docx"

    first = _xml_part_hashes(render_docx(template, VALUES).content)
    assert "word/document.xml" in first
    assert any(name.startswith("word/header") or name.startswith("word/footer") for name in first), \
        f"в D06 нет колонтитулов: {sorted(first)}"
    for iteration in range(2):
        again = _xml_part_hashes(render_docx(template, VALUES).content)
        assert again == first, f"XML-части D06 изменились на итерации {iteration}"
