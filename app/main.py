# MODULE: main
# PURPOSE: FastAPI-фабрика сервиса garant-mvp (этап B1 — скелет MAX-бота).
# CONTRACT: create_app() -> FastAPI; lifespan поднимает SQLite (WAL), сценарий и MAX-клиент,
#           кладёт их в app.state и корректно освобождает ресурсы при остановке.
# DEPENDENCIES: fastapi, app.config, app.db.repositories, app.core.dialog.engine,
#               app.channels.max_client, app.channels.max_router, app.api.{system,webhooks}
# GRACE-MARKUP: v21.0
"""Точка входа ASGI: `uvicorn app.main:app`."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import content, documents, legal, profile, system, webhooks
from app.api.modules_gate import ModuleDisabled, module_disabled_response
from app.channels.max_client import MaxClient
from app.channels.max_router import MaxUpdateRouter
from app.channels.tg_client import TgClient
from app.channels.worker import DialogWorker
from app.config import ensure_prod_ready, get_settings
from app.core.ai.assistant import Assistant
from app.core.content import load_map_content
from app.core.dialog.engine import DialogEngine
from app.core.docgen.zip_builder import DocGenService
from app.core.enrich.service import EnrichService
from app.core.log import block, configure_logging, get_logger
from app.core.modules import enabled_ids
from app.core.profile.service import ProfileService
from app.db.repositories import Repository

_LOG = get_logger("main")


async def _purge_loop(app: FastAPI) -> None:
    """
    @contract Фоновая периодическая очистка (Major #8): раз в PURGE_INTERVAL_S секунд.
    @pre app.state.settings/docgen/profiles готовы (запускается из lifespan после их создания).
    @post Каждые interval секунд вызывает docgen.purge_expired() и profiles.purge_inactive();
          исключения логируются и не роняют процесс; отмена задачи завершает цикл.
    @param app Экземпляр FastAPI.
    @return None (бесконечный цикл до отмены)
    @belief [INVARIANT: ttl_cleanup] ZIP с данными клиента не лежат дольше TTL даже на простаивающем сервисе.
    """
    interval = max(1, int(app.state.settings.purge_interval_s))
    while True:
        await asyncio.sleep(interval)
        try:
            removed_builds = app.state.docgen.purge_expired()
            removed_profiles = app.state.profiles.purge_inactive()
            if removed_builds or removed_profiles:
                _LOG.info(
                    block(
                        "main",
                        "_purge_loop",
                        "PURGE",
                        f"builds={removed_builds} profiles={removed_profiles}",
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — фоновая уборка не должна ронять сервис
            _LOG.error(block("main", "_purge_loop", "ERROR", f"{type(exc).__name__}"))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """
    @contract Инициализирует и освобождает ресурсы приложения.
    @pre Настройки читаемы из ENV/.env; schema.sql и сценарий существуют.
    @post До yield: app.state.settings/repo/engine/max_client/router готовы, БД в WAL.
          После yield: HTTP-клиент закрыт, соединение с БД закрыто.
    @param app Экземпляр FastAPI.
    @return асинхронный контекст-менеджер.
    @throws RuntimeError если схема/сценарий отсутствуют (fail loud, без «тихого» старта).
    @belief [INVARIANT] в логах старта нет токена — только token_present.
    """
    settings = get_settings()
    configure_logging(settings.log_level)
    ensure_prod_ready(settings)
    if not settings.api_auth_enabled:
        _LOG.warning(
            block("main", "lifespan", "WARN", "API_TOKEN is empty: /profile/* and /documents/* are open (dev only)")
        )

    repository = Repository(settings.db_path, settings.schema_path)
    repository.connect()
    enricher = EnrichService(settings, repository)
    engine = DialogEngine.load(settings.scenario_path, enricher)
    client = MaxClient(settings)
    tg_client = TgClient(settings)
    profiles = ProfileService(settings, repository)
    docgen = DocGenService(settings, repository)
    assistant = Assistant(settings)
    map_content = load_map_content(settings.map_content_path)
    if map_content is None:
        _LOG.warning(block("main", "lifespan", "WARN", "map content unavailable (see core.content)"))

    app.state.settings = settings
    app.state.repo = repository
    app.state.engine = engine
    app.state.enricher = enricher
    app.state.max_client = client
    app.state.tg_client = tg_client
    app.state.profiles = profiles
    app.state.docgen = docgen
    app.state.assistant = assistant
    app.state.content = map_content
    router = MaxUpdateRouter(
        engine=engine,
        repository=repository,
        client=client,
        settings=settings,
        profiles=profiles,
        docgen=docgen,
        assistant=assistant,
    )
    worker = DialogWorker(router, workers=settings.worker_count)
    app.state.router = router
    app.state.worker = worker
    await worker.start()
    purged = profiles.purge_inactive()
    if purged:
        _LOG.info(block("main", "lifespan", "PURGE", f"inactive profiles removed={purged}"))
    expired_builds = docgen.purge_expired()
    if expired_builds:
        _LOG.info(block("main", "lifespan", "PURGE", f"expired builds removed={expired_builds}"))
    purge_task: asyncio.Task[None] | None = None
    if int(settings.purge_interval_s) > 0:
        purge_task = asyncio.create_task(_purge_loop(app), name="purge-loop")
    app.state.purge_task = purge_task
    _LOG.info(
        block(
            "main",
            "lifespan",
            "START",
            (
                f"service=garant-mvp stage=b5 api={settings.api_base} token_present={settings.token_present} "
                f"dry_run={settings.max_dry_run} tls_insecure={settings.max_tls_insecure} "
                f"db={settings.db_path.name} scenario={engine.consent_version} "
                f"questions={engine.question_count} workers={worker.workers} "
                f"profile_master_key={bool(settings.profile_master_key.strip())} "
                f"enrich={'api_fns' if settings.api_fns_enabled else 'manual'} "
                f"modules={len(enabled_ids(settings))}"
            ),
        )
    )
    try:
        yield
    finally:
        if purge_task is not None:
            purge_task.cancel()
            with suppress(asyncio.CancelledError):
                await purge_task
        await worker.stop()
        await enricher.aclose()
        await client.aclose()
        await tg_client.aclose()
        repository.close()
        _LOG.info(block("main", "lifespan", "END", "resources released"))


def create_app() -> FastAPI:
    """
    @contract Собирает приложение: lifespan + CORS + роутеры system/webhooks/legal/content/profile/documents.
    @pre нет
    @post Возвращает новый экземпляр FastAPI: GET /healthz, GET /readyz, POST /webhook/max[/{secret}],
          /legal/*, /modules, /map, /laws, /calendar, POST /leads, /profile/*, /documents/* (включая
          /documents/build-direct), GET /d/{token}, CORS для WebView (allow_origins=["*"],
          GET/POST/OPTIONS, Authorization/Content-Type, expose_headers для Content-Disposition и
          X-Garant-*, без credentials). Выключенный модуль (GARANT_MODULES) -> 503 module_disabled.
          В prod (APP_ENV=prod) /docs и /openapi.json отключены.
    @return FastAPI
    @throws ничего не поднимает (инициализация ресурсов — в lifespan).
    @belief [INVARIANT] фабрика не логирует секреты и не ходит в сеть на этапе импорта.
    @belief [INVARIANT: no_docs_in_prod] в prod схемы API (Swagger/OpenAPI) недоступны.
    """
    settings = get_settings()
    is_prod = settings.is_prod
    # Рекомендация для прода: uvicorn запускать с --no-access-log (см. deploy/garant-mvp-web.service),
    # чтобы легаси-секрет в path /webhook/max/{secret} не попадал в access-log.
    app = FastAPI(
        title="garant-mvp",
        version="0.1.0-b1",
        lifespan=lifespan,
        docs_url=None if is_prod else "/docs",
        redoc_url=None,
        openapi_url=None if is_prod else "/openapi.json",
    )
    # CORS для Android WebView (origin https://appassets.androidplatform.net) и локальной отладки:
    # без credentials (Bearer передаётся заголовком Authorization), preflight-кэш 10 мин.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        # WebView (origin https://appassets.androidplatform.net) кросс-доменный: без expose_headers
        # JS не прочитает имя файла и X-Garant-* (они не CORS-safelisted) — только их имена.
        expose_headers=[
            "Content-Disposition",
            "X-Garant-Documents",
            "X-Garant-Codes",
            "X-Garant-Warnings",
            "X-Garant-Has-Schema",
        ],
        allow_credentials=False,
        max_age=600,
    )

    @app.exception_handler(ModuleDisabled)
    async def _on_module_disabled(_request: Request, exc: ModuleDisabled) -> JSONResponse:
        """@contract Выключенный модуль -> 503 {"ok":false,"reason":"module_disabled"} (без трейса)."""
        _LOG.info(block("main", "module_gate", "SKIP", f"module={exc.module_id}"))
        return module_disabled_response()

    app.include_router(system.router)
    app.include_router(webhooks.router)
    app.include_router(legal.router)
    app.include_router(content.router)
    app.include_router(profile.router)
    app.include_router(profile.export_router)
    app.include_router(documents.router)
    return app


app = create_app()
