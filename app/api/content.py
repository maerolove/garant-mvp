# MODULE: api.content
# PURPOSE: Публичный контент карты требований (C4): GET /modules, /map, /laws, /calendar и заявка
#          менеджеру POST /leads. Без Bearer, без записи в БД.
# CONTRACT: GET /modules -> {ok,slogan,as_of,modules:[{id,title,description,enabled}]} (no-store).
#           /map (гейт map) -> {ok:true, ...map_2027.json} (public, max-age=300).
#           /laws (гейт laws) -> {ok,as_of,laws,disclaimer}; /calendar (гейт map) -> {ok,as_of,calendar,checklists}.
#           Выключенный модуль -> 503 {"ok":false,"reason":"module_disabled"}; нет контента ->
#           503 {"ok":false,"reason":"content_unavailable"}.
#           POST /leads (гейт manager, тело ≤4 КБ) -> 200 {ok:true,delivered:true} либо
#           {ok:true,delivered:false,fallback:"bot",bot_links:{max,tg}}; 400/413/429/503.
#           Текст и контакт заявки НЕ пишутся в БД и НЕ логируются (только длины/флаги).
# DEPENDENCIES: fastapi, app.core.modules, app.api.modules_gate, app.core.log
# GRACE-MARKUP: v21.0
"""Публичные эндпоинты карты требований и заявка менеджеру без хранения ПДн."""

from __future__ import annotations

import json
import time
from collections import deque
from typing import Any, Final

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.api.modules_gate import is_module_enabled, module_disabled_response
from app.core.log import block, get_logger
from app.core.modules import module_list

_LOG = get_logger("api.content")
router = APIRouter(tags=["content"])

_LEAD_BODY_LIMIT_BYTES: Final[int] = 4 * 1024
_LEAD_LIMITS: Final[tuple[tuple[str, int], ...]] = (
    ("topic", 100),
    ("message", 1000),
    ("contact", 200),
    ("name", 100),
    ("org", 200),
)
_BOT_LINKS: Final[dict[str, str]] = {
    "max": "https://max.ru/se15235291_bot",
    "tg": "https://t.me/Frdogarantbot",
}
# Рейт-лимит заявок: in-memory скользящее окно на процесс (константы модульные для тестов).
_LEAD_WINDOW_S: Final[float] = 3600.0
_LEAD_MAX_PER_WINDOW: Final[int] = 30
_LEAD_TIMES: deque[float] = deque()
_INVALID_JSON: Final[object] = object()


def _content(request: Request) -> dict[str, Any] | None:
    """
    @contract Возвращает загруженный контент карты из app.state либо None.
    @pre lifespan выполнен (или контент не загружен из-за ошибки файла).
    @post dict (map_2027.json) либо None -> эндпоинты отдают 503 content_unavailable.
    @param request Запрос FastAPI.
    @return dict[str, Any] | None
    """
    value = getattr(request.app.state, "content", None)
    return value if isinstance(value, dict) else None


def _content_unavailable() -> JSONResponse:
    """@contract Ответ 503, если контент карты не загружен/битый."""
    return JSONResponse({"ok": False, "reason": "content_unavailable"}, status_code=503)


def _meta(content: dict[str, Any]) -> dict[str, Any]:
    """@contract Безопасно достаёт meta-объект контента (пустой dict при отсутствии/неверном типе)."""
    meta = content.get("meta")
    return meta if isinstance(meta, dict) else {}


def _as_of(content: dict[str, Any]) -> str:
    """@contract Строка даты актуальности контента (meta.as_of) или ''."""
    return str(_meta(content).get("as_of") or "")


@router.get("/modules")
async def get_modules(request: Request) -> JSONResponse:
    """
    @contract GET /modules — список 12 включаемых модулей с флагами enabled (без Bearer).
    @pre settings.garant_modules прочитан (пусто -> все включены); контент может быть не загружен.
    @post 200 {"ok":true,"slogan":<из map>,"as_of":<meta.as_of>,"modules":[{id,title,description,enabled}]},
          Cache-Control: no-store.
    @param request Запрос FastAPI.
    @return JSONResponse
    @belief [INVARIANT] список модулей отдаётся всегда (даже при content_unavailable), slogan/as_of — ''.
    """
    content = _content(request)
    slogan = str(content.get("slogan") or "") if content is not None else ""
    as_of = _as_of(content) if content is not None else ""
    settings = getattr(request.app.state, "settings", None)
    payload = {
        "ok": True,
        "slogan": slogan,
        "as_of": as_of,
        "modules": module_list(settings),
    }
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get("/map")
async def get_map(request: Request) -> JSONResponse:
    """
    @contract GET /map — полная карта требований (map_2027.json + ok:true), гейт модуля map.
    @pre модуль map включён; контент загружен lifespan.
    @post 200 JSON (meta, slogan, laws, domains, calendar_2027, checklists) + "ok": true,
          Cache-Control: public, max-age=300; 503 module_disabled / content_unavailable.
    @param request Запрос FastAPI.
    @return JSONResponse
    @belief [INVARIANT] содержимое файла не модифицируется (кроме добавления "ok": true).
    """
    if not is_module_enabled(request, "map"):
        return module_disabled_response()
    content = _content(request)
    if content is None:
        return _content_unavailable()
    payload: dict[str, Any] = {"ok": True}
    payload.update(content)
    return JSONResponse(payload, headers={"Cache-Control": "public, max-age=300"})


@router.get("/laws")
async def get_laws(request: Request) -> JSONResponse:
    """
    @contract GET /laws — реестр НПА из контента (гейт модуля laws).
    @pre модуль laws включён; контент загружен.
    @post 200 {"ok":true,"as_of":...,"laws":[...],"disclaimer":...}; 503 module_disabled/content_unavailable.
    @param request Запрос FastAPI.
    @return JSONResponse
    @belief [INVARIANT] законы не дублируются в коде — только из map_2027.json.
    """
    if not is_module_enabled(request, "laws"):
        return module_disabled_response()
    content = _content(request)
    if content is None:
        return _content_unavailable()
    laws = content.get("laws")
    payload = {
        "ok": True,
        "as_of": _as_of(content),
        "disclaimer": str(_meta(content).get("disclaimer") or ""),
        "laws": laws if isinstance(laws, list) else [],
    }
    return JSONResponse(payload, headers={"Cache-Control": "public, max-age=300"})


@router.get("/calendar")
async def get_calendar(request: Request) -> JSONResponse:
    """
    @contract GET /calendar — календарь 2027 и чек-листы из контента (гейт модуля map).
    @pre модуль map включён; контент загружен.
    @post 200 {"ok":true,"as_of":...,"calendar":[...],"checklists":[...]};
          503 module_disabled / content_unavailable.
    @param request Запрос FastAPI.
    @return JSONResponse
    """
    if not is_module_enabled(request, "map"):
        return module_disabled_response()
    content = _content(request)
    if content is None:
        return _content_unavailable()
    calendar = content.get("calendar_2027")
    checklists = content.get("checklists")
    payload = {
        "ok": True,
        "as_of": _as_of(content),
        "calendar": calendar if isinstance(calendar, list) else [],
        "checklists": checklists if isinstance(checklists, list) else [],
    }
    return JSONResponse(payload, headers={"Cache-Control": "public, max-age=300"})


async def _read_lead_body(request: Request) -> tuple[bytes | None, int]:
    """
    @contract Читает JSON-тело POST /leads потоком с лимитом 4 КБ.
    @pre Content-Length может отсутствовать/быть нечисловым; тело может быть пустым.
    @post (bytes, 200) при успехе; (None, 413) если тело больше лимита (Content-Length до чтения).
    @param request Запрос FastAPI.
    @return tuple[bytes | None, int]
    @belief [INVARIANT: bounded_read] тело больше 4 КБ не читается целиком.
    """
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > _LEAD_BODY_LIMIT_BYTES:
                return None, 413
        except ValueError:
            pass
    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > _LEAD_BODY_LIMIT_BYTES:
            return None, 413
    return bytes(buffer), 200


def _lead_value(raw: Any, limit: int) -> str:
    """
    @contract Нормализует поле заявки: только строка, trim, обрезка до limit.
    @pre raw — значение из JSON (любой тип).
    @post str без крайних пробелов, ≤ limit; не-строка -> ''.
    @param raw Сырое значение.
    @param limit Максимальная длина.
    @return str
    """
    if not isinstance(raw, str):
        return ""
    return raw.strip()[:limit]


def _rate_allow(now: float | None = None) -> bool:
    """
    @contract In-memory рейт-лимит заявок: не более _LEAD_MAX_PER_WINDOW за _LEAD_WINDOW_S.
    @pre вызывается из event loop (один процесс).
    @post True и фиксация времени при разрешении; False при превышении окна.
    @param now Момент времени (monotonic; None -> сейчас).
    @return bool
    @belief [INVARIANT] старые отметки вычищаются из окна (память не растёт бесконечно).
    """
    moment = time.monotonic() if now is None else now
    cutoff = moment - _LEAD_WINDOW_S
    while _LEAD_TIMES and _LEAD_TIMES[0] <= cutoff:
        _LEAD_TIMES.popleft()
    if len(_LEAD_TIMES) >= _LEAD_MAX_PER_WINDOW:
        return False
    _LEAD_TIMES.append(moment)
    return True


def _lead_text(lead: dict[str, str]) -> str:
    """
    @contract Текст заявки для отправки менеджеру (тема, имя, организация, контакт, сообщение).
    @pre lead — словарь после allowlist-нормализации.
    @post Непустая строка ≤ ~1700 символов; пустые поля не включаются.
    @param lead Нормализованные поля заявки.
    @return str
    """
    lines = ["Заявка из приложения ГАРАНТ"]
    for label, key in (
        ("Тема", "topic"),
        ("Имя", "name"),
        ("Организация", "org"),
        ("Контакт", "contact"),
        ("Сообщение", "message"),
    ):
        if lead.get(key):
            lines.append(f"{label}: {lead[key]}")
    return "\n".join(lines)


async def _deliver_lead(request: Request, lead: dict[str, str]) -> tuple[bool, str]:
    """
    @contract Отправляет текст заявки в настроенный чат (LEADS_CHANNEL=max|tg, LEADS_CHAT_ID).
    @pre app.state.settings и клиенты каналов доступны (max_client, tg_client).
    @post (True, channel) при успешной отправке; (False, channel|"none") если канал не настроен,
          клиент отсутствует или отправка упала (WARN без текста и контакта).
    @param request Запрос FastAPI.
    @param lead Нормализованные поля заявки.
    @return tuple[bool, str]
    @belief [INVARIANT: lead_no_pii_logs] текст заявки, контакт и имя не попадают в лог.
    """
    settings = getattr(request.app.state, "settings", None)
    channel = str(getattr(settings, "leads_channel", "") or "").strip().lower()
    chat_id = str(getattr(settings, "leads_chat_id", "") or "").strip()
    if channel not in ("max", "tg"):
        return False, "none"
    if not chat_id:
        return False, channel
    client = getattr(request.app.state, "max_client" if channel == "max" else "tg_client", None)
    if client is None:
        return False, channel
    try:
        await client.send_message(chat_id, _lead_text(lead))
    except Exception as exc:  # noqa: BLE001 — сбой отправки не должен ронять приём заявки
        _LOG.warning(
            block("api.content", "deliver_lead", "WARN", f"channel={channel} error={type(exc).__name__}")
        )
        return False, channel
    return True, channel


def _parse_lead(raw_body: bytes) -> tuple[dict[str, str] | None, str]:
    """
    @contract Разбирает и allowlist-нормализует JSON-тело заявки.
    @pre raw_body — уже ограниченные байты тела (≤4 КБ).
    @post (lead, "") при валидном JSON-объекте; (None, "invalid_json") для пустого/битого JSON;
          (None, "invalid_body") если верхний уровень — не объект.
    @param raw_body Байты тела запроса.
    @return tuple[dict[str, str] | None, str]
    @belief [INVARIANT: lead_allowlist] только 5 разрешённых полей, остальные молча отбрасываются.
    """
    try:
        data: Any = json.loads(raw_body.decode("utf-8")) if raw_body else _INVALID_JSON
    except (ValueError, UnicodeDecodeError):
        data = _INVALID_JSON
    if data is _INVALID_JSON:
        return None, "invalid_json"
    if not isinstance(data, dict):
        return None, "invalid_body"
    lead = {key: _lead_value(data.get(key), limit) for key, limit in _LEAD_LIMITS}
    return lead, ""


@router.post("/leads")
async def create_lead(request: Request) -> JSONResponse:
    """
    @contract POST /leads — приём заявки менеджеру (гейт модуля manager, тело ≤4 КБ).
    @pre Тело JSON-объект: topic (≤100), message (≤1000), contact (≤200), name (≤100), org (≤200);
         нужно непустое message ИЛИ contact. Ничего не пишется в БД и в логи.
    @post 200 {"ok":true,"delivered":true} либо
          {"ok":true,"delivered":false,"fallback":"bot","bot_links":{"max":...,"tg":...}};
          400 invalid_json / invalid_body / empty_lead; 413 too_big; 429 rate_limited;
          503 module_disabled.
    @param request Запрос FastAPI.
    @return JSONResponse
    @belief [INVARIANT: lead_no_storage] ни БД, ни аудит, ни лог не содержат текст/контакт заявки.
    @belief [INVARIANT: lead_allowlist] только 5 разрешённых полей, остальные молча отбрасываются.
    """
    if not is_module_enabled(request, "manager"):
        return module_disabled_response()
    raw_body, status = await _read_lead_body(request)
    if raw_body is None:
        reason = "too_big" if status == 413 else "invalid_json"
        return JSONResponse({"ok": False, "reason": reason}, status_code=status)
    lead, error = _parse_lead(raw_body)
    if lead is None:
        return JSONResponse({"ok": False, "reason": error}, status_code=400)
    if not lead["message"] and not lead["contact"]:
        return JSONResponse({"ok": False, "reason": "empty_lead"}, status_code=400)
    if not _rate_allow():
        _LOG.warning(block("api.content", "create_lead", "RATE", "rate_limited"))
        return JSONResponse(
            {"ok": False, "reason": "rate_limited"}, status_code=429, headers={"Retry-After": "60"}
        )
    delivered, channel = await _deliver_lead(request, lead)
    _LOG.info(
        block(
            "api.content",
            "create_lead",
            "END",
            (
                f"topic_len={len(lead['topic'])} has_contact={bool(lead['contact'])} "
                f"delivered={delivered} channel={channel}"
            ),
        )
    )
    if delivered:
        return JSONResponse({"ok": True, "delivered": True})
    return JSONResponse(
        {
            "ok": True,
            "delivered": False,
            "fallback": "bot",
            "bot_links": dict(_BOT_LINKS),
        }
    )
