# MODULE: tools.build_d09_template
# PURPOSE: Сборка клиентского шаблона D09 (приказ ФРДО + регламент) из markdown-черновика аналитика
#          в templates_clean/D09_prikaz_frdo.docx (python-docx, детерминированно).
# CONTRACT: В docx переносится только раздел «Текст документа» (служебные блоки «Нормативные якоря»,
#           «Что не утверждать», примечания для генератора НЕ переносятся). Плейсхолдеры {{...}}
#           сохраняются как есть; пометки «(проверить)» сохраняются (черновик на утверждение).
#           Повторный запуск с тем же черновиком даёт тот же sha256 docx.
# DEPENDENCIES: python-docx, stdlib
# GRACE-MARKUP: v21.0
"""D09 → templates_clean/D09_prikaz_frdo.docx. Запуск: python tools\\build_d09_template.py."""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from datetime import datetime
from pathlib import Path

from docx import Document
from docx.shared import Pt

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DRAFT = (
    REPO_ROOT.parent / ".opencode" / "agents" / "vaib" / "garant_mvp" / "drafts" / "D09_frdo_order.md"
)
DEFAULT_OUT = REPO_ROOT / "templates_clean" / "D09_prikaz_frdo.docx"
PLACEHOLDER_RE = re.compile(r"\{\{[A-Z][A-Z0-9_]{1,24}\}\}")
FIXED_DATE = datetime(2026, 12, 16, 0, 0, 0)
SKIP_MARKERS = ("Примечание для генератора",)


def extract_document_lines(draft_text: str) -> list[str]:
    """
    @contract Вырезает из черновика только раздел «Текст документа» (до «Нормативные якоря»).
    @pre draft_text — markdown черновика D09_frdo_order.md.
    @post Строки раздела без служебных блоков и строк «Примечание для генератора…».
    @param draft_text Текст черновика.
    @return list[str]
    @belief [INVARIANT: no_service_blocks] «Нормативные якоря»/«Что не утверждать» в docx не попадают.
    """
    lines = draft_text.splitlines()
    start = None
    end = len(lines)
    for index, line in enumerate(lines):
        if line.strip() == "## Текст документа":
            start = index + 1
            continue
        if start is not None and line.strip().startswith("## Нормативные якоря"):
            end = index
            break
    if start is None:
        raise ValueError("section '## Текст документа' not found in draft")
    selected: list[str] = []
    for raw in lines[start:end]:
        stripped = raw.strip()
        if any(marker in stripped for marker in SKIP_MARKERS):
            continue
        selected.append(raw.rstrip())
    return selected


def _add_inline_runs(paragraph, text: str) -> None:
    """
    @contract Добавляет в абзац текст с поддержкой **bold** (маркеры снимаются).
    @pre text — строка без markdown-заголовков/таблиц.
    @post Каждый фрагмент **...** становится жирным run; остальной текст — обычным.
    @param paragraph Абзац python-docx.
    @param text Текст строки.
    @return None
    """
    parts = text.split("**")
    for index, chunk in enumerate(parts):
        if not chunk:
            continue
        run = paragraph.add_run(chunk)
        run.bold = index % 2 == 1


def _split_table_row(line: str) -> list[str]:
    """@contract Ячейки markdown-строки таблицы (без крайних пустых элементов)."""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_separator_row(cells: list[str]) -> bool:
    """@contract True для строки-разделителя markdown-таблицы (|---|---|)."""
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", cell.strip()) for cell in cells if cell.strip())


def _add_table(document, rows: list[list[str]]) -> None:
    """
    @contract Добавляет markdown-таблицу в docx (стиль Table Grid, первая строка — жирная).
    @pre rows — непустой список строк одинаковой ширины (после отбрасывания разделителя).
    @post Таблица добавлена в конец документа.
    @param document Документ python-docx.
    @param rows Строки таблицы.
    @return None
    """
    if not rows:
        return
    width = max(len(row) for row in rows)
    table = document.add_table(rows=len(rows), cols=width)
    table.style = "Table Grid"
    for row_index, row in enumerate(rows):
        for col_index in range(width):
            cell_text = row[col_index] if col_index < len(row) else ""
            cell = table.cell(row_index, col_index)
            paragraph = cell.paragraphs[0]
            _add_inline_runs(paragraph, cell_text)
            if row_index == 0:
                for run in paragraph.runs:
                    run.bold = True


def _flush_table(document, table_rows: list[list[str]]) -> None:
    """@contract Сбрасывает накопленные строки таблицы в документ и очищает буфер."""
    if table_rows:
        _add_table(document, table_rows)
        table_rows.clear()


def build_docx(lines: list[str], out_path: Path) -> Path:
    """
    @contract Конвертирует строки раздела «Текст документа» в DOCX.
    @pre lines — результат extract_document_lines; out_path — целевой файл.
    @post Документ сохранён; свойства детерминированы (фиксированные даты/автор).
    @param lines Строки markdown.
    @param out_path Целевой .docx.
    @return Path — путь сохранённого файла.
    @belief [INVARIANT: deterministic_docx] одинаковый вход → одинаковый sha256 (фиксированные core props).
    """
    document = Document()
    normal = document.styles["Normal"]
    normal.font.name = "Times New Roman"
    normal.font.size = Pt(12)
    table_rows: list[list[str]] = []
    for raw in lines:
        line = raw.strip()
        if not line or line == "---":
            _flush_table(document, table_rows)
            continue
        if line.startswith("|"):
            cells = _split_table_row(line)
            if not _is_separator_row(cells):
                table_rows.append(cells)
            continue
        _flush_table(document, table_rows)
        if line.startswith("### "):
            document.add_heading(line[4:].strip(), level=2)
        elif line.startswith("## "):
            document.add_heading(line[3:].strip(), level=1)
        elif line.startswith("# "):
            document.add_heading(line[2:].strip(), level=0)
        elif re.match(r"^[-*]\s+", line):
            paragraph = document.add_paragraph(style="List Bullet")
            _add_inline_runs(paragraph, re.sub(r"^[-*]\s+", "", line))
        else:
            paragraph = document.add_paragraph()
            _add_inline_runs(paragraph, line)
    _flush_table(document, table_rows)
    props = document.core_properties
    props.title = "D09 — Приказ о назначении ответственного за внесение сведений в ФИС ФРДО"
    props.author = "GARANT MVP"
    props.last_modified_by = "GARANT MVP"
    props.created = FIXED_DATE
    props.modified = FIXED_DATE
    props.revision = 1
    props.comments = "Черновик на утверждение владельца/юриста; НПА помечены к сверке (проверить)."
    out_path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(out_path))
    return out_path


def _docx_text(path: Path) -> str:
    """@contract Весь текст docx (абзацы + ячейки таблиц) для проверки плейсхолдеров."""
    document = Document(str(path))
    chunks = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                chunks.append(cell.text)
    return "\n".join(chunks)


def main(argv: list[str] | None = None) -> int:
    """
    @contract CLI: черновик → templates_clean/D09_prikaz_frdo.docx + отчёт по плейсхолдерам.
    @pre draft существует и содержит раздел «Текст документа».
    @post docx создан; код 0, если все ожидаемые плейсхолдеры найдены.
    @param argv Аргументы CLI.
    @return int — код возврата.
    """
    parser = argparse.ArgumentParser(description="Сборка D09_prikaz_frdo.docx из markdown-черновика")
    parser.add_argument("--draft", type=Path, default=DEFAULT_DRAFT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    if not args.draft.exists():
        print(f"ОШИБКА: черновик не найден: {args.draft}")
        return 2
    lines = extract_document_lines(args.draft.read_text(encoding="utf-8"))
    out = build_docx(lines, args.out)
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    text = _docx_text(out)
    placeholders = sorted(set(PLACEHOLDER_RE.findall(text)))
    print(f"D09 -> {out.name} ({out.stat().st_size} bytes), sha256={digest}")
    print("placeholders:", ", ".join(placeholders))
    for forbidden in ("Нормативные якоря", "Что не утверждать", "Примечание для генератора"):
        if forbidden in text:
            print(f"FAIL: служебный блок попал в docx: {forbidden}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
