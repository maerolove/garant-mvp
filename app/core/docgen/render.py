# MODULE: core.docgen.render
# PURPOSE: Подстановка плейсхолдеров {{...}} в DOCX через python-docx (тело, таблицы, колонтитулы, свойства).
# CONTRACT: Placeholder-ы ищутся по всем w:t с группировкой по ближайшему w:p (включая w:txbxContent),
#           поэтому разрыв {{NAME}} между runs обрабатывается корректно. Известные плейсхолдеры без
#           значения рендерятся прочерком «—» и возвращаются в unfilled; неизвестные {{FOO}} и
#           отсутствующие обязательные (ORG/ORG_SHORT/DATE/DOC_NO) -> missing_required/unknown
#           (DocGenService поднимает BuildFailed без частичного ZIP).
# DEPENDENCIES: python-docx (lxml), zipfile, io, xml.sax.saxutils
# GRACE-MARKUP: v21.0
"""Рендер одного DOCX: значения из org+answers+системных, fail-loud на неизвестных плейсхолдерах."""

from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final, Mapping
from xml.sax.saxutils import escape as xml_escape

import docx
from docx.oxml.ns import qn

EM_DASH: Final[str] = "—"
SKIP_MARKERS: Final[frozenset[str]] = frozenset({"-", "__ephemeral__"})
_REQUIRED: Final[frozenset[str]] = frozenset({"ORG", "ORG_SHORT", "DATE", "DOC_NO"})
_KNOWN: Final[frozenset[str]] = frozenset(
    {
        "ORG",
        "ORG_SHORT",
        "INN",
        "OGRN",
        "KPP",
        "ADDR",
        "CITY",
        "FIO",
        "DATE",
        "DOC_NO",
        "ARM_LIST",
        "OS_LIST",
        "PRICE",
        "PHONE",
        "EMAIL",
        "SITE",
        "SERIAL_NO",
        "LICENSE_NO",
        "ORG_ID",
    }
)
_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_]*)\s*\}\}")
_LEFTOVER_RE: Final[re.Pattern[str]] = re.compile(r"\{\{[^{}]{1,64}\}\}")
_XML_SPACE: Final[str] = "{http://www.w3.org/XML/1998/namespace}space"
_CORE_TEXT_FIELDS: Final[tuple[str, ...]] = (
    "author",
    "category",
    "comments",
    "content_status",
    "identifier",
    "keywords",
    "language",
    "last_modified_by",
    "subject",
    "title",
    "version",
)


class BuildFailed(RuntimeError):
    """
    @class BuildFailed
    @contract Сборка невозможна: нет шаблона, неизвестный плейсхолдер или нет обязательного значения.
    @dependencies нет
    @grace-markup v21.0
    """

    def __init__(self, missing: list[str] | tuple[str, ...]) -> None:
        unique = tuple(dict.fromkeys(str(item) for item in missing if str(item)))
        self.missing = unique
        detail = ", ".join(unique) if unique else "данных"
        super().__init__(f"BUILD_FAILED: не хватает {detail}")


@dataclass(frozen=True, slots=True)
class RenderOutcome:
    """
    @class RenderOutcome
    @contract Результат рендера одного DOCX: байты файла и списки незаполненных/неизвестных плейсхолдеров.
    @dependencies нет
    @grace-markup v21.0
    """

    content: bytes
    unfilled: tuple[str, ...]
    unknown: tuple[str, ...]
    missing_required: tuple[str, ...]


def _clean(value: object) -> str:
    """@contract Нормализует значение плейсхолдера: пустое и маркеры пропуска/эфемерного -> ''."""
    text = "" if value is None else str(value).strip()
    if not text or text in SKIP_MARKERS:
        return ""
    return text


def load_labels(scenario_path: Path) -> dict[str, str]:
    """
    @contract Собирает подписи вариантов ответов из сценария (для ARM_LIST).
    @pre scenario_path — JSON анкеты (152_ord.json).
    @post Словарь "question_id:value" -> label; при отсутствии/ошибке файла — пустой словарь.
    @param scenario_path Путь к сценарию.
    @return dict[str, str]
    @belief [INVARIANT] тексты подписей не дублируются в коде — берутся из JSON сценария.
    """
    try:
        raw = json.loads(Path(scenario_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    items = raw.get("questions", {}).get("items", []) if isinstance(raw, dict) else []
    labels: dict[str, str] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        for option in item.get("options") or []:
            if isinstance(option, dict) and option.get("value") and option.get("label"):
                labels[f"{item['id']}:{option['value']}"] = str(option["label"])
    return labels


def os_label(os_value: object, labels: Mapping[str, str] | None = None) -> str:
    """
    @contract Человекочитаемая подпись ОС из ответа os (для {{OS_LIST}}, ARM_LIST и README).
    @pre os_value — код ответа (win7/win10/win11/linux/astra/mixed), '-'/'__ephemeral__'/None -> ''.
    @post windows/linux/astra -> label из сценария (os:*); mixed -> «Windows / Linux (смешанно)»;
          пустое значение -> ''. Значение не выдумывается при отсутствии ответа.
    @param os_value Значение ответа os.
    @param labels Подписи вариантов из сценария (load_labels).
    @return str
    @belief [INVARIANT] mixed всегда читается как «Windows / Linux (смешанно)» даже без labels.
    """
    value = _clean(os_value)
    if not value:
        return ""
    if value == "mixed":
        return "Windows / Linux (смешанно)"
    return (labels or {}).get(f"os:{value}", value)


def _arm_list(answers: Mapping[str, str], labels: Mapping[str, str]) -> str:
    """
    @contract Человекочитаемый перечень АРМ из ответов (число, назначение, ОС).
    @pre answers — allowlist-ответы анкеты.
    @post Строка вида «6–20; назначение: учебный процесс; ОС: Windows 10» либо '' (если ответов нет).
    @param answers Ответы анкеты.
    @param labels Подписи вариантов из сценария.
    @return str
    @belief [INVARIANT] подписи берутся из сценария с фолбэком на код значения; mixed -> «Windows / Linux (смешанно)».
    """
    parts: list[str] = []
    count = _clean(answers.get("arm_count"))
    if count:
        parts.append(labels.get(f"arm_count:{count}", count))
    purpose = _clean(answers.get("arm_purpose"))
    if purpose:
        parts.append(f"назначение: {labels.get(f'arm_purpose:{purpose}', purpose)}")
    os_text = os_label(answers.get("os"), labels)
    if os_text:
        parts.append(f"ОС: {os_text}")
    return "; ".join(parts)


def resolve_values(
    org: Mapping[str, Any],
    answers: Mapping[str, str],
    *,
    price: str | None = None,
    today: date | None = None,
    doc_no: str = "1",
    labels: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """
    @contract Строит карту значений для плейсхолдеров из org + answers + системных.
    @pre org — публичные поля организации (name_full/name_short/inn/ogrn/kpp/address);
         answers — allowlist-ответы; price — из tariffs.yaml (None -> не подставляется).
    @post В словаре только непустые значения; '-' и '__ephemeral__' трактуются как отсутствие.
          OS_LIST — подпись ОС (mixed -> «Windows / Linux (смешанно)»); без ответа os ключа нет
          (известный плейсхолдер -> «—» + unfilled, не BuildFailed).
    @param org Публичные реквизиты организации.
    @param answers Ответы анкеты.
    @param price Цена из tariffs.yaml (строка) или None.
    @param today Дата документа (None -> сегодня).
    @param doc_no Номер документа.
    @param labels Подписи вариантов из сценария.
    @return dict[str, str]
    @belief [INVARIANT] ПДн не запрашиваются: FIO/PHONE/SITE/SERIAL_NO остаются пустыми (-> «—»).
    @belief [INVARIANT: price_source] цена берётся только из tariffs.yaml, не выдумывается.
    """
    org = dict(org or {})
    answers = dict(answers or {})
    label_map = labels or {}
    name_full = _clean(org.get("name_full"))
    name_short = _clean(org.get("name_short"))
    values: dict[str, str] = {}
    if name_full or name_short:
        values["ORG"] = name_full or name_short
        values["ORG_SHORT"] = name_short or name_full
    for key, field in (("INN", "inn"), ("OGRN", "ogrn"), ("KPP", "kpp"), ("ADDR", "address")):
        value = _clean(org.get(field))
        if value:
            values[key] = value
    # {{CITY}} — город из реквизитов организации (ORG.city, иначе region); при отсутствии — «—» + unfilled.
    city = _clean(org.get("city")) or _clean(org.get("region"))
    if city:
        values["CITY"] = city
    values["DATE"] = (today or date.today()).strftime("%d.%m.%Y")
    values["DOC_NO"] = _clean(doc_no) or "1"
    arms = _arm_list(answers, label_map)
    if arms:
        values["ARM_LIST"] = arms
    os_text = os_label(answers.get("os"), label_map)
    if os_text:
        values["OS_LIST"] = os_text
    license_no = _clean(answers.get("fstek_number"))
    if license_no:
        values["LICENSE_NO"] = license_no
    email = _clean(answers.get("email_kp"))
    if email:
        values["EMAIL"] = email
    price_text = _clean(price)
    if price_text:
        values["PRICE"] = price_text
    return values


class _Collector:
    """
    @class _Collector
    @contract Копилка исходов подстановки: незаполненные, неизвестные и обязательные плейсхолдеры.
    @dependencies нет
    @grace-markup v21.0
    """

    def __init__(self) -> None:
        self.unfilled: set[str] = set()
        self.unknown: set[str] = set()
        self.missing_required: set[str] = set()

    def substitute(self, text: str, values: Mapping[str, str], *, xml: bool = False) -> str:
        """
        @contract Заменяет {{NAME}} в строке по карте значений.
        @pre text — сырой текст абзаца или XML-части.
        @post Значение -> подстановка (с XML-экранированием при xml=True); известный без значения ->
              «—» + unfilled; обязательный без значения -> missing_required (текст не меняется);
              неизвестный -> unknown (текст не меняется).
        @param text Исходный текст.
        @param values Карта значений.
        @param xml Экранировать ли значения как XML-текст.
        @return str
        @belief [INVARIANT: no_invented_values] отсутствующее значение никогда не заменяется догадкой.
        """
        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            raw = values.get(name)
            if raw:
                return xml_escape(raw) if xml else raw
            token = "{{%s}}" % name
            if name in _REQUIRED:
                self.missing_required.add(token)
                return match.group(0)
            if name in _KNOWN:
                self.unfilled.add(token)
                return EM_DASH
            self.unknown.add(token)
            return match.group(0)

        return _PLACEHOLDER_RE.sub(replace, text)


def _owning_paragraph(element: Any) -> Any:
    """@contract Ближайший предок w:p для w:t (включая абзацы внутри w:txbxContent)."""
    parent = element.getparent()
    while parent is not None:
        if parent.tag == qn("w:p"):
            return parent
        parent = parent.getparent()
    return None


def _replace_in_element(root: Any, collector: _Collector, values: Mapping[str, str]) -> None:
    """
    @contract Подставляет плейсхолдеры во всех абзацах XML-части (тело, таблицы, колонтитулы, textbox).
    @pre root — корневой lxml-элемент части DOCX (document/header/footer/...).
    @post Текст абзаца с {{...}} переписывается в первый w:t, остальные w:t очищаются
          (разрыв плейсхолдера между runs склеивается); форматирование первого run сохраняется.
    @param root Корень XML-части.
    @param collector Копилка исходов.
    @param values Карта значений.
    @return None
    @belief [INVARIANT] абзацы без '{{' не изменяются (быстрый путь, не трогаем форматирование).
    @belief [INVARIANT: stable_group_keys] ключ группы — сам lxml-элемент абзаца (или w:t при
            отсутствии w:p-владельца), а не id(): словарь держит сильную ссылку на прокси абзаца до
            конца группировки, поэтому один абзац = одна группа и адрес прокси не переиспользуется
            (иначе w:t разных абзацев склеивались бы в первом w:t и второй абзац терял текст).
    """
    groups: dict[Any, list[Any]] = {}
    for node in root.iter(qn("w:t")):
        owner = _owning_paragraph(node)
        key = owner if owner is not None else node
        groups.setdefault(key, []).append(node)
    for key, nodes in groups.items():
        joined = "".join(node.text or "" for node in nodes)
        if "{{" not in joined:
            continue
        replaced = collector.substitute(joined, values)
        if replaced == joined:
            continue
        nodes[0].text = replaced
        if replaced != replaced.strip():
            nodes[0].set(_XML_SPACE, "preserve")
        for extra in nodes[1:]:
            extra.text = ""


def _replace_core_properties(document: Any, collector: _Collector, values: Mapping[str, str]) -> None:
    """
    @contract Подставляет плейсхолдеры в строковые свойства документа (core.xml).
    @pre document — открытый python-docx Document.
    @post Строковые поля core_properties с '{{' обновлены; остальные не тронуты.
    @param document Документ python-docx.
    @param collector Копилка исходов.
    @param values Карта значений.
    @return None
    """
    props = document.core_properties
    for field in _CORE_TEXT_FIELDS:
        current = getattr(props, field, None)
        if isinstance(current, str) and "{{" in current:
            setattr(props, field, collector.substitute(current, values))


def _replace_raw_docprops(document: Any, collector: _Collector, values: Mapping[str, str]) -> None:
    """
    @contract Подставляет плейсхолдеры в raw-XML части docProps (app.xml: <Company>{{ORG}}</Company>, custom.xml).
    @pre Части /docProps/*.xml без lxml-элемента лежат в пакете как bytes.
    @post Значения экранируются как XML-текст; часть переписывается только при наличии '{{'.
    @param document Документ python-docx.
    @param collector Копилка исходов.
    @param values Карта значений.
    @return None
    @belief [INVARIANT] в docProps/app.xml не остаётся {{ORG}}: иначе grep по XML даст остаток.
    """
    for part in document.part.package.iter_parts():
        partname = str(part.partname)
        if not partname.startswith("/docProps/") or getattr(part, "element", None) is not None:
            continue
        if not hasattr(part, "_blob"):
            continue
        try:
            text = part.blob.decode("utf-8")
        except (UnicodeDecodeError, AttributeError):
            continue
        if "{{" not in text:
            continue
        replaced = collector.substitute(text, values, xml=True)
        if replaced != text:
            part._blob = replaced.encode("utf-8")


def _scan_leftovers(content: bytes) -> tuple[str, ...]:
    """
    @contract Контрольный скан всех XML-частей готового DOCX на остатки {{...}}.
    @pre content — байты сохранённого DOCX.
    @post Возвращает отсортированный список найденных токенов (должен быть пустым).
    @param content Байты DOCX.
    @return tuple[str, ...]
    @belief [INVARIANT: zero_unresolved] в ZIP не попадает документ с незамещённым плейсхолдером.
    """
    leftovers: set[str] = set()
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        for name in archive.namelist():
            if not name.endswith(".xml"):
                continue
            xml_text = archive.read(name).decode("utf-8", errors="ignore")
            if "{{" not in xml_text:
                continue
            for match in _LEFTOVER_RE.finditer(xml_text):
                leftovers.add(match.group(0))
    return tuple(sorted(leftovers))


def render_docx(template_path: Path, values: Mapping[str, str]) -> RenderOutcome:
    """
    @contract Открывает шаблон DOCX, подставляет значения и возвращает байты результата.
    @pre template_path — существующий очищенный шаблон из templates_clean; values — карта значений.
    @post Все части (body/таблицы/колонтитулы/textbox/docProps/core props) обновлены;
          результат проверен контрольным сканом на остатки '{{'.
    @param template_path Путь к шаблону.
    @param values Карта значений плейсхолдеров.
    @return RenderOutcome (content, unfilled, unknown, missing_required)
    @throws FileNotFoundError если файл шаблона отсутствует (DocGenService превращает в BuildFailed).
    @throws docx.opc.exceptions.PackageNotFoundError если файл не является DOCX.
    @belief [INVARIANT] исходный шаблон на диске не изменяется — рендер только в памяти.
    """
    path = Path(template_path)
    if not path.is_file():
        raise FileNotFoundError(str(path))
    collector = _Collector()
    document = docx.Document(str(path))
    for part in document.part.package.iter_parts():
        partname = str(part.partname)
        element = getattr(part, "element", None)
        if element is not None and partname.startswith("/word/"):
            _replace_in_element(element, collector, values)
    _replace_core_properties(document, collector, values)
    _replace_raw_docprops(document, collector, values)
    buffer = io.BytesIO()
    document.save(buffer)
    content = buffer.getvalue()
    leftovers = _scan_leftovers(content)
    if leftovers:
        collector.unknown.update(leftovers)
    return RenderOutcome(
        content=content,
        unfilled=tuple(sorted(collector.unfilled)),
        unknown=tuple(sorted(collector.unknown)),
        missing_required=tuple(sorted(collector.missing_required)),
    )
