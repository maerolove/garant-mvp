# MODULE: core.svg.schema
# PURPOSE: Детерминированная SVG-схема инфраструктуры из org + answers (B7): layout -> render -> sanitize.
# CONTRACT: одинаковый вход -> байт-в-байт одинаковый SVG; только stdlib; viewBox 1200x760;
#           никаких внешних ресурсов и <script>, весь текст экранируется html.escape;
#           точное число АРМ не выдумывается — только диапазон из ответа (1–5/6–20/21–50/более 50).
#           LLM (опционально) может прислать только координаты/подписи, разметку рисует наш шаблон.
# DEPENDENCIES: html, textwrap, json, math (stdlib); app.core.svg.sanitize
# GRACE-MARKUP: v21.0
"""SVG-схема инфраструктуры: блоки «Организация», «АРМ», «ОС», «СЗИ/СКЗИ», «защищённый контур»."""

from __future__ import annotations

import html
import json
import math
import re
import textwrap
from typing import Any, Final, Mapping

from app.core.svg.sanitize import sanitize_svg

CANVAS_W: Final[int] = 1200
CANVAS_H: Final[int] = 760
MOVABLE_IDS: Final[tuple[str, ...]] = ("org", "arms", "os", "szi")
ANNOTATION_MAX: Final[int] = 80
FONT: Final[str] = "Arial, Helvetica, sans-serif"
_TITLE: Final[str] = "Схема инфраструктуры обработки персональных данных"
_FOOTER: Final[str] = (
    "Схема построена по ответам анкеты; не является моделью угроз и не подтверждает соответствие требованиям."
)
# D6: недоверенный ответ LLM валидируется до применения. Опасные схемы и обработчики событий
# в подписях -> suggestion отбрасывается целиком (детерминированная схема + WARNING llm_fallback).
# Разметка <...> сама по себе допустима: она экранируется html.escape на рендере.
_DANGEROUS_SCHEME_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:javascript|data|vbscript|file)\s*:"
)
_EVENT_HANDLER_RE: Final[re.Pattern[str]] = re.compile(r"(?i)\bon[a-z]+\s*=")
_CONTROL_CHARS_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _esc(value: object) -> str:
    """@contract Экранирует текст/атрибут для XML (html.escape, включая кавычки)."""
    return html.escape(str(value), quote=True)


def _clean(value: object) -> str:
    """@contract Строка без крайних пробелов; None/маркеры пропуска -> ''."""
    text = "" if value is None else str(value).strip()
    if text in {"", "-", "__ephemeral__"}:
        return ""
    return text


def _label(labels: Mapping[str, str], question_id: str, value: str, default: str = "не указано") -> str:
    """@contract Подпись варианта из сценария (152_ord.json) с фолбэком на код и default."""
    if not value:
        return default
    return labels.get(f"{question_id}:{value}", value)


def _wrap(text: str, width: int, max_lines: int = 3) -> list[str]:
    """
    @contract Переносит длинный текст на строки фиксированной ширины.
    @pre text — непустая строка; width > 0.
    @post Не более max_lines строк; хвост обрезается многоточием.
    @param text Исходный текст.
    @param width Максимум символов в строке.
    @param max_lines Максимум строк.
    @return list[str]
    @belief [INVARIANT] перенос детерминирован (textwrap без локали/случайности).
    """
    chunks = textwrap.wrap(text, width=max(8, int(width))) or [""]
    if len(chunks) > max_lines:
        chunks = chunks[:max_lines]
        chunks[-1] = chunks[-1][: max(1, len(chunks[-1]) - 1)] + "…"
    return chunks


def build_layout(
    org: Mapping[str, Any] | None,
    answers: Mapping[str, str] | None,
    labels: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """
    @contract Строит детерминированное описание схемы (блоки, контур, факты, стрелки) из org + answers.
    @pre org — публичные реквизиты организации; answers — allowlist-ответы анкеты.
    @post Возвращает dict: canvas, title, subtitle, contour, blocks[org,arms,os,szi], facts[uz,license,frdo],
          arrows (идентификаторы блоков). Точное число АРМ не выводится — только диапазон.
    @param org Публичные реквизиты организации.
    @param answers Ответы анкеты.
    @param labels Подписи вариантов из сценария (load_labels).
    @return dict[str, Any]
    @belief [INVARIANT: no_invented_numbers] в схеме нет чисел, которых не было в ответах (кроме координат).
    """
    org_map = dict(org or {})
    ans = {str(key): str(value) for key, value in (answers or {}).items()}
    label_map = dict(labels or {})
    name = _clean(org_map.get("name_full")) or _clean(org_map.get("name_short")) or "Организация не указана"
    inn = _clean(org_map.get("inn"))
    ogrn = _clean(org_map.get("ogrn"))
    org_lines = _wrap(name, width=64, max_lines=2)
    requisites = "ИНН: " + (inn or "—")
    if ogrn:
        requisites += "  •  ОГРН: " + ogrn
    org_lines.append(requisites)

    arm_value = _clean(ans.get("arm_count"))
    arm_label = _label(label_map, "arm_count", arm_value, "не указано")
    if arm_value:
        arm_main = arm_label if "АРМ" in arm_label else f"{arm_label} АРМ"
    else:
        arm_main = "не указано"
    purpose = _clean(ans.get("arm_purpose"))
    arm_lines = [arm_main, "назначение: " + _label(label_map, "arm_purpose", purpose, "не указано")]

    os_value = _clean(ans.get("os"))
    os_lines = [_label(label_map, "os", os_value, "не указано")]

    szi_value = _clean(ans.get("szi"))
    szi_label = _label(label_map, "szi", szi_value, "не указано")
    if szi_value == "none":
        szi_label = "нет (не установлены)"
    szi_lines = [szi_label]

    uz_value = _clean(ans.get("uz_level"))
    uz_text = "Уровень защищённости: " + _label(label_map, "uz_level", uz_value, "не определён")
    lic_value = _clean(ans.get("fstek_license"))
    lic_text = "Лицензия ФСТЭК/ФСБ: " + _label(label_map, "fstek_license", lic_value, "не указано")
    lic_no = _clean(ans.get("fstek_number"))
    if lic_no:
        lic_text += f" (№ {lic_no})"
    frdo_value = _clean(ans.get("frdo"))
    frdo_text = "Комплект ФРДО: " + _label(label_map, "frdo", frdo_value, "не указано")

    org_type = _clean(ans.get("org_type"))
    subtitle = _label(label_map, "org_type", org_type, "") if org_type else ""

    return {
        "canvas": {"w": CANVAS_W, "h": CANVAS_H},
        "title": _TITLE,
        "subtitle": subtitle,
        "contour": {"x": 48, "y": 200, "w": 1104, "h": 320, "label": "защищённый контур"},
        "blocks": [
            {"id": "org", "x": 60, "y": 70, "w": 1080, "h": 100, "title": "Организация", "lines": org_lines},
            {"id": "arms", "x": 80, "y": 250, "w": 300, "h": 140, "title": "АРМ", "lines": arm_lines},
            {"id": "os", "x": 450, "y": 250, "w": 300, "h": 140, "title": "ОС", "lines": os_lines},
            {"id": "szi", "x": 820, "y": 250, "w": 300, "h": 140, "title": "СЗИ / СКЗИ", "lines": szi_lines},
        ],
        "facts": [
            {"id": "uz", "x": 60, "y": 570, "w": 340, "h": 100, "text": uz_text},
            {"id": "license", "x": 430, "y": 570, "w": 340, "h": 100, "text": lic_text},
            {"id": "frdo", "x": 800, "y": 570, "w": 340, "h": 100, "text": frdo_text},
        ],
        "arrows": [
            {"from": "org", "to": "arms"},
            {"from": "org", "to": "os"},
            {"from": "org", "to": "szi"},
        ],
        "footer": _FOOTER,
    }


def describe_layout(layout: Mapping[str, Any]) -> str:
    """
    @contract Текстовое (JSON) описание layout для LLM-улучшайзера: только id/координаты/подписи.
    @pre layout получен из build_layout.
    @post Строка JSON с полями canvas, blocks(id,title,lines,x,y,w,h), facts, contour, arrows.
    @param layout Описание схемы.
    @return str
    @belief [INVARIANT] в описание не попадают ПДн — только публичные поля org/answers.
    """
    return json.dumps(
        {
            "canvas": layout.get("canvas"),
            "blocks": [
                {key: block.get(key) for key in ("id", "title", "lines", "x", "y", "w", "h")}
                for block in layout.get("blocks", [])
            ],
            "facts": [fact.get("text") for fact in layout.get("facts", [])],
            "contour": layout.get("contour"),
            "movable": list(MOVABLE_IDS),
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def _unsafe_text_reason(text: str) -> str:
    """
    @contract Ищет в строке недоверенного происхождения активные конструкции.
    @pre text — строка из ответа LLM (подпись/значение).
    @post '' если строка безопасна; иначе код причины: control_chars | scheme:<имя> | event_handler.
    @param text Проверяемая строка.
    @return str
    @belief [INVARIANT: llm_no_active_scheme] javascript:/data:/vbscript:/file: и on*= не проходят.
    """
    if _CONTROL_CHARS_RE.search(text):
        return "control_chars"
    scheme = _DANGEROUS_SCHEME_RE.search(text)
    if scheme:
        return "scheme:" + scheme.group(0).replace(" ", "").lower().rstrip(":")
    if _EVENT_HANDLER_RE.search(text):
        return "event_handler"
    return ""


def validate_suggestion(suggestion: Any) -> tuple[bool, str]:
    """
    @contract Валидирует недоверенный ответ LLM целиком до применения к layout (D6).
    @pre suggestion — результат parse_suggestion/request_suggestion (тип может быть любым).
    @post (True, '') только для Mapping с словарями positions/annotations, где все подписи —
          строки без опасных схем/обработчиков/control-символов. Иначе (False, reason) —
          suggestion отбрасывается полностью (детерминированная схема + WARNING llm_fallback).
    @param suggestion Предложение LLM.
    @return tuple[bool, str]
    @belief [INVARIANT: llm_untrusted_rejected] недоверенный ответ не влияет на выдаваемую схему.
    @belief [INVARIANT] разметка <...> в подписи экранируется рендером (html.escape), а не исполняется.
    """
    if not isinstance(suggestion, Mapping):
        return False, "type"
    positions = suggestion.get("positions")
    annotations = suggestion.get("annotations")
    if positions is not None and not isinstance(positions, Mapping):
        return False, "positions_type"
    if annotations is not None and not isinstance(annotations, Mapping):
        return False, "annotations_type"
    if annotations:
        for text in annotations.values():
            if not isinstance(text, str):
                return False, "annotation_type"
            cleaned = " ".join(text.split())[:ANNOTATION_MAX]
            for candidate in (text, cleaned):
                reason = _unsafe_text_reason(candidate)
                if reason:
                    return False, reason
    return True, ""


def _overlaps(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    """@contract Прямоугольники блоков пересекаются (с зазором 8 px)."""
    gap = 8
    return not (
        first["x"] + first["w"] + gap <= second["x"]
        or second["x"] + second["w"] + gap <= first["x"]
        or first["y"] + first["h"] + gap <= second["y"]
        or second["y"] + second["h"] + gap <= first["y"]
    )


def _parse_position(raw: Any, block: Mapping[str, Any], canvas: Mapping[str, Any]) -> tuple[int, int] | None:
    """
    @contract Валидирует и ограничивает координаты блока из ответа LLM.
    @pre raw — [x, y] (числа); block — блок с w/h; canvas — {w, h}.
    @post (x, y) в пределах холста (блок не выходит за границы) либо None для мусора/NaN.
    @param raw Значение из JSON LLM.
    @param block Блок layout.
    @param canvas Размеры холста.
    @return tuple[int, int] | None
    @belief [INVARIANT] LLM не может вывести блок за пределы viewBox.
    """
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    try:
        x = float(raw[0])
        y = float(raw[1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    max_x = max(0, int(canvas.get("w", CANVAS_W)) - int(block["w"]))
    max_y = max(0, int(canvas.get("h", CANVAS_H)) - int(block["h"]))
    return int(min(max(x, 0), max_x)), int(min(max(y, 0), max_y))


def apply_improvements(layout: Mapping[str, Any], suggestion: Mapping[str, Any] | None) -> dict[str, Any]:
    """
    @contract Применяет к нашему layout только координаты и текстовые подписи от LLM (не разметку).
    @pre layout — из build_layout; suggestion — {"positions": {id: [x,y]}, "annotations": {id: str}} или None.
    @post Блоки сдвинуты в пределах холста без наложений (иначе откат), подписи обрезаны до 80 символов
          и экранируются на рендере; неизвестные id игнорируются.
    @param layout Исходный layout.
    @param suggestion Предложение LLM.
    @return dict[str, Any] — новый layout (исходный не мутируется).
    @belief [INVARIANT: llm_no_markup] LLM не может добавить теги/скрипты: только числа и текст.
    """
    blocks = [dict(block, lines=list(block.get("lines", []))) for block in layout.get("blocks", [])]
    if not isinstance(suggestion, Mapping):
        return {**dict(layout), "blocks": blocks}
    valid, _reason = validate_suggestion(suggestion)
    if not valid:
        # D6: недоверенный ответ отбрасываем целиком — layout остаётся детерминированным.
        return {**dict(layout), "blocks": blocks}
    positions = suggestion.get("positions")
    canvas = layout.get("canvas", {"w": CANVAS_W, "h": CANVAS_H})
    if isinstance(positions, Mapping):
        fixed = list(layout.get("facts", []))
        placed: list[dict[str, Any]] = []
        for block in blocks:
            proposed = dict(block)
            raw = positions.get(block["id"]) if block["id"] in MOVABLE_IDS else None
            coords = _parse_position(raw, block, canvas) if raw is not None else None
            if coords is not None:
                proposed["x"], proposed["y"] = coords
                if any(_overlaps(proposed, other) for other in placed) or any(
                    _overlaps(proposed, fact) for fact in fixed
                ):
                    proposed = dict(block)
            placed.append(proposed)
        blocks = placed
    annotations = suggestion.get("annotations")
    if isinstance(annotations, Mapping):
        by_id = {block["id"]: block for block in blocks}
        for block_id, text in annotations.items():
            block = by_id.get(str(block_id))
            if block is None or not isinstance(text, str):
                continue
            clean = " ".join(text.split())[:ANNOTATION_MAX]
            if clean:
                block["lines"] = [*block["lines"], clean]
    return {**dict(layout), "blocks": blocks}


def _text_lines(lines: list[str], x: int, first_y: int, max_width_chars: int, *, css_class: str = "") -> list[str]:
    """
    @contract Рендерит строки текста SVG (<text> на строку) с экранированием.
    @pre lines — строки; x/first_y — координаты; max_width_chars — ширина переноса.
    @post Возвращает список элементов <text> с шагом 22 px.
    @param lines Исходные строки.
    @param x Координата X.
    @param first_y Y первой строки.
    @param max_width_chars Символов в строке.
    @param css_class Доп. CSS-класс (не используется во внешнем CSS).
    @return list[str]
    """
    out: list[str] = []
    y = first_y
    for line in lines:
        for chunk in _wrap(str(line), max_width_chars, max_lines=2):
            size = 14 if css_class else 15
            weight = ' font-weight="bold"' if css_class else ""
            out.append(
                f'  <text x="{x}" y="{y}" font-family="{FONT}" font-size="{size}"{weight} '
                f'fill="#0f172a">{_esc(chunk)}</text>'
            )
            y += 22
    return out


def render_svg(layout: Mapping[str, Any]) -> str:
    """
    @contract Рисует SVG по layout (наш шаблон; LLM-подписи уже в layout.lines).
    @pre layout — из build_layout/apply_improvements.
    @post Возвращает валидный SVG (viewBox 1200x760, только whitelisted-теги, без script/внешних ссылок).
    @param layout Описание схемы.
    @return str
    @belief [INVARIANT: deterministic] рендер не использует время/случайность: одинаковый layout -> одинаковый SVG.
    @belief [INVARIANT: safe_render] весь текст проходит html.escape; ссылки только внутренние (#arrow).
    """
    canvas = layout.get("canvas", {"w": CANVAS_W, "h": CANVAS_H})
    width = int(canvas.get("w", CANVAS_W))
    height = int(canvas.get("h", CANVAS_H))
    blocks = {block["id"]: block for block in layout.get("blocks", [])}
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" '
        f'height="{height}" role="img" aria-label="{_esc(layout.get("title", _TITLE))}">',
        "  <defs>",
        '    <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" '
        'orient="auto-start-reverse">',
        '      <path d="M 0 0 L 10 5 L 0 10 z" fill="#1d4ed8"/>',
        "    </marker>",
        "  </defs>",
        f'  <rect x="0" y="0" width="{width}" height="{height}" fill="#f8fafc"/>',
        f'  <text x="60" y="42" font-family="{FONT}" font-size="24" font-weight="bold" '
        f'fill="#0f172a">{_esc(layout.get("title", _TITLE))}</text>',
    ]
    subtitle = _clean(layout.get("subtitle"))
    if subtitle:
        parts.append(
            f'  <text x="{width - 60}" y="42" text-anchor="end" font-family="{FONT}" font-size="16" '
            f'fill="#475569">{_esc("Тип организации: " + subtitle)}</text>'
        )
    contour = layout.get("contour") or {"x": 48, "y": 200, "w": width - 96, "h": 320, "label": "защищённый контур"}
    parts.append(
        f'  <rect x="{contour["x"]}" y="{contour["y"]}" width="{contour["w"]}" height="{contour["h"]}" rx="18" '
        f'fill="#e0ecff" stroke="#1d4ed8" stroke-width="2" stroke-dasharray="10 6"/>'
    )
    parts.append(
        f'  <text x="{contour["x"] + 18}" y="{contour["y"] + 26}" font-family="{FONT}" font-size="15" '
        f'font-weight="bold" fill="#1d4ed8">{_esc(contour.get("label", "защищённый контур"))}</text>'
    )
    for arrow in layout.get("arrows", []):
        source = blocks.get(arrow.get("from", ""))
        target = blocks.get(arrow.get("to", ""))
        if source is None or target is None:
            continue
        x1 = int(source["x"] + source["w"] / 2)
        y1 = int(source["y"] + source["h"])
        x2 = int(target["x"] + target["w"] / 2)
        y2 = int(target["y"] - 4)
        parts.append(
            f'  <line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="#1d4ed8" stroke-width="2" '
            f'marker-end="url(#arrow)"/>'
        )
    for block in layout.get("blocks", []):
        block_id = block["id"]
        fill = "#eef2ff" if block_id == "org" else "#ffffff"
        parts.append(
            f'  <rect x="{block["x"]}" y="{block["y"]}" width="{block["w"]}" height="{block["h"]}" rx="12" '
            f'fill="{fill}" stroke="#1d4ed8" stroke-width="1.5"/>'
        )
        parts.append(
            f'  <text x="{block["x"] + 18}" y="{block["y"] + 30}" font-family="{FONT}" font-size="17" '
            f'font-weight="bold" fill="#1d4ed8">{_esc(block.get("title", ""))}</text>'
        )
        max_chars = max(18, int((block["w"] - 36) / 8.2))
        parts.extend(_text_lines(list(block.get("lines", [])), block["x"] + 18, block["y"] + 58, max_chars))
    for fact in layout.get("facts", []):
        parts.append(
            f'  <rect x="{fact["x"]}" y="{fact["y"]}" width="{fact["w"]}" height="{fact["h"]}" rx="12" '
            f'fill="#f1f5f9" stroke="#94a3b8" stroke-width="1.5"/>'
        )
        parts.extend(_text_lines([str(fact.get("text", ""))], fact["x"] + 16, fact["y"] + 30, 36))
    footer = _clean(layout.get("footer"))
    if footer:
        parts.append(
            f'  <text x="60" y="{height - 30}" font-family="{FONT}" font-size="13" fill="#64748b">'
            f"{_esc(footer)}</text>"
        )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def build_schema(
    org: Mapping[str, Any] | None,
    answers: Mapping[str, str] | None,
    labels: Mapping[str, str] | None = None,
    *,
    suggestion: Mapping[str, Any] | None = None,
) -> str:
    """
    @contract Полный детерминированный конвейер SVG: layout -> (опц. улучшения LLM) -> render -> sanitize.
    @pre org/answers — публичные данные; suggestion — только {"positions","annotations"} от LLM или None.
    @post Возвращает валидный по санитайзу SVG; одинаковый вход (и suggestion) -> одинаковый выход.
    @param org Публичные реквизиты организации.
    @param answers Ответы анкеты.
    @param labels Подписи вариантов из сценария.
    @param suggestion Уже провалидированное предложение LLM (или None).
    @return str
    @throws SvgSanitizeError если итоговый SVG не прошёл санитайз (не должно случаться на нашем шаблоне).
    @belief [INVARIANT: sanitize_before_return] наружу уходит только SVG, прошедший sanitize_svg().
    """
    layout = build_layout(org, answers, labels)
    if suggestion is not None:
        layout = apply_improvements(layout, suggestion)
    svg = render_svg(layout)
    return sanitize_svg(svg)
