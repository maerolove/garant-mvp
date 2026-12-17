# MODULE: core.ai
# PURPOSE: ИИ-помощник (B9): детерминированные ответы FAQ + опциональный OpenRouter (без ПДн).
# CONTRACT: Наружу отдаётся Assistant.answer(question, chat_hash, org_type) -> текст с дисклеймером.
# DEPENDENCIES: stdlib urllib/json, app.config, app.core.pii_guard, app.core.dialog.ui_texts
# GRACE-MARKUP: v21.0
"""Пакет ИИ-помощника."""

from __future__ import annotations

from app.core.ai.assistant import Assistant

__all__ = ["Assistant"]
