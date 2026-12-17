# MODULE: api.documents
# PURPOSE: HTTP-доступ к сборке документов (B6): выдача ZIP по одноразовой ссылке /d/{token},
#          запуск сборки из WebUI (POST /documents/build по client_id или session_id) и прямая
#          сборка из мобильного приложения по JSON (POST /documents/build-direct) без БД.
# CONTRACT: GET /d/{token} отдаёт application/zip ровно один раз в пределах TTL (иначе 404);
#           POST /documents/build -> 200 {ok,url,documents,warnings,codes,expires_at},
#           422 {ok:false,reason:"build_failed",missing:[...]}, 404 при отсутствии субъекта.
#           POST /documents/build-direct -> 200 application/zip + X-Garant-* заголовки,
#           422 build_failed, 400 invalid_json/invalid_body, 413 too_big, 503 busy/docgen_unavailable;
#           в БД ничего не пишется, реквизиты организации и ответы не логируются.
#           Токен выдачи не логируется; в ответах нет ПДн.
# DEPENDENCIES: fastapi, app.core.docgen.zip_builder, app.db.repositories
# GRACE-MARKUP: v21.0
"""Эндпоинты документов: одноразовая ссылка на ZIP, сборка по профилю/сессии и build-direct."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Final, Mapping

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from app.api.auth import require_api_token
from app.api.modules_gate import require_module
from app.core.docgen.render import BuildFailed
from app.core.docgen.zip_builder import DocGenService, DownloadUnavailable
from app.core.log import block, get_logger

_LOG = get_logger("api.documents")
router = APIRouter(tags=["documents"])
_BODY_LIMIT_BYTES = 16 * 1024  # JSON-тело /documents/build и /documents/build-direct

# --- build-direct: allowlist полей, лимиты, семафор -------------------------------------
_ORG_KEYS: Final[frozenset[str]] = frozenset(
    {"name_full", "name_short", "inn", "ogrn", "kpp", "address", "city", "region"}
)
_ANSWER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "org_type",
        "arm_count",
        "arm_purpose",
        "os",
        "szi",
        "szi_replace",
        "fstek_license",
        "fstek_number",
        "uz_level",
        "frdo",
        "email_kp",
    }
)
_SKIP_VALUES: Final[frozenset[str]] = frozenset({"-", "__ephemeral__", "пропустить"})
_VALUE_MAX_LEN: Final[int] = 200
_DIRECT_CONCURRENCY: Final[int] = 3
_DIRECT_WAIT_S: Final[float] = 15.0
# Семафор на event loop: TestClient/uvicorn используют разные loop'ы, а Semaphore привязывается
# к первому loop'у при ожидании; поэтому держим по экземпляру на loop (не более 16 записей).
_DIRECT_SEMAPHORES: dict[int, asyncio.Semaphore] = {}


def _direct_semaphore() -> asyncio.Semaphore:
    """
    @contract Семафор ограничения одновременных сборок build-direct (3 на процесс).
    @pre вызывается из работающего event loop (async-эндпоинт).
    @post Возвращает asyncio.Semaphore(_DIRECT_CONCURRENCY), привязанный к текущему loop.
    @return asyncio.Semaphore
    @belief [INVARIANT: bounded_direct_builds] одновременно собирается не более 3 комплектов.
    """
    loop_key = id(asyncio.get_running_loop())
    semaphore = _DIRECT_SEMAPHORES.get(loop_key)
    if semaphore is None:
        if len(_DIRECT_SEMAPHORES) >= 16:
            _DIRECT_SEMAPHORES.clear()
        semaphore = asyncio.Semaphore(_DIRECT_CONCURRENCY)
        _DIRECT_SEMAPHORES[loop_key] = semaphore
    return semaphore


def _clean_direct_value(value: Any) -> str:
    """
    @contract Нормализует значение поля build-direct: только строки/числа, ≤200 символов.
    @pre value — элемент JSON-объекта (может быть любым типом).
    @post Непустая строка без крайних пробелов и без маркеров пропуска («-», «__ephemeral__»,
          «пропустить», регистр не важен); bool/None/объекты/массивы -> ''.
    @param value Сырое значение из JSON.
    @return str ('' = значение отсутствует, в словарь не включается)
    @belief [INVARIANT] маркеры пропуска не попадают в документы как текст.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    text = str(value).strip()
    if not text or text in _SKIP_VALUES or text.lower() == "пропустить":
        return ""
    return text[:_VALUE_MAX_LEN]


def _sanitize_direct_map(raw: Mapping[str, Any], allowed: frozenset[str]) -> dict[str, str]:
    """
    @contract Allowlist-санитизация объекта org/answers для build-direct.
    @pre raw — JSON-объект из тела запроса.
    @post В результате только ключи из allowed с непустыми строками (≤200 символов);
          неизвестные ключи и маркеры пропуска молча отбрасываются.
    @param raw Исходный объект из тела.
    @param allowed Allowlist допустимых ключей.
    @return dict[str, str]
    @belief [INVARIANT: direct_allowlist] произвольные поля JSON не доходят до шаблонов и логов.
    """
    cleaned: dict[str, str] = {}
    for key in allowed:
        if key not in raw:
            continue
        value = _clean_direct_value(raw.get(key))
        if value:
            cleaned[key] = value
    return cleaned


async def _read_build_body(request: Request) -> tuple[dict[str, Any] | None, int]:
    """
    @contract Читает JSON-тело POST /documents/build и /documents/build-direct потоком с лимитом 16 КБ.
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


@router.get(
    "/documents/schema.svg",
    dependencies=[Depends(require_api_token), Depends(require_module("docs"))],
)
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


@router.post(
    "/documents/build",
    dependencies=[Depends(require_api_token), Depends(require_module("docs"))],
)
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


@router.post(
    "/documents/build-direct",
    dependencies=[Depends(require_api_token), Depends(require_module("docs"))],
)
async def build_documents_direct(request: Request) -> Response:
    """
    @contract POST /documents/build-direct — чистая сборка ZIP по JSON из мобильного приложения.
    @pre Тело JSON (≤16 КБ): {"org": {...}, "answers": {...}} (оба — объекты); поля проходят
         allowlist-санитизацию (≤200 символов, маркеры пропуска = отсутствие); Bearer проверен.
    @post 200 application/zip + Content-Disposition (garant-docs-<slug>-<YYYYMMDD>.zip),
          Cache-Control: no-store, X-Garant-Documents, X-Garant-Codes, X-Garant-Warnings,
          X-Garant-Has-Schema; 400 invalid_json/invalid_body; 413 too_big;
          422 {ok:false,reason:"build_failed",missing:[...]}; 503 busy/docgen_unavailable;
          500 build_error при непредвиденном сбое рендера.
    @param request Запрос FastAPI.
    @return Response (ZIP либо JSON ошибки)
    @belief [INVARIANT: no_db_side_effects] ни builds, ни audit, ни файлы на диске не создаются.
    @belief [INVARIANT: no_pii_in_logs] org/answers/email не логируются; в логе только счётчики и коды.
    @belief [INVARIANT: bounded_direct_builds] не более 3 одновременных сборок; ожидание ≤15 с -> 503 busy.
    """
    service = _docgen(request)
    if service is None:
        return JSONResponse({"ok": False, "reason": "docgen_unavailable"}, status_code=503)
    body, status = await _read_build_body(request)
    if body is None:
        reason = "too_big" if status == 413 else "invalid_json"
        return JSONResponse({"ok": False, "reason": reason}, status_code=status)
    raw_org = body.get("org")
    raw_answers = body.get("answers")
    if not isinstance(raw_org, dict) or not isinstance(raw_answers, dict):
        return JSONResponse({"ok": False, "reason": "invalid_body"}, status_code=400)
    org = _sanitize_direct_map(raw_org, _ORG_KEYS)
    answers = _sanitize_direct_map(raw_answers, _ANSWER_KEYS)
    semaphore = _direct_semaphore()
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=_DIRECT_WAIT_S)
    except TimeoutError:
        _LOG.warning(block("api.documents", "build_documents_direct", "BUSY", 'subject="direct"'))
        return JSONResponse(
            {"ok": False, "reason": "busy"}, status_code=503, headers={"Retry-After": "1"}
        )
    try:
        result = await asyncio.to_thread(service.render_zip_bytes, org, answers)
    except BuildFailed as exc:
        _LOG.warning(
            block(
                "api.documents",
                "build_documents_direct",
                "FAIL",
                f'missing_items={len(exc.missing)} subject="direct"',
            )
        )
        return JSONResponse(
            {"ok": False, "reason": "build_failed", "missing": list(exc.missing)}, status_code=422
        )
    except Exception as exc:  # noqa: BLE001 — не отдаём 500-трейс наружу
        _LOG.error(block("api.documents", "build_documents_direct", "ERROR", f"{type(exc).__name__}"))
        return JSONResponse({"ok": False, "reason": "build_error"}, status_code=500)
    finally:
        semaphore.release()
    _LOG.info(
        block(
            "api.documents",
            "build_documents_direct",
            "END",
            (
                f"docs={result.documents} warnings={len(result.warnings)} "
                f"codes={','.join(result.codes)} size={len(result.zip_bytes)} subject=\"direct\""
            ),
        )
    )
    return Response(
        content=result.zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{result.archive_filename}"',
            "Cache-Control": "no-store",
            "X-Garant-Documents": str(result.documents),
            "X-Garant-Codes": ",".join(result.codes),
            "X-Garant-Warnings": ",".join(result.warnings),
            "X-Garant-Has-Schema": "1" if result.has_schema else "0",
        },
    )


def _load_json(raw: object, fallback: Any) -> Any:
    """@contract Разбирает JSON-колонку профиля; битый/пустой JSON -> fallback."""
    try:
        return json.loads(str(raw or "")) if raw else fallback
    except ValueError:
        return fallback
