# MODULE: db.repositories
# PURPOSE: Доступ к SQLite (WAL): сессии FSM, идемпотентность апдейтов, факты согласия.
# CONTRACT: Repository — синхронный, потокобезопасный (Lock) слой хранения;
#           наружу отдаются только модели Session и примитивы, никаких ПДн и тел сообщений.
# DEPENDENCIES: sqlite3, threading, app.db.schema.sql
# GRACE-MARKUP: v21.0
"""Репозитории SQLite. Короткие синхронные операции (микросекунды) поверх WAL-соединения."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Mapping, Sequence

from app.core.enrich.models import OrgPublic
from app.core.log import block, get_logger

_LOG = get_logger("db.repositories")

# Ключ ответа анкеты: id вопроса сценария. Ограничение защищает answers_json от мусора.
_ANSWER_KEY: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]{0,31}")
MAX_ANSWER_VALUE: Final[int] = 200
MAX_ANSWERS_BYTES: Final[int] = 8192

# Nullable-колонки, добавленные после первой версии схемы (миграция на месте).
_MIGRATIONS: Final[tuple[tuple[str, str, str], ...]] = (
    ("sessions", "dialog_json", "TEXT"),
)

# Ретраи коротких «занятых» операций SQLite (busy_timeout уже ждёт, но при длительной блокировке
# другого процесса/потока возвращаем временную ошибку, а не 500).
_BUSY_RETRIES: Final[int] = 2
_BUSY_BACKOFF_S: Final[tuple[float, ...]] = (0.05, 0.10)  # суммарно <= 150 мс (в пределах 200 мс)


class RepositoryBusy(RuntimeError):
    """
    @class RepositoryBusy
    @contract БД занята (SQLITE_BUSY/locked после коротких ретраев): временная недоступность,
              вызывающий слой отвечает 503/404, а не 500.
    @dependencies нет
    @grace-markup v21.0
    """


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    """
    @contract True, если ошибка SQLite — «database is locked/busy» (временная блокировка).
    @pre exc — sqlite3.OperationalError.
    @post Сравнение по тексту сообщения (locked/busy), без учёта регистра.
    @param exc Ошибка SQLite.
    @return bool
    @belief [INVARIANT] не-related ошибки (no such table, syntax) не ретраятся и не маскируются.
    """
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _now() -> str:
    """UTC-время в ISO-8601 — единый формат для всех timestamp в схеме."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _decode_answers(raw: object) -> dict[str, str]:
    """
    @contract Разбирает answers_json в безопасный словарь ответов.
    @pre raw — значение колонки (может быть None, мусором или не-dict).
    @post Возвращает только пары с ключом [a-z][a-z0-9_]{0,31}; битый JSON -> {}.
    @param raw Значение колонки answers_json.
    @return dict[str, str]
    @belief [INVARIANT] посторонние/ПДн-ключи в ответы анкеты не попадают.
    """
    try:
        data = json.loads(str(raw or "{}"))
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items() if _ANSWER_KEY.fullmatch(str(key))}


def _bounded_answers(data: dict[str, str], fallback: dict[str, str]) -> tuple[str, dict[str, str]]:
    """
    @contract Сериализует ответы с ограничением размера.
    @pre data — актуальные ответы; fallback — только что применённая правка.
    @post При превышении MAX_ANSWERS_BYTES возвращается компактный набор (fallback) и WARNING.
    @param data Полный набор ответов.
    @param fallback Правка текущего шага (минимально необходимое состояние).
    @return (json, актуальный словарь ответов)
    @belief [INVARIANT] ответы не могут раздуть строку БД сверх лимита.
    """
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True)
    if len(encoded.encode("utf-8")) <= MAX_ANSWERS_BYTES:
        return encoded, data
    _LOG.warning(block("db.repositories", "_bounded_answers", "SKIP", "answers payload too big"))
    reduced = dict(fallback)
    return json.dumps(reduced, ensure_ascii=False, sort_keys=True), reduced


def _org_to_json(org: OrgPublic) -> str:
    """
    @contract Сериализует публичные реквизиты организации в JSON (UTF-8, без экранирования).
    @pre org — модель с белым списком полей.
    @post Строка содержит только PUBLIC_FIELDS + source.
    @param org Публичные реквизиты.
    @return str
    @belief [INVARIANT] ПДн (руководители/телефоны/e-mail) в JSON попасть не могут.
    """
    return json.dumps(org.to_dict(), ensure_ascii=False, sort_keys=True)


def _org_from_json(raw: str) -> OrgPublic | None:
    """
    @contract Восстанавливает OrgPublic из JSON-колонки.
    @pre raw — строка из БД (может быть '{}' или мусором).
    @post Возвращает None для пустого/невалидного JSON; лишние ключи отбрасываются.
    @param raw JSON-строка.
    @return OrgPublic | None
    @belief [INVARIANT] неизвестные ключи в модели не появляются (только известные поля).
    """
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    allowed = set(OrgPublic.__dataclass_fields__)
    values = {key: str(value) for key, value in data.items() if key in allowed}
    return OrgPublic(**values) if values else None


@dataclass(frozen=True, slots=True)
class Session:
    """
    @class Session
    @contract Снимок сессии канала: псевдоним чата (hash), состояние FSM, публичные ответы.
    @dependencies нет
    @grace-markup v21.0
    """

    id: str
    channel: str
    chat_id_hash: str
    state: str
    answers_json: str
    created_at: str
    updated_at: str


class Repository:
    """
    @class Repository
    @contract Единственный владелец sqlite3-соединения процесса.
              Все методы идемпотентны там, где это заявлено (register_update, add_consent).
    @dependencies sqlite3, файл schema.sql
    @grace-markup v21.0
    """

    def __init__(self, db_path: Path, schema_path: Path) -> None:
        self._db_path = db_path
        self._schema_path = schema_path
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    # --- lifecycle -------------------------------------------------------
    def connect(self) -> None:
        """
        @contract Открывает соединение, включает WAL и применяет schema.sql (idempotent).
        @pre Родительский каталог БД может отсутствовать — он создаётся.
        @post self._conn готов; повторный вызов переоткрывает соединение.
        @return None
        @throws sqlite3.Error при невозможности открыть файл/применить схему.
        @belief [POSTCONDITION] после connect() доступен ping() == True.
        """
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 3000")
        conn.executescript(self._schema_path.read_text(encoding="utf-8"))
        conn.commit()
        self._ensure_columns(conn)
        self._conn = conn
        _LOG.info(
            block("db.repositories", "connect", "END", f"sqlite ready path={self._db_path.name} wal=on")
        )

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection) -> None:
        """
        @contract Идемпотентно добавляет новые nullable-колонки в существующие таблицы.
        @pre Схема уже применена (CREATE TABLE IF NOT EXISTS не меняет старые БД).
        @post Колонки из _MIGRATIONS существуют; повторный вызов ничего не делает.
        @param conn Открытое соединение.
        @return None
        @belief [INVARIANT] обновление кода не требует ручной миграции SQLite-файла.
        """
        for table, column, ddl in _MIGRATIONS:
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                _LOG.info(block("db.repositories", "_ensure_columns", "MIGRATE", f"{table}.{column} added"))
        conn.commit()

    def close(self) -> None:
        """
        @contract Закрывает соединение, если оно открыто. Повторный вызов безопасен.
        @pre нет
        @post self._conn is None
        @return None
        @throws sqlite3.Error при ошибке закрытия (пробрасывается выше — не глотаем).
        @belief [INVARIANT] после close() методы доступа требуют повторного connect().
        """
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _require(self) -> sqlite3.Connection:
        """@contract Возвращает живое соединение; @throws RuntimeError если connect() не вызван."""
        if self._conn is None:
            raise RuntimeError("repository is not connected")
        return self._conn

    # --- служебное -------------------------------------------------------
    def ping(self) -> bool:
        """
        @contract Проверяет доступность БД одним SELECT 1.
        @pre нет
        @post Не меняет состояние БД.
        @return True при успехе, False при любой ошибке sqlite3.
        @belief [INVARIANT] используется в /readyz; исключения не пробрасываются наружу.
        """
        try:
            self._require().execute("SELECT 1").fetchone()
            return True
        except (sqlite3.Error, RuntimeError) as exc:
            _LOG.warning(block("db.repositories", "ping", "ERROR", f"db unavailable: {type(exc).__name__}"))
            return False

    def count_sessions(self) -> int:
        """
        @contract Возвращает число строк в sessions (диагностика/метрики самопроверки).
        @pre connect() выполнен
        @post Состояние БД не меняется.
        @return int >= 0
        @throws sqlite3.Error при ошибке запроса.
        @belief [AUDIT] метод нужен для проверки «ровно одна сессия на /start» без чтения данных.
        """
        with self._lock:
            row = self._require().execute("SELECT COUNT(*) AS n FROM sessions").fetchone()
        return int(row["n"])

    # --- идемпотентность апдейтов ---------------------------------------
    def register_update(self, update_id: str) -> bool:
        """
        @contract Атомарно регистрирует update_id; True — апдейт новый, False — уже был.
        @pre update_id непустой (для MAX — mid/update_id/дайджест тела).
        @post При True в events появляется строка; при False состояние БД не меняется.
        @param update_id Устойчивый идентификатор апдейта.
        @return bool
        @throws ValueError если update_id пустой.
        @belief [INVARIANT] повторная доставка одного update_id не приводит к повторным действиям.
        """
        if not update_id:
            raise ValueError("update_id must be non-empty")
        with self._lock:
            conn = self._require()
            cur = conn.execute(
                "INSERT OR IGNORE INTO events (update_id, received_at) VALUES (?, ?)",
                (update_id, _now()),
            )
            conn.commit()
        return cur.rowcount == 1

    # --- сессии ----------------------------------------------------------
    def get_or_create_session(self, channel: str, chat_id_hash: str) -> Session:
        """
        @contract Возвращает активную сессию канала или создаёт новую в состоянии 'start'.
        @pre channel и chat_id_hash непустые; connect() выполнен.
        @post В sessions не более одной строки на (channel, chat_id_hash).
        @param channel Код канала ("max").
        @param chat_id_hash HMAC-SHA256 внешней ссылки (см. core.hashing.hash_ref).
        @return Session
        @throws ValueError при пустых аргументах; sqlite3.Error при сбое записи.
        @belief [INVARIANT] открытый chat_id в БД не попадает никогда.
        """
        if not channel or not chat_id_hash:
            raise ValueError("channel/chat_id_hash must be non-empty")
        existing = self._select_session(channel, chat_id_hash)
        if existing is not None:
            return existing
        session_id = f"ses_{uuid.uuid4().hex}"
        now = _now()
        with self._lock:
            conn = self._require()
            try:
                conn.execute(
                    "INSERT INTO sessions (id, channel, chat_id_hash, state, answers_json, created_at, updated_at)"
                    " VALUES (?, ?, ?, 'start', '{}', ?, ?)",
                    (session_id, channel, chat_id_hash, now, now),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                # Гонка двух одновременных апдейтов: побеждает первая вставка.
                conn.rollback()
                existing = self._select_session(channel, chat_id_hash)
                if existing is None:
                    raise
                return existing
        _LOG.info(
            block("db.repositories", "get_or_create_session", "END", f"created session={session_id[:12]}")
        )
        return Session(session_id, channel, chat_id_hash, "start", "{}", now, now)

    def _select_session(self, channel: str, chat_id_hash: str) -> Session | None:
        """@contract Возвращает сессию или None; @pre connect() выполнен."""
        with self._lock:
            row = self._require().execute(
                "SELECT id, channel, chat_id_hash, state, answers_json, created_at, updated_at"
                " FROM sessions WHERE channel = ? AND chat_id_hash = ?",
                (channel, chat_id_hash),
            ).fetchone()
        if row is None:
            return None
        return Session(
            id=row["id"],
            channel=row["channel"],
            chat_id_hash=row["chat_id_hash"],
            state=row["state"],
            answers_json=row["answers_json"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def set_state(self, session_id: str, state: str, *, clear_answers: bool = False) -> None:
        """
        @contract Переводит сессию в новое состояние FSM и обновляет updated_at.
        @pre session_id существует; state — одно из состояний сценария.
        @post При clear_answers=True answers_json сбрасывается в '{}', dialog_json очищается,
              а выбранная организация удаляется (согласие не затрагивается).
        @param session_id Идентификатор сессии.
        @param state Новое состояние.
        @param clear_answers Флаг очистки ответов (используется для /start и /reset).
        @return None
        @throws ValueError при пустом state; sqlite3.Error при сбое записи.
        @belief [INVARIANT] answers_json содержит только PUBLIC-ответы (ПДн не пишутся).
        @belief [INVARIANT] /start и /reset чистят и служебный dialog_json (метка сборки не переживает сброс).
        """
        if not state:
            raise ValueError("state must be non-empty")
        now = _now()
        with self._lock:
            conn = self._require()
            if clear_answers:
                conn.execute(
                    "UPDATE sessions SET state = ?, answers_json = '{}', dialog_json = NULL, updated_at = ?"
                    " WHERE id = ?",
                    (state, now, session_id),
                )
                # Сброс диалога означает и сброс выбранной организации (но не согласия).
                conn.execute("DELETE FROM org_profiles WHERE session_id = ?", (session_id,))
            else:
                conn.execute(
                    "UPDATE sessions SET state = ?, updated_at = ? WHERE id = ?",
                    (state, now, session_id),
                )
            conn.commit()

    def reset_session(self, session_id: str) -> None:
        """
        @contract Сбрасывает диалог сессии в состояние 'start' с очисткой ответов и организации.
        @pre session_id существует.
        @post state = 'start', answers_json = '{}', строка org_profiles удалена;
              запись в consents НЕ удаляется (согласие — юридический факт, отзывается отдельно).
        @param session_id Идентификатор сессии.
        @return None
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT: consent_survives_reset] /reset не отзывает согласие: следующий текст
                сразу продолжает диалог с шага 'inn', гейт согласия повторно не показывается.
        """
        self.set_state(session_id, "start", clear_answers=True)

    # --- согласия --------------------------------------------------------
    def add_consent(self, session_id: str, version: str, ip_hash: str = "", ua_hash: str = "") -> None:
        """
        @contract Идемпотентно фиксирует факт согласия версии version.
        @pre session_id существует; version непустой; ip/ua передаются ТОЛЬКО хешами.
        @post Повторное принятие той же версии не создаёт дубликат и не падает.
        @param session_id Идентификатор сессии.
        @param version Версия текста согласия (из сценария).
        @param ip_hash sha256 IP или пустая строка, если канал IP не передаёт.
        @param ua_hash sha256 User-Agent или пустая строка.
        @return None
        @throws ValueError при пустом version; sqlite3.Error при сбое записи.
        @belief [INVARIANT] в consents нет открытых IP/UA — только хеши.
        """
        if not version:
            raise ValueError("version must be non-empty")
        with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT OR IGNORE INTO consents (session_id, version, accepted_at, ip_hash, ua_hash)"
                " VALUES (?, ?, ?, ?, ?)",
                (session_id, version, _now(), ip_hash, ua_hash),
            )
            conn.commit()

    def has_consent(self, session_id: str, version: str) -> bool:
        """
        @contract Сообщает, принято ли согласие указанной версии.
        @pre session_id/version непустые.
        @post Состояние БД не меняется.
        @param session_id Идентификатор сессии.
        @param version Версия текста согласия.
        @return True если запись есть.
        @throws ValueError при пустых аргументах.
        @belief [INVARIANT] гейт согласия проверяется на сервере, а не на клиенте.
        """
        if not session_id or not version:
            raise ValueError("session_id/version must be non-empty")
        with self._lock:
            row = self._require().execute(
                "SELECT 1 FROM consents WHERE session_id = ? AND version = ?",
                (session_id, version),
            ).fetchone()
        return row is not None

    # --- ответы анкеты ----------------------------------------------------
    def merge_answers(
        self,
        session_id: str,
        values: Mapping[str, str] | None = None,
        unset: Sequence[str] = (),
    ) -> dict[str, str]:
        """
        @contract Атомарно применяет правки ответов анкеты к answers_json.
        @pre session_id существует; ключи соответствуют id вопросов сценария.
        @post Установленные значения записаны, перечисленные в unset — удалены;
              итоговый JSON не превышает MAX_ANSWERS_BYTES, посторонние ключи игнорируются.
        @param session_id Идентификатор сессии.
        @param values Пары «id вопроса -> значение» (None/пусто = без добавлений).
        @param unset Ключи, которые нужно удалить (откат «назад»).
        @return Актуальный словарь ответов после правки.
        @throws ValueError если ключ не соответствует формату id вопроса.
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT: allowlist_keys] в БД попадают только ключи [a-z][a-z0-9_]{0,31}.
        @belief [INVARIANT: bounded] значение и весь JSON ограничены по размеру.
        """
        patch: dict[str, str] = {}
        for key, value in (values or {}).items():
            if not _ANSWER_KEY.fullmatch(str(key)):
                raise ValueError(f"answer key is invalid: {key!r}")
            patch[str(key)] = str(value)[:MAX_ANSWER_VALUE]
        removals = tuple(str(key) for key in unset)
        with self._lock:
            conn = self._require()
            row = conn.execute("SELECT answers_json FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                raise ValueError("session not found")
            current = _decode_answers(row["answers_json"])
            current.update(patch)
            for key in removals:
                current.pop(key, None)
            encoded, current = _bounded_answers(current, patch)
            conn.execute(
                "UPDATE sessions SET answers_json = ?, updated_at = ? WHERE id = ?",
                (encoded, _now(), session_id),
            )
            conn.commit()
        return current

    def get_answers(self, session_id: str) -> dict[str, str]:
        """
        @contract Читает ответы анкеты сессии.
        @pre session_id непустой.
        @post Битый/пустой JSON трактуется как пустой словарь; ключи фильтруются по формату.
        @param session_id Идентификатор сессии.
        @return dict[str, str]
        @throws ValueError при пустом session_id.
        @belief [INVARIANT] мусор в answers_json не роняет диалог.
        """
        if not session_id:
            raise ValueError("session_id must be non-empty")
        with self._lock:
            row = self._require().execute(
                "SELECT answers_json FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return {}
        return _decode_answers(row["answers_json"])

    # --- кэш обогащения и выбранная организация --------------------------
    def get_cached_org(self, inn_hash: str, ttl_days: int = 30) -> OrgPublic | None:
        """
        @contract Возвращает публичные данные организации из кэша, если запись свежая.
        @pre inn_hash непустой; ttl_days >= 0.
        @post Просроченная или битая запись кэша считается отсутствующей (None).
        @param inn_hash HMAC ИНН (ключ кэша; открытый ИНН в ключе не используется).
        @param ttl_days Срок жизни записи в днях (по умолчанию 30).
        @return OrgPublic | None
        @throws ValueError если inn_hash пустой.
        @belief [INVARIANT] кэш хранит только публичные поля (см. OrgPublic.to_dict).
        """
        if not inn_hash:
            raise ValueError("inn_hash must be non-empty")
        with self._lock:
            row = self._require().execute(
                "SELECT org_json, fetched_at FROM inn_cache WHERE inn_hash = ?",
                (inn_hash,),
            ).fetchone()
        if row is None:
            return None
        if self._cache_expired(str(row["fetched_at"]), int(ttl_days)):
            _LOG.info(block("db.repositories", "get_cached_org", "SKIP", "cache expired"))
            return None
        org = _org_from_json(str(row["org_json"]))
        if org is not None:
            org = OrgPublic(**{**org.to_dict(), "source": "cache"})
        return org

    @staticmethod
    def _cache_expired(fetched_at: str, ttl_days: int) -> bool:
        """
        @contract Проверяет, истёк ли TTL записи кэша.
        @pre fetched_at — ISO-строка из БД; некорректное значение считается просроченным.
        @post Исключения не поднимаются.
        @param fetched_at Время получения данных.
        @param ttl_days Срок жизни в днях.
        @return True, если запись нужно перезапросить.
        @belief [INVARIANT] битый timestamp не «залипает» в кэше навсегда.
        """
        try:
            stamp = datetime.fromisoformat(fetched_at)
        except ValueError:
            return True
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return datetime.now(UTC) - stamp > timedelta(days=max(0, ttl_days))

    def save_cached_org(self, inn_hash: str, org: OrgPublic) -> None:
        """
        @contract Сохраняет/обновляет публичные данные организации в кэше (upsert).
        @pre inn_hash непустой; org содержит публичные поля.
        @post Повторный вызов обновляет org_json и fetched_at (TTL отсчитывается заново).
        @param inn_hash HMAC ИНН.
        @param org Публичные реквизиты.
        @return None
        @throws ValueError при пустом inn_hash; sqlite3.Error при сбое записи.
        @belief [INVARIANT] кэшируются только положительные результаты (негативные — не хранятся).
        """
        if not inn_hash:
            raise ValueError("inn_hash must be non-empty")
        with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO inn_cache (inn_hash, org_json, fetched_at) VALUES (?, ?, ?)"
                " ON CONFLICT(inn_hash) DO UPDATE SET org_json = excluded.org_json,"
                " fetched_at = excluded.fetched_at",
                (inn_hash, _org_to_json(org), _now()),
            )
            conn.commit()

    def get_org_profile(self, session_id: str) -> OrgPublic | None:
        """
        @contract Возвращает организацию, выбранную в сессии (подтверждённую или ожидающую).
        @pre session_id непустой.
        @post None, если организация ещё не выбрана; поля source/confirmed сохраняются в модели.
        @param session_id Идентификатор сессии.
        @return OrgPublic | None
        @throws ValueError при пустом session_id.
        @belief [INVARIANT] состояние «ожидает подтверждения» выводится из строки org_profiles,
                а не из answers_json (он остаётся пустым до шага вопросов).
        """
        if not session_id:
            raise ValueError("session_id must be non-empty")
        with self._lock:
            row = self._require().execute(
                "SELECT org_json, source, confirmed FROM org_profiles WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        org = _org_from_json(str(row["org_json"]))
        if org is None:
            return None
        return OrgPublic(**{**org.to_dict(), "source": str(row["source"]) or org.source})

    def save_org_profile(
        self,
        session_id: str,
        org: OrgPublic,
        *,
        inn_hash: str = "",
        confirmed: bool = False,
    ) -> None:
        """
        @contract Сохраняет организацию сессии (upsert) вместе с пометкой подтверждения.
        @pre session_id существует; org — публичные реквизиты.
        @post Строка org_profiles создана/обновлена; confirmed выставляется по флагу.
        @param session_id Идентификатор сессии.
        @param org Публичные реквизиты (для ручного ввода — только name_*).
        @param inn_hash HMAC ИНН (пустой для ручного ввода).
        @param confirmed True, если пользователь подтвердил организацию.
        @return None
        @throws ValueError при пустом session_id; sqlite3.Error при сбое записи.
        @belief [INVARIANT] открытый ИНН хранится только внутри org_json как публичный реквизит.
        """
        if not session_id:
            raise ValueError("session_id must be non-empty")
        now = _now()
        with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO org_profiles (session_id, org_json, source, confirmed, inn_hash,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id) DO UPDATE SET org_json = excluded.org_json,"
                " source = excluded.source, confirmed = excluded.confirmed,"
                " inn_hash = excluded.inn_hash, updated_at = excluded.updated_at",
                (session_id, _org_to_json(org), org.source, 1 if confirmed else 0, inn_hash, now, now),
            )
            conn.commit()

    def confirm_org_profile(self, session_id: str) -> None:
        """
        @contract Помечает выбранную организацию подтверждённой пользователем.
        @pre session_id существует; строка org_profiles присутствует (иначе no-op).
        @post confirmed = 1, updated_at обновлён.
        @param session_id Идентификатор сессии.
        @return None
        @throws sqlite3.Error при сбое записи.
        @belief [POSTCONDITION] после подтверждения шаг ИНН считается пройденным.
        """
        with self._lock:
            conn = self._require()
            conn.execute(
                "UPDATE org_profiles SET confirmed = 1, updated_at = ? WHERE session_id = ?",
                (_now(), session_id),
            )
            conn.commit()

    def clear_org_profile(self, session_id: str) -> None:
        """
        @contract Удаляет выбранную организацию сессии (пользователь нажал «изменить»).
        @pre session_id непустой.
        @post Строки org_profiles для сессии нет; сессия и согласие не затрагиваются.
        @param session_id Идентификатор сессии.
        @return None
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT] удаляется только организация; consents остаётся неизменным.
        """
        with self._lock:
            conn = self._require()
            conn.execute("DELETE FROM org_profiles WHERE session_id = ?", (session_id,))
            conn.commit()

    # --- служебное состояние диалога (импорт профиля и т.п.) --------------
    def get_dialog(self, session_id: str) -> dict[str, object]:
        """
        @contract Читает служебное состояние диалога из sessions.dialog_json.
        @pre session_id непустой.
        @post Битый/пустой JSON трактуется как пустой словарь.
        @param session_id Идентификатор сессии.
        @return dict[str, object]
        @belief [INVARIANT] в dialog_json нет ПДн и кодов: только токены и шаги служебных сценариев.
        """
        if not session_id:
            raise ValueError("session_id must be non-empty")
        with self._lock:
            row = self._require().execute(
                "SELECT dialog_json FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if row is None or row["dialog_json"] in (None, ""):
            return {}
        try:
            data = json.loads(str(row["dialog_json"]))
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def set_dialog(self, session_id: str, data: dict[str, object] | None) -> None:
        """
        @contract Перезаписывает служебное состояние диалога.
        @pre session_id существует.
        @post Пустой dict/None сохраняется как NULL (чистое состояние), updated_at обновлён.
        @param session_id Идентификатор сессии.
        @param data Состояние диалога или None.
        @return None
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT] размер состояния ограничен 4096 байтами (защита от раздувания).
        """
        payload = None
        if data:
            encoded = json.dumps(data, ensure_ascii=False, sort_keys=True)
            payload = encoded if len(encoded.encode("utf-8")) <= 4096 else None
        with self._lock:
            conn = self._require()
            conn.execute(
                "UPDATE sessions SET dialog_json = ?, updated_at = ? WHERE id = ?",
                (payload, _now(), session_id),
            )
            conn.commit()

    # --- профиль клиента (B5) --------------------------------------------
    def replace_answers(self, session_id: str, answers: Mapping[str, str]) -> dict[str, str]:
        """
        @contract Полностью заменяет ответы анкеты (например, при загрузке профиля).
        @pre session_id существует; ключи — id вопросов сценария.
        @post answers_json = allowlist-подмножество переданных пар; лишние ключи отбрасываются.
        @param session_id Идентификатор сессии.
        @param answers Новые ответы.
        @return dict[str, str] — сохранённый набор.
        @throws ValueError если ключ не соответствует формату id вопроса.
        @belief [INVARIANT: allowlist_keys] в БД попадают только ключи [a-z][a-z0-9_]{0,31}.
        """
        patch: dict[str, str] = {}
        for key, value in answers.items():
            if not _ANSWER_KEY.fullmatch(str(key)):
                raise ValueError(f"answer key is invalid: {key!r}")
            patch[str(key)] = str(value)[:MAX_ANSWER_VALUE]
        encoded = json.dumps(patch, ensure_ascii=False, sort_keys=True)
        with self._lock:
            conn = self._require()
            conn.execute(
                "UPDATE sessions SET answers_json = ?, updated_at = ? WHERE id = ?",
                (encoded, _now(), session_id),
            )
            conn.commit()
        return patch

    def upsert_profile(
        self,
        *,
        client_id: str,
        chat_ref: str | None,
        org_json: str,
        answers_json: str,
        docset_json: str,
        answers_hash: str,
        templates_version: int,
        profile_version: int,
        payload_enc: str,
        inactive_until: str | None = None,
    ) -> None:
        """
        @contract Создаёт или обновляет профиль клиента.
        @pre client_id непустой; JSON-поля уже сериализованы и прошли allowlist-проверку.
        @post Строка client_profiles создана/обновлена, updated_at = сейчас.
        @param client_id Случайный идентификатор профиля.
        @param chat_ref HMAC чата (None при импорте без привязки).
        @param org_json Публичные реквизиты организации.
        @param answers_json Ответы анкеты (allowlist).
        @param docset_json Состав комплекта.
        @param answers_hash sha256 канонических ответов.
        @param templates_version Версия шаблонов на момент сохранения.
        @param profile_version Версия профиля.
        @param payload_enc Зашифрованный снимок профиля (пустая строка, если ключа нет).
        @param inactive_until Момент, после которого профиль считается неактивным.
        @return None
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT] открытый chat_id в БД не попадает: только chat_ref (HMAC).
        """
        now = _now()
        with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO client_profiles (client_id, chat_ref, org_json, answers_json, docset_json,"
                " answers_hash, templates_version, profile_version, created_at, updated_at, inactive_until,"
                " payload_enc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(client_id) DO UPDATE SET chat_ref = excluded.chat_ref,"
                " org_json = excluded.org_json, answers_json = excluded.answers_json,"
                " docset_json = excluded.docset_json, answers_hash = excluded.answers_hash,"
                " templates_version = excluded.templates_version, profile_version = excluded.profile_version,"
                " updated_at = excluded.updated_at, inactive_until = excluded.inactive_until,"
                " payload_enc = excluded.payload_enc",
                (
                    client_id,
                    chat_ref,
                    org_json,
                    answers_json,
                    docset_json,
                    answers_hash,
                    int(templates_version),
                    int(profile_version),
                    now,
                    now,
                    inactive_until,
                    payload_enc,
                ),
            )
            conn.commit()

    def _profile_row(self, where: str, value: object) -> dict[str, object] | None:
        """@contract Возвращает строку профиля по условию (внутренний помощник)."""
        with self._lock:
            row = self._require().execute(
                "SELECT * FROM client_profiles WHERE " + where,
                (value,),
            ).fetchone()
        return dict(row) if row is not None else None

    def profile_by_chat_ref(self, chat_ref: str) -> dict[str, object] | None:
        """
        @contract Находит профиль по HMAC чата.
        @pre chat_ref непустой.
        @post Возвращает строку профиля или None.
        @param chat_ref HMAC(HASH_SALT, chat_id).
        @return dict[str, object] | None
        @throws ValueError при пустом chat_ref.
        @belief [INVARIANT] поиск идёт только по псевдониму — открытый chat_id не нужен.
        """
        if not chat_ref:
            raise ValueError("chat_ref must be non-empty")
        return self._profile_row("chat_ref = ?", chat_ref)

    def profile_by_id(self, client_id: str) -> dict[str, object] | None:
        """
        @contract Находит профиль по client_id.
        @pre client_id непустой.
        @post Возвращает строку профиля или None.
        @param client_id Идентификатор профиля.
        @return dict[str, object] | None
        @throws ValueError при пустом client_id.
        """
        if not client_id:
            raise ValueError("client_id must be non-empty")
        return self._profile_row("client_id = ?", client_id)

    def set_profile_chat_ref(self, client_id: str, chat_ref: str) -> None:
        """
        @contract Привязывает профиль к чату (после подтверждения импорта из другого профиля).
        @pre client_id/chat_ref непустые; chat_ref не занят другим профилем (иначе UNIQUE).
        @post chat_ref профиля обновлён; открытый chat_id не сохраняется.
        @param client_id Идентификатор профиля.
        @param chat_ref HMAC чата.
        @throws sqlite3.Error при сбое записи (в т.ч. UNIQUE, если chat_ref занят).
        @belief [INVARIANT] перезапись чужой привязки возможна только по явному подтверждению.
        """
        with self._lock:
            conn = self._require()
            conn.execute(
                "UPDATE client_profiles SET chat_ref = ?, updated_at = ? WHERE client_id = ?",
                (chat_ref, _now(), client_id),
            )
            conn.commit()

    def detach_chat_profiles(self, chat_ref: str, *, keep_client_id: str | None = None) -> list[dict[str, object]]:
        """
        @contract Отвязывает профили, привязанные к чату (chat_ref = NULL), кроме keep_client_id.
        @pre chat_ref непустой; keep_client_id — профиль, который остаётся/будет привязан (или None).
        @post У отвязанных строк chat_ref = NULL, updated_at обновлён; сами строки остаются в БД
              как история (не удаляются); возвращаются отвязанные строки (client_id, profile_version).
        @param chat_ref HMAC чата.
        @param keep_client_id Профиль, который не трогаем (новый владелец привязки).
        @return list[dict[str, object]]
        @throws ValueError при пустом chat_ref; sqlite3.Error при сбое записи.
        @belief [INVARIANT: rebind_history] старый профиль чата сохраняется в БД и не теряет версию.
        @belief [INVARIANT] перед привязкой нового профиля chat_ref чата свободен — UNIQUE не падает.
        """
        if not chat_ref:
            raise ValueError("chat_ref must be non-empty")
        keep = keep_client_id or ""
        with self._lock:
            conn = self._require()
            rows = conn.execute(
                "SELECT client_id, profile_version FROM client_profiles WHERE chat_ref = ? AND client_id != ?",
                (chat_ref, keep),
            ).fetchall()
            detached = [dict(row) for row in rows]
            if detached:
                conn.execute(
                    "UPDATE client_profiles SET chat_ref = NULL, updated_at = ?"
                    " WHERE chat_ref = ? AND client_id != ?",
                    (_now(), chat_ref, keep),
                )
                conn.commit()
        return detached

    def save_profile_snapshot(self, client_id: str, version: int, snapshot_json: str) -> None:
        """
        @contract Сохраняет снимок версии профиля (история версий).
        @pre client_id непустой; version >= 1.
        @post Строка profile_versions создана или заменена.
        @param client_id Идентификатор профиля.
        @param version Номер версии.
        @param snapshot_json Снимок (зашифрованный либо канонический JSON).
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT] история версий позволяет откатиться без повторного опроса.
        """
        with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO profile_versions (client_id, version, snapshot_json, created_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(client_id, version) DO UPDATE SET snapshot_json = excluded.snapshot_json",
                (client_id, int(version), snapshot_json, _now()),
            )
            conn.commit()

    def profile_versions(self, client_id: str) -> list[dict[str, object]]:
        """
        @contract Возвращает историю версий профиля (новые первыми).
        @pre client_id непустой.
        @post Список словарей {version, snapshot_json, created_at}; пусто, если версий нет.
        @param client_id Идентификатор профиля.
        @return list[dict[str, object]]
        """
        with self._lock:
            rows = self._require().execute(
                "SELECT version, snapshot_json, created_at FROM profile_versions"
                " WHERE client_id = ? ORDER BY version DESC",
                (client_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_profile(self, client_id: str) -> bool:
        """
        @contract Удаляет профиль вместе с историей версий, метаданными файлов и экспорт-ссылками.
        @pre client_id непустой.
        @post Строки client_profiles/profile_versions/profile_files/profile_exports удалены;
              False, если профиля не было.
        @param client_id Идентификатор профиля.
        @return bool
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT] удаление — это DELETE, а не «мягкая» пометка, по требованию владельца.
        """
        with self._lock:
            conn = self._require()
            cursor = conn.execute("DELETE FROM client_profiles WHERE client_id = ?", (client_id,))
            conn.execute("DELETE FROM profile_versions WHERE client_id = ?", (client_id,))
            conn.execute("DELETE FROM profile_files WHERE client_id = ?", (client_id,))
            conn.execute("DELETE FROM profile_exports WHERE client_id = ?", (client_id,))
            conn.commit()
        return cursor.rowcount > 0

    def purge_inactive_profile(self, client_id: str, before_iso: str) -> bool:
        """
        @contract Атомарно удаляет неактивный профиль и его дочерние строки (без дублей аудита).
        @pre client_id/before_iso непустые; before_iso — граница «сейчас минус TTL».
        @post DELETE ... WHERE client_id=? AND (inactive_until < ? OR (inactive_until IS NULL AND
              updated_at < ?)); True только у процесса, реально удалившего строку (rowcount == 1).
              Дочерние строки удаляются только победителем.
        @param client_id Идентификатор профиля.
        @param before_iso Граница неактивности.
        @return bool
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT: purge_once] при одновременной очистке двух процессов аудит
                profile_inactive/profile_purged пишет только победитель (нет дублей).
        """
        with self._lock:
            conn = self._require()
            cursor = conn.execute(
                "DELETE FROM client_profiles WHERE client_id = ? AND ("
                "  (inactive_until IS NOT NULL AND inactive_until < ?)"
                "  OR (inactive_until IS NULL AND updated_at < ?)"
                ")",
                (client_id, before_iso, before_iso),
            )
            if cursor.rowcount != 1:
                conn.commit()
                return False
            conn.execute("DELETE FROM profile_versions WHERE client_id = ?", (client_id,))
            conn.execute("DELETE FROM profile_files WHERE client_id = ?", (client_id,))
            conn.execute("DELETE FROM profile_exports WHERE client_id = ?", (client_id,))
            conn.commit()
        return True

    # --- одноразовые ссылки экспорта профиля (/e/{token}) ------------------
    def create_profile_export(
        self,
        *,
        token_hash: str,
        client_id: str,
        filename: str,
        payload_json: str,
        created_at: str,
        expires_at: str,
    ) -> None:
        """
        @contract Регистрирует одноразовую ссылку экспорта (в БД только sha256 токена).
        @pre token_hash/client_id/payload_json непустые; открытый токен сюда не передаётся.
        @post Строка profile_exports создана (used_at = NULL).
        @param token_hash sha256(token) hex.
        @param client_id Профиль-источник.
        @param filename Имя файла для Content-Disposition.
        @param payload_json Зашифрованный файл garant-profile/2 (JSON-строка).
        @param created_at Момент создания (ISO UTC).
        @param expires_at Момент истечения ссылки (ISO UTC).
        @return None
        @throws ValueError при пустом token_hash; sqlite3.Error при сбое записи.
        @belief [INVARIANT] открытый токен ссылки в БД не попадает — только его sha256.
        """
        if not token_hash:
            raise ValueError("token_hash must be non-empty")
        with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO profile_exports (token_hash, client_id, filename, payload_json,"
                " created_at, expires_at, used_at) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (token_hash, client_id[:200], filename[:120], payload_json, created_at, expires_at),
            )
            conn.commit()

    def claim_profile_export(self, token_hash: str, now_iso: str) -> dict[str, object] | None:
        """
        @contract Атомарный claim одноразовой ссылки экспорта (как claim_build).
        @pre token_hash непустой; now_iso — ISO UTC (тот же формат, что expires_at).
        @post UPDATE profile_exports SET used_at=? WHERE token_hash=? AND used_at IS NULL AND
              expires_at > ?; rowcount == 1 -> возвращается строка (победитель), иначе None.
        @param token_hash sha256(token) hex.
        @param now_iso Текущее время ISO UTC.
        @return dict[str, object] | None
        @throws ValueError при пустом token_hash; RepositoryBusy если БД занята после ретраев.
        @belief [INVARIANT: one_time_export] параллельные GET /e/{token}: 200 получает ровно один.
        """
        if not token_hash:
            raise ValueError("token_hash must be non-empty")
        sql = (
            "UPDATE profile_exports SET used_at = ?"
            " WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?"
        )
        last_error: sqlite3.OperationalError | None = None
        for attempt in range(_BUSY_RETRIES + 1):
            try:
                with self._lock:
                    conn = self._require()
                    cursor = conn.execute(sql, (now_iso, token_hash, now_iso))
                    conn.commit()
                    if cursor.rowcount != 1:
                        return None
                    row = conn.execute(
                        "SELECT * FROM profile_exports WHERE token_hash = ?", (token_hash,)
                    ).fetchone()
                    return dict(row) if row is not None else None
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc):
                    raise
                last_error = exc
                if attempt < _BUSY_RETRIES:
                    time.sleep(_BUSY_BACKOFF_S[min(attempt, len(_BUSY_BACKOFF_S) - 1)])
        _LOG.warning(block("db.repositories", "claim_profile_export", "BUSY", f"retries={_BUSY_RETRIES}"))
        raise RepositoryBusy("database is busy") from last_error

    def delete_profile_export(self, token_hash: str) -> bool:
        """@contract Удаляет строку одноразовой экспорт-ссылки (после выдачи/истечения)."""
        if not token_hash:
            return False
        with self._lock:
            conn = self._require()
            cursor = conn.execute("DELETE FROM profile_exports WHERE token_hash = ?", (token_hash,))
            conn.commit()
        return cursor.rowcount > 0

    def purge_expired_exports(self, now_iso: str) -> int:
        """
        @contract Удаляет истёкшие и использованные одноразовые экспорт-ссылки.
        @pre now_iso — текущее время ISO UTC.
        @post Строки profile_exports с expires_at <= now_iso или used_at IS NOT NULL удалены.
        @param now_iso Текущее время ISO UTC.
        @return int — сколько строк удалено.
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT: export_ttl_cleanup] после TTL в БД не остаётся ни ссылки, ни зашифрованного файла.
        """
        with self._lock:
            conn = self._require()
            cursor = conn.execute(
                "DELETE FROM profile_exports WHERE expires_at <= ? OR used_at IS NOT NULL", (now_iso,)
            )
            conn.commit()
        return int(cursor.rowcount or 0)

    def record_profile_file(self, file_id: str, client_id: str | None, sha256: str) -> None:
        """
        @contract Фиксирует метаданные выгруженного файла профиля (без содержимого и кода).
        @pre file_id/sha256 непустые.
        @post Строка profile_files создана/обновлена.
        @param file_id Идентификатор файла (случайный).
        @param client_id Профиль-источник или None.
        @param sha256 Чек-сумма файла.
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT] в БД нет ни содержимого файла, ни кода шифрования.
        """
        with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO profile_files (file_id, client_id, sha256, created_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(file_id) DO UPDATE SET sha256 = excluded.sha256",
                (file_id, client_id, sha256, _now()),
            )
            conn.commit()

    def inactive_profiles(self, before_iso: str) -> list[dict[str, object]]:
        """
        @contract Возвращает профили, у которых истёк TTL неактивности или он не выставлен.
        @pre before_iso — ISO-граница «сейчас минус TTL».
        @post Список словарей профилей (без расшифровки содержимого).
        @param before_iso Граница неактивности.
        @return list[dict[str, object]]
        @belief [INVARIANT] удаление происходит не молча: сначала аудит, потом DELETE.
        """
        with self._lock:
            rows = self._require().execute(
                "SELECT client_id, chat_ref FROM client_profiles"
                " WHERE (inactive_until IS NOT NULL AND inactive_until < ?)"
                "    OR (inactive_until IS NULL AND updated_at < ?)",
                (before_iso, before_iso),
            ).fetchall()
        return [dict(row) for row in rows]

    # --- аудит ------------------------------------------------------------
    def audit(self, event: str, subject: str = "", meta: Mapping[str, object] | None = None) -> None:
        """
        @contract Пишет факт в audit_log (без содержимого профиля и без ПДн).
        @pre event непустой.
        @post Строка аудита добавлена; meta_json ограничен по размеру.
        @param event Код события (profile_export/profile_import/profile_deleted/...).
        @param subject subject (обычно client_id).
        @param meta Технические метаданные (счётчики, флаги).
        @throws ValueError при пустом event; sqlite3.Error при сбое записи.
        @belief [INVARIANT] аудит не содержит кодов, ключей, ответов анкеты и открытых id.
        """
        if not event:
            raise ValueError("event must be non-empty")
        encoded = json.dumps(dict(meta or {}), ensure_ascii=False, sort_keys=True)[:2048]
        with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO audit_log (event, subject, created_at, meta_json) VALUES (?, ?, ?, ?)",
                (event, subject, _now(), encoded),
            )
            conn.commit()

    def audit_tail(self, limit: int = 20) -> list[dict[str, object]]:
        """
        @contract Возвращает последние записи аудита (для админки/тестов).
        @pre limit > 0.
        @post Список словарей {event, subject, created_at, meta_json} (новые первыми).
        @param limit Сколько записей вернуть.
        @return list[dict[str, object]]
        """
        with self._lock:
            rows = self._require().execute(
                "SELECT event, subject, created_at, meta_json FROM audit_log ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    # --- сборки документов (B6 docgen) ------------------------------------
    def create_build(
        self,
        *,
        token_hash: str,
        subject_kind: str,
        subject_id: str,
        archive: str,
        sha256: str,
        docs_count: int,
        size_bytes: int,
        created_at: str,
        expires_at: str,
        warnings_json: str = "[]",
    ) -> None:
        """
        @contract Регистрирует собранный комплект (ZIP лежит в builds_path, в БД — только sha256 токена).
        @pre token_hash непустой (sha256 одноразового токена); открытый токен сюда не передаётся.
        @post Строка builds создана; used_at = NULL.
        @param token_hash sha256 токена выдачи.
        @param subject_kind session | client.
        @param subject_id Идентификатор сессии/профиля.
        @param archive Имя файла для Content-Disposition.
        @param sha256 sha256 содержимого ZIP.
        @param docs_count Число документов в комплекте.
        @param size_bytes Размер ZIP в байтах.
        @param created_at Момент сборки (ISO UTC).
        @param expires_at Момент истечения ссылки (ISO UTC).
        @param warnings_json JSON-список кодов/причин пропущенных шаблонов.
        @return None
        @throws ValueError при пустом token_hash; sqlite3.Error при сбое записи.
        @belief [INVARIANT] открытый токен в БД не попадает никогда — только его sha256.
        """
        if not token_hash:
            raise ValueError("token_hash must be non-empty")
        with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO builds (token_hash, subject_kind, subject_id, archive, sha256, docs_count,"
                " size_bytes, created_at, expires_at, used_at, warnings_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (
                    token_hash,
                    subject_kind,
                    subject_id[:200],
                    archive[:120],
                    sha256,
                    int(docs_count),
                    int(size_bytes),
                    created_at,
                    expires_at,
                    warnings_json[:2048],
                ),
            )
            conn.commit()

    def get_build(self, token_hash: str) -> dict[str, object] | None:
        """
        @contract Находит сборку по sha256 токена.
        @pre token_hash непустой.
        @post Возвращает строку builds (dict) или None.
        @param token_hash sha256 токена выдачи.
        @return dict[str, object] | None
        @throws ValueError при пустом token_hash.
        """
        if not token_hash:
            raise ValueError("token_hash must be non-empty")
        with self._lock:
            row = self._require().execute(
                "SELECT * FROM builds WHERE token_hash = ?", (token_hash,)
            ).fetchone()
        return dict(row) if row is not None else None

    def mark_build_used(self, token_hash: str, used_at: str) -> None:
        """
        @contract Помечает одноразовую ссылку использованной (повторная выдача невозможна).
        @pre token_hash существует.
        @post used_at = переданное время; повторный вызов не меняет первую метку.
        @param token_hash sha256 токена выдачи.
        @param used_at Момент выдачи файла (ISO UTC).
        @return None
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT: one_time_link] после отметки download() обязан вернуть None.
        """
        with self._lock:
            conn = self._require()
            conn.execute(
                "UPDATE builds SET used_at = COALESCE(used_at, ?) WHERE token_hash = ?",
                (used_at, token_hash),
            )
            conn.commit()

    def claim_build(self, token_hash: str, now_iso: str) -> bool:
        """
        @contract Атомарно забирает одноразовую ссылку (claim) на выдачу ZIP.
        @pre token_hash непустой; now_iso — текущее время ISO UTC (тот же формат, что expires_at).
        @post Ровно один победитель: UPDATE ... WHERE token_hash=? AND used_at IS NULL AND expires_at > ?
              с rowcount == 1; параллельный/повторный/истёкший вызов получает False.
        @param token_hash sha256 токена выдачи.
        @param now_iso Текущее время ISO UTC.
        @return bool — True только у победителя.
        @throws ValueError при пустом token_hash; sqlite3.Error при сбое записи.
        @belief [INVARIANT: atomic_claim] гонка get_build -> is_file -> mark_build_used исключена:
                право на файл даёт только rowcount == 1 атомарного UPDATE.
        """
        if not token_hash:
            raise ValueError("token_hash must be non-empty")
        sql = (
            "UPDATE builds SET used_at = ?"
            " WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?"
        )
        last_error: sqlite3.OperationalError | None = None
        for attempt in range(_BUSY_RETRIES + 1):
            try:
                with self._lock:
                    conn = self._require()
                    cursor = conn.execute(sql, (now_iso, token_hash, now_iso))
                    conn.commit()
                    return cursor.rowcount == 1
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc):
                    raise
                last_error = exc
                if attempt < _BUSY_RETRIES:
                    time.sleep(_BUSY_BACKOFF_S[min(attempt, len(_BUSY_BACKOFF_S) - 1)])
        _LOG.warning(block("db.repositories", "claim_build", "BUSY", f"retries={_BUSY_RETRIES}"))
        raise RepositoryBusy("database is busy") from last_error

    def purge_expired_builds(self, now_iso: str) -> list[dict[str, object]]:
        """
        @contract Удаляет из БД истёкшие и использованные сборки и возвращает их для чистки файлов.
        @pre now_iso — текущее время ISO UTC.
        @post Строки с expires_at <= now_iso или used_at IS NOT NULL удалены.
        @param now_iso Текущее время ISO UTC.
        @return list[dict[str, object]] — удалённые строки (token_hash, archive) для удаления файлов.
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT: ttl_cleanup] после TTL в builds и builds_path не остаётся следов комплекта.
        """
        with self._lock:
            conn = self._require()
            rows = conn.execute(
                "SELECT * FROM builds WHERE expires_at <= ? OR used_at IS NOT NULL", (now_iso,)
            ).fetchall()
            deleted = [dict(row) for row in rows]
            if deleted:
                conn.execute(
                    "DELETE FROM builds WHERE expires_at <= ? OR used_at IS NOT NULL", (now_iso,)
                )
            conn.commit()
        return deleted
