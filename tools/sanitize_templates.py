# MODULE: SanitizeTemplates
# PURPOSE: Изготовить канонические обезличенные копии .docx-шаблонов в templates_clean/ (оригиналы не меняются)
#          и выпустить REGISTRY.yaml + SANITIZE_REPORT.md.
# CONTRACT: 1) templates_docx только читается; 2) каждый готовый шаблон не содержит ИНН/ОГРН/КПП,
#           названий организаций, адресов, телефонов/почт, ФИО (кроме нормативных ссылок);
#           3) всё, что не удалось заменить, попадает в отчёт — «молчаливых» пропусков нет.
# DEPENDENCIES: python-docx (уже в проекте), stdlib (re, zipfile, argparse), tools/template_patterns.py
# GRACE-MARKUP: v21.0
"""Санитайз шаблонов: templates_docx -> templates_clean.

Запуск:
    python tools/sanitize_templates.py --extra-terms C:\\Temp\\opencode\\org_terms.txt
    python tools/sanitize_templates.py --order-list
"""

from __future__ import annotations

import argparse
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Iterator

import yaml
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import qn

if TYPE_CHECKING:  # pragma: no cover - только для аннотаций
    from lxml import etree

import template_patterns as tp

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SRC = REPO_ROOT / "templates_docx"
DEFAULT_OUT = REPO_ROOT / "templates_clean"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
VERSION = 1
# Фиксированная дата zip-записей: без неё sha256 .docx меняется от прогона к прогону.
FIXED_ZIP_DATE = (1980, 1, 1, 0, 0, 0)

# Части пакета, которые не видны через python-docx, но обязаны быть проверены
# (сноски/комментарии/свойства приложения).
EXTRA_XML_PARTS = ("word/footnotes.xml", "word/endnotes.xml", "word/comments.xml")
PROP_PARTS = ("docProps/app.xml", "docProps/custom.xml", "docProps/core.xml")
HEADER_FOOTER_FIELDS = (
    "header", "first_page_header", "even_page_header",
    "footer", "first_page_footer", "even_page_footer",
)


@dataclass(frozen=True)
class TemplateSpec:
    """Описание канонического шаблона: код, источник, целевое имя.

    @class TemplateSpec
    @contract source — путь относительно templates_docx; target — имя файла в templates_clean.
    """

    code: str
    title: str
    source: str | None
    target: str | None
    notes: str
    status: str = "ready"
    # Пост-замены ПОСЛЕ обезличивания (OS/ARM-плейсхолдеры и т.п.): пары (шаблон regex, замена).
    post_rules: tuple[tuple[str, str], ...] = ()
    # Опциональная пост-очистка таблиц (doc, result) -> None; вызывается после post_rules.
    cleaner: object | None = None


def _unique_cells(row) -> list:
    """@contract Уникальные ячейки строки таблицы (объединённые ячейки не дублируются)."""
    seen: set[int] = set()
    cells = []
    for cell in row.cells:
        key = id(cell._tc)
        if key in seen:
            continue
        seen.add(key)
        cells.append(cell)
    return cells


def _reset_paragraph(paragraph, value: str) -> bool:
    """@contract Полностью заменяет содержимое абзаца текстом value; True, если текст изменился."""
    if paragraph.text == value:
        return False
    element = paragraph._p  # noqa: SLF001 — прямая правка XML абзаца
    for child in list(element):
        if child.tag != qn("w:pPr"):
            element.remove(child)
    paragraph.add_run(value)
    return True


def _is_arm_header_row(cells: list) -> bool:
    """@contract True, если строка — заголовок группы «АРМ № N» (все ячейки одинаковы)."""
    texts = [cell.text.strip() for cell in cells]
    return bool(texts) and len(set(texts)) == 1 and texts[0].startswith("АРМ")


def _placeholder_for_label(label: str) -> str:
    """@contract Плейсхолдер по подписи строки: лицензия -> LICENSE_NO, прочее -> SERIAL_NO."""
    return "{{LICENSE_NO}}" if "лиценз" in label.lower() else "{{SERIAL_NO}}"


def _clean_arm_header(cells: list, arm_no: int) -> int:
    """@contract Переименовывает заголовок группы «АРМ № N» (нумерация по порядку групп)."""
    changed = 0
    for cell in cells:
        for paragraph in cell.paragraphs:
            if paragraph.text.strip() and _reset_paragraph(paragraph, f"АРМ № {arm_no}"):
                changed += 1
    return changed


def _clean_registry_cell(cell) -> int:
    """@contract Заменяет значения после подписей в ячейке «Заводской (регистрационный) номер»."""
    changed = 0
    pending: str | None = None
    for paragraph in cell.paragraphs:
        text = paragraph.text.strip()
        if not text:
            continue
        if pending is not None:
            changed += int(_reset_paragraph(paragraph, pending))
            pending = None
            continue
        lines = [line.strip() for line in paragraph.text.splitlines() if line.strip()]
        match = re.match(r"^(?P<label>[^:]+?)\s*:\s*(?P<value>.*)$", lines[-1])
        if not match:
            continue
        label = match.group("label").strip()
        placeholder = _placeholder_for_label(label)
        value = match.group("value").strip()
        if not value:
            pending = placeholder
        elif len(lines) == 1:
            changed += int(_reset_paragraph(paragraph, f"{label}: {placeholder}"))
        else:
            lines[-1] = f"{label}: {placeholder}"
            changed += int(_reset_paragraph(paragraph, "\n".join(lines)))
    return changed


def _clean_place_cell(cell, arm_no: int) -> int:
    """@contract Нормализует «Кабинет № ___» и «АРМ № N» в колонке места установки."""
    changed = 0
    for paragraph in cell.paragraphs:
        text = paragraph.text.strip()
        if text.startswith("Кабинет №") and "{{" in text:
            changed += int(_reset_paragraph(paragraph, "Кабинет № ___"))
        elif text.startswith("АРМ №"):
            target = f"АРМ № {arm_no}" if arm_no else "АРМ № ___"
            changed += int(_reset_paragraph(paragraph, target))
    return changed


def _clean_table_inventory(table) -> int:
    """@contract Таблица ОТСС: заводские номера -> {{SERIAL_NO}}, заголовки «АРМ № N»."""
    changed = 0
    arm_no = 0
    for row in table.rows[1:]:
        cells = _unique_cells(row)
        if _is_arm_header_row(cells):
            arm_no += 1
            changed += _clean_arm_header(cells, arm_no)
            continue
        if len(cells) < 4:
            continue
        for paragraph in cells[-1].paragraphs:
            if paragraph.text.strip():
                changed += int(_reset_paragraph(paragraph, "{{SERIAL_NO}}"))
    return changed


def _clean_table_registry(table) -> int:
    """@contract Таблица СЗИ: серийные/лицензионные поля -> плейсхолдеры, место установки."""
    changed = 0
    arm_no = 0
    for row in table.rows[1:]:
        cells = _unique_cells(row)
        if _is_arm_header_row(cells):
            arm_no += 1
            changed += _clean_arm_header(cells, arm_no)
            continue
        if len(cells) < 5:
            continue
        changed += _clean_registry_cell(cells[2])
        changed += _clean_place_cell(cells[4], arm_no)
    return changed


def _clean_table_software(table) -> int:
    """@contract Таблица ПО: заголовки «АРМ № N» и номера лицензий -> {{LICENSE_NO}}."""
    changed = 0
    arm_no = 0
    for row in table.rows[1:]:
        cells = _unique_cells(row)
        if _is_arm_header_row(cells):
            arm_no += 1
            changed += _clean_arm_header(cells, arm_no)
            continue
        if len(cells) < 3:
            continue
        for paragraph in cells[2].paragraphs:
            if paragraph.text.strip():
                changed += int(_reset_paragraph(paragraph, "{{LICENSE_NO}}"))
    return changed


def _cleanup_d11_linux(doc, result: "FileResult") -> None:
    """Пост-очистка D11 (Linux): таблицы серийных номеров, лицензий и заголовков АРМ.

    @contract Определяет таблицу по заголовку и нормализует клиентские серийники/номера
              в плейсхолдеры {{SERIAL_NO}} / {{LICENSE_NO}}, не оставляя реквизитов клиента.
    @pre doc — документ после _apply_post_rules; result — аккумулятор текущего файла.
    @post Серийные/лицензионные значения заменены плейсхолдерами; число правок в counts["d11_cleanup"].
    @param doc Документ python-docx.
    @param result Аккумулятор статистики.
    @return None
    """
    changed = 0
    for table in doc.tables:
        rows = table.rows
        if not rows:
            continue
        header = " ".join(cell.text for cell in _unique_cells(rows[0]))
        if "Заводской (инвентарный) номер" in header:
            changed += _clean_table_inventory(table)
        elif "Заводской (регистрационный) номер" in header:
            changed += _clean_table_registry(table)
        elif "Серийный номер (номер лицензии)" in header:
            changed += _clean_table_software(table)
    if changed:
        result.counts["d11_cleanup"] = result.counts.get("d11_cleanup", 0) + changed


# Общее пост-правило для протоколов/ОРД: в п. 2.1.1 (перечень ОТСС) добавляем перечень АРМ.
_ARM_POST_RULES: tuple[tuple[str, str], ...] = (
    (
        r"(2\.1\.1\s+Перечень основных технических средств и систем.*?\{\{ORG_SHORT\}\}\.)",
        r"\1 Перечень АРМ: {{ARM_LIST}}.",
    ),
)

TEMPLATE_SPECS: tuple[TemplateSpec, ...] = (
    TemplateSpec(
        code="D01",
        title="Приказ о проведении ЕТК и обеспечении безопасности ПДн (152-ФЗ)",
        source="Приказ о ЕТК НАВИГАТО 152фз.docx",
        target="D01_prikaz_etk_152fz.docx",
        notes="Бланк приказа ЕТК (ПП РФ №1119, приказ ФСТЭК №21). Реквизиты организации "
              "и ФИО — плейсхолдеры; НПА-ссылки сохранены дословно.",
    ),
    TemplateSpec(
        code="D02",
        title="Приказ о проведении ежегодного технического контроля (ПП РФ №825, ФИС ФРДО)",
        source="Приказ о проведение ежегодного технического контроля.docx",
        target="D02_prikaz_etk_yearly.docx",
        notes="Вариант приказа ЕТК с формулировками по ПП РФ №825 и ФИС ФРДО. "
              "Пустые места ([ФИО полностью], [Должность]) сохранены как есть.",
    ),
    TemplateSpec(
        code="D03",
        title="Протокол ежегодного технического контроля АРМ",
        source="Текучка/Протокол ЕТК новый  258.docx",
        target="D03_protokol_etk_arm.docx",
        notes="Основной шаблон протокола ЕТК по АРМ (Windows-вариант; ОС подставляется {{OS_LIST}}). "
              "Обезличены организация, адрес, ФИО членов комиссии, даты и заводские/лицензионные номера; "
              "перечень АРМ — плейсхолдер {{ARM_LIST}}.",
        post_rules=_ARM_POST_RULES + (
            (r"Windows\s*7,\s*Windows\s*8,\s*Windows\s*10,\s*Windows\s*11[^.;\n]*", "{{OS_LIST}}"),
            (r"(?:Microsoft\s+)?Windows(?:\s*\d+(?:\s+Pro)?)?", "{{OS_LIST}}"),
        ),
    ),
    TemplateSpec(
        code="D04",
        title="Комплект организационно-распорядительной документации (ОРД)",
        source="Текучка/Шаблон ОРД новый.docx",
        target="D04_ord_komplekt.docx",
        notes="Шаблон уже на 1C-полях: {CompanyRequisite...} переведены в {{ORG}}/{{ORG_SHORT}}/{{FIO}}/"
              "{{ADDR}}/{{DATE}}/{{DOC_NO}}. Организация-партнёр ИСПДн обезличена как {{ORG}}. "
              "OS-нейтральный: ОС — {{OS_LIST}}, перечень АРМ — {{ARM_LIST}} (Windows и Linux).",
        post_rules=_ARM_POST_RULES + (
            (r"Microsoft\s+Windows\s*\d+[^|;\n]*", "{{OS_LIST}}"),
            (r"Windows\s*\d+(?:\s*/\s*Windows\s*\d+)*", "{{OS_LIST}}"),
        ),
    ),
    TemplateSpec(
        code="D05",
        title="Коммерческое предложение на ЕТК АРМ",
        source="Текучка/КП ЕТК 15.docx",
        target="D05_kp_etk.docx",
        notes="Цены и реквизиты Исполнителя заменены плейсхолдерами: цифры в КП должны приходить "
              "из tariffs.yaml, а не из шаблона.",
    ),
    TemplateSpec(
        code="D06",
        title="Договор на услуги по ИСПДн / отчётности ФИС ФРДО со спецификацией",
        source="Текучка/Договор ФРДО Госуслуги C87S.docx",
        target="D06_dogovor_uslug.docx",
        notes="Обезличены обе стороны (Исполнитель/Заказчик), банковские реквизиты, ФИО "
              "подписантов, суммы, номер и дата договора. Юридические формулировки и НПА не менялись.",
    ),
    TemplateSpec(
        code="D07",
        title="Памятка: перечень НПА и организационно-технических мероприятий",
        source="НПА и описания.docx",
        target="D07_pamyatka_npa.docx",
        notes="Справочный материал без реквизитов клиента; используется как приложение к комплекту "
              "и как источник для legal/npa_registry.yaml.",
    ),
    TemplateSpec(
        code="D08",
        title="Протокол периодического контроля (обследование АРМ)",
        source="Текучка/Протокол контроля 09.06.26.docx",
        target="D08_protokol_period_kontrolya.docx",
        notes="Альтернативный протокол (периодический контроль АРМ). Обезличены организация, адреса, "
              "ФИО, номера оборудования; состав АРМ требует {{ARM_LIST}} при сборке.",
    ),
    TemplateSpec(
        code="D09",
        title="Приказ о назначении ответственного за внесение данных в ФИС ФРДО",
        source=None,
        target="D09_prikaz_frdo.docx",
        notes="Черновик на утверждение владельца/юриста; НПА помечены к сверке (проверить). "
              "Файл собран из markdown-черновика аналитика (tools/build_d09_template.py); "
              "готовый D09 санитайзер не перезаписывает — только проверяет остатки и плейсхолдеры.",
        status="ready",
    ),
    TemplateSpec(
        code="D10",
        title="Согласие на обработку данных (consent_v2) / политика / уведомление — сервисные тексты",
        source=None,
        target=None,
        notes="НЕ клиентский документ: сервисные юртексты вынесены в legal/ (consent_v2.md, "
              "privacy_policy.md, notice.md) и в клиентский ZIP не входят; клиентская политика — "
              "отдельный документ POL-01 (бэклог).",
        status="service",
    ),
    TemplateSpec(
        code="D11",
        title="Протокол ЕТК по АРМ (Linux / РЕД ОС)",
        source="linux_src/D11_protokol_etk_linux_src.docx",
        target="D11_protokol_etk_arm_linux.docx",
        notes="Linux-вариант из протокола 265 (РЕД ОС/Linux, ViPNet SafeBoot/Client for Linux, Dr.Web). "
              "ОС — {{OS_LIST}}, перечень АРМ — {{ARM_LIST}}; НПА/сертификаты проверить.",
        post_rules=_ARM_POST_RULES + (
            (r"Linux\s+Red\s*OS", "{{OS_LIST}}"),
            (r"РЕД\s*ОС\s*\(\s*Linux\s*\)", "{{OS_LIST}}"),
            # Город между двумя схлопнутыми адресными прогонами («{{ADDR}}, ГОРОД, {{ADDR}}»).
            (r"\{\{ADDR\}\},\s*[А-ЯЁA-Z][А-ЯЁA-Zа-яё\-]+,\s*\{\{ADDR\}\}", "{{ADDR}}"),
            # Полное наименование госучреждения в кавычках -> один плейсхолдер организации.
            (
                r"ГОСУДАРСТВЕННОЕ\s+АВТОНОМНОЕ\s+ПРОФЕССИОНАЛЬНОЕ\s+ОБРАЗОВАТЕЛЬНОЕ\s+"
                r"УЧРЕЖДЕНИЕ[^\"\n]*\"",
                "{{ORG}}",
            ),
            # Базовые правила уже свернули ОПФ в {{ORG}}, а хвост названия в кавычках
            # («{{ORG}}ВЫСШАЯ ... ШКОЛА (КОЛЛЕДЖ) ... ФАМИЛИЯ"») остаётся — срезаем его до кавычки.
            (r"\{\{ORG\}\}[^\"\n]*\"", "{{ORG}}"),
            (r"\(далее\s*[–—-]\s*\{\{ORG\}\}\)", "(далее – {{ORG_SHORT}})"),
            # Модель ноутбука: артикул вида A515-56-32DM содержит «515-56-32» и ловится правилом
            # телефона ({{PHONE}}), поэтому артикул с цифровыми группами убираем целиком —
            # остаётся только линейка «Acer Aspire 5».
            (
                r"Acer\s+Aspire\s+5(?:\s+A(?:\{\{PHONE\}\}|\d[\d\-–]*)[A-Z]{0,3})?",
                "Acer Aspire 5",
            ),
        ),
        cleaner=_cleanup_d11_linux,
    ),
)


@dataclass
class FileResult:
    """Результат обработки одного шаблона.

    @class FileResult
    @contract counts — замены по типам правил; leftovers — что осталось после проверки.
    """

    spec: TemplateSpec
    placeholders: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    collapsed: int = 0
    leftovers: dict[str, list[str]] = field(default_factory=dict)
    error: str = ""


def iter_paragraph_elements(root: "etree._Element") -> Iterator["etree._Element"]:
    """Идёт по «листовым» параграфам: вложенные (в текстовых полях) обрабатываются сами.

    @contract Возвращает каждый w:p, внутри которого нет другого w:p.
    @pre root — элемент документа/колонтитула.
    @post ни один w:t не посещается дважды.
    """
    for para in root.iter(qn("w:p")):
        if len(list(para.iter(qn("w:p")))) == 1:
            yield para


def _set_text(node: "etree._Element", value: str) -> None:
    """Пишет текст в w:t, сохраняя значимые пробелы.

    @contract Для строк с ведущими/замыкающими пробелами выставляет xml:space=preserve.
    @pre node — элемент w:t.
    @post node.text == value.
    """
    node.text = value
    if value != value.strip():
        node.set(XML_SPACE, "preserve")


def _scrub_paragraph(para: "etree._Element", scrubber: tp.TextScrubber) -> tuple[dict[str, int], bool]:
    """Обезличивает один параграф: сначала по run-ам, при разрыве — склейкой.

    @contract Возвращает (статистика замен, признак склейки run-ов).
    @pre para — элемент w:p без вложенных w:p.
    @post форматирование сохраняется, если шаблон не разорван между run-ами.
    @param para элемент параграфа.
    @param scrubber применяемый набор правил.
    @return статистика и флаг склейки.
    """
    nodes = [t for t in para.iter(qn("w:t")) if t.text]
    if not nodes:
        return {}, False
    joined = "".join(t.text for t in nodes)
    new_joined, counts = scrubber.run(joined)
    if new_joined == joined:
        return {}, False
    per_node = [scrubber.run(t.text)[0] for t in nodes]
    if "".join(per_node) == new_joined:
        for node, value in zip(nodes, per_node):
            _set_text(node, value)
        return counts, False
    _set_text(nodes[0], new_joined)
    for node in nodes[1:]:
        _set_text(node, "")
    return counts, True


def scrub_element(root: "etree._Element", scrubber: tp.TextScrubber) -> dict[str, int]:
    """Обезличивает все параграфы внутри элемента.

    @contract Для каждого параграфа пробует замену в каждом run (форматирование
              сохраняется); если шаблон разорван между run-ами — склеивает текст.
    @pre root — w:document / w:hdr / w:ftr / w:footnotes и т.п.
    @post возвращает {правило: число замен} и счётчик склеек в ключе collapsed_runs.
    @param root корневой XML-элемент части документа.
    @param scrubber применяемый набор правил.
    @return статистика замен по этому элементу.
    @belief [INVARIANT] после обработки повторный прогон не меняет текст (идемпотентность).
    """
    stats: dict[str, int] = {}
    for para in iter_paragraph_elements(root):
        counts, collapsed = _scrub_paragraph(para, scrubber)
        for key, amount in counts.items():
            stats[key] = stats.get(key, 0) + amount
        if collapsed:
            stats["collapsed_runs"] = stats.get("collapsed_runs", 0) + 1
    return stats


def collect_text(root: "etree._Element") -> str:
    """Собирает текст всех листовых параграфов элемента.

    @contract Склеивает w:t внутри параграфа (без разделителей) и абзацы через \\n.
    @pre root — XML-элемент части документа.
    @post возвращает текст, пригодный для поиска сущностей и терминов.
    """
    return "\n".join(collect_paragraph_texts(root))


def collect_paragraph_texts(root: "etree._Element") -> list[str]:
    """Возвращает тексты листовых параграфов (склеенные по run-ам).

    @contract Один элемент списка = один абзац; пустые абзацы отбрасываются.
    @pre root — XML-элемент части документа.
    @post порядок абзацев соответствует документу.
    @param root корневой XML-элемент части документа.
    @return список текстов абзацев.
    """
    texts: list[str] = []
    for para in iter_paragraph_elements(root):
        text = "".join(t.text or "" for t in para.iter(qn("w:t")))
        if text.strip():
            texts.append(text)
    return texts


def document_roots(doc) -> list["etree._Element"]:
    """Перечисляет все XML-части, где может жить текст документа.

    @contract Включает тело документа и уникальные колонтитулы всех секций.
    @pre doc — python-docx Document.
    @post каждый элемент встречается в списке один раз; отсутствующие колонтитулы пропущены.
    """
    roots: list["etree._Element"] = [doc.element]
    seen: set[int] = {id(doc.element)}
    for section in doc.sections:
        for name in HEADER_FOOTER_FIELDS:
            holder = getattr(section, name)
            if holder.is_linked_to_previous:
                continue
            element = holder._element  # noqa: SLF001 - публичного доступа к w:hdr/w:ftr нет
            if element is None or id(element) in seen:
                continue
            seen.add(id(element))
            roots.append(element)
    return roots


def scrub_core_properties(doc, scrubber: tp.TextScrubber) -> dict[str, int]:
    """Чистит свойства документа: автор, название, ключевые слова, комментарии.

    @contract author/last_modified_by принудительно заменяются на «GARANT MVP».
    @pre doc — python-docx Document.
    @post в core.xml не остаётся ФИО и названий организаций.
    @param doc документ.
    @param scrubber правила (используются для title/subject/comments и др.).
    @return статистика замен.
    """
    stats: dict[str, int] = {}
    props = doc.core_properties
    props.author = "GARANT MVP"
    props.last_modified_by = "GARANT MVP"
    stats["core_author"] = 2
    for name in ("title", "subject", "keywords", "comments", "category",
                 "content_status", "identifier", "version", "language"):
        value = getattr(props, name, None)
        if not value:
            continue
        cleaned, counts = scrubber.run(str(value))
        for key, amount in counts.items():
            stats[key] = stats.get(key, 0) + amount
        if cleaned != value:
            try:
                setattr(props, name, cleaned)
            except ValueError:
                stats["core_prop_locked"] = stats.get("core_prop_locked", 0) + 1
    return stats


def scrub_package(dst: Path, scrubber: tp.TextScrubber) -> dict[str, int]:
    """Дочищает части пакета, недоступные python-docx (app.xml, сноски, комментарии).

    @contract Всегда перезаписывает zip, ставя частям фиксированную дату — так sha256
              готового шаблона воспроизводим между прогонами.
    @pre dst — существующий .docx.
    @post <Company> и <Manager> в docProps/app.xml обезличены; сноски/комментарии прошли правила.
    @param dst путь к файлу-копии.
    @param scrubber применяемые правила.
    @return статистика замен по частям пакета.
    @belief [INVARIANT] повторный прогон санитайза даёт побайтово тот же файл.
    """
    stats: dict[str, int] = {}
    with zipfile.ZipFile(dst) as source:
        items = [(info, source.read(info.filename)) for info in source.infolist()]
    result: list[tuple[zipfile.ZipInfo, bytes]] = []
    for info, data in items:
        name = info.filename
        if name == "docProps/app.xml":
            text = data.decode("utf-8")
            updated = re.sub(r"<Company>.*?</Company>", "<Company>{{ORG}}</Company>",
                             text, flags=re.S)
            updated = re.sub(r"<Manager>.*?</Manager>", "<Manager></Manager>", updated, flags=re.S)
            if updated != text:
                data = updated.encode("utf-8")
                stats["app_company"] = 1
        elif name in EXTRA_XML_PARTS:
            text = data.decode("utf-8")
            if re.search(r"<w:t[ >]", text):
                root = parse_xml(text.encode("utf-8"))
                part_stats = scrub_element(root, scrubber)
                if part_stats:
                    data = tp_serialize(root)
                    for key, amount in part_stats.items():
                        stats[key] = stats.get(key, 0) + amount
        result.append((info, data))
    # Пакет перезаписываем ВСЕГДА с фиксированной датой частей: иначе python-docx
    # ставит текущее время в zip-записи, и sha256 меняется от прогона к прогону.
    tmp = dst.with_suffix(".docx.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as target:
        for info, data in result:
            info.date_time = FIXED_ZIP_DATE
            info.compress_type = zipfile.ZIP_DEFLATED
            target.writestr(info, data)
    tmp.replace(dst)
    return stats


def tp_serialize(root: "etree._Element") -> bytes:
    """Сериализует XML-часть обратно в байты (UTF-8, с XML-декларацией).

    @contract Возвращает валидный XML, пригодный для записи в пакет .docx.
    @pre root — элемент, полученный из parse_xml.
    @post декларация encoding="UTF-8" присутствует.
    """
    from lxml import etree  # локальный импорт: нужен только при правке доп. частей

    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def load_extra_terms(path: Path | None) -> list[str]:
    """Читает локальный список терминов (по строке), которого не должно быть в репозитории.

    @contract Пустой/отсутствующий файл -> пустой список (без исключения).
    @pre path указывает на текстовый файл UTF-8 или None.
    @post возвращает непустые строки без комментариев (#).
    @param path путь к файлу терминов.
    @return список терминов.
    """
    if path is None or not path.exists():
        return []
    terms = []
    for line in io.open(path, encoding="utf-8-sig"):
        line = line.strip()
        if line and not line.startswith("#"):
            terms.append(line)
    return terms


def _regex_hits(paragraphs: list[str], pattern: str, props_text: str) -> list[str]:
    """Ищет совпадения по абзацам, при их отсутствии — по свойствам пакета.

    @contract Возвращает замаскированные совпадения (не более 5).
    @pre pattern — валидное регулярное выражение.
    @post пустой список означает «совпадений нет».
    @param paragraphs тексты абзацев.
    @param pattern регулярное выражение.
    @param props_text текстовое представление свойств.
    @return список маскированных совпадений.
    """
    hits = [tp.mask(m.group(0)) for paragraph in paragraphs
            for m in re.finditer(pattern, paragraph)]
    if hits:
        return hits[:5]
    return [tp.mask(m.group(0)) for m in re.finditer(pattern, props_text)][:5]


def detect_leftovers(paragraphs: list[str], props_text: str) -> dict[str, list[str]]:
    """Ищет то, что обязано было исчезнуть после обезличивания.

    @contract Проверка идёт ПО АБЗАЦАМ (границы абзацев не создают ложных склеек).
    @pre paragraphs — тексты абзацев готового файла; props_text — свойства пакета.
    @post пустой словарь означает «пригоден».
    @param paragraphs тексты абзацев.
    @param props_text текстовое представление свойств документа.
    @return найденные остатки (только HARD_CATEGORIES).
    """
    found: dict[str, list[str]] = {}
    for name, pattern in tp.DETECT_RULES:
        if name not in tp.HARD_CATEGORIES:
            continue
        hits = _regex_hits(paragraphs, pattern, props_text)
        if hits:
            found[name] = hits
    address = [run for paragraph in paragraphs for run in tp.find_address_runs(paragraph)]
    if address:
        found["addr_run"] = [tp.mask(run) for run in address[:5]]
    return found


def _apply_rules(doc, scrubber: tp.TextScrubber, result: FileResult) -> None:
    """Прогоняет правила по всем частям документа и копит статистику в результате.

    @contract Обновляет result.counts и result.collapsed; свойства чистятся отдельно.
    @pre doc — открытый документ-копия.
    @post документ в памяти обезличен.
    @param doc документ python-docx.
    @param scrubber применяемые правила.
    @param result аккумулятор статистики.
    """
    for root in document_roots(doc):
        counts = scrub_element(root, scrubber)
        result.collapsed += counts.pop("collapsed_runs", 0)
        for key, amount in counts.items():
            result.counts[key] = result.counts.get(key, 0) + amount
    for key, amount in scrub_core_properties(doc, scrubber).items():
        result.counts[key] = result.counts.get(key, 0) + amount


def _iter_all_paragraphs(doc):
    """@contract Все абзацы документа: тело, таблицы (включая вложенные), колонтитулы."""
    def walk(container):
        for paragraph in container.paragraphs:
            yield paragraph
        for table in container.tables:
            for row in table.rows:
                for cell in row.cells:
                    yield from walk(cell)

    yield from walk(doc)
    for section in doc.sections:
        for holder in (
            section.header,
            section.first_page_header,
            section.even_page_header,
            section.footer,
            section.first_page_footer,
            section.even_page_footer,
        ):
            try:
                yield from walk(holder)
            except Exception:  # noqa: BLE001 — связанный колонтитул может быть недоступен
                continue


def _set_paragraph_xml_text(paragraph, value: str) -> None:
    """Заменяет текст абзаца целиком: первый w:t получает value, остальные очищаются.

    @contract Работает по всем w:t абзаца (включая гиперссылки/поля), а не только по прямым run.
    @pre у абзаца есть хотя бы один w:t (иначе текст некуда записать).
    @post Текст абзаца равен value; пробельные края сохраняются через xml:space="preserve".
    """
    nodes = list(paragraph._p.iter(qn("w:t")))  # noqa: SLF001 — нужен доступ к XML абзаца
    if not nodes:
        return
    nodes[0].text = value
    if value != value.strip():
        nodes[0].set(XML_SPACE, "preserve")
    for extra in nodes[1:]:
        extra.text = ""


def _apply_post_rules(doc, spec: TemplateSpec, result: FileResult) -> None:
    """Применяет post_rules спецификации к абзацам документа (после обезличивания, до сохранения).

    @contract Замена выполняется по склеенному тексту всех w:t абзаца (включая гиперссылки/поля);
              результат пишется в первый w:t, остальные текстовые узлы очищаются.
    @pre doc — документ после _apply_rules; spec.post_rules — пары (regex, замена).
    @post Документ дополнен OS/ARM-плейсхолдерами; число замен учтено в result.counts["post_rule"].
    @param doc Документ python-docx.
    @param spec Спецификация шаблона.
    @param result Аккумулятор статистики.
    @return None
    """
    if not spec.post_rules:
        return
    total = 0
    for paragraph in _iter_all_paragraphs(doc):
        nodes = list(paragraph._p.iter(qn("w:t")))  # noqa: SLF001 — текст из всех w:t абзаца
        if not nodes:
            continue
        text = "".join(node.text or "" for node in nodes)
        if not text:
            continue
        updated = text
        for pattern, replacement in spec.post_rules:
            updated, hits = re.subn(pattern, replacement, updated)
            total += hits
        if updated != text:
            _set_paragraph_xml_text(paragraph, updated)
    if total:
        result.counts["post_rule"] = result.counts.get("post_rule", 0) + total


def sanitize_one(spec: TemplateSpec, scrubber_factory, src_root: Path, out_root: Path,
                 extra_terms: Iterable[str]) -> FileResult:
    """Создаёт обезличенную копию одного шаблона и проверяет результат.

    @contract Оригинал в src_root не изменяется (только чтение).
    @pre spec.status == "ready" и source/target заполнены.
    @post файл в out_root существует; leftovers содержит остатки или пуст.
    @param spec описание шаблона.
    @param scrubber_factory callable(terms) -> TextScrubber.
    @param src_root корень templates_docx.
    @param out_root корень templates_clean.
    @param extra_terms внешние термины (локальный файл).
    @return результат обработки.
    """
    result = FileResult(spec=spec)
    if spec.status != "ready" or spec.target is None:
        return result
    if spec.source is None:
        # Готовый шаблон, собранный не из templates_docx (D09 из markdown-черновика):
        # НЕ перезаписываем (идемпотентность sha256), только проверяем остатки и плейсхолдеры.
        dst = out_root / spec.target
        if not dst.exists():
            result.error = f"готовый файл отсутствует: {spec.target}"
            return result
        return _verify_existing(dst, spec, result)
    src, dst = src_root / spec.source, out_root / spec.target
    if not src.exists():
        result.error = f"источник не найден: {spec.source}"
        return result
    return _transform(src, dst, spec, scrubber_factory, extra_terms, result)


def _verify_existing(dst: Path, spec: TemplateSpec, result: FileResult) -> FileResult:
    """Проверяет уже готовый docx (без перезаписи файла).

    @contract Файл не изменяется; result.leftovers/placeholders заполняются по его содержимому.
    @pre dst существует и является .docx.
    @post результат пригоден для registry_yaml/report без ошибок при чистом шаблоне.
    @param dst путь готового шаблона в templates_clean.
    @param spec спецификация шаблона.
    @param result аккумулятор.
    @return тот же result.
    """
    try:
        verify = Document(str(dst))
    except Exception as exc:  # noqa: BLE001
        result.error = f"{type(exc).__name__}: {exc}"
        return result
    paragraphs: list[str] = []
    for root in document_roots(verify):
        paragraphs.extend(collect_paragraph_texts(root))
    props_text = json.dumps({k: str(v) for k, v in _props(verify).items()}, ensure_ascii=False)
    result.leftovers = detect_leftovers(paragraphs, props_text)
    result.placeholders = sorted(set(re.findall(tp.PLACEHOLDER, "\n".join(paragraphs))))
    return result


def _transform(src: Path, dst: Path, spec: TemplateSpec, scrubber_factory,
               extra_terms: Iterable[str], result: FileResult) -> FileResult:
    """Выполняет санитайз файла и его проверку (выделено ради сложности).

    @contract result.error заполняется при любом исключении, файл не остаётся частичным.
    @pre src существует; dst — целевой путь.
    @post result.placeholders/leftovers заполнены по готовому файлу.
    @param src исходный .docx.
    @param dst целевой .docx.
    @param spec спецификация шаблона.
    @param scrubber_factory фабрика правил.
    @param extra_terms внешние термины.
    @param result аккумулятор.
    @return тот же result.
    """
    try:
        doc = Document(str(src))
        terms = list(extra_terms) + tp.discover_org_terms(
            "\n".join(collect_text(root) for root in document_roots(doc)))
        scrubber = scrubber_factory(terms)
        _apply_rules(doc, scrubber, result)
        _apply_post_rules(doc, spec, result)
        if spec.cleaner is not None:
            spec.cleaner(doc, result)
        dst.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(dst))
        for key, amount in scrub_package(dst, scrubber).items():
            result.counts[key] = result.counts.get(key, 0) + amount
    except Exception as exc:  # noqa: BLE001
        result.error = f"{type(exc).__name__}: {exc}"
        return result
    verify = Document(str(dst))
    paragraphs: list[str] = []
    for root in document_roots(verify):
        paragraphs.extend(collect_paragraph_texts(root))
    props_text = json.dumps({k: str(v) for k, v in _props(verify).items()}, ensure_ascii=False)
    result.leftovers = detect_leftovers(paragraphs, props_text)
    result.placeholders = sorted(set(re.findall(tp.PLACEHOLDER, "\n".join(paragraphs))))
    return result


def _props(doc) -> dict[str, object]:
    """Возвращает «читаемые» свойства документа для проверки.

    @contract Включает только непустые значения.
    @pre doc — python-docx Document.
    @post ключи соответствуют core properties.
    """
    props = doc.core_properties
    names = ("author", "last_modified_by", "title", "subject", "keywords",
             "comments", "category", "identifier", "version")
    return {name: getattr(props, name) for name in names if getattr(props, name)}


def registry_yaml(results: list[FileResult], specs: Iterable[TemplateSpec]) -> str:
    """Формирует REGISTRY.yaml по фактическим результатам обработки.

    @contract placeholders берутся из готовых файлов (что реально есть, а не что задумано);
              сериализация — yaml.safe_dump, поэтому «{{ORG}}» всегда в кавычках и
              yaml.safe_load() возвращает список словарей, а не flow-mapping.
    @pre results получены sanitize_one.
    @post реестр читается yaml.safe_load() без ConstructorError; status=missing сохранён.
    @param results результаты по готовым шаблонам.
    @param specs все спецификации (включая status=missing).
    @return текст реестра.
    @throws yaml.YAMLError если данные содержат несериализуемые типы (ошибка разработчика).
    """
    by_code = {res.spec.code: res for res in results}
    entries: list[dict[str, object]] = []
    for spec in specs:
        res = by_code.get(spec.code)
        placeholders = list(res.placeholders) if res else []
        status = spec.status if not (res and res.error) else "failed"
        entries.append({
            "code": spec.code,
            "title": spec.title,
            "source": spec.source,
            "file": spec.target,
            "version": VERSION,
            "status": status,
            "placeholders": placeholders,
            "notes": spec.notes,
        })
    body = yaml.safe_dump({"templates": entries}, allow_unicode=True, sort_keys=False,
                          default_flow_style=False, width=200)
    header = ("# MODULE: TemplatesCleanRegistry\n"
              "# Реестр канонических шаблонов GARANT MVP (генерируется tools/sanitize_templates.py).\n"
              "# placeholders — строки вида \"{{ORG}}\"; читать yaml.safe_load().\n"
              f"# version: {VERSION}\n")
    return header + body


def _report_head(ready: int, failed: int, extra_terms: int,
                 total: dict[str, int]) -> list[str]:
    """Формирует шапку отчёта и таблицу замен по типам.

    @contract Возвращает готовые строки markdown.
    @pre total получен суммированием counts по результатам.
    @post таблица отсортирована по убыванию количества.
    @param ready число успешно обработанных шаблонов.
    @param failed число ошибок.
    @param extra_terms число внешних терминов.
    @param total {правило: замен}.
    @return строки отчёта.
    """
    lines = ["# SANITIZE REPORT — templates_clean", "",
             f"Шаблонов обработано: **{ready}**; ошибок: **{failed}**; "
             f"внешних терминов из локального файла: **{extra_terms}**.", "",
             "## 1. Замены по типам (сумма по всем файлам)", "",
             "| Тип замены | Сколько |", "|---|---:|"]
    for key, amount in sorted(total.items(), key=lambda kv: -kv[1]):
        lines.append(f"| `{key}` | {amount} |")
    return lines


def _report_files(results: list[FileResult]) -> list[str]:
    """Формирует секцию «Файлы» с числом замен, склеек и списком плейсхолдеров.

    @contract Строки только для status=ready; ошибки показываются вместо файла.
    @pre results получены sanitize_one.
    @post список плейсхолдеров соответствует содержимому готового файла.
    @param results результаты обработки.
    @return строки отчёта.
    """
    lines = ["", "## 2. Файлы", "",
             "| Код | Файл | Замен | Склеек runs | Плейсхолдеры |", "|---|---|---:|---:|---|"]
    for res in results:
        if res.spec.status != "ready":
            continue
        if res.error:
            lines.append(f"| {res.spec.code} | — | 0 | 0 | ошибка: {res.error} |")
            continue
        lines.append(f"| {res.spec.code} | `{res.spec.target}` | {sum(res.counts.values())} | "
                     f"{res.collapsed} | {', '.join(res.placeholders)} |")
    return lines


def _report_acceptance(results: list[FileResult]) -> list[str]:
    """Формирует секцию приёмки: остатки в готовых файлах или подтверждение «0».

    @contract Секция всегда содержит итоговую фразу «Остатков не найдено…» либо находки.
    @pre results получены sanitize_one.
    @post для чистого прогона возвращается одна строка-подтверждение.
    @param results результаты обработки.
    @return строки отчёта.
    """
    lines = ["", "## 3. Приёмка (остатки в готовых файлах)", ""]
    leftovers = {r.spec.code: r.leftovers for r in results if r.leftovers}
    if not leftovers:
        lines.append("Остатков не найдено: ИНН/ОГРН/КПП, названия организаций, адреса, "
                     "телефоны/почты, ФИО, адресные прогоны, 1C-поля — 0 совпадений.")
        return lines
    for code, found in leftovers.items():
        for category, samples in found.items():
            lines.append(f"- **{code}** `{category}`: {len(samples)} шт. (маска: {samples[0]})")
    return lines


def _report_tail(results: list[FileResult], specs: Iterable[TemplateSpec]) -> list[str]:
    """Формирует секции «Коды реестра» и «Ограничения/блокеры».

    @contract Блокеры D09/D10 описываются явно, чтобы не было «молчаливого отсутствия».
    @pre results получены sanitize_one.
    @post список кодов совпадает со спецификациями.
    @param results результаты обработки.
    @param specs все спецификации.
    @return строки отчёта.
    """
    lines = ["", "## 4. Коды реестра", ""]
    for spec in specs:
        if spec.status == "ready":
            mark = "готов"
        elif spec.status == "service":
            mark = "**СЕРВИСНЫЙ ТЕКСТ** (service, не в клиентском ZIP)"
        else:
            mark = f"**НЕ ГОТОВ** ({spec.status})"
        lines.append(f"- `{spec.code}` — {spec.title} — {mark}")
    lines += ["", "## 5. Блокеры и ограничения", ""]
    for res in results:
        if res.error:
            lines.append(f"- `{res.spec.code}`: ошибка обработки — {res.error}")
    for spec in specs:
        if spec.status != "ready":
            lines.append(f"- `{spec.code}` — {spec.notes}")
    lines += [
        "- Нормативные ссылки (даты и номера ФЗ/ПП/приказов ФСТЭК) сохранены дословно — это "
        "проверяется callback-ами в `template_patterns._skip_npa_date/_skip_npa_number`.",
        "- Форматирование внутри параграфа может схлопнуться до первого run, если шаблон разорван "
        "между run-ами: число таких мест указано в колонке «Склеек runs».",
        "- Внешние термины (ФИО/аббревиатуры организаций) подаются локальным файлом, в репозиторий "
        "не попадают; в отчёте они не публикуются.",
        "- Состав АРМ и перечень СЗИ остаются в тексте как есть — их должен подставлять генератор "
        "(`{{ARM_LIST}}`), иначе шаблон описывает конкретного клиента.",
    ]
    return lines


def write_report(results: list[FileResult], specs: Iterable[TemplateSpec], dst: Path,
                 extra_terms: int) -> None:
    """Пишет SANITIZE_REPORT.md: сколько файлов, замен по типам, что не удалось.

    @contract В отчёт не попадают реальные названия организаций/ФИО (только маски и категории).
    @pre results получены sanitize_one.
    @post файл отчёта создан.
    @param results результаты обработки.
    @param specs все спецификации.
    @param dst путь отчёта.
    @param extra_terms сколько внешних терминов подгружено.
    """
    ready = [r for r in results if not r.error and r.spec.status == "ready"]
    failed = [r for r in results if r.error]
    total: dict[str, int] = {}
    for res in results:
        for key, amount in res.counts.items():
            total[key] = total.get(key, 0) + amount
    lines = _report_head(len(ready), len(failed), extra_terms, total)
    lines += _report_files(results)
    lines += _report_acceptance(results)
    lines += _report_tail(results, specs)
    io.open(dst, "w", encoding="utf-8").write("\n".join(lines) + "\n")


def _run_specs(args: argparse.Namespace) -> list[FileResult]:
    """Обрабатывает выбранные спецификации и пишет артефакты в --out.

    @contract Ничего не пишет в templates_docx.
    @pre args.src != args.out, args содержит src/out/only/extra-terms.
    @post REGISTRY.yaml и SANITIZE_REPORT.md обновлены.
    @param args разобранные аргументы CLI.
    @return результаты обработки.
    """
    extra = load_extra_terms(args.extra_terms)
    specs = [s for s in TEMPLATE_SPECS
             if s.status == "ready" and (not args.only or s.code in args.only)]
    results = [sanitize_one(spec, tp.TextScrubber, args.src, args.out, extra) for spec in specs]
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "REGISTRY.yaml").write_text(registry_yaml(results, TEMPLATE_SPECS), encoding="utf-8")
    write_report(results, TEMPLATE_SPECS, args.out / "SANITIZE_REPORT.md", len(extra))
    return results


def main(argv: list[str] | None = None) -> int:
    """CLI: санитайз всех спецификаций + реестр + отчёт.

    @contract Ничего не пишет в templates_docx; код возврата 0 только при 0 ошибок и 0 остатков.
    @pre Пути src/out не совпадают.
    @post templates_clean содержит .docx, REGISTRY.yaml, SANITIZE_REPORT.md.
    @param argv аргументы командной строки (None -> sys.argv).
    @return 0 — успех, 1 — есть ошибки/остатки.
    """
    args = _parse_args(argv)
    if args.src.resolve() == args.out.resolve():
        print("ОШИБКА: --src и --out совпадают; оригиналы менять нельзя")
        return 1
    if args.order_list:
        for spec in TEMPLATE_SPECS:
            print(f"{spec.code} | {spec.status:8s} | {spec.source or '—'} -> {spec.target or '—'}")
        return 0
    results = _run_specs(args)
    bad = _print_results(results)
    print(f"\nГотово: {len(results)} файлов, реестр и отчёт в {args.out}")
    return 1 if bad else 0


def _print_results(results: list[FileResult]) -> int:
    """Печатает итог по каждому шаблону и считает число проблемных.

    @contract Возвращает число файлов с ошибкой или остатками.
    @pre results получены sanitize_one.
    @post в stdout нет реальных реквизитов (только коды, счётчики и категории).
    @param results результаты обработки.
    @return число проблемных файлов.
    """
    bad = 0
    for res in results:
        if res.error:
            bad += 1
            print(f"FAIL {res.spec.code}: {res.error}")
            continue
        print(f"OK   {res.spec.code} -> {res.spec.target}: замен {sum(res.counts.values())}, "
              f"склеек {res.collapsed}, остатки {sorted(res.leftovers) or 'нет'}")
        bad += 1 if res.leftovers else 0
    return bad


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Разбирает аргументы CLI санитайзера.

    @contract Возвращает Namespace с полями src/out/only/extra_terms/order_list.
    @pre argv — список строк или None.
    @post значения по умолчанию указывают на каталоги проекта.
    @param argv аргументы командной строки.
    @return разобранные аргументы.
    """
    parser = argparse.ArgumentParser(description="Обезличивание .docx-шаблонов GARANT MVP")
    parser.add_argument("--src", type=Path, default=DEFAULT_SRC)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--only", action="append", default=None, help="коды шаблонов, напр. --only D03")
    parser.add_argument("--extra-terms", type=Path, default=None,
                        help="локальный файл терминов (не хранится в репозитории)")
    parser.add_argument("--order-list", action="store_true", help="показать план и выйти")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(main())
