# MODULE: api.webhooks
# PURPOSE: Приём вебхуков MAX: быстрый ACK 200 и передача апдейта в MaxUpdateRouter.
# CONTRACT: при заданном MAX_WEBHOOK_SECRET секрет сравнивается constant-time (hmac.compare_digest)
#           и несовпадение даёт 403; в prod пустой секрет — fail-closed (503), в dev — разрешён.
#           Бюджет обработки ограничен WEBHOOK_BUDGET_S; ошибки логируются, но не дают 5xx.
# DEPENDENCIES: fastapi, hmac, app.channels.max_router
# GRACE-MARKUP: v21.0
"""Вебхуки каналов. B3: MAX + constant-time проверка секрета и fail-closed в prod."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.log import block, get_logger

_LOG = get_logger("api.webhooks")
router = APIRouter(tags=["webhooks"])


HEADER_SECRET: str = "X-Max-Secret"


@router.post("/webhook/max")
async def max_webhook(request: Request) -> JSONResponse:
    """
    @contract Точка приёма апдейтов MAX: основной способ секрета — заголовок X-Max-Secret.
    @pre Приложение поднято; тело — JSON-объект апдейта.
    @post При заданном MAX_WEBHOOK_SECRET: совпал заголовок X-Max-Secret (constant-time) -> 200,
          иначе 403; в dev без секрета — 200 и обработка; в prod без секрета — 503 (fail-closed).
    @param request Запрос FastAPI.
    @return JSONResponse (200 | 403 | 503)
    @belief [INVARIANT: fast_ack] ACK не превышает WEBHOOK_BUDGET_S + накладные расходы.
    @belief [INVARIANT: secret_not_echoed] секрет не попадает в ответы и логи.
    """
    return await _handle_max(request, path_secret=None)


@router.post("/webhook/max/{secret}")
async def max_webhook_secret(secret: str, request: Request) -> JSONResponse:
    """
    @contract Точка приёма апдейтов MAX с секретом в сегменте пути (легаси-совместимость).
    @pre MAX_WEBHOOK_SECRET задан в ENV; secret из пути (или заголовок X-Max-Secret) совпадает с ним.
    @post Возвращает 200 и результат обработки; при несовпадении — 403 без обработки.
          Для прода рекомендуется /webhook/max + X-Max-Secret: секрет в path попадает в access-log
          (запускайте uvicorn с --no-access-log или отключите access_log в nginx).
    @param secret Секретный сегмент URL.
    @param request Запрос FastAPI.
    @return JSONResponse
    @belief [INVARIANT] неверный секрет не приводит ни к каким записям в БД.
    @belief [INVARIANT: secret_not_echoed] значение секрета не логируется и не возвращается в ответе.
    """
    return await _handle_max(request, path_secret=secret)


def _secret_matches(expected: str, provided: str | None) -> bool:
    """
    @contract Сравнивает секрет вебхука за постоянное время.
    @pre expected непустой; provided может быть None.
    @post Сравнение не зависит от длины совпадающего префикса (hmac.compare_digest).
    @param expected Ожидаемый секрет из настроек.
    @param provided Секрет из заголовка X-Max-Secret либо из легаси-пути.
    @return bool
    @belief [INVARIANT: constant_time] ранний выход по несовпадению префикса невозможен.
    """
    if not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


async def _handle_max(request: Request, *, path_secret: str | None) -> JSONResponse:
    """
    @contract Общая реализация приёма апдейта MAX для обоих маршрутов.
    @pre app.state содержит settings и router (см. lifespan).
    @post Секрет берётся из заголовка X-Max-Secret (основной способ), иначе из path (легаси);
          апдейт обработан максимум один раз; ответ 200, кроме отказа по секрету (403)
          и отсутствия секрета в prod (503).
    @param request Запрос FastAPI.
    @param path_secret Секрет из пути либо None.
    @return JSONResponse
    @throws ничего не пробрасывает: ошибки обработки логируются и превращаются в 200.
    @belief [INVARIANT: always_200] MAX повторяет доставку на любой не-200, поэтому 5xx
            запрещён для уже аутентифицированных апдейтов.
    @belief [INVARIANT: fail_closed_prod] прод не обрабатывает вебхук без секрета.
    @belief [INVARIANT: secret_not_echoed] переданный секрет не пишется в лог и не возвращается.
    """
    settings = request.app.state.settings
    expected = settings.max_webhook_secret.strip()
    if expected:
        header_secret = request.headers.get(HEADER_SECRET)
        provided = header_secret if header_secret is not None else path_secret
        if not _secret_matches(expected, provided):
            _LOG.warning(block("api.webhooks", "_handle_max", "SKIP", "webhook secret mismatch"))
            return JSONResponse({"ok": False, "reason": "forbidden"}, status_code=403)
    elif settings.is_prod:
        # Fail-closed: прод без секрета не должен принимать апдейты вообще.
        _LOG.error(block("api.webhooks", "_handle_max", "FAIL", "webhook secret missing in prod"))
        return JSONResponse({"ok": False, "reason": "webhook_secret_missing"}, status_code=503)
    else:
        _LOG.warning(block("api.webhooks", "_handle_max", "WARN", "webhook secret absent (dev: open route)"))

    try:
        payload: Any = await request.json()
    except ValueError:
        _LOG.warning(block("api.webhooks", "_handle_max", "ERROR", "invalid json body"))
        return JSONResponse({"ok": False, "reason": "invalid_json"}, status_code=200)

    if not isinstance(payload, dict):
        _LOG.warning(block("api.webhooks", "_handle_max", "ERROR", "payload is not an object"))
        return JSONResponse({"ok": False, "reason": "invalid_payload"}, status_code=200)

    update_router = request.app.state.worker
    try:
        result = await update_router.submit(payload, timeout=settings.webhook_budget_s)
    except Exception:  # noqa: BLE001 — контракт «всегда 200» для вебхука канала
        _LOG.exception(block("api.webhooks", "_handle_max", "ERROR", "unhandled update error"))
        return JSONResponse({"ok": False, "reason": "internal"}, status_code=200)

    if result is None:
        # Осознанная деградация: ACK важнее обработки; задача продолжается в воркере.
        _LOG.warning(
            block(
                "api.webhooks",
                "_handle_max",
                "TIMEOUT",
                f"budget={settings.webhook_budget_s}s exceeded -> deferred",
            )
        )
        return JSONResponse({"ok": True, "deferred": True, "reason": "budget_exceeded"}, status_code=200)

    return JSONResponse(result, status_code=200)
