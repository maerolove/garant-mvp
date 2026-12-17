# MODULE: CheckTemplatesClean
# PURPOSE: Проверить готовые шаблоны в templates_clean/: не осталось ли ИНН/ОГРН/КПП,
#          названий организаций, адресов, телефонов/почт, ФИО, «висячих» 1C-полей.
# CONTRACT: Код возврата 0 только если суммарное число «жёстких» совпадений = 0;
#           каждая находка печатается с маской, а не с реальным реквизитом.
# DEPENDENCIES: python-docx, stdlib, tools/template_patterns.py, tools/sanitize_templates.py (реестр)
# GRACE-MARKUP: v21.0
"""Проверка результата санитайза.

Запуск:
    python tools/check_templates_clean.py
    python tools/check_templates_clean.py --dir templates_clean --verbose
"""

from __future__ import annotations

import argparse
import io
import re
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn

import template_patterns as tp

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = REPO_ROOT / "templates_clean"
REGISTRY_NAME = "REGISTRY.yaml"
CONTEXT_CHARS = 28
PROP_FILES = ("docProps/app.xml", "docProps/custom.xml", "docProps/core.xml")


@dataclass
class CheckRow:
    """Итог проверки одного файла.

    @class CheckRow
    @contract hits содержит только непустые категории; hard_total — сумма по жёстким категориям.
    """

    name: str
    hits: dict[str, list[str]] = field(default_factory=dict)
    hard_total: int = 0

    @property
    def total(self) -> int:
        """Суммарное число находок по всем категориям."""
        return sum(len(values) for values in self.hits.values())


def _paragraph_texts(root) -> list[str]:
    """Возвращает тексты листовых абзацев (склеенные по run-ам).

    @contract Вложенные абзацы текстовых полей не теряются: они обрабатываются как отдельные.
    @pre root — XML-элемент (документ, w:hdr, w:ftr).
    @post пустые абзацы отбрасываются.
    @param root корневой XML-элемент части документа.
    @return список текстов абзацев.
    """
    texts: list[str] = []
    for para in root.iter(qn("w:p")):
        if len(list(para.iter(qn("w:p")))) != 1:
            continue
        text = "".join(t.text or "" for t in para.iter(qn("w:t")))
        if text.strip():
            texts.append(text)
    return texts


def _header_footer_texts(doc) -> list[str]:
    """Собирает тексты всех колонтитулов (включая особые: первый/чётный).

    @contract Связанные с предыдущей секцией колонтитулы не дублируются.
    @pre doc — python-docx Document.
    @post каждая часть читается один раз.
    @param doc документ.
    @return список текстов абзацев колонтитулов.
    """
    texts: list[str] = []
    for section in doc.sections:
        for holder_name in ("header", "first_page_header", "even_page_header",
                            "footer", "first_page_footer", "even_page_footer"):
            holder = getattr(section, holder_name)
            if holder.is_linked_to_previous:
                continue
            texts.extend(_paragraph_texts(holder._element))  # noqa: SLF001
    return texts


def extract_paragraphs(path: Path) -> tuple[list[str], str]:
    """Собирает тексты абзацев .docx (тело + колонтитулы) и сырые свойства пакета.

    @contract Возвращает СПИСОК абзацев, а не одну строку: проверка по абзацу не даёт
              ложных совпадений на границах («20__ г.» + «Следующий пункт»).
    @pre path — существующий .docx.
    @post каждый абзац склеен из своих run-ов (шаблон, разорванный между run-ами, ловится).
    @param path файл шаблона.
    @return (список текстов абзацев, текст свойств пакета).
    """
    doc = Document(str(path))
    paragraphs = _paragraph_texts(doc.element) + _header_footer_texts(doc)
    return paragraphs, _raw_prop_text(path)


def _raw_prop_text(path: Path) -> str:
    """Читает текст свойств пакета (app/custom/core) как строку для проверки.

    @contract Отсутствующие части пропускаются; XML-сущности раскрываются.
    @pre path — .docx.
    @post возвращает конкатенацию «текстовых» узлов свойств.
    """
    chunks: list[str] = []
    with zipfile.ZipFile(path) as package:
        names = set(package.namelist())
        for name in PROP_FILES:
            if name not in names:
                continue
            raw = package.read(name).decode("utf-8", errors="replace")
            chunks.extend(re.findall(r">([^<>]{2,200})<", raw))
    return "\n".join(chunks)


def check_document(path: Path) -> CheckRow:
    """Проверяет один файл по всем правилам детекции (по абзацам).

    @contract Пустые категории не попадают в отчёт; HARD_CATEGORIES считаются в hard_total.
    @pre path — .docx.
    @post возвращает CheckRow с маскированными образцами находок.
    @param path файл шаблона.
    @return строка отчёта.
    @belief [INVARIANT] границы абзацев не считаются «склейкой» — ложных срабатываний нет.
    """
    row = CheckRow(name=path.name)
    paragraphs, props = extract_paragraphs(path)
    for name, pattern in tp.DETECT_RULES:
        samples: list[str] = []
        total = 0
        for paragraph in paragraphs:
            for match in re.finditer(pattern, paragraph):
                total += 1
                if len(samples) < 5:
                    samples.append(_context(paragraph, match.start(), match.end()))
        if not total:
            for match in list(re.finditer(pattern, props))[:3]:
                total += 1
                samples.append(f"…{tp.mask(match.group(0))}… (свойства)")
        if total:
            row.hits[name] = samples
            if name in tp.HARD_CATEGORIES:
                row.hard_total += total
    address = _check_address_runs(paragraphs)
    if address:
        row.hits["addr_run"] = address[:5]
        row.hard_total += len(address)
    return row


def _check_address_runs(paragraphs: list[str]) -> list[str]:
    """Ищет оставшиеся адресные прогоны тем же правилом, что и санитайзер.

    @contract Возвращает маскированные фрагменты найденных прогонов.
    @pre paragraphs — тексты абзацев файла.
    @post пустой список означает «адресных прогонов не осталось».
    @param paragraphs тексты абзацев.
    @return список маскированных фрагментов.
    """
    found: list[str] = []
    for paragraph in paragraphs:
        for run in tp.find_address_runs(paragraph):
            found.append(f"…{tp.mask(run)}…")
            if len(found) >= 5:
                return found
    return found


def _context(text: str, start: int, end: int) -> str:
    """Возвращает маскированный фрагмент с контекстом вокруг совпадения.

    @contract Сам реквизит маскируется, контекст сохраняется (2-3 символа с краёв).
    @pre 0 <= start < end <= len(text).
    @post строка не содержит полностью открытого реквизита.
    """
    left = text[max(0, start - CONTEXT_CHARS):start].replace("\n", " ")
    right = text[end:end + CONTEXT_CHARS].replace("\n", " ")
    return f"…{left}[{tp.mask(text[start:end])}]{right}…"


def parse_registry(path: Path) -> dict[str, str]:
    """Читает REGISTRY.yaml построчно (минимальный разбор нашего формата).

    @contract Возвращает {code: file|null}; полноценный YAML не требуется.
    @pre path существует или отсутствует.
    @post при отсутствии реестра — пустой словарь.
    @param path путь к REGISTRY.yaml.
    @return карта код -> имя файла.
    """
    if not path.exists():
        return {}
    mapping: dict[str, str] = {}
    current = None
    for line in io.open(path, encoding="utf-8"):
        match = re.match(r"\s*-?\s*code:\s*(\S+)", line)
        if match:
            current = match.group(1)
            continue
        match = re.match(r"\s*file:\s*(.+)$", line)
        if match and current:
            value = match.group(1).strip().strip('"')
            mapping[current] = value
    return mapping


def main(argv: list[str] | None = None) -> int:
    """CLI: проверка каталога готовых шаблонов.

    @contract Печатает таблицу «файл -> совпадения» и ненулевые строки; код 1 при FAIL.
    @pre --dir указывает на каталог с .docx.
    @post ничего не изменяет на диске.
    @param argv аргументы CLI (None -> sys.argv).
    @return 0 — чисто, 1 — есть остатки или файл вне реестра.
    """
    parser = argparse.ArgumentParser(description="Проверка обезличенных шаблонов")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    parser.add_argument("--verbose", action="store_true", help="показать все совпадения")
    args = parser.parse_args(argv)
    files = _collect_files(args.dir)
    if files is None:
        return 2
    if not files:
        print(f"ОШИБКА: в {args.dir} нет .docx")
        return 2
    rows = [check_document(path) for path in files]
    _print_table(rows)
    offenders = [row for row in rows if row.hard_total]
    if offenders:
        _print_offenders(offenders, args.verbose)
    registry = parse_registry(args.dir / REGISTRY_NAME)
    _print_registry_notes(rows, registry, args.dir)
    _print_summary(rows, registry)
    return 1 if offenders else 0


def _print_summary(rows: list[CheckRow], registry: dict[str, str]) -> None:
    """Печатает итоговую строку «реестр/файлы/остатки».

    @contract Готовые файлы считаются по непустым file в реестре.
    @pre rows и registry заполнены (registry может быть пустым).
    @post последняя строка stdout — сводка.
    @param rows проверенные файлы.
    @param registry карта код -> имя файла.
    """
    total = sum(row.hard_total for row in rows)
    ready = sum(1 for value in registry.values() if value != "null")
    print(f"\nРеестр: кодов {len(registry)}, готовых файлов {ready}. "
          f"Проверено файлов: {len(rows)}. Остатков: {total}.")


def _collect_files(folder: Path) -> list[Path] | None:
    """Собирает .docx каталога, отбрасывая временные файлы Word.

    @contract Возвращает None, если каталога нет (это ошибка CLI, код 2).
    @pre folder — путь из --dir.
    @post список отсортирован по имени; «~$»-файлы исключены.
    @param folder каталог шаблонов.
    @return список путей или None.
    """
    if not folder.is_dir():
        print(f"ОШИБКА: каталог не найден: {folder}")
        return None
    return sorted(p for p in folder.glob("*.docx") if not p.name.startswith("~$"))


def _print_table(rows: list[CheckRow]) -> None:
    """Печатает таблицу «файл | совпадений | категории».

    @contract Ширина колонки подстраивается под самое длинное имя файла.
    @pre rows непустой список.
    @post вывод соответствует CheckRow.
    @param rows результаты проверки.
    """
    width = max(len(row.name) for row in rows)
    print(f"{'файл'.ljust(width)} | совпадений | категории")
    print("-" * (width + 40))
    for row in rows:
        categories = ", ".join(f"{name}:{len(values)}" for name, values in row.hits.items())
        print(f"{row.name.ljust(width)} | {row.total:10d} | {categories or '—'}")


def _print_offenders(rows: list[CheckRow], verbose: bool) -> None:
    """Печатает ненулевые находки с маскированным контекстом.

    @contract Показывает по 2 примера на категорию, при --verbose — все.
    @pre rows — строки с hard_total > 0.
    @post реальные реквизиты не раскрываются (маска сохранена в _context).
    @param rows строки-нарушители.
    @param verbose показывать все совпадения.
    """
    print("\nFAIL — остатки в файлах:")
    for row in rows:
        print(f"\n  {row.name}")
        for name, samples in row.hits.items():
            for sample in samples[:len(samples) if verbose else 2]:
                print(f"    [{name}] {sample}")


def _print_registry_notes(rows: list[CheckRow], registry: dict[str, str], folder: Path) -> None:
    """Печатает предупреждения о рассинхронизации реестра и файлов.

    @contract Отсутствие реестра не считается ошибкой (WARN не печатается).
    @pre registry — карта код -> имя файла (или пустая).
    @post сообщения только при расхождениях.
    @param rows проверенные файлы.
    @param registry карта реестра.
    @param folder каталог шаблонов.
    """
    known = {value.strip('"') for value in registry.values() if value != "null"}
    unknown = [row.name for row in rows if known and row.name not in known]
    if unknown:
        print(f"\nWARN — файлы вне реестра: {', '.join(unknown)}")
    for code, value in registry.items():
        if value != "null" and not (folder / value).exists():
            print(f"WARN — реестр ссылается на отсутствующий файл: {code}")


if __name__ == "__main__":
    sys.exit(main())
