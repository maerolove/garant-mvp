# MODULE: tests.test_b1_system
# PURPOSE: Проверка служебных эндпоинтов B1 (/healthz, /readyz) и регресса на UTF-8 BOM в `.env`.
# CONTRACT: готовность отражает живой БД и наличие токена MAX; токен никогда не возвращается в теле.
# DEPENDENCIES: pytest, tests.conftest.harness
# GRACE-MARKUP: v21.0
"""Пункт 1 обязательного набора: healthz 200 + схема, readyz 200 + max_token is True (BOM-регресс)."""

from __future__ import annotations

import logging

import pytest

from app import config as config_module


def test_healthz_schema(harness) -> None:
    """@contract GET /healthz -> 200 и ровно три поля схемы, без обращения к БД/сети."""
    with harness() as h:
        response = h.client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "service": "garant-mvp", "stage": "b1"}
        assert set(response.json()) == {"status", "service", "stage"}


def test_readyz_ok_with_live_db_and_token(harness) -> None:
    """
    @contract GET /readyz -> 200, db=ok, max_token is True.
    @belief [INVARIANT: bom_regression] MAX_BOT_TOKEN — первый ключ `.env`, сохранённого с BOM;
              без `utf-8-sig` ключ терялся и max_token становился False.
    """
    with harness() as h:
        response = h.client.get("/readyz")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ready"
        assert body["checks"]["db"] == "ok"
        assert body["checks"]["max_token"] is True
        assert body["checks"]["dry_run"] is True
        assert body["checks"]["tls_insecure"] is False
        assert body["checks"]["scenario"] == "consent_v2"
        # Значение токена не раскрывается ни в одном поле ответа.
        assert h.settings.max_bot_token
        assert h.settings.max_bot_token not in response.text


def test_readyz_reports_token_absent_when_env_empty(harness) -> None:
    """@contract Пустой MAX_BOT_TOKEN в окружении перекрывает `.env` -> max_token False."""
    with harness(token_present=False) as h:
        body = h.client.get("/readyz").json()
        assert body["checks"]["max_token"] is False


def test_readyz_503_when_db_unavailable(harness, monkeypatch) -> None:
    """@contract При недоступной БД /readyz отвечает 503 status=degraded, а не 5xx-падением."""
    with harness() as h:
        monkeypatch.setattr(h.app.state.repo, "ping", lambda: False)
        response = h.client.get("/readyz")
        assert response.status_code == 503
        assert response.json()["status"] == "degraded"
        assert response.json()["checks"]["db"] == "fail"


def test_env_reader_strips_bom(tmp_path, monkeypatch) -> None:
    """
    @contract `_read_env_file` возвращает первый ключ файла, записанного в UTF-8 с BOM.
    @post get_settings() отдаёт token_present=True для файла с BOM.
    """
    env_file = tmp_path / ".env"
    env_file.write_bytes("MAX_BOT_TOKEN=tok-from-bom\nMAX_API_BASE=https://max.invalid\n".encode("utf-8-sig"))
    monkeypatch.setattr(config_module, "ENV_FILE", env_file)
    monkeypatch.delenv("MAX_BOT_TOKEN", raising=False)
    monkeypatch.delenv("MAX_API_BASE", raising=False)
    config_module.get_settings.cache_clear()
    try:
        settings = config_module.get_settings()
        assert settings.max_bot_token == "tok-from-bom"
        assert settings.token_present is True
    finally:
        config_module.get_settings.cache_clear()


def test_naive_utf8_read_loses_first_key(tmp_path) -> None:
    """
    @contract Документирует природу регресса: чтение без `utf-8-sig` оставляет BOM в первом ключе.
    @belief [INVARIANT] именно это ломало MAX_BOT_TOKEN и `readyz.max_token`.
    """
    env_file = tmp_path / ".env"
    env_file.write_bytes(b"\xef\xbb\xbfMAX_BOT_TOKEN=tok\n")
    parsed: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        parsed[key.strip().lower()] = value.strip()
    assert "max_bot_token" not in parsed
    assert "\ufeffmax_bot_token" in parsed


def test_env_reader_keeps_hash_characters_in_value(tmp_path, monkeypatch) -> None:
    """@contract Значение с символом '#' не обрезается (важно для токенов и соли)."""
    env_file = tmp_path / ".env"
    env_file.write_text("MAX_BOT_TOKEN=abc#def\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "ENV_FILE", env_file)
    monkeypatch.delenv("MAX_BOT_TOKEN", raising=False)
    config_module.get_settings.cache_clear()
    try:
        assert config_module.get_settings().max_bot_token == "abc#def"
    finally:
        config_module.get_settings.cache_clear()


def test_missing_env_file_gives_empty_token(tmp_path, monkeypatch) -> None:
    """@contract Отсутствующий `.env` не роняет приложение: token_present=False, дефолты валидны."""
    monkeypatch.setattr(config_module, "ENV_FILE", tmp_path / "absent.env")
    monkeypatch.delenv("MAX_BOT_TOKEN", raising=False)
    config_module.get_settings.cache_clear()
    try:
        settings = config_module.get_settings()
        assert settings.token_present is False
        assert settings.db_path.is_absolute()
    finally:
        config_module.get_settings.cache_clear()


# --- prod-гейт на ключ псевдонимизации (регресс D2) ---------------------------
def test_prod_with_empty_hash_salt_raises_runtime_error() -> None:
    """
    @contract APP_ENV=prod + пустой HASH_SALT -> RuntimeError на создании настроек.
    @belief [INVARIANT: prod_salt] прод не может стартовать без ключа HMAC (иначе chat_id обратим).
    @post Текст ошибки объясняет причину и не содержит значений секретов/токена.
    """
    with pytest.raises(RuntimeError) as captured:
        config_module.Settings(app_env="prod", hash_salt="", max_bot_token="SECRET-TOKEN-VALUE")

    message = str(captured.value)
    assert "HASH_SALT" in message
    assert "prod" in message.lower()
    assert "SECRET-TOKEN-VALUE" not in message
    assert "token" not in message.lower(), "сообщение не должно подсказывать ключи окружения"


@pytest.mark.parametrize("env_name", ["prod", "PROD", "production", " Production "])
def test_prod_env_name_variants_block_empty_salt(env_name: str) -> None:
    """@contract Варианты написания prod одинаково требуют HASH_SALT."""
    with pytest.raises(RuntimeError):
        config_module.Settings(app_env=env_name, hash_salt="")


def test_dev_with_empty_salt_uses_process_key() -> None:
    """@contract В dev пустая соль допустима: hash_key непустой (ключ процесса), hash_salt остаётся ''."""
    settings = config_module.Settings(app_env="dev", hash_salt="", max_bot_token="TOK")
    assert settings.hash_salt == ""
    assert settings.hash_key
    assert settings.hash_key == settings.hash_key, "ключ процесса стабилен внутри процесса"


def test_prod_with_salt_starts_and_value_is_not_logged() -> None:
    """@contract В prod с заданной солью настройки собираются; значение соли не появляется в логах."""
    salt = "PROD-SALT-VALUE-0123456789abcdef0123456789abcdef"
    records: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:  # noqa: D102 — тестовый сборщик
            records.append(record.getMessage())

    handler = _Collect()
    root = logging.getLogger()
    root.addHandler(handler)
    previous_level = root.level
    root.setLevel(logging.DEBUG)
    try:
        settings = config_module.Settings(app_env="prod", hash_salt=salt, max_bot_token="TOKEN-X")
        assert settings.hash_key == salt
        _ = settings.hash_key  # повторное чтение не должно логировать значение
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)

    assert salt not in "\n".join(records)
    assert "TOKEN-X" not in "\n".join(records)


def test_prod_salt_gate_does_not_validate_strength() -> None:
    """
    @contract ТЕКУЩЕЕ поведение: prod-гейт проверяет только непустоту, но не длину/энтропию соли.
    @belief [GAP] HASH_SALT=1 проходит гейт, хотя перебор тривиален; рекомендация в B3 —
           минимальная длина (>=32) и отказ старта на короткой соли.
    """
    settings = config_module.Settings(app_env="prod", hash_salt="1", max_bot_token="x")
    assert settings.hash_key == "1"


def test_app_startup_fails_in_prod_without_salt(monkeypatch, tmp_path) -> None:
    """
    @contract Прод-процесс не поднимается без HASH_SALT: падение происходит на старте lifespan,
              а не при первом сообщении пользователя.
    """
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("HASH_SALT", "")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "var" / "prod_guard.db"))
    config_module.get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError) as captured:
            with TestClient(create_app()):
                pass  # сюда управление попасть не должно
        assert "HASH_SALT" in str(captured.value)
    finally:
        config_module.get_settings.cache_clear()


def test_ca_bundle_missing_file_is_not_validated(tmp_path) -> None:
    """
    @contract ТЕКУЩЕЕ поведение: путь MAX_CA_BUNDLE принимается без проверки существования файла.
    @belief [GAP] после `Copy-Item .env.example .env` в конфиг попадает
           `certs/russian_trusted_bundle.pem`, которого в репозитории нет; ошибка всплывёт только
           на первом исходящем запросе (и вебхук ответит 200). В B3 нужен fail-fast на старте.
    """
    missing = tmp_path / "russian_trusted_bundle.pem"
    settings = config_module.Settings(max_ca_bundle=str(missing))
    assert settings.ca_bundle_path == missing
    assert not settings.ca_bundle_path.exists()
