# MODULE: core.docgen
# PURPOSE: Сборка комплекта документов (B6): реестр очищенных шаблонов -> рендер DOCX -> ZIP с TTL.
# CONTRACT: Наружу отдаются только DocGenService, BuildResult/BuildFailed и загрузчики реестра/карты комплектов.
# DEPENDENCIES: python-docx, PyYAML, app.db.repositories, app.config
# GRACE-MARKUP: v21.0
"""Пакет docgen: сборка документов из templates_clean (только очищенные шаблоны)."""

from __future__ import annotations

from app.core.docgen.registry import (
    DocsetConfig,
    DocsetError,
    RegistryError,
    TemplateEntry,
    TemplateRegistry,
    load_docset_config,
    load_docset_map,
)
from app.core.docgen.zip_builder import (
    BuildFailed,
    BuildResult,
    DocGenService,
    DownloadResult,
    DownloadUnavailable,
)

__all__ = [
    "BuildFailed",
    "BuildResult",
    "DocGenService",
    "DocsetConfig",
    "DocsetError",
    "DownloadResult",
    "DownloadUnavailable",
    "RegistryError",
    "TemplateEntry",
    "TemplateRegistry",
    "load_docset_config",
    "load_docset_map",
]
