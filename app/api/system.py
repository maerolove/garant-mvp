# MODULE: api.system
# PURPOSE: Служебные эндпоинты: liveness (/healthz) и готовность зависимостей (/readyz).
# CONTRACT: /healthz отвечает 200 без обращения к внешним системам; /readyz возвращает 503,
#           если БД недоступна. Секреты в ответах не раскрываются (только флаг «токен задан»).
# DEPENDENCIES: fastapi, app.db.repositories, app.config
# GRACE-MARKUP: v21.0
"""Системные проверки. Используются nginx/systemd и самопроверкой этапа."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.log import block, get_logger

_LOG = get_logger("api.system")
router = APIRouter(tags=["system"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """
    @contract Liveness-проба процесса.
    @pre нет
    @post Побочных эффектов нет; БД и сеть не затрагиваются.
    @return {"status": "ok", "service": "garant-mvp", "stage": "b1"}
    @belief [INVARIANT] /healthz не может вернуть 5xx из-за внешних зависимостей.
    """
    return {"status": "ok", "service": "garant-mvp", "stage": "b1"}


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    """
    @contract Readiness-проба: проверяет БД и наличие токена MAX.
    @pre Приложение поднято через lifespan (есть app.state.repo/settings/engine/max_client).
    @post Возвращает 200 при доступной БД, 503 при недоступной; состояние не меняется.
    @param request Запрос FastAPI (доступ к app.state).
    @return JSONResponse с checks: db, max_token, dry_run, scenario.
    @throws RuntimeError если lifespan не выполнен (обращение к отсутствующему state).
    @belief [INVARIANT] значение токена не возвращается — только boolean.
    """
    repository = request.app.state.repo
    settings = request.app.state.settings
    engine = request.app.state.engine
    db_ok = repository.ping()
    body: dict[str, Any] = {
        "status": "ready" if db_ok else "degraded",
        "checks": {
            "db": "ok" if db_ok else "fail",
            "max_token": settings.token_present,
            "dry_run": settings.max_dry_run,
            "tls_insecure": settings.max_tls_insecure,
            "scenario": engine.consent_version,
        },
    }
    if not db_ok:
        _LOG.warning(block("api.system", "readyz", "FAIL", "db ping failed"))
    return JSONResponse(body, status_code=200 if db_ok else 503)
