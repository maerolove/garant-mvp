# MODULE: core.svg
# PURPOSE: SVG-схема инфраструктуры (B7): детерминированный layout/render + опциональный LLM + санитайз.
# CONTRACT: Наружу отдаются build_schema/build_layout/render_svg/sanitize_svg и request_suggestion.
# DEPENDENCIES: stdlib (xml.etree, html, textwrap, urllib), app.core.log
# GRACE-MARKUP: v21.0
"""Пакет генерации SVG-схемы инфраструктуры."""

from __future__ import annotations

from app.core.svg.llm import parse_suggestion, request_suggestion
from app.core.svg.sanitize import ALLOWED_TAGS, SvgSanitizeError, sanitize_svg
from app.core.svg.schema import (
    apply_improvements,
    build_layout,
    build_schema,
    describe_layout,
    render_svg,
    validate_suggestion,
)

__all__ = [
    "ALLOWED_TAGS",
    "SvgSanitizeError",
    "apply_improvements",
    "build_layout",
    "build_schema",
    "describe_layout",
    "parse_suggestion",
    "render_svg",
    "request_suggestion",
    "sanitize_svg",
    "validate_suggestion",
]
