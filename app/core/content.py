# MODULE: core.content
# PURPOSE: Загрузка статического контента карты требований (app/content/map_2027.json) в память процесса.
# CONTRACT: load_map_content(path) читает JSON (utf-8-sig) и возвращает dict; при отсутствии файла,
#           битом JSON или не-объекте логирует WARN и возвращает None (эндпоинты отдают 503
#           content_unavailable), процесс не падает.
# DEPENDENCIES: stdlib (json, pathlib), app.core.log
# GRACE-MARKUP: v21.0
"""Загрузчик контента карты 2027: безопасная деградация вместо падения на старте."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.core.log import block, get_logger

_LOG = get_logger("core.content")


def load_map_content(path: Path) -> dict[str, Any] | None:
    """
    @contract Загружает JSON карты требований (4 домена, законы, календарь, чек-листы).
    @pre path — путь к файлу контента (может не существовать или быть битым).
    @post dict при успехе; None + WARN в лог при OSError/ValueError/не-объектном JSON.
          Содержимое и путь не логируются (только имя файла).
    @param path Путь к map_2027.json.
    @return dict[str, Any] | None
    @belief [INVARIANT: fail_soft] битый/отсутствующий контент не роняет старт сервиса (503 на /map).
    """
    file_path = Path(path)
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        _LOG.warning(
            block(
                "core.content",
                "load_map_content",
                "WARN",
                f"content_unavailable file={file_path.name} error={type(exc).__name__}",
            )
        )
        return None
    except (ValueError, UnicodeDecodeError) as exc:
        _LOG.warning(
            block(
                "core.content",
                "load_map_content",
                "WARN",
                f"content_invalid file={file_path.name} error={type(exc).__name__}",
            )
        )
        return None
    if not isinstance(raw, dict):
        _LOG.warning(
            block(
                "core.content",
                "load_map_content",
                "WARN",
                f"content_invalid file={file_path.name} error=not_object",
            )
        )
        return None
    return raw
