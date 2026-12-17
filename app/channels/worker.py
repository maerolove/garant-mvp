# MODULE: channels.worker
# PURPOSE: Очередь апдейтов MAX с 1–2 воркерами: ACK не зависит от длительности шага (ИНН, сборка).
# CONTRACT: submit() кладёт задачу в очередь и ждёт результат не дольше budget; при превышении
#           возвращает None (webhook отвечает 200 deferred), а обработка продолжается в воркере.
#           Повторный апдейт с тем же update_id не создаёт вторую задачу (in-flight дедуп),
#           окончательная идемпотентность — по таблице events внутри роутера.
# DEPENDENCIES: asyncio, app.channels.max_router
# GRACE-MARKUP: v21.0
"""Очередь-воркер диалога. Не знает про HTTP: только «задача -> результат»."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from app.channels.max_router import MaxUpdateRouter
from app.core.log import block, get_logger

_LOG = get_logger("channels.worker")


@dataclass(slots=True)
class _Job:
    """
    @class _Job
    @contract Задача обработки одного апдейта: ключ дедупликации, тело и future результата.
    @dependencies нет
    @grace-markup v21.0
    """

    key: str
    payload: dict[str, Any]
    future: asyncio.Future


def _consume_result(future: asyncio.Future) -> None:
    """
    @contract Поглощает исключение/результат future, которую никто не дождался.
    @pre future создана в submit().
    @post Неподнятые исключения не попадают в лог как «exception was never retrieved».
    @belief [AUDIT] ошибки уже логируются в воркере и в webhook, дубль в stderr не нужен.
    """
    if future.cancelled():
        return
    try:
        future.exception()
    except Exception:  # noqa: BLE001 — future в некорректном состоянии
        return


class DialogWorker:
    """
    @class DialogWorker
    @contract Пул воркеров над asyncio.Queue: каждый апдейт обрабатывается максимум одной задачей.
    @dependencies MaxUpdateRouter
    @grace-markup v21.0
    """

    def __init__(self, router: MaxUpdateRouter, *, workers: int = 2, name: str = "dialog") -> None:
        self._router = router
        self._workers = max(1, int(workers))
        self._name = name
        self._queue: asyncio.Queue[_Job] = asyncio.Queue()
        self._tasks: list[asyncio.Task[None]] = []
        self._inflight: set[str] = set()

    async def start(self) -> None:
        """
        @contract Запускает воркеры (идемпотентно).
        @pre Вызывается внутри работающего event loop (lifespan).
        @post Задачи-воркеры созданы и ждут в очереди; app.state.worker готов принимать апдейты.
        @return None
        @belief [INVARIANT] повторный start() не удваивает число воркеров.
        """
        if self._tasks:
            return
        for index in range(self._workers):
            self._tasks.append(asyncio.create_task(self._run(index), name=f"{self._name}-worker-{index}"))
        _LOG.info(block("channels.worker", "start", "START", f"workers={self._workers}"))

    async def stop(self) -> None:
        """
        @contract Останавливает воркеры и отменяет незавершённые задачи.
        @pre нет
        @post Задачи отменены, очередь освобождена, in-flight ключи очищены.
        @return None
        @belief [INVARIANT] остановка не оставляет висящих задач в event loop (важно для тестов).
        """
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        while not self._queue.empty():
            job = self._queue.get_nowait()
            if not job.future.done():
                job.future.cancel()
            self._queue.task_done()
        self._inflight.clear()
        _LOG.info(block("channels.worker", "stop", "END", "workers stopped"))

    @property
    def workers(self) -> int:
        """@contract Число запущенных воркеров (для readyz/диагностики)."""
        return len(self._tasks)

    @property
    def pending(self) -> int:
        """@contract Число задач в очереди (диагностика деградации)."""
        return self._queue.qsize()

    @property
    def inflight(self) -> int:
        """@contract Число апдейтов, находящихся в обработке прямо сейчас."""
        return len(self._inflight)

    async def submit(self, payload: dict[str, Any], *, timeout: float) -> dict[str, Any] | None:
        """
        @contract Ставит апдейт в очередь и ждёт результат не дольше timeout.
        @pre payload — объект апдейта; timeout > 0.
        @post Возвращает результат роутера, либо None при превышении бюджета (обработка продолжится);
              повторный апдейт с тем же ключом возвращает {"ok": True, "duplicate": True}
              и не создаёт вторую задачу.
        @param payload Тело апдейта MAX.
        @param timeout Бюджет ожидания ACK (WEBHOOK_BUDGET_S).
        @return dict[str, Any] | None
        @throws Exception пробрасывает ошибку обработки, чтобы webhook ответил 200 {ok:false,reason:internal}.
        @belief [INVARIANT: no_second_task] in-flight апдейт не дублируется в очереди.
        @belief [INVARIANT: slow_ok] таймаут не отменяет обработку (future под shield).
        """
        key = self._router.update_key(payload)
        if key in self._inflight:
            _LOG.info(block("channels.worker", "submit", "SKIP", "in-flight duplicate"))
            return {"ok": True, "duplicate": True}
        if not self._tasks:
            # Воркеры не запущены (юнит-вызов без lifespan): обрабатываем синхронно.
            return await self._router.handle_update(payload)

        self._inflight.add(key)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        future.add_done_callback(_consume_result)
        await self._queue.put(_Job(key=key, payload=payload, future=future))
        if self._queue.qsize() > 1:
            _LOG.info(block("channels.worker", "submit", "QUEUE", f"pending={self._queue.qsize()}"))
        try:
            async with asyncio.timeout(timeout):
                return await asyncio.shield(future)
        except TimeoutError:
            _LOG.warning(
                block("channels.worker", "submit", "DEFERRED", f"budget={timeout}s exceeded, job continues")
            )
            return None

    async def _run(self, index: int) -> None:
        """
        @contract Цикл воркера: берёт задачу, выполняет роутер, разрешает future.
        @pre Диалог/БД инициализированы в lifespan.
        @post Исключение шага передаётся в future (webhook отвечает 200 internal), ключ снимается.
        @param index Номер воркера (для логов).
        @belief [INVARIANT] ключ снимается из in-flight в любом исходе, иначе апдейты «залипнут».
        """
        while True:
            job = await self._queue.get()
            try:
                result = await self._router.handle_update(job.payload)
                if not job.future.done():
                    job.future.set_result(result)
            except asyncio.CancelledError:
                if not job.future.done():
                    job.future.cancel()
                raise
            except Exception as exc:  # noqa: BLE001 — ошибка уходит в future, а не в воркер
                _LOG.error(block("channels.worker", "_run", "ERROR", f"worker={index} {type(exc).__name__}"))
                if not job.future.done():
                    job.future.set_exception(exc)
            finally:
                self._inflight.discard(job.key)
                self._queue.task_done()
