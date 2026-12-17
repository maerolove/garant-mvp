# MODULE: api.modules_gate
# PURPOSE: Гейт включаемых модулей для существующих роутов (docs -> /documents/*, profile -> /profile/*).
# CONTRACT: при выключенном модуле зависимость поднимает ModuleDisabled -> обработчик в main отдаёт
#           503 {"ok": false, "reason": "module_disabled"}. Проверка читает settings.garant_modules
#           (по умолчанию пусто -> все модули включены).
# DEPENDENCIES: fastapi, app.core.modules
# GRACE-MARKUP: v21.0
"""Зависимости FastAPI require_module() и исключение ModuleDisabled."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from app.core.modules import parse_enabled


class ModuleDisabled(Exception):
    """
    @class ModuleDisabled
    @contract Модуль выключен в GARANT_MODULES: запрос к его роутам не выполняется (503).
    @dependencies нет
    @grace-markup v21.0
    """

    def __init__(self, module_id: str) -> None:
        super().__init__(f"module_disabled: {module_id}")
        self.module_id = module_id


def module_disabled_response() -> JSONResponse:
    """@contract Стандартный ответ 503 при выключенном модуле."""
    return JSONResponse({"ok": False, "reason": "module_disabled"}, status_code=503)


def is_module_enabled(request: Request, module_id: str) -> bool:
    """
    @contract Проверяет, включён ли модуль по текущим настройкам приложения.
    @pre request.app.state.settings может отсутствовать (тогда все модули включены).
    @post True, если module_id входит в parse_enabled(settings.garant_modules).
    @param request Запрос FastAPI.
    @param module_id Идентификатор модуля из app.core.modules.MODULES.
    @return bool
    @belief [INVARIANT] отсутствие settings трактуется как пустой GARANT_MODULES (все включены).
    """
    settings = getattr(request.app.state, "settings", None)
    raw = str(getattr(settings, "garant_modules", "") or "") if settings is not None else ""
    return module_id in parse_enabled(raw)


def require_module(module_id: str) -> Callable[[Request], Coroutine[Any, Any, None]]:
    """
    @contract Фабрика FastAPI-зависимости: пропускает запрос только при включённом модуле.
    @pre module_id — существующий id модуля.
    @post Возвращает async-зависимость; при выключенном модуле поднимает ModuleDisabled.
    @param module_id Идентфикатор модуля (docs, profile, ...).
    @return Callable[[Request], Coroutine[Any, Any, None]]
    @belief [INVARIANT: module_gate] выключенный модуль не выполняет обработчик роута.
    """

    async def dependency(request: Request) -> None:
        if not is_module_enabled(request, module_id):
            raise ModuleDisabled(module_id)

    return dependency
