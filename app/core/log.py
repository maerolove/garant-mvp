# MODULE: core.log
# PURPOSE: Логирование в формате GRACE-блоков `[module][func][BLOCK]`, без тел сообщений и секретов.
# CONTRACT: get_logger(module) -> logging.Logger; block(...) формирует префикс блока.
#           Логгеры только описывают факты (id, статусы, длительности), никогда — тексты сообщений,
#           chat_id в открытом виде и токены.
# DEPENDENCIES: stdlib logging
# GRACE-MARKUP: v21.0
"""Хелперы логирования. Единый формат блоков и запрет на ПДн/секреты в логах."""

from __future__ import annotations

import logging
import re

# Сторонние библиотеки, которые пишут полные URL с query (chat_id/user_id) на уровне INFO.
_THIRD_PARTY_LOGGERS: tuple[str, ...] = ("httpx", "httpcore", "urllib3")
_SENSITIVE_QUERY = re.compile(r"(chat_id|user_id|access_token|token)=([^\s&\"']+)")


class QueryRedactionFilter(logging.Filter):
    """
    @class QueryRedactionFilter
    @contract Страховочный фильтр: заменяет значения chat_id/user_id/token в тексте записи на <redacted>.
    @dependencies stdlib logging, re
    @grace-markup v21.0
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """
        @contract Обезличивает чувствительные query-параметры в сообщении записи.
        @pre record — запись логгера (может содержать args-подстановки).
        @post Если совпадение найдено, record.msg переписан, record.args очищены.
        @param record Запись лога.
        @return Всегда True (запись не отбрасывается, только редактируется).
        @belief [INVARIANT] ошибка форматирования записи не приводит к потере лога.
        """
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 — фильтр не имеет права ломать логирование
            return True
        if "=" not in message:
            return True
        redacted = _SENSITIVE_QUERY.sub(r"\1=<redacted>", message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def silence_third_party_loggers(level: int = logging.WARNING) -> None:
    """
    @contract Приглушает сторонние HTTP-логгеры и вешает на них фильтр редактирования.
    @pre нет
    @post Логгеры httpx/httpcore/urllib3 имеют уровень `level` и не более одного
          QueryRedactionFilter; повторные вызовы идемпотентны.
    @param level Уровень, ниже которого записи библиотек не создаются (по умолчанию WARNING).
    @return None
    @belief [INVARIANT] URL с query (chat_id) не попадает в лог ни из приложения, ни из библиотек.
    """
    for name in _THIRD_PARTY_LOGGERS:
        logger = logging.getLogger(name)
        if logger.level != level:
            logger.setLevel(level)
        if not any(isinstance(existing, QueryRedactionFilter) for existing in logger.filters):
            logger.addFilter(QueryRedactionFilter())


def get_logger(module: str) -> logging.Logger:
    """
    @contract Возвращает логгер с именем `garant.<module>`.
    @pre module — короткое имя модуля без пробелов (например, "max_client").
    @post Логгер участвует в общем root-конфиге, префикс `garant.` общий для сервиса.
    @param module Имя модуля (используется в имени логгера).
    @return logging.Logger
    @throws ValueError если module пустой.
    @belief [INVARIANT] имена логгеров стабильны — по ним строится фильтрация в проде.
    """
    if not module:
        raise ValueError("module must be non-empty")
    return logging.getLogger(f"garant.{module}")


def block(module: str, func: str, name: str, message: str) -> str:
    """
    @contract Формирует строку лога вида `[module][func][BLOCK] message`.
    @pre Все аргументы непустые; message не содержит ПДн, токенов и тел сообщений.
    @post Возвращает готовую строку, пригодную для передачи в logger.info/warning/error.
    @param module Имя модуля.
    @param func Имя функции/обработчика.
    @param name Имя GRACE-блока (START/END/ERROR/SKIP/DECISION/...).
    @param message Фактическое описание события.
    @return str
    @throws ValueError если какой-либо аргумент пустой.
    @belief [AUDIT] по префиксу блока можно восстановить путь исполнения без чтения тел.
    """
    if not (module and func and name and message):
        raise ValueError("block() arguments must be non-empty")
    return f"[{module}][{func}][{name}] {message}"


def configure_logging(level: str = "INFO") -> None:
    """
    @contract Настраивает root-логгер процесса (идемпотентно).
    @pre level — имя уровня logging ("INFO", "DEBUG", ...).
    @post Формат `%(asctime)s %(levelname)-8s %(name)s %(message)s` применён; уровень выставлен.
    @param level Уровень логирования из настроек (LOG_LEVEL).
    @return None
    @throws ValueError если уровень неизвестен.
    @belief [PRECONDITION] вызывается один раз на старте приложения в lifespan.
    """
    numeric = logging.getLevelName(level.upper())
    if not isinstance(numeric, int):
        raise ValueError(f"unknown log level: {level}")
    logging.basicConfig(
        level=numeric,
        format="%(asctime)s %(levelname)-8s %(name)s %(message)s",
        force=True,
    )
    # Сторонние HTTP-библиотеки пишут полные URL с query (chat_id/user_id) на INFO — глушим.
    silence_third_party_loggers()
