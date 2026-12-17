# MODULE: TemplatePatterns
# PURPOSE: Единый набор правил обезличивания и детекции реквизитов для .docx-шаблонов GARANT MVP.
# CONTRACT: PATTERN_RULES применяется по порядку и идемпотентен; DETECT_RULES ловит ровно то,
#           что PATTERN_RULES обязан убрать (плюс «висячие» 1C-поля). Правила не меняют
#           нормативные ссылки (даты/номера НПА) — это проверяется callback-ами.
# DEPENDENCIES: только stdlib (re) + вызывающий код даёт текст параграфа.
# GRACE-MARKUP: v21.0
"""Правила обезличивания и проверки шаблонов.

Модуль сознательно не знает про python-docx: он работает с текстом параграфа.
Это позволяет применить один и тот же набор правил и к .docx (санитайз), и к
готовым файлам (проверка), и к свойствам документа.
"""

from __future__ import annotations

import re
from typing import Callable, Final, Iterable, Match

PLACEHOLDER: Final[str] = r"\{\{[A-Z][A-Z0-9_]{1,24}\}\}"

# Организационно-правовые формы: порядок в альтернативе — от длинных к коротким,
# иначе «АО» съест «ПАО», а «ООО» не соберётся целиком.
ORG_PREFIX: Final[str] = (
    r"(?:АНОО|АНО|АО|ГАОУ|ГАПОУ|ГАУ|ГБДОУ|ГБНОУ|ГБОУ|ГБПОУ|ГБУ|ГКОУ|ГКУ|ГУП|ЗАО|ИП"
    r"|МАДОУ|МАОУ|МБДОУ|МБОУ|МБУ|МКОУ|МУП|НОУ|ОАО|ООО|ПАО|ФГАОУ|ФГБНУ|ФГБОУ|ФГБУ|ФГУП|ФГУ|ЧОУ|ЧУ)"
)
ORG_FORM_TAIL: Final[str] = r"(?:ДПО|ВО|СПО|НПО|ДО|ОО|ПО|СОШ|ОШ|ДОУ|лицей|гимнази)"

# Аббревиатуры, которые НЕ являются идентификатором организации. Нужны, чтобы
# «(далее – ОИ)» не превращалось в плейсхолдер организации.
GENERIC_ABBR: Final[frozenset[str]] = frozenset({
    "АРМ", "АС", "ВТСС", "ЕТК", "ЗИС", "ЗТС", "ИБ", "ИС", "ИТ", "КЗ", "КИИ", "КП",
    "ЛВС", "НПА", "НСД", "ОИ", "ОПС", "ОС", "ОТСС", "ПДн", "ПК", "ПО", "РФ", "САВЗ",
    "СВТ", "СЗИ", "СПО", "ТЗ", "УКФ", "УПД", "ФИО", "ФИС", "ФРДО", "ЭЦМ", "ЭЦП",
    "ИСПДн", "ИСПДН", "АСУБП", "ПД", "ДПО", "СПО", "ВО", "ГИА", "ВШМ", "ОО",
})

# Маркеры денежных сумм: нужен либо разрядный пробел, либо знак валюты, либо
# целый параграф из одного числа (ячейка таблицы) — иначе «ст. 346.11» станет суммой.
MONEY_RULES: Final[tuple[tuple[str, str], ...]] = (
    ("money_cell", r"\A\s*\d{1,9}(?:[ \u00a0]\d{3})*[.,]\d{2}\s*\Z"),
    ("money_group", r"(?<![\d.,])\d{1,3}(?:[ \u00a0]\d{3})+[.,]\d{2}(?![\d])"),
    ("money_cur", r"(?<![\d.,])\d{1,6}[.,]\d{2}(?=\s*(?:₽|руб))"),
)


MONTHS: Final[str] = (r"(?:январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр"
                      r"|ноябр|декабр)")

# Признаки нормативного акта в тексте перед датой/номером: «Федерального закона от …»,
# «ПП РФ от …», «приказа ФСТЭК России от …», «письма Рособрнадзора № …».
NPA_KEYWORDS: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:закон\w*|постановлени\w*|приказ\w*\s+(?:ФСТЭК|ФСБ|Мин\w*|Рособрнадзор|РФ)"
    r"|письм\w*|кодекс|КоАП|ГК\s+РФ|НК\s+РФ|стат\w*|пункт\w*|приложени\w*|ПП\s+РФ"
    r"|ФЗ\s*(?:РФ)?|Федеральн\w+|Распоряжени\w+)"
)
NPA_DATE_BEFORE: Final[re.Pattern[str]] = re.compile(
    rf"(?i)(?:\bот\s*|\bот\u00a0)\s*(?:\d{{2}}\.\d{{2}}\.\d{{4}}|\d{{1,2}}\s+{MONTHS}[а-яё]*\s+\d{{4}})?"
    rf"\s*$"
)
# «№ 07-407 от 02.03.2017» — номер, который остался цифровым, значит это ссылка на акт.
DOCNO_BEFORE_DATE: Final[re.Pattern[str]] = re.compile(r"(?i)№\s*\d[\w\-/.]*\s*от\s*$")


def _skip_npa_date(match: Match[str]) -> str:
    """Оставляет нетронутыми даты нормативных актов: «... от 27.07.2006 № 152-ФЗ».

    @contract Дата документа заменяется на {{DATE}}, дата НПА — нет.
    @pre match получен по правилу даты (числовой или словесной).
    @post при срабатывании возвращается исходная подстрока.
    @belief [INVARIANT] юридические ссылки в шаблонах остаются дословными.
    """
    text = match.string
    prefix = text[max(0, match.start() - 96):match.start()]
    if NPA_DATE_BEFORE.search(prefix) and NPA_KEYWORDS.search(prefix):
        return match.group(0)
    if DOCNO_BEFORE_DATE.search(prefix):
        return match.group(0)
    return "{{DATE}}"


def _skip_npa_number(match: Match[str]) -> str:
    """Заменяет номер документа на {{DOC_NO}}, но не номер закона/постановления.

    @contract Номера НПА («№ 152-ФЗ», «ПП РФ от 26.08.2013 № 729») не меняются.
    @pre match получен по правилу «№ <число>».
    @post при срабатывании возвращается исходная подстрока.
    @belief [INVARIANT] конструкция «от <дата> № <число>» всегда считается ссылкой на НПА.
    """
    text = match.string
    prefix = text[max(0, match.start() - 96):match.start()]
    tail = text[match.end():match.end() + 8]
    law_after = re.match(r"(?i)\s*-\s*(?:ФЗ|РФ|[А-ЯA-Z]{2,4}\b)", tail)
    if NPA_KEYWORDS.search(prefix) or law_after or NPA_DATE_BEFORE.search(prefix):
        return match.group(0)
    return f"{match.group('sign')} {{{{DOC_NO}}}}"


# Базовые правила «текст -> плейсхолдер». Порядок КРИТИЧЕН: сначала контекстные
# (labels), потом «голые» номера, потом ФИО/даты, потом адреса и суммы.
# Номера документов идут ДО дат, чтобы «Приказ № 07-407 (документ) от 02.03.2017»
# превращался в «{{DOC_NO}} от {{DATE}}» парой, а не наполовину.
BASE_RULES: Final[tuple[tuple[str, str, str], ...]] = (
    ("merge_company_uf", r"\{ompanyUf[A-Za-z]*\d{4,}\}", "{{ORG_ID}}"),
    ("merge_company_full", r"\{CompanyRequisiteRqCompanyFullName\}", "{{ORG}}"),
    ("merge_company_short", r"\{CompanyRequisiteRqCompanyName\}", "{{ORG_SHORT}}"),
    ("merge_director", r"\{CompanyRequisiteRqDirector[^}\n]*\}", "{{FIO}}"),
    ("merge_addr", r"\{CompanyRequisiteRqAddr[^}\n]*\}", "{{ADDR}}"),
    ("merge_docno", r"\{DocumentNumber\}", "{{DOC_NO}}"),
    ("merge_date", r"\{DocumentCreateTime[^}\n]*\}", "{{DATE}}"),
    # Организации: сначала в кавычках (полное имя обрезается кавычкой). Между ОПФ и
    # кавычкой допускаем форму («ДПО») и 1–2 коротких капс-токена («АО КБ "…"»).
    ("org_quoted",
     rf"(?<![А-ЯЁA-Z]){ORG_PREFIX}(?:\s*(?:{ORG_FORM_TAIL}|[А-ЯЁ]{{2,5}})){{0,2}}\s*"
     r"[«\"“][^»\"”\n]{1,150}[»\"”]",
     "{{ORG}}"),
    ("org_legal_form",
     r"(?<![А-ЯЁ])(?:ОБЩЕСТВО\s+С\s+ОГРАНИЧЕННОЙ\s+ОТВЕТСТВЕННОСТЬЮ"
     r"|АВТОНОМНАЯ\s+НЕКОММЕРЧЕСКАЯ\s+ОРГАНИЗАЦИЯ)"
     r"\s*[«\"“][^»\"”\n]{1,150}[»\"”]",
     "{{ORG}}"),
    # Государственные формы без кавычек: «ФГБУ ЦИТИС», «ГБУЗ ПКГБ».
    ("org_state_unquoted",
     r"(?<![А-ЯЁA-Z])(?:ФГБУ|ФГАОУ|ФГБОУ|ФГБНУ|ГБУ|ГКУ|МБУ|ГАУ)\s+"
     r"[А-ЯЁ][А-ЯЁ0-9\-]{2,30}(?:\s+[А-ЯЁ][А-ЯЁ0-9\-]{2,30}){0,4}",
     "{{ORG}}"),
    # Реквизиты по подписи (порядок: редкие 20-значные счета раньше прочих).
    ("bik_label", r"(?i)\b(БИК)\s*[:№]?\s*\d{9}(?!\d)", r"\1 {{BIK}}"),
    ("acc_label", r"(?i)\b((?:р/с|к/с|расч[её]тн\w*\s+сч[её]т))\s*[:№]?\s*\d{20}(?!\d)",
     r"\1 {{ACC}}"),
    ("inn_label", r"(?i)\b(ИНН)\s*[:№]?\s*(?:\d{10}|\d{12})(?!\d)", r"\1 {{INN}}"),
    ("ogrn_label", r"(?i)\b(ОГРНИП|ОГРН)\s*[:№]?\s*(?:\d{13}|\d{15})(?!\d)", r"\1 {{OGRN}}"),
    ("kpp_label", r"(?i)\b(КПП)\s*[:№]?\s*\d{9}(?!\d)", r"\1 {{KPP}}"),
    ("inn_bare", r"(?<!\d)(?:\d{10}|\d{12})(?!\d)", "{{INN}}"),
    ("ogrn_bare", r"(?<!\d)(?:\d{13}|\d{15})(?!\d)", "{{OGRN}}"),
    ("kpp_bare", r"(?<!\d)\d{4}[0-9А-ЯA-Z]{2}\d{3}(?!\d)", "{{KPP}}"),
    ("docno_keyword",
     r"(?i)(?P<kw>Протокол\w*|Приказ\w*|Договор\w*|Акт\w*|Заявк\w*|Сч[её]т\w*)\s*(?:№|N)\s*"
     r"[0-9][0-9A-Za-zА-Яа-я\-/.]{0,24}",
     "{{DOCNO_KW}}"),
    ("docno_bare", r"(?P<sign>№|N)\s*(?P<num>\d{1,6})(?![\d\-/])", "{{DOC_NO}}"),
    ("phone_full",
     r"(?<![\d])(?:\+7|8)\s*[\-\(]?\s*\d{3}\s*[\-\)]?\s*\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?![\d])",
     "{{PHONE}}"),
    ("phone_local", r"(?<![\d\-])\d{3}[\s\-]\d{2}[\s\-]\d{2}(?![\d])", "{{PHONE}}"),
    ("email", r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,64}\.[A-Za-z]{2,10}", "{{EMAIL}}"),
    ("site", r"(?i)(?<![A-Za-z0-9.\-])[a-z0-9][a-z0-9\-]{2,40}\.(?:pro|ru|com|net|org|io)\b",
     "{{SITE}}"),
    # ФИО: сначала «ФАМИЛИЯ И. О.» (в т.ч. капсом), затем полное ФИО по отчеству.
    ("fio_initial_caps", r"(?<![А-ЯЁа-яё])[А-ЯЁ][А-ЯЁ\-]{2,22}\s+[А-ЯЁ]\.\s?[А-ЯЁ]\.",
     "{{FIO}}"),
    ("fio_initials", r"(?<![А-ЯЁа-яё])[А-ЯЁ][А-ЯЁа-яё\-]{2,22}\s+[А-ЯЁ]\.\s?[А-ЯЁ]\.", "{{FIO}}"),
    ("date_numeric", r"(?<!\d)\d{2}\.\d{2}\.\d{4}(?!\d)", _skip_npa_date),
    ("date_verbal",
     r"(?<!\d)\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября"
     r"|октября|ноября|декабря)\s+\d{4}\s*(?:г\.|года)?",
     _skip_npa_date),
    ("license_key", r"(?<![\w\-])\d{5}-\d{5}-\d{5}-[A-Z0-9]{5}(?![\w\-])", "{{LICENSE_NO}}"),
    ("serial_alnum", r"(?<![\w\-])\d{6}[A-Z0-9]{5,12}(?![\w\-])", "{{SERIAL_NO}}"),
)

FIO_FULL_RE: Final[str] = (
    r"(?<![А-ЯЁа-яё])[А-ЯЁ][А-ЯЁа-яё\-]{2,22}\s+[А-ЯЁ][А-ЯЁа-яё\-]{2,22}\s+"
    r"[А-ЯЁ][А-ЯЁа-яё\-]{2,22}(?:ОВИЧ|ЕВИЧ|ЬЕВИЧ|ОВНА|ЕВНА|ИЧНА)"
)
DOCNO_BARE_RE: Final[str] = r"(?P<sign>№|N)\s*(?P<num>\d{1,6})(?![\d\-/])"

# Сегмент адреса: улица, дом, корпус, квартира, город, область, индекс.
# (?i) — потому что клиенты пишут и «Г.МОСКВА», и «г. Москва»; границы (?<!...) не дают
# принять «АУЛ» за «УЛ», а «модуль» — за улицу.
ADDR_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(
    r"""^\s*(?:
        (?<![А-ЯЁA-Za-z])[^,;\n]{0,120}?
        (?<![А-ЯЁA-Za-z])(?:УЛИЦА|УЛ|ПРОСПЕКТ|ПР-КТ|ПР-Т|ПЕРЕУЛОК|ПЕР|ШОССЕ|БУЛЬВАР|Б-Р
           |НАБЕРЕЖНАЯ|НАБ|ПЛОЩАДЬ|ПЛ|ПРОЕЗД|ТУПИК|ТЕР|ТЕРРИТОРИЯ|КИЛОМЕТР|КМ|МИКРОРАЙОН|МКР)
        \.?(?![А-ЯЁA-Za-z])
      | (?<![А-ЯЁA-Za-z])(?:ДОМ|Д|КОРПУС|КОРП|К|КВАРТИРА|КВ|ПОМЕЩЕНИЕ|ПОМЕЩ|ПОМ|ОФИС|ОФ
           |СТРОЕНИЕ|СТР|ЭТАЖ|ЭТ|ЛИТЕРА|ЛИТ)\.?\s*\d+[А-ЯЁA-Z]?
      | (?<![А-ЯЁA-Za-z])(?:ГОРОД|Г|ПОСЕЛОК|ПОС|ПОСЁЛОК|ДЕРЕВНЯ|ДЕР|СЕЛО|С)\.?
        \s*[А-ЯЁA-Z][А-ЯЁA-Zа-яё\-]{1,40}
      | (?:[А-ЯЁA-Z]{3,}\s+){0,4}(?:ОБЛАСТЬ|КРАЙ|РАЙОН|ОКРУГ|АВТОНОМНЫЙ\s+ОКРУГ)
        (?:\s+[А-ЯЁA-Z][А-ЯЁA-Zа-яё\-. ]{1,40})?
      | (?:РОССИЯ|РОССИЙСКАЯ\s+ФЕДЕРАЦИЯ|РФ)
      | \d{6}\.?
    )\s*$""",
    re.VERBOSE | re.IGNORECASE,
)

# Маркер адреса перед улицей: «по адресу:», «адрес:» — сам оборот в шаблоне полезно сохранить.
ADDR_MARKER_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:по\s+адресу|адрес[а-яё]*|расположенн[а-яё]*)\s*:\s*"
)

# Правила ДЕТЕКЦИИ для check_templates_clean.py. Применяются К КАЖДОМУ АБЗАЦУ
# отдельно (иначе «20__ г.» + следующий абзац дают ложное «г. Следующее»).
DETECT_RULES: Final[tuple[tuple[str, str], ...]] = (
    ("inn", r"(?i)\bИНН\b\s*[:№]?\s*(?:\d{10}|\d{12})|(?<!\d)(?:\d{10}|\d{12})(?!\d)"),
    ("ogrn", r"(?i)\bОГРН(?:ИП)?\b\s*[:№]?\s*(?:\d{13}|\d{15})|(?<!\d)(?:\d{13}|\d{15})(?!\d)"),
    ("kpp", r"(?i)\bКПП\b\s*[:№]?\s*\d{9}|(?<!\d)\d{4}[0-9А-ЯA-Z]{2}\d{3}(?!\d)"),
    ("org", rf"(?<![А-ЯЁA-Z]){ORG_PREFIX}(?![А-ЯЁA-Z])"),
    ("org_caps_name", r"(?<![А-ЯЁ])(?:ОБЩЕСТВО\s+С\s+ОГРАНИЧЕННОЙ|АВТОНОМНАЯ\s+НЕКОММЕРЧЕСКАЯ)"),
    ("phone", r"(?<![\d])(?:\+7|8)\s*[\-\(]?\s*\d{3}\s*[\-\)]?\s*\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?![\d])"),
    ("phone_local", r"(?<![\d\-])\d{3}[\s\-]\d{2}[\s\-]\d{2}(?![\d])"),
    ("email", r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,64}\.[A-Za-z]{2,10}"),
    ("site", r"(?i)(?<![A-Za-z0-9.\-])[a-z0-9][a-z0-9\-]{2,40}\.(?:pro|ru|com|net|org|io)\b"),
    ("fio", r"(?<![А-ЯЁа-яё])[А-ЯЁ][А-ЯЁа-яё\-]{2,22}\s+[А-ЯЁ]\.\s?[А-ЯЁ]\."),
    ("fio_full", FIO_FULL_RE),
    ("addr_street", r"(?i)(?<![А-ЯЁA-Za-z])(?:УЛ\.|УЛИЦА|ПР-КТ|ПРОСПЕКТ|ПЕРЕУЛОК|ШОССЕ|БУЛЬВАР"
                    r"|НАБЕРЕЖНАЯ)(?![А-ЯЁA-Za-z])"),
    # Готовые плейсхолдеры {{ORG}} не должны считаться «висячим» 1C-полем.
    ("merge_field", r"(?<!\{)\{[A-Za-z][A-Za-z0-9_~=#\s.]{3,80}\}(?!\})"),
)

HARD_CATEGORIES: Final[frozenset[str]] = frozenset({
    "inn", "ogrn", "kpp", "org", "org_caps_name", "phone", "phone_local", "email",
    "site", "fio", "fio_full", "addr_street", "addr_run", "merge_field",
})

DALE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<name>[А-ЯЁ][А-ЯЁ\-\s.]{3,120}?)\s*\(\s*(?:далее|именуем\w*)[^()]{0,12}?"
    r"[–—-]\s*(?P<abbr>[А-ЯЁ][А-ЯЁ\-]{1,11})\s*\)"
)
ORG_CONTEXT_RE: Final[re.Pattern[str]] = re.compile(
    # (?i:…) — только для ключевого слова («организации»/«Организации»); сам идентификатор
    # обязан быть капсом, иначе «за организацию обработки» станет {{ORG}}.
    r"(?i:организаци\w*|учреждени\w*|оператор\w*)\s+(?:[«\"]?)(?P<tok>[А-ЯЁ][А-ЯЁ\-]{2,11})\b"
)


def mask(text: str, keep: int = 2) -> str:
    """Маскирует значение для логов и отчётов: «ГАРАНТ» -> «ГА*****».

    @contract Возвращает строку той же длины (кроме коротких), без середины.
    @pre text is not None.
    @post len(result) == len(text) для len(text) > 2*keep, иначе звёзды.
    @belief [INVARIANT] реальные названия не попадают в stdout/отчёт.
    """
    if len(text) <= 2 * keep:
        return "*" * len(text)
    return text[:keep] + "*" * (len(text) - 2 * keep) + text[-keep:]


def _address_run_spans(text: str) -> list[tuple[int, int]]:
    """Находит символьные интервалы адресных прогонов (2+ сегмента подряд).

    @contract Возвращает интервалы в исходной строке, не пересекающиеся между собой.
    @pre text — текст одного параграфа.
    @post интервалы отсортированы по возрастанию начала.
    @param text исходный текст.
    @return список (start, end).
    """
    parts = re.split(r"(,\s*)", text)
    segments = parts[0::2]
    positions: list[tuple[int, int]] = []
    cursor = 0
    for index, part in enumerate(parts):
        if index % 2 == 0:
            positions.append((cursor, cursor + len(part)))
        cursor += len(part)
    # Хвостовая пунктуация («119361;») не должна мешать распознаванию сегмента.
    flags = [bool(ADDR_SEGMENT_RE.match(re.sub(r"[.;:]+$", "", segment))) for segment in segments]
    if sum(flags) < 2:
        return []
    runs: list[tuple[int, int]] = []
    index = 0
    while index < len(segments):
        if flags[index]:
            last = index
            while last + 1 < len(segments) and flags[last + 1]:
                last += 1
            if last - index + 1 >= 2:
                runs.append((_trim_address_marker(text, positions[index][0],
                                                  positions[index][1]), positions[last][1]))
                index = last + 1
                continue
        index += 1
    return runs


def _trim_address_marker(text: str, start: int, segment_end: int) -> int:
    """Сдвигает начало адресного прогона за «по адресу:», сохраняя оборот в тексте.

    @contract Возвращает позицию начала адреса; если маркера нет — исходный start.
    @pre start/segment_end — границы первого сегмента прогона.
    @post возвращаемое значение не выходит за segment_end.
    @param text исходный текст параграфа.
    @param start начало первого сегмента.
    @param segment_end конец первого сегмента.
    """
    marker = ADDR_MARKER_RE.search(text, start, segment_end)
    if marker and marker.end() < segment_end:
        return marker.end()
    return start


def scrub_address_runs(text: str) -> str:
    """Схлопывает прогон адресных сегментов в один {{ADDR}}.

    @contract Заменяет ТОЛЬКО прогоны из 2+ подряд идущих адресных сегментов.
    @pre text — текст одного параграфа (или строки).
    @post одиночные «г. Москва» и нумерованные пункты не затрагиваются.
    @param text исходный текст параграфа.
    @return текст с {{ADDR}} вместо адресных прогонов.
    @belief [INVARIANT] разделители вне прогона сохраняются дословно.
    """
    runs = _address_run_spans(text)
    if not runs:
        return text
    chunks: list[str] = []
    cursor = 0
    for start, end in runs:
        chunks.append(text[cursor:start])
        chunks.append("{{ADDR}}")
        cursor = end
    chunks.append(text[cursor:])
    return "".join(chunks)


def find_address_runs(text: str) -> list[str]:
    """Возвращает найденные адресные прогоны (для проверки готовых шаблонов).

    @contract Пустой список означает «адресов не осталось».
    @pre text — текст одного параграфа.
    @post каждый элемент — подстрока text без крайних пробелов.
    @param text проверяемый текст.
    @return список найденных прогонов.
    """
    return [text[start:end].strip(" ,") for start, end in _address_run_spans(text)]


def discover_org_terms(text: str) -> list[str]:
    """Находит идентификаторы организаций, которые не ловятся ОПФ-паттернами.

    @contract Возвращает литеральные строки (сокращение и полное имя), найденные по
              конструкции «(далее – X)» и по контексту «организации X».
    @pre text содержит полный текст документа.
    @post каждое возвращённое значение встречается в text; GENERIC_ABBR отброшены.
    @param text полный текст документа (все части).
    @return список терминов, отсортированный по убыванию длины.
    @belief [INVARIANT] термины-аббревиатуры общего назначения (ИСПДн, СЗИ) не попадают.
    """
    terms: set[str] = set()
    for match in DALE_RE.finditer(text):
        abbr = match.group("abbr")
        if abbr in GENERIC_ABBR:
            continue
        terms.add(abbr)
        name = match.group("name").strip(" .")
        if len(name) >= 6:
            terms.add(name)
    for match in ORG_CONTEXT_RE.finditer(text):
        token = match.group("tok")
        if token not in GENERIC_ABBR:
            terms.add(token)
    return sorted(terms, key=len, reverse=True)


def org_placeholder(term: str) -> str:
    """Выбирает плейсхолдер для найденного термина организации.

    @contract Короткое однозначное сокращение -> {{ORG_SHORT}}, прочее -> {{ORG}}.
    @pre term — непустая строка.
    @post возвращает один из двух плейсхолдеров.
    """
    is_abbr = " " not in term and term.isupper() and len(term) <= 12
    return "{{ORG_SHORT}}" if is_abbr else "{{ORG}}"


def _kw_docno(match: Match[str]) -> str:
    """Превращает «Протокол № 258» в «Протокол № {{DOC_NO}}», сохраняя ключевое слово.

    @contract Ключевое слово и знак «№» остаются на месте, номер заменяется.
    @pre match получен по BASE_RULES["docno_keyword"].
    @post строка содержит {{DOC_NO}}.
    """
    return f"{match.group('kw')} № {{{{DOC_NO}}}}"


# Правила, которым нужен собственный callback (контекст нормативных ссылок).
DOCNO_HANDLERS: Final[dict[str, Callable[[Match[str]], str]]] = {
    "docno_keyword": _kw_docno,
    "docno_bare": _skip_npa_number,
}


def _replace(pattern: str | re.Pattern[str],
             repl: str | Callable[[Match[str]], str],
             text: str, flags: int = 0) -> tuple[str, int]:
    """Выполняет замену и возвращает (текст, число срабатываний).

    @contract Не глотает исключения re: некорректный шаблон — ошибка разработчика.
    @pre pattern совместим с re.sub.
    @post при 0 замен текст идентичен исходному.
    """
    return re.subn(pattern, repl, text, flags=flags)


class TextScrubber:
    """Применяет правила обезличивания к тексту параграфа и считает замены по типам.

    @class TextScrubber
    @contract run() возвращает новый текст и ЛОКАЛЬНУЮ статистику (self ни на что
              не влияет), поэтому предварительный «сухой» прогон бесплатен.
    @dependencies template_patterns (BASE_RULES, MONEY_RULES), stdlib re
    @grace-markup v21.0
    """

    def __init__(self, extra_terms: Iterable[str] = ()) -> None:
        # Динамические термины (найдены в документе) + явные из локального файла.
        self.extra_terms: list[str] = [t for t in extra_terms if t and len(t) >= 3]
        self._term_patterns: list[tuple[re.Pattern[str], str]] = [
            (re.compile(re.escape(term)), org_placeholder(term)) for term in self.extra_terms
        ]

    def run(self, text: str) -> tuple[str, dict[str, int]]:
        """Обезличивает текст параграфа.

        @contract Возвращает (новый текст, {правило: число замен}).
        @pre text — строка (может быть пустой).
        @post адресные прогоны схлопнуты; нормативные ссылки не изменены.
        @param text исходный текст.
        @return текст и статистика замен.
        @belief [POSTCONDITION] повторный вызов на результате не меняет строку.
        """
        counts: dict[str, int] = {}
        if not text:
            return text, counts
        result = text
        # Сначала общие правила: «ФГБУ ЦИТИС» должно обрезаться как организация целиком,
        # иначе точечный термин «ЦИТИС» оставит висеть «ФГБУ».
        for name, pattern, repl in BASE_RULES:
            result, hits = _replace(pattern, DOCNO_HANDLERS.get(name, repl), result)
            _bump(counts, name, hits)
        result, hits = _replace(FIO_FULL_RE, "{{FIO}}", result, flags=re.IGNORECASE)
        _bump(counts, "fio_full", hits)
        for name, pattern in MONEY_RULES:
            result, hits = _replace(pattern, "{{PRICE}}", result)
            _bump(counts, name, hits)
        for pattern, placeholder in self._term_patterns:
            result, hits = pattern.subn(placeholder, result)
            _bump(counts, "extra_term", hits)
        scrubbed = scrub_address_runs(result)
        if scrubbed != result:
            _bump(counts, "addr_run", 1)
        return scrubbed, counts

    def apply(self, text: str) -> str:
        """Обезличивает текст, отбрасывая статистику (удобно для свойств документа).

        @contract Возвращает только текст.
        @pre text — строка.
        @post результат идентичен run(text)[0].
        """
        return self.run(text)[0]


def _bump(counters: dict[str, int], name: str, amount: int) -> None:
    """Инкрементирует счётчик правила, если были замены.

    @contract Нулевые срабатывания не создают ключ.
    @pre counters — словарь счётчиков.
    @post counters[name] увеличился на amount.
    """
    if amount:
        counters[name] = counters.get(name, 0) + amount
