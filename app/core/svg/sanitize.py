# MODULE: core.svg.sanitize
# PURPOSE: Санитайз SVG перед отдачей (B7): whitelist тегов, запрет script/on*/внешних ссылок/foreignObject/image.
# CONTRACT: sanitize_svg(text) -> text либо SvgSanitizeError; SVG обязан парситься xml.etree.ElementTree.
#           Разрешены только теги whitelist (svg,g,rect,text,line,path,circle,defs,marker,polyline),
#           href/xlink:href — только внутренние (#...), url(...) — только url(#...), DOCTYPE/ENTITY запрещены.
# DEPENDENCIES: xml.etree.ElementTree, re (stdlib)
# GRACE-MARKUP: v21.0
"""Санитайз SVG: defense-in-depth для детерминированного и LLM-улучшенного результата."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Final

ALLOWED_TAGS: Final[frozenset[str]] = frozenset(
    {"svg", "g", "rect", "text", "line", "path", "circle", "defs", "marker", "polyline"}
)
_URL_RE: Final[re.Pattern[str]] = re.compile(r"url\(\s*['\"]?([^)'\"]*)['\"]?\s*\)", re.IGNORECASE)
_FORBIDDEN_SUBSTRINGS: Final[tuple[str, ...]] = ("<!doctype", "<!entity")


class SvgSanitizeError(ValueError):
    """
    @class SvgSanitizeError
    @contract SVG не прошёл проверку безопасности/валидности (не отдаётся наружу).
    @dependencies нет
    @grace-markup v21.0
    """


def _local(tag: str) -> str:
    """@contract Локальное имя XML-тега/атрибута без namespace-префикса."""
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _url_targets(value: str) -> list[str]:
    """@contract Все цели url(...) в значении атрибута."""
    return [match.group(1).strip() for match in _URL_RE.finditer(value)]


def _check_attr(name: str, value: str) -> None:
    """
    @contract Проверяет один атрибут элемента SVG на опасные конструкции.
    @pre name — имя атрибута из разобранного XML; value — строковое значение.
    @post Поднимает SvgSanitizeError при on*-обработчике, внешнем href, javascript:/data: или внешнем url().
    @param name Имя атрибута.
    @param value Значение атрибута.
    @throws SvgSanitizeError при нарушении политики.
    @belief [INVARIANT: no_external_refs] внешние ссылки и обработчики событий в SVG не проходят.
    """
    local = _local(name)
    if local.startswith("on"):
        raise SvgSanitizeError(f"event_handler:{local}")
    lowered = value.lower()
    if "javascript:" in lowered or "data:" in lowered:
        raise SvgSanitizeError("unsafe_scheme")
    if local == "href" or name.lower().endswith("}href") or local == "src":
        if not value.strip().startswith("#"):
            raise SvgSanitizeError("external_href")
    for target in _url_targets(value):
        if not target.startswith("#"):
            raise SvgSanitizeError("external_url")
    if "url(" in lowered and not _URL_RE.search(value):
        raise SvgSanitizeError("malformed_url")


def sanitize_svg(svg_text: str) -> str:
    """
    @contract Проверяет SVG на whitelist тегов и безопасность атрибутов; возвращает исходный текст.
    @pre svg_text — строка SVG (детерминированный шаблон или результат LLM-компоновки).
    @post Текст валиден как XML (ElementTree.fromstring), корень svg, запрещённых тегов/атрибутов нет.
    @param svg_text SVG-разметка.
    @return str — тот же текст (без пересборки, чтобы сохранить форматирование).
    @throws SvgSanitizeError если SVG пуст, не парсится, содержит DOCTYPE/script/foreignObject/image/on*/внешние ссылки.
    @belief [INVARIANT: whitelist_tags] только svg,g,rect,text,line,path,circle,defs,marker,polyline.
    """
    if not isinstance(svg_text, str) or not svg_text.strip():
        raise SvgSanitizeError("empty")
    lowered = svg_text.lower()
    for needle in _FORBIDDEN_SUBSTRINGS:
        if needle in lowered:
            raise SvgSanitizeError(f"forbidden:{needle}")
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        raise SvgSanitizeError("xml_invalid") from exc
    if _local(root.tag) != "svg":
        raise SvgSanitizeError("root_not_svg")
    for elem in root.iter():
        tag = _local(elem.tag)
        if tag not in ALLOWED_TAGS:
            raise SvgSanitizeError(f"tag:{tag}")
        for attr_name, attr_value in elem.attrib.items():
            _check_attr(attr_name, str(attr_value))
    return svg_text
