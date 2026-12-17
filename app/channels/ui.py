# MODULE: channels.ui
# PURPOSE: Кнопки/меню/раскладки для MAX и Telegram (единые ряды кнопок → формат канала).
# CONTRACT: Простой формат кнопки: {"text": str, "payload": str} (callback) или {"text": str, "url": str} (link).
#           MAX: attachments=[{"type":"inline_keyboard","payload":{"buttons": rows}}] (≤7 в ряду, text ≤128,
#           payload ≤1024); TG: reply_markup={"inline_keyboard": rows} (callback_data ≤64 байт).
#           Префиксы callback-payload: m:* (меню), a:<qid>:<value> (ответ анкеты), nav:back|skip,
#           c:accept|ok|edit, p:continue|update|restart|export|import|delete.
# DEPENDENCIES: app.core.dialog.ui_texts
# GRACE-MARKUP: v21.0
"""UI-кнопки: построение рядов и конвертация в MAX/TG."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Final

from app.core.dialog.ui_texts import button_label

MAX_TEXT: Final[int] = 128
MAX_PAYLOAD: Final[int] = 1024
TG_CALLBACK_MAX: Final[int] = 64
_ZIP_URL_RE: Final[re.Pattern[str]] = re.compile(r"(?:https?://[^\s()<>]+)?/d/[A-Za-z0-9_\-]+")


@dataclass(frozen=True, slots=True)
class UiMessage:
    """
    @class UiMessage
    @contract Исходящее сообщение UI: текст + опциональные ряды кнопок (простой формат).
    @dependencies нет
    @grace-markup v21.0
    """

    text: str
    rows: tuple[tuple[dict[str, str], ...], ...] = ()


def btn(ui: dict[str, Any], key: str, payload: str) -> dict[str, str]:
    """@contract Callback-кнопка с подписью из ui.buttons[key] и payload."""
    return {"text": button_label(ui, key), "payload": payload}


def link_btn(ui: dict[str, Any], key: str, url: str) -> dict[str, str]:
    """@contract Link-кнопка с подписью из ui.buttons[key] и URL."""
    return {"text": button_label(ui, key), "url": url}


def chunk_rows(buttons: list[dict[str, str]], per_row: int = 2) -> tuple[tuple[dict[str, str], ...], ...]:
    """@contract Группирует кнопки в ряды по per_row (по 2 в ряд; ≤7 для MAX)."""
    step = max(1, min(int(per_row), 7))
    return tuple(tuple(buttons[i:i + step]) for i in range(0, len(buttons), step))


def main_menu_rows(ui: dict[str, Any], *, with_fill: bool = True) -> tuple[tuple[dict[str, str], ...], ...]:
    """@contract Главное меню: Подготовить комплект / Мой профиль / Спросить ИИ / Что входит / Связаться."""
    rows: list[tuple[dict[str, str], ...]] = []
    if with_fill:
        rows.append((btn(ui, "fill", "m:fill"),))
    rows.append((btn(ui, "profile", "m:profile"), btn(ui, "ai", "m:ai")))
    rows.append((btn(ui, "what", "m:what"), btn(ui, "contact", "m:contact")))
    return tuple(rows)


def profile_menu_rows(ui: dict[str, Any]) -> tuple[tuple[dict[str, str], ...], ...]:
    """@contract Меню вернувшегося клиента: Продолжить / Обновить / Заново / ИИ / Что входит / Связаться."""
    return (
        (btn(ui, "continue", "p:continue"), btn(ui, "update", "p:update")),
        (btn(ui, "restart", "p:restart"), btn(ui, "ai", "m:ai")),
        (btn(ui, "what", "m:what"), btn(ui, "contact", "m:contact")),
    )


def consent_rows(ui: dict[str, Any]) -> tuple[tuple[dict[str, str], ...], ...]:
    """@contract Ряд согласия: кнопка «Принимаю условия» (payload c:accept)."""
    return ((btn(ui, "accept", "c:accept"),),)


def home_rows(ui: dict[str, Any]) -> tuple[tuple[dict[str, str], ...], ...]:
    """@contract Один ряд «В меню»."""
    return ((btn(ui, "home", "m:home"),),)


def help_rows(ui: dict[str, Any]) -> tuple[tuple[dict[str, str], ...], ...]:
    """@contract Кнопки справки /help: Подготовить комплект / Профиль / ИИ / В меню."""
    return (
        (btn(ui, "fill", "m:fill"), btn(ui, "profile", "m:profile")),
        (btn(ui, "ai", "m:ai"), btn(ui, "home", "m:home")),
    )


def question_rows(ui: dict[str, Any], item: Any) -> tuple[tuple[dict[str, str], ...], ...]:
    """
    @contract Кнопки вопроса анкеты: choice — варианты по 2 в ряд + Назад (+ Пропустить для опциональных);
              text/email — Назад (+ Пропустить для опциональных).
    @pre item — Question из DialogEngine (id, type, options, optional).
    @post payload варианта: a:<qid>:<value>; навигация: nav:back / nav:skip.
    @param ui Секция ui сценария.
    @param item Текущий вопрос.
    @return tuple рядов кнопок.
    @belief [INVARIANT: short_payload] payload ≤64 байт (лимит TG callback_data) — значения опций короткие.
    """
    rows: list[tuple[dict[str, str], ...]] = []
    if getattr(item, "type", "") == "choice":
        buttons = [{"text": opt.label, "payload": f"a:{item.id}:{opt.value}"} for opt in item.options]
        rows.extend(chunk_rows(buttons, 2))
    nav: list[dict[str, str]] = []
    if getattr(item, "optional", False):
        nav.append(btn(ui, "skip", "nav:skip"))
    nav.append(btn(ui, "back", "nav:back"))
    rows.append(tuple(nav))
    return tuple(rows)


def summary_rows(ui: dict[str, Any]) -> tuple[tuple[dict[str, str], ...], ...]:
    """@contract Кнопки сводки анкеты: Подтвердить / Изменить / В меню."""
    return (
        (btn(ui, "ok", "c:ok"), btn(ui, "edit", "c:edit")),
        (btn(ui, "home", "m:home"),),
    )


def extract_zip_url(text: str) -> str | None:
    """
    @contract Ищет ссылку /d/{token} в тексте итога сборки.
    @pre text — строка ответа бота.
    @post Возвращает URL (абсолютный или относительный) либо None.
    @param text Текст сообщения.
    @return str | None
    """
    match = _ZIP_URL_RE.search(str(text or ""))
    return match.group(0) if match else None


def build_rows(ui: dict[str, Any], url: str | None) -> tuple[tuple[dict[str, str], ...], ...]:
    """@contract Кнопки после сборки: Скачать ZIP (link, если URL абсолютный) / Профиль / В меню."""
    rows: list[tuple[dict[str, str], ...]] = []
    if url and url.startswith(("http://", "https://")):
        rows.append((link_btn(ui, "download", url),))
    rows.append((btn(ui, "profile", "m:profile"), btn(ui, "home", "m:home")))
    return tuple(rows)


def build_failed_rows(ui: dict[str, Any]) -> tuple[tuple[dict[str, str], ...], ...]:
    """@contract Кнопки при BuildFailed: Подготовить заново / Спросить ИИ / В меню."""
    return (
        (btn(ui, "fill", "m:fill"), btn(ui, "ai", "m:ai")),
        (btn(ui, "home", "m:home"),),
    )


def to_max_buttons(rows: tuple[tuple[dict[str, str], ...], ...]) -> list[list[dict[str, Any]]]:
    """
    @contract Конвертирует ряды кнопок в MAX attachments.inline_keyboard.payload.buttons.
    @pre rows — ряды простых кнопок (≤7 в ряду).
    @post callback → {"type":"callback","text","payload"}; link → {"type":"link","text","url"};
          text обрезается до 128, payload до 1024; пустые ряды отбрасываются.
    @param rows Ряды кнопок.
    @return list[list[dict]]
    @belief [INVARIANT: max_limits] 7 кнопок в ряду, text ≤128, payload ≤1024.
    """
    result: list[list[dict[str, Any]]] = []
    for row in rows:
        out_row: list[dict[str, Any]] = []
        for item in row[:7]:
            text = str(item.get("text", ""))[:MAX_TEXT]
            if item.get("url"):
                out_row.append({"type": "link", "text": text, "url": str(item["url"])})
            elif item.get("payload"):
                out_row.append({"type": "callback", "text": text, "payload": str(item["payload"])[:MAX_PAYLOAD]})
        if out_row:
            result.append(out_row)
    return result


def to_tg_markup(rows: tuple[tuple[dict[str, str], ...], ...]) -> dict[str, Any] | None:
    """
    @contract Конвертирует ряды кнопок в Telegram reply_markup.inline_keyboard.
    @pre rows — ряды простых кнопок; payload ≤64 байт UTF-8 (иначе кнопка пропускается).
    @post {"inline_keyboard": [[{"text","callback_data"|"url"}, ...]]} либо None для пустых рядов.
    @param rows Ряды кнопок.
    @return dict | None
    @belief [INVARIANT: tg_callback_64] слишком длинный callback_data не отправляется (кнопка пропускается).
    """
    keyboard: list[list[dict[str, str]]] = []
    for row in rows:
        out_row: list[dict[str, str]] = []
        for item in row:
            text = str(item.get("text", ""))[:MAX_TEXT]
            if item.get("url"):
                out_row.append({"text": text, "url": str(item["url"])})
            elif item.get("payload"):
                payload = str(item["payload"])
                if len(payload.encode("utf-8")) <= TG_CALLBACK_MAX:
                    out_row.append({"text": text, "callback_data": payload})
        if out_row:
            keyboard.append(out_row)
    return {"inline_keyboard": keyboard} if keyboard else None
