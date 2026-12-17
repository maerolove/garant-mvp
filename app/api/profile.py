# MODULE: api.profile
# PURPOSE: HTTP-доступ к профилю клиента (B5): карточка, экспорт файла, импорт с кодом, удаление.
# CONTRACT: Bearer-авторизация по API_TOKEN (если задан; пусто = dev, эндпоинты открыты).
#           Ответы не содержат ПДн, chat_ref и кодов; код импорта принимается только телом запроса,
#           не логируется и не сохраняется. Тело ограничено PROFILE_MAX_FILE_BYTES (413 при превышении,
#           проверка Content-Length до чтения + потоковое чтение с обрезкой). apply-import НЕ принимает
#           chat_ref из тела: привязка вычисляется только сервером; client_id пути сверяется с тикетом.
# DEPENDENCIES: fastapi, asyncio, email.parser, app.core.profile.service, app.api.auth
# GRACE-MARKUP: v21.0
"""Эндпоинты профиля. Работают с тем же ProfileService, что и бот (одна БД, один аудит)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from email import policy as email_policy
from email.parser import BytesParser
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from app.api.auth import require_api_token
from app.api.modules_gate import require_module
from app.core.log import block, get_logger
from app.core.profile.service import ProfileError, ProfileService
from app.db.repositories import RepositoryBusy

_LOG = get_logger("api.profile")
router = APIRouter(
    tags=["profile"],
    dependencies=[Depends(require_api_token), Depends(require_module("profile"))],
)
# Публичный роутер без Bearer: одноразовая ссылка экспорта /e/{token} (capability URL, как /d/{token}).
export_router = APIRouter(tags=["profile"])

_JSON_BODY_LIMIT_BYTES = 16 * 1024  # служебные JSON-тела (token/code/bind/confirm) — маленькие
_MULTIPART_OVERHEAD_BYTES = 16 * 1024  # запас на boundary/заголовки частей multipart


class PayloadTooLarge(Exception):
    """
    @class PayloadTooLarge
    @contract Тело запроса превышает допустимый лимит (ответ 413).
    @dependencies нет
    @grace-markup v21.0
    """


def _too_large() -> JSONResponse:
    """@contract Стандартный ответ 413 при превышении лимита тела."""
    return JSONResponse({"ok": False, "reason": "too_big"}, status_code=413)


def _token_tag(token: str) -> str:
    """@contract Короткий безопасный тег токена для логов: sha256(token)[:8] (сам токен не логируется)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:8]


def _service(request: Request) -> ProfileService:
    """
    @contract Возвращает ProfileService из app.state.
    @pre lifespan выполнен (сервис создан в main).
    @post Сервис готов к операциям; при отсутствии — RuntimeError.
    @param request Запрос FastAPI.
    @return ProfileService
    @throws RuntimeError если приложение поднято без профиля (ошибка конфигурации).
    @belief [INVARIANT] API и бот используют один и тот же экземпляр сервиса.
    """
    service = getattr(request.app.state, "profiles", None)
    if service is None:
        raise RuntimeError("profile service is not configured")
    return service


@router.get("/profile/{client_id}")
async def profile_card(client_id: str, request: Request) -> JSONResponse:
    """
    @contract GET /profile/{client_id} — карточка профиля без ПДн.
    @pre client_id соответствует существующему профилю; при API_TOKEN задан — Bearer проверен.
    @post 200 с публичными полями либо 404.
    @param client_id Идентификатор профиля.
    @param request Запрос FastAPI.
    @return JSONResponse
    @belief [INVARIANT] в карточке нет chat_ref, ответов целиком и кодов.
    """
    card = _service(request).by_id(client_id)
    if card is None:
        return JSONResponse({"ok": False, "reason": "not_found"}, status_code=404)
    return JSONResponse({"ok": True, "profile": _service(request).card_dict(card)})


@router.get("/profile/{client_id}/export")
async def profile_export(client_id: str, request: Request) -> Response:
    """
    @contract GET /profile/{client_id}/export — зашифрованный файл профиля (attachment).
    @pre Профиль существует; при API_TOKEN задан — Bearer проверен.
    @post 200 с application/json и Content-Disposition; 404 при отсутствии профиля.
    @param client_id Идентификатор профиля.
    @param request Запрос FastAPI.
    @return Response
    @belief [INVARIANT] файл содержит только schema/kdf/nonce/ciphertext/tag/created_at.
    @belief [INVARIANT] код шифрования в файле и ответе отсутствует (выдаётся только в чате).
    """
    service = _service(request)
    try:
        filename, payload = await asyncio.to_thread(service.download, client_id)
    except ProfileError:
        return JSONResponse({"ok": False, "reason": "no_export"}, status_code=404)
    body = json.dumps(payload, ensure_ascii=False)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


@export_router.get("/e/{token}")
async def profile_export_one_time(token: str, request: Request) -> Response:
    """
    @contract GET /e/{token} — одноразовая отдача зашифрованного файла профиля БЕЗ Bearer (как /d/{token}).
    @pre token — токен из ссылки в чате (в БД хранится только sha256(token)); TTL 15 минут.
    @post 200 application/json (garant-profile/2), Content-Disposition: attachment, Cache-Control: no-store;
          404 если ссылка неизвестна, истекла или уже использована; 503 если БД занята.
    @param token Одноразовый токен ссылки экспорта.
    @param request Запрос FastAPI.
    @return Response
    @belief [INVARIANT: one_time_export] атомарный claim: повторный/параллельный запрос получает 404.
    @belief [AUDIT] открытый токен не логируется (только sha256(token)[:8] в сервисе).
    """
    service = _service(request)
    try:
        item = await asyncio.to_thread(service.download_by_token, token)
    except RepositoryBusy:
        _LOG.warning(block("api.profile", "profile_export_one_time", "BUSY", "db busy"))
        return JSONResponse(
            {"ok": False, "reason": "busy"}, status_code=503, headers={"Retry-After": "1"}
        )
    if item is None:
        return JSONResponse({"ok": False, "reason": "not_found_or_expired"}, status_code=404)
    filename, payload = item
    body = json.dumps(payload, ensure_ascii=False)
    return Response(
        content=body,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/profile/import")
async def profile_import(request: Request) -> JSONResponse:
    """
    @contract POST /profile/import — принимает файл профиля (≤64 КБ) и создаёт тикет импорта.
    @pre Тело — JSON-файл профиля (multipart `file` или сырое тело); Content-Length проверяется до чтения.
    @post 200 {"ok":true,"token":...,"attempts_left":N}; 400 с причиной; 413 если тело > лимита.
    @param request Запрос FastAPI.
    @return JSONResponse
    @throws ничего: ошибки валидации превращаются в 400/413.
    @belief [INVARIANT] до ввода кода содержимое не расшифровывается и не сохраняется.
    @belief [INVARIANT: bounded_read] тело больше лимита не читается целиком (413 на раннем шаге).
    """
    try:
        raw = await _read_body(request)
    except PayloadTooLarge:
        return _too_large()
    if raw is None:
        return JSONResponse({"ok": False, "reason": "empty_body"}, status_code=400)
    try:
        ticket = _service(request).begin_import(raw)
    except ProfileError as exc:
        return JSONResponse({"ok": False, "reason": exc.code}, status_code=400)
    _LOG.info(block("api.profile", "profile_import", "END", f"token={_token_tag(ticket.token)}"))
    return JSONResponse(
        {
            "ok": True,
            "token": ticket.token,
            "needs_code": ticket.needs_code,
            "attempts_left": ticket.attempts_left,
        }
    )


def _declared_too_large(request: Request, limit: int) -> bool:
    """
    @contract Проверяет заголовок Content-Length до чтения тела.
    @pre limit > 0; Content-Length может отсутствовать/быть нечисловым.
    @post True, если заявленная длина больше лимита (тело не читается — сразу 413).
    @param request Запрос FastAPI.
    @param limit Лимит в байтах.
    @return bool
    @belief [INVARIANT: early_reject] гигантский Content-Length не приводит к чтению потока.
    """
    declared = request.headers.get("content-length")
    if not declared:
        return False
    try:
        value = int(declared)
    except ValueError:
        return False
    return value > limit


async def _read_limited(request: Request, limit: int) -> bytes:
    """
    @contract Читает тело запроса потоком не более limit байт (+1 для детекта превышения).
    @pre request.stream() доступен; limit > 0.
    @post Возвращает байты тела; при превышении лимита поднимает PayloadTooLarge, не читая остаток.
    @param request Запрос FastAPI.
    @param limit Максимум байт.
    @return bytes
    @throws PayloadTooLarge если Content-Length > limit или поток превысил limit.
    @belief [INVARIANT: bounded_read] память ограничена limit байт независимо от размера запроса.
    """
    if _declared_too_large(request, limit):
        raise PayloadTooLarge()
    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > limit:
            raise PayloadTooLarge()
    return bytes(buffer)


def _multipart_file(raw: bytes, content_type: str) -> bytes | None:
    """
    @contract Извлекает содержимое части `file` из уже ограниченного по размеру multipart-тела.
    @pre raw — байты тела ≤ limit+overhead; content_type содержит boundary.
    @post Возвращает байты файла/текстового поля `file` либо None (часть не найдена/не multipart).
    @param raw Тело запроса.
    @param content_type Заголовок Content-Type с boundary.
    @return bytes | None
    @belief [INVARIANT] парсинг идёт stdlib email по уже прочитанным ограниченным байтам.
    """
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8", errors="replace")
    try:
        message = BytesParser(policy=email_policy.default).parsebytes(header + raw)
    except Exception:  # noqa: BLE001 — битый multipart трактуем как «файла нет»
        return None
    if not message.is_multipart():
        return None
    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        if part.get_param("name", header="content-disposition") != "file":
            continue
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            return payload
        text_payload = part.get_payload(decode=False)
        if isinstance(text_payload, str):
            return text_payload.encode("utf-8")
    return None


async def _read_body(request: Request) -> bytes | None:
    """
    @contract Извлекает содержимое файла из multipart или сырого тела запроса с ограничением размера.
    @pre Тело может быть multipart (`file`) либо application/json; лимит из настроек (64 КБ).
    @post Возвращает байты файла или None, если тело пустое; при превышении лимита — PayloadTooLarge.
    @param request Запрос FastAPI.
    @return bytes | None
    @throws PayloadTooLarge если тело/файл больше PROFILE_MAX_FILE_BYTES.
    @belief [INVARIANT] поддерживаются оба способа, чтобы работали и бот, и WebUI.
    @belief [INVARIANT: bounded_read] сырое тело читается потоком до limit, multipart — до limit+overhead.
    """
    limit = max(1, int(request.app.state.settings.profile_max_file_bytes))
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        raw = await _read_limited(request, limit + _MULTIPART_OVERHEAD_BYTES)
        payload = _multipart_file(raw, content_type)
        if payload is None:
            return None
        if len(payload) > limit:
            raise PayloadTooLarge()
        return payload or None
    raw = await _read_limited(request, limit)
    return raw or None


async def _read_json(request: Request, limit: int = _JSON_BODY_LIMIT_BYTES) -> dict[str, Any] | None:
    """
    @contract Читает ограниченное JSON-тело запроса (служебные тела token/code/bind/confirm).
    @pre limit > 0; тело может отсутствовать.
    @post Возвращает dict либо None при пустом/битом/не-объектном JSON; при превышении — PayloadTooLarge.
    @param request Запрос FastAPI.
    @param limit Максимум байт тела.
    @return dict[str, Any] | None
    @throws PayloadTooLarge если тело больше limit.
    @belief [INVARIANT: bounded_read] служебный JSON не может раздуть память процесса.
    """
    raw = await _read_limited(request, limit)
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


@router.post("/profile/{client_id}/apply-import")
async def profile_apply_import(client_id: str, request: Request) -> JSONResponse:
    """
    @contract POST /profile/{client_id}/apply-import — применяет импорт как новую версию.
    @pre Тело {"token": <token>, "code": <код>, "bind"?: bool}. Поле chat_ref из тела ИГНОРИРУЕТСЯ:
         HMAC чата берётся только из сохранённой привязки профиля client_id (серверный источник).
         client_id пути обязан совпадать с client_id из расшифрованного тикета.
    @post 200 {"ok":true,"client_id","profile_version","diff":{...}};
          400 (bad_code/conflict/...) с attempts_left; 404 client_mismatch; 413 слишком большое тело.
    @param client_id Идентификатор профиля из пути.
    @param request Запрос FastAPI.
    @return JSONResponse
    @belief [INVARIANT] без подтверждения (bind) чужой профиль не перезаписывается.
    @belief [INVARIANT: server_side_binding] клиент не может задать chat_ref запросом.
    @belief [INVARIANT: no_loop_block] scrypt-проверка кода выполняется в threadpool (asyncio.to_thread).
    """
    service = _service(request)
    client_key = str(client_id or "").strip()
    if not client_key:
        return JSONResponse({"ok": False, "reason": "client_id_required"}, status_code=400)
    try:
        body = await _read_json(request)
    except PayloadTooLarge:
        return _too_large()
    if body is None:
        return JSONResponse({"ok": False, "reason": "invalid_json"}, status_code=400)
    token = str(body.get("token", ""))
    code = str(body.get("code", ""))
    bind = bool(body.get("bind", False))
    repository = request.app.state.repo
    row = repository.profile_by_id(client_key)
    server_chat_ref = str(row.get("chat_ref") or "") if row is not None else ""
    try:
        ticket = await asyncio.to_thread(service.submit_code, token, code, chat_ref=server_chat_ref)
    except ProfileError as exc:
        payload: dict[str, Any] = {"ok": False, "reason": exc.code}
        if exc.attempts_left:
            payload["attempts_left"] = exc.attempts_left
        return JSONResponse(payload, status_code=400)
    if ticket.client_id and ticket.client_id != client_key:
        _LOG.warning(block("api.profile", "profile_apply_import", "SKIP", "client_mismatch"))
        return JSONResponse({"ok": False, "reason": "client_mismatch"}, status_code=404)
    try:
        card = await asyncio.to_thread(
            service.apply_import, token, chat_ref=server_chat_ref, bind=bind
        )
    except ProfileError as exc:
        payload = {"ok": False, "reason": exc.code}
        if exc.attempts_left:
            payload["attempts_left"] = exc.attempts_left
        return JSONResponse(payload, status_code=400)
    return JSONResponse(
        {
            "ok": True,
            "client_id": card.client_id,
            "profile_version": card.version,
            "diff": {key: list(value) for key, value in ticket.diff.items()},
        }
    )


@router.post("/profile/{client_id}/delete")
async def profile_delete(client_id: str, request: Request) -> JSONResponse:
    """
    @contract POST /profile/{client_id}/delete — удаляет профиль (требует confirm=true).
    @pre Тело {"confirm": true} (ограниченный JSON); при API_TOKEN задан — Bearer проверен.
    @post 200 {"ok":true,"deleted":bool} либо 400 без подтверждения; 413 при гигантском теле.
    @param client_id Идентификатор профиля.
    @param request Запрос FastAPI.
    @return JSONResponse
    @belief [INVARIANT] удаление невозможно без явного подтверждения; факт пишется в аудит.
    """
    try:
        body = await _read_json(request)
    except PayloadTooLarge:
        return _too_large()
    if body is None:
        body = {}
    if not body.get("confirm"):
        return JSONResponse({"ok": False, "reason": "confirmation_required"}, status_code=400)
    deleted = _service(request).delete(client_id)
    _LOG.info(block("api.profile", "profile_delete", "END", f"client={client_id[:12]} deleted={deleted}"))
    return JSONResponse({"ok": True, "deleted": deleted})
