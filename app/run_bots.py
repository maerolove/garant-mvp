# MODULE: run_bots
# PURPOSE: Единая точка запуска ботов TG+MAX (long polling) без uvicorn: поллеры + очередь-воркер.
# CONTRACT: `python -m app.run_bots` поднимает выбранные каналы (RUN_TG/RUN_MAX), общий DialogEngine,
#           профиль и воркер; Ctrl+C/SIGTERM — graceful shutdown (отмена задач, закрытие клиентов).
#           Токены и тексты сообщений не логируются.
# DEPENDENCIES: asyncio, app.config, app.main (фабрика ресурсов), app.channels.*
# GRACE-MARKUP: v21.0
"""Запуск ботов одной командой. Webhook-сервер не нужен: оба канала работают на long polling."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from typing import Any

from app.channels.max_client import MaxClient
from app.channels.max_polling import MaxPoller
from app.channels.max_router import MaxUpdateRouter
from app.channels.tg_client import TgClient
from app.channels.tg_router import TgUpdateRouter
from app.channels.worker import DialogWorker
from app.config import ensure_prod_ready, get_settings
from app.core.ai.assistant import Assistant
from app.core.dialog.engine import DialogEngine
from app.core.docgen.zip_builder import DocGenService
from app.core.enrich.service import EnrichService
from app.core.log import block, configure_logging, get_logger
from app.core.profile.service import ProfileService
from app.db.repositories import Repository

_LOG = get_logger("run_bots")


class BotRuntime:
    """
    @class BotRuntime
    @contract Владелец ресурсов ботов: БД, движок, профиль, клиенты, воркер и задачи поллинга.
    @dependencies app.config, app.db, app.core, app.channels
    @grace-markup v21.0
    """

    def __init__(self) -> None:
        self._settings = get_settings()
        self._repository = Repository(self._settings.db_path, self._settings.schema_path)
        self._repository.connect()
        self._enricher = EnrichService(self._settings, self._repository)
        self._engine = DialogEngine.load(self._settings.scenario_path, self._enricher)
        self._profiles = ProfileService(self._settings, self._repository)
        self._docgen = DocGenService(self._settings, self._repository)
        self._assistant = Assistant(self._settings)
        self._max_client = MaxClient(self._settings)
        self._max_router = MaxUpdateRouter(
            engine=self._engine,
            repository=self._repository,
            client=self._max_client,
            settings=self._settings,
            profiles=self._profiles,
            docgen=self._docgen,
            assistant=self._assistant,
        )
        self._max_worker = DialogWorker(self._max_router, workers=self._settings.worker_count, name="max")
        self._max_poller = MaxPoller(self._settings, self._max_router)
        self._tg_client = TgClient(self._settings)
        self._tg_router = TgUpdateRouter(
            engine=self._engine,
            repository=self._repository,
            client=self._tg_client,
            settings=self._settings,
            profiles=self._profiles,
            docgen=self._docgen,
            assistant=self._assistant,
        )
        self._purge_task: asyncio.Task[None] | None = None

    @property
    def settings(self) -> Any:
        """@contract Действующие настройки процесса."""
        return self._settings

    async def start(self) -> None:
        """
        @contract Поднимает воркер MAX и (при RUN_MAX=1) поллинг MAX.
        @pre Настройки валидны; БД открыта.
        @post Воркер и поллер запущены как задачи; TTL-очистка профилей выполнена.
        @belief [INVARIANT] без RUN_MAX поллинг не стартует, но воркер остаётся (для webhook-режима).
        """
        await self._max_worker.start()
        purged = self._profiles.purge_inactive()
        if purged:
            _LOG.info(block("run_bots", "start", "PURGE", f"inactive profiles removed={purged}"))
        expired_builds = self._docgen.purge_expired()
        if expired_builds:
            _LOG.info(block("run_bots", "start", "PURGE", f"expired builds removed={expired_builds}"))
        if int(self._settings.purge_interval_s) > 0 and self._purge_task is None:
            self._purge_task = asyncio.create_task(self._purge_loop(), name="purge-loop")
        if self._settings.run_max:
            asyncio.create_task(self._max_poller.poll_forever(), name="max-poll")

    async def _purge_loop(self) -> None:
        """
        @contract Фоновая периодическая очистка (Major #8): раз в PURGE_INTERVAL_S секунд.
        @pre start() запустил задачу; docgen/profiles готовы.
        @post Каждые interval секунд гасит истёкшие сборки (TTL 15 мин) и неактивные профили;
              исключения логируются и не роняют процесс; отмена завершает цикл.
        @return None (бесконечный цикл до отмены)
        @belief [INVARIANT: ttl_cleanup] ZIP/профили не переживают TTL на простаивающем боте.
        """
        interval = max(1, int(self._settings.purge_interval_s))
        while True:
            await asyncio.sleep(interval)
            try:
                removed_builds = self._docgen.purge_expired()
                removed_profiles = self._profiles.purge_inactive()
                if removed_builds or removed_profiles:
                    _LOG.info(
                        block(
                            "run_bots",
                            "_purge_loop",
                            "PURGE",
                            f"builds={removed_builds} profiles={removed_profiles}",
                        )
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — фоновая уборка не должна ронять ботов
                _LOG.error(block("run_bots", "_purge_loop", "ERROR", f"{type(exc).__name__}"))

    async def tg_loop(self) -> None:
        """
        @contract Long polling Telegram: getUpdates -> TgRouter, offset подтверждается после обработки.
        @pre TELEGRAM_BOT_TOKEN задан (иначе цикл не запускается вызывающим).
        @post Апдейты обрабатываются по одному; offset растёт, повторы не дублируются.
        @belief [INVARIANT] ошибки API не роняют процесс: backoff и продолжение цикла.
        @belief [INVARIANT] 409 Conflict (webhook/другой поллер) приводит к одному deleteWebhook.
        """
        offset = 0
        backoff = 2.0
        webhook_checked = False
        while True:
            try:
                if not webhook_checked:
                    webhook_checked = True
                    await self._clear_tg_webhook()
                updates = await self._tg_client.get_updates(offset)
                backoff = 2.0
                for update in updates:
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        offset = max(offset, update_id + 1)
                    await self._tg_router.handle_update(update)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — поллинг не должен падать
                if "409" in str(exc):
                    # Другой getUpdates уже активен (второй процесс/предыдущий long-poll):
                    # ждём коротко, webhook повторно не трогаем.
                    _LOG.warning(block("run_bots", "tg_loop", "CONFLICT", "409 another getUpdates active"))
                    await asyncio.sleep(2.0)
                    continue
                _LOG.warning(
                    block("run_bots", "tg_loop", "RETRY", f"{type(exc).__name__} backoff={int(backoff)}s")
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _clear_tg_webhook(self) -> None:
        """
        @contract Снимает Telegram-webhook, если он был установлен (иначе long polling даёт 409).
        @pre Токен задан.
        @post При установленном webhook — deleteWebhook; при отсутствии — только лог.
        @belief [INVARIANT] 409 Conflict без webhook означает второй активный getUpdates.
        @belief [INVARIANT] токен в лог не попадает.
        """
        try:
            info = await self._tg_client._call("getWebhookInfo", {}, retry=False)
            if info.get("url"):
                await self._tg_client.delete_webhook()
                _LOG.info(block("run_bots", "_clear_tg_webhook", "END", "webhook cleared for polling"))
            else:
                _LOG.info(block("run_bots", "_clear_tg_webhook", "SKIP", "webhook not set"))
        except Exception as exc:  # noqa: BLE001 — не блокирует запуск
            _LOG.warning(block("run_bots", "_clear_tg_webhook", "WARN", f"{type(exc).__name__}"))

    async def stop(self) -> None:
        """
        @contract Освобождает ресурсы в обратном порядке.
        @pre runtime создан.
        @post Клиенты закрыты, воркер остановлен, БД закрыта.
        @belief [INVARIANT] повторный вызов безопасен (закрытия идемпотентны).
        """
        if self._purge_task is not None:
            self._purge_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._purge_task
            self._purge_task = None
        await self._max_worker.stop()
        await self._max_poller.aclose()
        await self._tg_client.aclose()
        await self._max_client.aclose()
        await self._enricher.aclose()
        self._repository.close()


async def _run(runtime: BotRuntime) -> None:
    """
    @contract Запускает выбранные каналы и ждёт остановки сигналом (SIGTERM/SIGINT/SIGBREAK).
    @pre runtime создан и БД доступна.
    @post По сигналу: stop_event -> отмена задач поллинга -> await runtime.stop() (закрытие клиентов,
          воркера, БД) -> лог «resources released». На Windows loop.add_signal_handler недоступен —
          fallback на signal.signal + call_soon_threadsafe (и KeyboardInterrupt в main()).
    @param runtime Экземпляр BotRuntime.
    @belief [INVARIANT] лог старта содержит только флаги каналов и имя БД.
    @belief [INVARIANT: graceful_shutdown] systemd stop не убивает процесс без runtime.stop().
    """
    settings = runtime.settings
    _LOG.info(
        block(
            "run_bots",
            "start",
            "START",
            f"tg={'on' if settings.run_tg else 'off'} max={'on' if settings.run_max else 'off'} "
            f"db={settings.db_path.name} dry_run={settings.max_dry_run}",
        )
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_stop(signal_name: str) -> None:
        if not stop_event.is_set():
            _LOG.info(block("run_bots", "_run", "SIGNAL", f"signal={signal_name} -> graceful shutdown"))
            stop_event.set()

    loop_handlers: list[int] = []
    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)):
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, _request_stop, sig.name)
            loop_handlers.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            try:
                signal.signal(
                    sig,
                    lambda _num, _frame, _name=sig.name: loop.call_soon_threadsafe(_request_stop, _name),
                )
            except (ValueError, OSError, AttributeError):
                continue

    await runtime.start()
    task = asyncio.create_task(runtime.tg_loop(), name="tg-poll") if settings.run_tg else None
    stop_task = asyncio.create_task(stop_event.wait(), name="stop-wait")
    try:
        waiters: set[asyncio.Task[Any]] = {stop_task}
        if task is not None:
            waiters.add(task)
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stop_task
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await runtime.stop()
        for sig in loop_handlers:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        _LOG.info(block("run_bots", "stop", "END", "resources released"))


def main() -> int:
    """
    @contract Точка входа `python -m app.run_bots`.
    @pre ENV/.env содержат токены каналов.
    @post Процесс работает до Ctrl+C/SIGTERM; возвращает 0 при штатной остановке.
    @return int
    @throws RuntimeError при нарушении прод-гейта (проверка конфигурации).
    @belief [INVARIANT] токены не печатаются даже при ошибке конфигурации.
    """
    settings = get_settings()
    configure_logging(settings.log_level)
    ensure_prod_ready(settings)
    runtime = BotRuntime()
    try:
        asyncio.run(_run(runtime))
    except KeyboardInterrupt:
        _LOG.info(block("run_bots", "main", "STOP", "keyboard interrupt"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
