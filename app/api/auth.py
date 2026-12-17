# MODULE: api.auth
# PURPOSE: Bearer-авторизация прикладных эндпоинтов (/profile/*, /documents/*) по API_TOKEN из ENV.
# CONTRACT: если API_TOKEN задан (>=16 символов в prod) — требуется заголовок
#           `Authorization: Bearer <token>`; сравнение constant-time (hmac.compare_digest), иначе 401.
#           Если API_TOKEN пуст (dev) — доступ открыт (WARNING пишется на старте в lifespan).
#           /healthz, /readyz, /webhook/* и одноразовая /d/{token} эту проверку не используют.
# DEPENDENCIES: fastapi, hmac
# GRACE-MARKUP: v21.0
"""Dependency `require_api_token` для FastAPI-роутеров."""

from __future__ import annotations

import hmac

from fastapi import HTTPException, Request


def _extract_bearer(header_value: str) -> str:
    """
    @contract Достаёт токен из заголовка Authorization: Bearer <token>.
    @pre header_value — строка заголовка (может быть пустой/произвольной).
    @post Возвращает токен без пробелов либо '' (схема не Bearer или токен пуст).
    @param header_value Значение заголовка Authorization.
    @return str
    @belief [INVARIANT] токен не логируется и не попадает в текст ошибки.
    """
    raw = (header_value or "").strip()
    if len(raw) < 8 or raw[:7].lower() != "bearer ":
        return ""
    return raw[7:].strip()


def token_matches(expected: str, provided: str) -> bool:
    """
    @contract Сравнивает токен с ожидаемым за постоянное время.
    @pre expected непустой; provided может быть пустым.
    @post True только при точном совпадении; длины сравниваемых буферов не раскрываются вызывающему.
    @param expected Ожидаемый токен из настроек.
    @param provided Токен из заголовка.
    @return bool
    @belief [INVARIANT: constant_time] сравнение через hmac.compare_digest, без раннего выхода по префиксу.
    """
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


async def require_api_token(request: Request) -> None:
    """
    @contract FastAPI-dependency: проверяет Bearer-токен, если API_TOKEN задан.
    @pre request.app.state.settings доступны (lifespan уже поднят).
    @post При пустом API_TOKEN (dev) — пропускает без проверки; при заданном — требует совпадения,
          иначе HTTPException 401 с WWW-Authenticate: Bearer.
    @param request Запрос FastAPI.
    @return None
    @throws HTTPException 401 если токен отсутствует/неверен (текст ошибки без эха значения).
    @belief [INVARIANT: api_auth] при заданном API_TOKEN ни один /profile/* и /documents/* без Bearer не отвечает.
    """
    settings = getattr(request.app.state, "settings", None)
    expected = (getattr(settings, "api_token", "") or "").strip()
    if not expected:
        return
    provided = _extract_bearer(request.headers.get("authorization", ""))
    if not token_matches(expected, provided):
        raise HTTPException(
            status_code=401,
            detail="unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )
