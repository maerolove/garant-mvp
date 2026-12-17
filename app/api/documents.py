# MODULE: api.documents
# PURPOSE: HTTP-доступ к сборке документов (B6): выдача ZIP по одноразовой ссылке /d/{token}
#          и запуск сборки из WebUI (POST /documents/build по client_id или session_id).
# CONTRACT: GET /d/{token} отдаёт application/zip ровно один раз в пределах TTL (иначе 404);
#           POST /documents/build -> 200 {ok,url,documents,warnings,codes,expires_at},
#           422 {ok:false,reason:"build_failed",missing:[...]}, 404 при отсутствии субъекта.
#           Токен выдачи не логируется; в ответах нет ПДн.
# DEPENDENCIES: fastapi, app.core.docgen.zip_builder, app.db.repositories
# GRACE-MARKUP: v21.0
"""Эндпоинты документов: одноразовая ссылка на ZIP и сборка по профилю/сессии."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from app.api.auth import require_api_token
from app.core.docgen.render import BuildFailed
from app.core.docgen.zip_builder import DocGenService, DownloadUnavailable
from app.core.log import block, get_logger

_LOG = get_logger("api.documents")
router = APIRouter(tags=["documents"])
_BODY_LIMIT_BYTES = 16 * 1024  # служебное JSON-тело /documents/build (client_id/session_id)


async def _read_build_body(request: Request) -> tuple[dict[str, Any] | None, int]:
    """
    @contract Читает JSON-тело POST /documents/build потоком с лимитом 16 КБ.
    @pre Тело может отсутствовать/быть битым/превышать лимит.
    @post (dict, 200) при успехе; (None, 413) если тело больше лимита; (None, 400) если не JSON-объект.
    @param request Запрос FastAPI.
    @return tuple[dict[str, Any] | None, int] — данные и код ошибки (200 = успех).
    @belief [INVARIANT: bounded_read] гигантское тело не читается целиком (413 по Content-Length/потоку).
    """
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > _BODY_LIMIT_BYTES:
                return None, 413
        except ValueError:
            pass
    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > _BODY_LIMIT_BYTES:
            return None, 413
    try:
        data = json.loads(buffer.decode("utf-8")) if buffer else None
    except (ValueError, UnicodeDecodeError):
        return None, 400
    if not isinstance(data, dict):
        return None, 400
    return data, 200


def _docgen(request: Request) -> DocGenService | None:
    """
    @contract Возвращает DocGenService из app.state либо None (lifespan не выполнен).
    @pre Приложение поднято (в норме сервис создан в lifespan).
    @post Сервис не создаётся лениво: его отсутствие — ошибка конфигурации, а не повод к сети.
    @param request Запрос FastAPI.
    @return DocGenService | None
    @belief [INVARIANT] API и бот используют один и тот же экземпляр сервиса (общий TTL-каталог и БД).
    """
    return getattr(request.app.state, "docgen", None)


@router.get("/d/{token}")
async def download_document_set(token: str, request: Request) -> Response:
    """
    @contract GET /d/{token} — одноразовая отдача ZIP комплекта по токену.
    @pre token — токен из ссылки (в БД хранится только его sha256).
    @post 200 application/zip с Cache-Control: no-store; 404 если токен неизвестен, истёк
          или уже использован; 503 если сервис сборки не сконфигурирован.
    @param token Одноразовый токен выдачи.
    @param request Запрос FastAPI.
    @return Response
    @belief [INVARIANT: one_time_link] второй запрос по той же ссылке получает 404.
    @belief [AUDIT] в лог пишется только префикс sha256 токена, сам токен не логируется.
    """
    service = _docgen(request)
    if service is None:
        return JSONResponse({"ok": False, "reason": "docgen_unavailable"}, status_code=503)
    try:
        item = await asyncio.to_thread(service.download, token)
    except DownloadUnavailable:
        _LOG.warning(block("api.documents", "download_document_set", "BUSY", "db busy"))
        return JSONResponse(
            {"ok": False, "reason": "busy"}, status_code=503, headers={"Retry-After": "1"}
        )
    if item is None:
        return JSONResponse({"ok": False, "reason": "not_found_or_expired"}, status_code=404)
    return Response(
        content=item.content,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{item.archive}"',
            "Cache-Control": "no-store",
        },
    )


def _resolve_subject(
    repository: Any, *, client_id: str, session_id: str
) -> tuple[dict[str, Any], dict[str, str], str, str] | None:
    """
    @contract Находит организацию и ответы для сборки по client_id (профиль) или session_id (сессия).
    @pre repository подключён; client_id/session_id — строки (могут быть пустыми).
    @post Возвращает (org, answers, subject_kind, subject_id) либо None, если субъект не найден.
    @param repository Repository приложения.
    @param client_id Идентификатор профиля клиента.
    @param session_id Идентификатор сессии чата.
    @return tuple[dict, dict, str, str] | None
    @belief [INVARIANT] в ответе только публичные реквизиты и allowlist-ответы из БД.
    """
    if client_id:
        row = repository.profile_by_id(client_id)
        if row is None:
            return None
        org = _load_json(row.get("org_json"), {})
        answers = _load_json(row.get("answers_json"), {})
        return (
            org if isinstance(org, dict) else {},
            answers if isinstance(answers, dict) else {},
            "client",
            client_id,
        )
    org_obj = repository.get_org_profile(session_id)
    if org_obj is None:
        return None
    return org_obj.to_dict(), repository.get_answers(session_id), "session", session_id


@router.get("/documents/schema.svg", dependencies=[Depends(require_api_token)])
async def documents_schema_svg(
    request: Request, session_id: str = "", client_id: str = ""
) -> Response:
    """
    @contract GET /documents/schema.svg — SVG-схема инфраструктуры по профилю или сессии (B7).
    @pre В query задан client_id либо session_id (один из них).
    @post 200 image/svg+xml (валидный SVG после санитайза); 400 — нет идентификатора;
          404 — субъект не найден; 503 — docgen не сконфигурирован; 500 — сбой генерации.
    @param request Запрос FastAPI.
    @param session_id Идентификатор сессии чата.
    @param client_id Идентификатор профиля клиента.
    @return Response
    @belief [INVARIANT: svg_safe] наружу отдаётся только SVG, прошедший sanitize_svg (без script/внешних ссылок).
    @belief [INVARIANT] схема детерминирована при выключенном SVG_LLM_ENABLED.
    """
    service = _docgen(request)
    if service is None:
        return JSONResponse({"ok": False, "reason": "docgen_unavailable"}, status_code=503)
    client_key = str(client_id or "").strip()
    session_key = str(session_id or "").strip()
    if not client_key and not session_key:
        return JSONResponse({"ok": False, "reason": "client_id_or_session_id_required"}, status_code=400)
    subject = _resolve_subject(request.app.state.repo, client_id=client_key, session_id=session_key)
    if subject is None:
        return JSONResponse({"ok": False, "reason": "not_found"}, status_code=404)
    org, answers, subject_kind, _subject_id = subject
    try:
        svg = await asyncio.to_thread(service.build_schema_svg, org, answers)
    except Exception as exc:  # noqa: BLE001 — сбой схемы не должен давать 500-трейс
        _LOG.error(block("api.documents", "documents_schema_svg", "ERROR", f"{type(exc).__name__}"))
        return JSONResponse({"ok": False, "reason": "schema_failed"}, status_code=500)
    _LOG.info(block("api.documents", "documents_schema_svg", "END", f"kind={subject_kind} bytes={len(svg)}"))
    return Response(
        content=svg.encode("utf-8"),
        media_type="image/svg+xml; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/documents/build", dependencies=[Depends(require_api_token)])
async def build_documents(request: Request) -> JSONResponse:
    """
    @contract POST /documents/build — сборка комплекта для WebUI по client_id или session_id.
    @pre Тело JSON (≤16 КБ): {"client_id": "..."} (профиль клиента) либо {"session_id": "..."} (сессия чата).
         При API_TOKEN задан — Bearer проверен.
    @post 200 {ok:true,url,documents,warnings,codes,expires_at,ttl_s,has_schema};
          422 {ok:false,reason:"build_failed",missing:[...]}; 404 — профиль/сессия не найдены;
          400 — нет идентификатора/битый JSON; 413 — тело больше лимита; 503 — docgen не сконфигурирован.
    @param request Запрос FastAPI.
    @return JSONResponse
    @throws ничего: ошибки сборки превращаются в JSON-ответы с кодами причин.
    @belief [INVARIANT] сборка не пишет в БД тексты документов и открытый токен.
    """
    service = _docgen(request)
    if service is None:
        return JSONResponse({"ok": False, "reason": "docgen_unavailable"}, status_code=503)
    body, status = await _read_build_body(request)
    if body is None:
        reason = "too_big" if status == 413 else "invalid_json"
        return JSONResponse({"ok": False, "reason": reason}, status_code=status)
    client_id = str(body.get("client_id") or "").strip()
    session_id = str(body.get("session_id") or "").strip()
    if not client_id and not session_id:
        return JSONResponse({"ok": False, "reason": "client_id_or_session_id_required"}, status_code=400)
    subject = _resolve_subject(request.app.state.repo, client_id=client_id, session_id=session_id)
    if subject is None:
        return JSONResponse({"ok": False, "reason": "not_found"}, status_code=404)
    org, answers, subject_kind, subject_id = subject
    try:
        result = await asyncio.to_thread(
            service.build,
            org=org,
            answers=answers,
            subject_kind=subject_kind,
            subject_id=subject_id,
        )
    except BuildFailed as exc:
        _LOG.warning(
            block("api.documents", "build_documents", "FAIL", f"missing_items={len(exc.missing)}")
        )
        return JSONResponse(
            {"ok": False, "reason": "build_failed", "missing": list(exc.missing)}, status_code=422
        )
    _LOG.info(
        block(
            "api.documents",
            "build_documents",
            "END",
            f"kind={subject_kind} docs={result.documents} warnings={len(result.warnings)}",
        )
    )
    return JSONResponse(
        {
            "ok": True,
            "url": result.url,
            "documents": result.documents,
            "warnings": list(result.warnings),
            "codes": list(result.codes),
            "expires_at": result.expires_at,
            "ttl_s": result.expires_in_s,
            "has_schema": result.has_schema,
            "schema_url": (
                "/documents/schema.svg?" + ("client_id=" if subject_kind == "client" else "session_id=")
                + subject_id
            ),
        }
    )


def _load_json(raw: object, fallback: Any) -> Any:
    """@contract Разбирает JSON-колонку профиля; битый/пустой JSON -> fallback."""
    try:
        return json.loads(str(raw or "")) if raw else fallback
    except ValueError:
        return fallback
