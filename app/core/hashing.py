# MODULE: core.hashing
# PURPOSE: Псевдонимизация внешних ссылок (chat_id/user_id) на HMAC-SHA256 с ключом из ENV.
# CONTRACT: hash_ref() — единственный способ получить хеш внешнего идентификатора;
#           сервис всегда передаёт непустой ключ (Settings.hash_key), поэтому хеш нельзя
#           перебрать без секрета; открытые chat_id/user_id не сохраняются в БД и не логируются.
# DEPENDENCIES: stdlib hashlib, hmac, secrets, threading
# GRACE-MARKUP: v21.0
"""Хеширование внешних идентификаторов: HMAC-SHA256, ключ — HASH_SALT (или ключ процесса в dev)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading

from app.core.log import block, get_logger

_LOG = get_logger("core.hashing")

_SEP = ":"
_PROCESS_KEY: str | None = None
_KEY_LOCK = threading.Lock()
_WARNED_UNKEYED = False


def process_key() -> str:
    """
    @contract Возвращает случайный ключ процесса (генерируется один раз на процесс).
    @pre нет
    @post Первый вызов создаёт ключ из `secrets.token_hex(32)` и пишет WARNING;
          последующие вызовы возвращают то же значение (потокобезопасно).
    @return Непустая hex-строка (64 символа).
    @belief [INVARIANT] ключ живёт только в памяти процесса: между рестартами хеши не совпадают.
    @belief [PRECONDITION] используется только когда HASH_SALT пуст (dev/local).
    """
    global _PROCESS_KEY
    if _PROCESS_KEY is None:
        with _KEY_LOCK:
            if _PROCESS_KEY is None:
                _PROCESS_KEY = secrets.token_hex(32)
                _LOG.warning(
                    block(
                        "core.hashing",
                        "process_key",
                        "WARN",
                        "HASH_SALT пуст: используется случайный ключ процесса "
                        "(хеши chat_id нестабильны между рестартами; в проде HASH_SALT обязателен)",
                    )
                )
    return _PROCESS_KEY


def _warn_unkeyed_once() -> None:
    """
    @contract Однократно предупреждает о вызове hash_ref без ключа.
    @pre нет
    @post WARNING пишется один раз на процесс (не заливает лог при переборе в тестах/диагностике).
    @return None
    @belief [AUDIT] предупреждение остаётся в логе, но не повторяется на каждый вызов.
    """
    global _WARNED_UNKEYED
    if _WARNED_UNKEYED:
        return
    with _KEY_LOCK:
        if _WARNED_UNKEYED:
            return
        _WARNED_UNKEYED = True
    _LOG.warning(
        block(
            "core.hashing",
            "hash_ref",
            "WARN",
            "hash_ref вызван без ключа: дайджест не защищён от перебора (используйте Settings.hash_key)",
        )
    )


def hash_ref(channel: str, ref: str | int, salt: str = "") -> str:
    """
    @contract Возвращает hex-дайджест HMAC-SHA256(key=salt, msg="channel:ref").
    @pre channel непустой; ref приводим к строке (int/str).
    @post При непустом salt результат детерминирован и невосстановим без ключа;
          при пустом salt используется обычный sha256 (диагностический путь, НЕ защищает
          от перебора) и пишется WARNING. Сервисный код обязан передавать Settings.hash_key.
    @param channel Код канала ("max", "web", "tg") — исключает коллизии между каналами.
    @param ref Внешний идентификатор чата/пользователя (в БД не сохраняется).
    @param salt Ключ HMAC (HASH_SALT либо ключ процесса в dev).
    @return 64-символьная hex-строка.
    @throws ValueError если channel пустой.
    @belief [INVARIANT] в БД и логах допускается только результат этой функции, не исходный ref.
    @belief [INVARIANT: keyed_default] пустой salt не воспроизводит хеш, записанный сервисом
            (сервис хеширует ключом Settings.hash_key, который в dev случаен).
    """
    if not channel:
        raise ValueError("channel must be non-empty")
    material = _SEP.join((channel, str(ref))).encode("utf-8")
    if salt:
        return hmac.new(salt.encode("utf-8"), material, hashlib.sha256).hexdigest()
    _warn_unkeyed_once()
    return hashlib.sha256(material).hexdigest()


def short(value: str, size: int = 12) -> str:
    """
    @contract Возвращает безопасный для логов префикс хеша.
    @pre value — уже хешированное значение; size > 0.
    @post Длина результата <= size, исходное значение не восстанавливается.
    @param value Хеш (результат hash_ref) либо служебный идентификатор.
    @param size Желаемая длина префикса.
    @return str
    @throws ValueError если size <= 0.
    @belief [AUDIT] логи содержат только префикс хеша — сопоставление сессии возможно, чтение ПДн нет.
    """
    if size <= 0:
        raise ValueError("size must be positive")
    return value[:size]
