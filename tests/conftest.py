# MODULE: tests.conftest
# PURPOSE: Фикстуры этапа B1: изолированный экземпляр приложения на tmp_path,
#          счётчики БД/отправок, перехват логов, построитель апдейтов MAX.
# CONTRACT: fixture `harness` -> фабрика контекст-менеджеров; fixture `mk_update` -> dict апдейта.
#           Никаких сетевых вызовов: отправка идёт в dry-run либо через MockTransport.
# DEPENDENCIES: fastapi.testclient, app.main.create_app, app.config.get_settings
# GRACE-MARKUP: v21.0
"""Общие фикстуры тестов B1. Реальные `var/garant_mvp.db` и живой `.env` не изменяются."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.channels.max_client import MaxClient
from app.config import get_settings
from app.main import create_app

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TABLE_NAMES = ("sessions", "events", "consents")
ALL_TABLES = ("sessions", "events", "consents", "inn_cache", "org_profiles")


class _CollectHandler(logging.Handler):
    """@contract Собирает отформатированные записи логгеров `garant.*` в список строк."""

    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102 — тривиальная реализация
        try:
            self.lines.append(f"{record.levelname} {record.name} {record.getMessage()}")
        except Exception:  # noqa: BLE001 — тестовый сборщик не должен падать
            self.lines.append("<unformattable>")


@dataclass
class Harness:
    """
    @class Harness
    @contract Снимок поднятого приложения: HTTP-клиент, пути БД, логи, записанные отправки.
    @dependencies TestClient, sqlite3
    @grace-markup v21.0
    """

    client: TestClient
    app: Any
    db_path: Path
    logs: list[str] = field(default_factory=list)
    sends: list[dict[str, Any]] = field(default_factory=list)

    @property
    def settings(self) -> Any:
        """@contract Актуальные настройки процесса, с которыми поднят lifespan."""
        return self.app.state.settings

    @property
    def log_text(self) -> str:
        """@contract Все перехваченные строки логов одной строкой (для regex-сканов)."""
        return "\n".join(self.logs)

    def counts(self) -> dict[str, int]:
        """@contract Число строк в sessions/events/consents (чтение отдельным соединением)."""
        conn = sqlite3.connect(str(self.db_path))
        try:
            return {name: int(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]) for name in TABLE_NAMES}
        finally:
            conn.close()

    def counts_all(self) -> dict[str, int]:
        """
        @contract Число строк во всех таблицах B3 (включая inn_cache/org_profiles).
        @post Не влияет на `counts()` — тот остаётся совместимым с проверками B1.
        """
        conn = sqlite3.connect(str(self.db_path))
        try:
            return {name: int(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]) for name in ALL_TABLES}
        finally:
            conn.close()

    def set_enrich_client(self, client: Any) -> None:
        """
        @contract Подменяет HTTP-клиент api-fns у живого EnrichService (сеть не используется).
        @pre Приложение поднято (lifespan создал app.state.enricher).
        @post Движок диалога продолжает использовать тот же EnrichService с новым клиентом.
        """
        self.app.state.enricher._client = client

    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        """@contract Произвольный SELECT по тестовой БД."""
        conn = sqlite3.connect(str(self.db_path))
        try:
            return [tuple(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        """@contract Прямая запись в тестовую БД (подготовка состояния, которого B1 не создаёт)."""
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def db_files(self) -> list[Path]:
        """@contract Файлы SQLite (db, -wal, -shm), которые существуют на момент вызова."""
        return [p for p in (self.db_path, Path(f"{self.db_path}-wal"), Path(f"{self.db_path}-shm")) if p.exists()]


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    """
    @contract Фабрика изолированных приложений: каждый вызов — своя БД в tmp_path и свои счётчики.
    @pre pytest временный каталог доступен на запись.
    @post Переменные окружения и кэш настроек восстановлены после выхода из контекста.
    @return Callable[..., ContextManager[Harness]]
    @belief [INVARIANT] живая БД `var/garant_mvp.db` не затрагивается: DB_PATH всегда в tmp_path.
    """

    @contextmanager
    def make(
        *,
        secret: str = "",
        dry_run: str = "1",
        budget: str = "2.5",
        token_present: bool = True,
        log_level: str = "DEBUG",
        salt: str = "b1-test-salt",
        env: dict[str, str] | None = None,
        bot_token: str | None = None,
    ) -> Iterator[Harness]:
        db_path = tmp_path / "var" / "garant_mvp.db"
        monkeypatch.setenv("DB_PATH", str(db_path))
        monkeypatch.setenv("MAX_DRY_RUN", dry_run)
        monkeypatch.setenv("MAX_WEBHOOK_SECRET", secret)
        monkeypatch.setenv("WEBHOOK_BUDGET_S", budget)
        monkeypatch.setenv("HASH_SALT", salt)
        monkeypatch.setenv("LOG_LEVEL", log_level)
        monkeypatch.setenv("MAX_TLS_INSECURE", "0")
        monkeypatch.setenv("MAX_RETRIES", "3")
        # api-fns по умолчанию выключен: без ключа шаг ИНН деградирует в ручной ввод (нет сети).
        monkeypatch.setenv("API_FNS_KEY", "")
        monkeypatch.setenv("APP_ENV", "dev")
        # Значения из операторского `.env` не должны влиять на тесты: фиксируем дефолты явно.
        monkeypatch.setenv("WORKER_COUNT", "2")
        monkeypatch.setenv("PUBLIC_BASE_URL", "https://mvp.garant-plus.pro")
        monkeypatch.setenv("PROFILE_MASTER_KEY", "")
        # B9: авторизация API и фоновая уборка — тоже детерминированно (dev, без фонового purge).
        monkeypatch.setenv("API_TOKEN", "")
        monkeypatch.setenv("PURGE_INTERVAL_S", "0")
        monkeypatch.setenv("SVG_LLM_ENABLED", "0")
        monkeypatch.setenv("OPENROUTER_API_KEY", "")
        # C4: включаемые модули, заявки менеджеру и контент карты — детерминированно (без операторских ENV).
        monkeypatch.setenv("GARANT_MODULES", "")
        monkeypatch.setenv("LEADS_CHANNEL", "")
        monkeypatch.setenv("LEADS_CHAT_ID", "")
        monkeypatch.setenv("MAP_CONTENT_PATH", str(PROJECT_ROOT / "app" / "content" / "map_2027.json"))
        for key, value in (env or {}).items():
            monkeypatch.setenv(key, value)
        if token_present:
            # Токен берётся из реального .env (регресс на UTF-8 BOM) — значение в тестах не печатается.
            monkeypatch.delenv("MAX_BOT_TOKEN", raising=False)
        else:
            monkeypatch.setenv("MAX_BOT_TOKEN", "")
        if bot_token is not None:
            monkeypatch.setenv("MAX_BOT_TOKEN", bot_token)
        get_settings.cache_clear()

        sends: list[dict[str, Any]] = []
        original_send = MaxClient.send_message

        async def spy_send(self: MaxClient, chat_id: Any, text: str, **kwargs: Any) -> Any:
            sends.append({"chat_id": chat_id, "text": text, "dry_run": bool(self._settings.max_dry_run)})
            return await original_send(self, chat_id, text, **kwargs)

        # Патчим класс, а не экземпляр: счётчик ловит и подменённый (fake) клиент.
        monkeypatch.setattr(MaxClient, "send_message", spy_send)

        app = create_app()
        handler = _CollectHandler()
        garant_logger = logging.getLogger("garant")
        garant_logger.addHandler(handler)
        previous_level = garant_logger.level
        garant_logger.setLevel(logging.DEBUG)
        try:
            with TestClient(app) as client:
                yield Harness(client=client, app=app, db_path=db_path, logs=handler.lines, sends=sends)
        finally:
            garant_logger.removeHandler(handler)
            garant_logger.setLevel(previous_level)
            get_settings.cache_clear()

    return make


@pytest.fixture
def repo_path(tmp_path: Path) -> Path:
    """@contract Путь временной БД для unit-тестов обогащения (живой `var/` не затрагивается)."""
    return tmp_path / "unit.db"


@pytest.fixture
def repo(repo_path: Path):
    """
    @contract Изолированный Repository на временной БД (для unit-тестов обогащения).
    @pre schema.sql проекта существует.
    @post После теста соединение закрыто; живая `var/garant_mvp.db` не затрагивается.
    """
    from app.config import SCHEMA_FILE
    from app.db.repositories import Repository

    repository = Repository(repo_path, SCHEMA_FILE)
    repository.connect()
    try:
        yield repository
    finally:
        repository.close()


@pytest.fixture
def mk_update() -> Callable[..., dict[str, Any]]:
    """
    @contract Строит апдейт MAX формата v2 (`message_created`).
    @pre chat_id/mid заданы вызывающим; text допускает пустую строку.
    @post Возвращает новый dict, пригодный для POST /webhook/max.
    @return Callable[..., dict[str, Any]]
    @belief [PRECONDITION] шифрование/подпись вебхука MAX не используется (секрет — сегмент пути).
    """

    def build(
        chat_id: int | str,
        text: str = "/start",
        *,
        mid: str | None = None,
        user_id: int | str | None = None,
        update_type: str = "message_created",
        with_body: bool = True,
        recipient: bool = True,
        sender: bool = True,
    ) -> dict[str, Any]:
        message: dict[str, Any] = {}
        if sender:
            message["sender"] = {"user_id": user_id if user_id is not None else chat_id}
        if recipient:
            message["recipient"] = {"chat_id": chat_id}
        if with_body:
            body: dict[str, Any] = {}
            if mid is not None:
                body["mid"] = mid
            body["text"] = text
            message["body"] = body
        return {"update_type": update_type, "message": message}

    return build


class Wizard:
    """
    @class Wizard
    @contract Помощник прохождения диалога B4 через вебхук: шаги с авто-уникальными mid.
    @dependencies mk_update
    @grace-markup v21.0
    """

    def __init__(self, mk_update: Callable[..., dict[str, Any]]) -> None:
        self._mk = mk_update
        self._seq = 0

    def mid(self, tag: str = "wz") -> str:
        """@contract Новый уникальный mid (дедупликация не мешает серии сообщений)."""
        self._seq += 1
        return f"{tag}-{self._seq}"

    def send(self, h: Harness, chat_id: int, text: str, *, tag: str = "wz"):
        """@contract Отправляет текст в чат и возвращает ответ вебхука (JSON-ответ проверяется тестом)."""
        response = h.client.post("/webhook/max", json=self._mk(chat_id, text, mid=self.mid(tag)))
        assert response.status_code == 200, response.text
        return response

    def enter_questions(self, h: Harness, chat_id: int, org: str = "ООО Ромашка") -> None:
        """
        @contract Доводит сессию до первого вопроса анкеты.
        @pre Приложение поднято; api-fns выключен (ручное название — без сети).
        @post state == 'questions'.
        """
        assert self.send(h, chat_id, "/start").json()["state"] == "consent"
        assert self.send(h, chat_id, "принимаю").json()["state"] == "inn"
        assert self.send(h, chat_id, org).json()["state"] == "inn"
        assert self.send(h, chat_id, "верно").json()["state"] == "questions"


@pytest.fixture
def wizard(mk_update) -> Wizard:
    """@contract Экземпляр помощника прохождения анкеты (счётчик mid — на тест)."""
    return Wizard(mk_update)
