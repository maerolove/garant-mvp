# MODULE: core.dialog.ui_texts
# PURPOSE: Загрузка секции `ui` сценария (подписи кнопок, тексты меню/ИИ/справки) без изменения движка.
# CONTRACT: Тексты UI берутся из 152_ord.json → ui.{menu_title,buttons,texts,faq}; при отсутствии ключа
#           используется встроенный фолбэк (сценарий может быть старой версии). Ключи texts/questions не меняются.
# DEPENDENCIES: json, pathlib, functools
# GRACE-MARKUP: v21.0
"""UI-тексты и подписи кнопок из сценария (единый источник для MAX/TG/ИИ)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

DEFAULT_UI: dict[str, Any] = {
    "menu_title": "Главное меню ГАРАНТ. Выберите действие или задайте вопрос:",
    "buttons": {
        "fill": "📝 Подготовить комплект",
        "profile": "👤 Мой профиль",
        "ai": "❓ Спросить ИИ",
        "what": "📦 Что входит в комплект",
        "contact": "📞 Связаться",
        "home": "🏠 В меню",
        "back": "⬅ Назад",
        "skip": "⏭ Пропустить",
        "ok": "✅ Подтвердить",
        "edit": "✏️ Изменить",
        "download": "📥 Скачать ZIP",
        "continue": "▶️ Продолжить",
        "update": "✏️ Обновить",
        "restart": "🔄 Заново",
        "accept": "✅ Принимаю условия",
        "manual": "✍️ Ввести название вручную",
        "export": "📤 Экспорт профиля",
        "import": "📥 Импорт профиля",
        "delete": "🗑 Удалить профиль",
    },
    "texts": {
        "ai_prompt": "Задайте вопрос о документах, ЕТК, ОРД, ФРДО или 152-ФЗ. Персональные данные не отправляйте.",
        "ai_fallback": "ИИ-помощник сейчас недоступен. Доступны меню: «Что входит в комплект», «Подготовить комплект».",
        "ai_pii": "В вопросе есть персональные данные ({kinds}). Уберите их и спросите без персональных данных.",
        "ai_limit": "Дневной лимит вопросов к ИИ исчерпан ({limit} в день).",
        "ai_disclaimer": "Не юридическая консультация.",
        "contact": "Связь с менеджером: ответьте на это сообщение — с вами свяжутся. Контакт оператора: {email}.",
        "contact_email_unknown": "уточняется (ответьте на сообщение — менеджер свяжется)",
        "what_header": "Что входит в комплект для «{label}» (готовых шаблонов: {ready}):",
        "what_empty": "Тип организации пока не выбран — нажмите «Подготовить комплект».",
        "what_note": "Точный состав зависит от типа организации и ОС.",
        "stale_button": "Кнопка устарела. Откройте меню заново.",
        "profile_actions_hint": "Действия с профилем:",
        "menu_title": "Главное меню ГАРАНТ. Выберите действие или задайте вопрос:",
        "help": (
            "ГАРАНТ — конструктор документов. Что умею:\n"
            "• «Подготовить комплект» — короткая анкета (тип организации, АРМ, ОС) и ZIP с шаблонами документов.\n"
            "• «Мой профиль» — карточка, экспорт/импорт профиля, удаление.\n"
            "• «Спросить ИИ» — ответы на вопросы о документах, ЕТК, ОРД, ФРДО и 152-ФЗ (без персональных данных).\n"
            "Команды: /start — начать, /menu — меню, /cancel — отменить текущий шаг, /help — эта справка.\n"
            "Не юридическая консультация."
        ),
        "cancel_done": "Текущий шаг отменён. Вы в меню — выберите действие.",
        "cancel_build": "Сборка комплекта уже запущена — отменить её нельзя. Дождитесь ссылки на ZIP.",
        "delete_cancelled": "Удаление отменено. Профиль не изменён.",
        "dialog_busy": "Сейчас идёт импорт или удаление профиля. Завершите шаг или отправьте /cancel, чтобы отменить.",
    },
    "faq": {},
}


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """@contract Рекурсивно сливает секцию ui сценария с фолбэком (значения сценария приоритетны)."""
    result = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = {**result[key], **value}
        else:
            result[key] = value
    return result


@lru_cache(maxsize=8)
def _load_cached(path_str: str) -> dict[str, Any]:
    """@contract Кэшированное чтение секции ui из JSON сценария (битый файл -> фолбэк)."""
    try:
        raw = json.loads(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_UI
    ui = raw.get("ui") if isinstance(raw, dict) else None
    return _merge(DEFAULT_UI, ui) if isinstance(ui, dict) else DEFAULT_UI


def load_ui(scenario_path: Path | str) -> dict[str, Any]:
    """
    @contract Возвращает секцию ui сценария (с фолбэком на DEFAULT_UI).
    @pre scenario_path — путь к 152_ord.json (может отсутствовать в юнит-тестах).
    @post Словарь с ключами menu_title/buttons/texts/faq; результат кэшируется по пути.
    @param scenario_path Путь к сценарию.
    @return dict[str, Any]
    @belief [INVARIANT: texts_from_scenario] подписи кнопок и тексты меню не захардкожены в роутерах.
    """
    return _load_cached(str(scenario_path))


def button_label(ui: dict[str, Any], key: str) -> str:
    """@contract Подпись кнопки по ключу из ui.buttons (фолбэк — сам ключ)."""
    buttons = ui.get("buttons") or {}
    return str(buttons.get(key, DEFAULT_UI["buttons"].get(key, key)))


def ui_text(ui: dict[str, Any], key: str, **values: object) -> str:
    """
    @contract Текст из ui.texts с безопасной подстановкой значений {name}.
    @pre key — ключ ui.texts; отсутствующие значения превращаются в пустую строку.
    @post Возвращает строку; при отсутствии ключа — ключ как есть.
    @param ui Секция ui из load_ui.
    @param key Ключ текста.
    @param values Подстановки.
    @return str
    """
    texts = ui.get("texts") or {}
    template = str(texts.get(key, DEFAULT_UI["texts"].get(key, "")))
    try:
        return template.format_map(_Safe(values))
    except (ValueError, IndexError, KeyError):
        return template


class _Safe(dict):
    """@contract Словарь подстановок: отсутствующий ключ -> ''."""

    def __missing__(self, key: str) -> str:  # noqa: D105 — тривиальная реализация
        return ""
