# MODULE: api.legal
# PURPOSE: Публичная отдача сервисных юридических текстов (B9): уведомление о нехранении, политика,
#          текст согласия consent_v2 — из legal/ без Bearer-авторизации.
# CONTRACT: GET /legal/notice -> plain text уведомления (3 строки); GET /legal/policy и /policy ->
#           краткая политика; GET /legal/consent -> текст согласия consent_v2 (882 знака, из legal/consent_v2.md).
#           Файлы читаются с диска при запросе (правка legal/*.md подхватывается без рестарта);
#           отсутствие файла -> 404, тексты не кэшируются браузером (Cache-Control: no-store).
# DEPENDENCIES: fastapi, app.config (Settings.legal_dir)
# GRACE-MARKUP: v21.0
"""Эндпоинты юридических текстов сервиса (без авторизации)."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from app.core.log import block, get_logger

_LOG = get_logger("api.legal")
router = APIRouter(tags=["legal"])

_CONSENT_BLOCK_RE = re.compile(r"<!-- BEGIN TEXT -->\s*(.*?)\s*<!-- END TEXT -->", re.S)


def _read_text(request: Request, filename: str) -> str | None:
    """
    @contract Читает текстовый файл из Settings.legal_dir (UTF-8), обрезая хвостовые переводы строк.
    @pre filename — простое имя файла (без сегментов пути); legal_dir настроен.
    @post Возвращает текст без крайних пустых строк либо None, если файла нет/ошибка чтения.
    @param request Запрос FastAPI (доступ к app.state.settings.legal_dir).
    @param filename Имя файла в legal/.
    @return str | None
    @belief [INVARIANT] path traversal невозможен: берётся только Path.name.
    """
    legal_dir = Path(request.app.state.settings.legal_dir)
    path = legal_dir / Path(filename).name
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return None


def _text_response(text: str) -> Response:
    """@contract 200 text/plain; charset=utf-8 без кэширования (Cache-Control: no-store)."""
    return PlainTextResponse(text, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})


@router.get("/legal/notice")
async def legal_notice(request: Request) -> Response:
    """
    @contract GET /legal/notice — уведомление о нехранении ПДн (часть C, 3 строки, 273 знака).
    @pre Приложение поднято; файл legal/notice.md существует.
    @post 200 text/plain с текстом уведомления; 404 если файл отсутствует.
    @param request Запрос FastAPI.
    @return Response
    @belief [INVARIANT: no_auth] эндпоинт доступен без Bearer (показывается до согласия).
    """
    text = _read_text(request, "notice.md")
    if text is None:
        return JSONResponse({"ok": False, "reason": "not_found"}, status_code=404)
    return _text_response(text)


@router.get("/legal/policy")
@router.get("/policy")
async def legal_policy(request: Request) -> Response:
    """
    @contract GET /legal/policy (алиас /policy) — краткая политика обработки данных (policy_v1).
    @pre Приложение поднято; файл legal/privacy_policy.md существует.
    @post 200 text/plain (markdown) с текстом политики; 404 если файла нет.
    @param request Запрос FastAPI.
    @return Response
    @belief [INVARIANT: no_auth] политика публична (на неё ссылается текст согласия).
    """
    text = _read_text(request, "privacy_policy.md")
    if text is None:
        return JSONResponse({"ok": False, "reason": "not_found"}, status_code=404)
    return _text_response(text)


@router.get("/legal/consent")
async def legal_consent(request: Request) -> Response:
    """
    @contract GET /legal/consent — текст согласия consent_v2 из legal/consent_v2.md (блок между маркерами).
    @pre Файл legal/consent_v2.md существует и содержит <!-- BEGIN TEXT -->…<!-- END TEXT -->.
    @post 200 text/plain с точным текстом согласия (882 знака); 404 если файла/блока нет.
    @param request Запрос FastAPI.
    @return Response
    @belief [INVARIANT: same_as_chat] текст совпадает с тем, что показывается в чате (scenario texts.consent).
    """
    raw = _read_text(request, "consent_v2.md")
    if raw is None:
        return JSONResponse({"ok": False, "reason": "not_found"}, status_code=404)
    match = _CONSENT_BLOCK_RE.search(raw)
    if match is None:
        return JSONResponse({"ok": False, "reason": "not_found"}, status_code=404)
    return _text_response(match.group(1).strip())


_LOG.debug(block("api.legal", "module", "INIT", "routes=/legal/notice,/legal/policy,/policy,/legal/consent"))
