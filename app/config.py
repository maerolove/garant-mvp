# MODULE: config
# PURPOSE: Единственная точка чтения настроек сервиса garant-mvp из ENV/.env (секреты не в коде).
# CONTRACT: get_settings() возвращает неизменяемый Settings; секреты (MAX_BOT_TOKEN, ARENA_API_KEY)
#           в логи не попадают — наружу отдаётся только флаг «токен задан» (Settings.token_present).
# DEPENDENCIES: pydantic-settings, pathlib
# GRACE-MARKUP: v21.0
"""Настройки приложения. Читаются из ENV и корневого `.env` проекта (не коммитится)."""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Final

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.hashing import process_key

_CONFIG_LOG = logging.getLogger("garant.config")

# Корень проекта: <root>/app/config.py -> <root>
PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
ENV_FILE: Final[Path] = PROJECT_ROOT / ".env"
SCENARIO_FILE: Final[Path] = PROJECT_ROOT / "app" / "scenarios" / "152_ord.json"
SCHEMA_FILE: Final[Path] = PROJECT_ROOT / "app" / "db" / "schema.sql"
# Дефолтный PUBLIC_BASE_URL указывает на чужой сервер (81.177.135.38) — в prod запрещён (ensure_prod_ready).
DEFAULT_PUBLIC_BASE_URL: Final[str] = "https://mvp.garant-plus.pro"


class Settings(BaseSettings):
    """
    @class Settings
    @contract Неизменяемый снимок конфигурации: значения берутся из ENV, затем из `.env`,
              затем из дефолтов. Секретов в дефолтах нет — токен по умолчанию пустой.
    @dependencies pydantic-settings 2.x, файл `.env` в корне проекта
    @grace-markup v21.0
    """

    model_config = SettingsConfigDict(
        extra="ignore",
        case_sensitive=False,
        # .env читается вручную (_read_env_file): python-dotenv не снимает UTF-8 BOM,
        # из-за чего первый ключ файла (MAX_BOT_TOKEN) молча терялся.
    )

    # --- сервис ---
    app_env: str = "dev"
    log_level: str = "INFO"
    # Bearer-токен для /profile/* и /documents/* (кроме одноразовой /d/{token}).
    # Пусто -> в dev эндпоинты открыты (WARNING в лог); в prod обязателен (>=16 символов).
    api_token: str = ""

    # --- MAX Bot API v2 ---
    max_bot_token: str = ""
    max_api_base: str = "https://platform-api2.max.ru"
    # путь к PEM-бандлу доверенных CA (Минцифры: Russian Trusted Root + Sub CA).
    # Пусто -> системный truststore. Относительный путь трактуется от корня проекта.
    max_ca_bundle: str = ""
    max_tls_insecure: bool = False  # АВАРИЙНЫЙ dev-флаг: только если бандла CA нет под рукой
    max_dry_run: bool = False  # 1 -> отправка только в лог, без сети
    max_timeout_s: float = 5.0
    max_retries: int = 3  # число ПОВТОРОВ (всего попыток = max_retries + 1)
    max_webhook_secret: str = ""  # если задан — путь /webhook/max/{secret}

    # --- хранилище/сценарий ---
    db_path: Path = PROJECT_ROOT / "var" / "garant_mvp.db"
    scenario_path: Path = SCENARIO_FILE
    schema_path: Path = SCHEMA_FILE
    # HASH_SALT: ключ HMAC для псевдонимизации chat_id/user_id.
    # В проде ОБЯЗАТЕЛЕН (иначе падение на старте); в dev при пустом значении берётся ключ процесса.
    hash_salt: str = ""
    webhook_budget_s: float = 2.5  # бюджет обработки внутри webhook (ACK <= 3 с)
    worker_count: int = 2  # число воркеров очереди апдейтов (1–2)

    # --- обогащение по ИНН (api-fns.ru) ---
    api_fns_key: str = ""  # секрет: только из .env/ENV, в логи и ответы не попадает
    api_fns_base: str = "https://api-fns.ru/api/egr"
    enrich_timeout_s: float = 8.0
    enrich_retries: int = 2  # число ПОВТОРОВ (всего попыток = enrich_retries + 1)
    enrich_breaker_failures: int = 3  # после стольких сбоев подряд breaker открывается
    enrich_breaker_cooldown_s: float = 300.0  # 5 минут не дёргаем api-fns
    inn_cache_ttl_days: int = 30

    # --- профиль клиента (B5) ---
    profile_master_key: str = ""  # AES-256-GCM ключ at-rest; в prod обязателен
    profile_inactive_ttl_days: int = 365
    export_ttl_s: int = 900  # TTL одноразовой ссылки экспорта профиля /e/{token} и кэша /profile/{id}/export
    profile_import_attempts: int = 3
    profile_import_ttl_s: int = 300
    profile_max_file_bytes: int = 65536
    templates_version: int = 1
    # Дефолт оставлен для dev/тестов; в prod ensure_prod_ready запрещает дефолтный URL (см. DEFAULT_PUBLIC_BASE_URL).
    public_base_url: str = DEFAULT_PUBLIC_BASE_URL  # ссылки в чате (экспорт профиля)

    # --- сборка документов (B6 docgen) ---
    templates_dir: Path = PROJECT_ROOT / "templates_clean"  # только очищенные шаблоны
    templates_registry: Path = PROJECT_ROOT / "templates_clean" / "REGISTRY.yaml"
    docset_map_path: Path = PROJECT_ROOT / "app" / "scenarios" / "docset_map.json"
    tariffs_path: Path = PROJECT_ROOT / "legal" / "tariffs.yaml"  # единственный источник цен
    legal_dir: Path = PROJECT_ROOT / "legal"  # consent_v2.md, privacy_policy.md, notice.md (сервисные юртексты)
    # --- включаемые модули и заявки менеджеру (C4: карта требований) ---
    # CSV: пусто -> все включены; all / none / "all,-docs" / "+manager" (см. app/core/modules.py).
    garant_modules: str = ""
    leads_channel: str = ""  # max | tg | "" (не отправлять, отдавать фолбэк на ботов)
    leads_chat_id: str = ""  # chat_id получателя заявок для выбранного канала
    map_content_path: Path = Path(__file__).resolve().parent / "content" / "map_2027.json"
    # Каталог сборок (tmpfs). Пусто -> <каталог БД>/builds (тесты изолируются вместе с DB_PATH).
    builds_dir: Path | None = None
    build_ttl_s: int = 900  # TTL ссылки на ZIP: 15 минут

    # --- SVG-схема инфраструктуры (B7) ---
    svg_llm_enabled: bool = False  # опциональный LLM-улучшайзер компоновки (по умолчанию выключен)
    openrouter_api_key: str = ""  # секрет: только ENV/.env, в логи не попадает
    svg_llm_model: str = ""  # бесплатная модель OpenRouter (например, из free-каталога)
    svg_llm_base_url: str = "https://openrouter.ai/api/v1/chat/completions"
    svg_llm_timeout_s: float = 15.0
    svg_llm_retries: int = 1  # число ПОВТОРОВ (всего попыток = retries + 1)

    # --- ИИ-помощник (UI, B9): OpenRouter, отдельно от SVG_LLM_* ---
    openrouter_model: str = "nvidia/nemotron-3.5-lightning:free"
    openrouter_base_url: str = "https://openrouter.ai/api/v1/chat/completions"
    ai_daily_limit: int = 20  # лимит запросов к LLM на чат в сутки (счётчик в памяти)
    ai_timeout_s: float = 15.0
    ai_retries: int = 1

    # --- Telegram-канал (long polling, без webhook) ---
    telegram_bot_token: str = ""  # секрет: только из ENV/.env, в логи не попадает
    tg_api_base: str = "https://api.telegram.org"
    tg_poll_timeout_s: int = 25
    tg_http_timeout_s: float = 35.0

    # --- режим запуска каналов (run_bots) ---
    run_tg: bool = True
    run_max: bool = True
    max_poll_timeout_s: int = 25
    # Периодическая фоновая очистка (builds TTL 15 мин + inactive profiles): интервал в секундах; 0 = выкл.
    purge_interval_s: int = 60

    @model_validator(mode="after")
    def _guard_hash_salt(self) -> "Settings":
        """
        @contract Проверяет обязательность HASH_SALT в зависимости от окружения.
        @pre Настройки собраны из ENV/.env.
        @post В dev/local с пустой солью пишется WARNING (ключ процесса сгенерируется лениво).
        @return self
        @throws RuntimeError если APP_ENV=prod и HASH_SALT пуст.
        @belief [INVARIANT: prod_salt] прод-процесс не может стартовать без ключа псевдонимизации.
        """
        self.hash_salt = self.hash_salt.strip()
        if self.hash_salt:
            return self
        if self.app_env.strip().lower() in {"prod", "production"}:
            raise RuntimeError(
                "HASH_SALT is required when APP_ENV=prod: без ключа HMAC хеши chat_id "
                "восстанавливаются перебором. Задайте HASH_SALT в .env (>=32 случайных символов)."
            )
        _CONFIG_LOG.warning(
            "HASH_SALT is empty: for dev a random process key is used, "
            "hashes are unstable between restarts (APP_ENV=%s)",
            self.app_env,
        )
        return self

    @property
    def hash_key(self) -> str:
        """
        @contract Действующий ключ HMAC для псевдонимизации внешних идентификаторов.
        @pre HASH_SALT проверен валидатором (в prod — непустой).
        @post Возвращает HASH_SALT либо ключ процесса (dev); значение не логируется.
        @return Непустая строка-ключ.
        @belief [INVARIANT] сервисный код хеширует только этим ключом, не пустой строкой.
        """
        return self.hash_salt or process_key()

    @field_validator(
        "db_path",
        "scenario_path",
        "schema_path",
        "templates_dir",
        "templates_registry",
        "docset_map_path",
        "tariffs_path",
        "legal_dir",
        "builds_dir",
        "map_content_path",
        mode="after",
    )
    @classmethod
    def _resolve_relative(cls, value: Path | None) -> Path | None:
        """Относительные пути в ENV трактуются от корня проекта, а не от cwd."""
        if value is None:
            return None
        return value if value.is_absolute() else (PROJECT_ROOT / value)

    @property
    def builds_path(self) -> Path:
        """
        @contract Каталог временных сборок ZIP (TTL-хранилище).
        @pre BUILD_DIR может быть не задан.
        @post Явный BUILDS_DIR приоритетен; иначе каталог builds рядом с файлом БД
              (так тесты с DB_PATH в tmp_path не трогают живой var/builds).
        @return Path
        @belief [INVARIANT: tmp_isolation] без явного BUILDS_DIR живые сборки не смешиваются с тестовыми.
        """
        if self.builds_dir is not None:
            return self.builds_dir
        return self.db_path.parent / "builds"

    @property
    def api_base(self) -> str:
        """Базовый URL API без завершающего слэша."""
        return self.max_api_base.rstrip("/")

    @property
    def ca_bundle_path(self) -> Path | None:
        """
        @contract Путь к PEM-бандлу доверенных CA или None (значит системный truststore).
        @pre MAX_CA_BUNDLE может быть пустым, абсолютным или относительным.
        @post Относительный путь разрешается от корня проекта, а не от cwd
              (сервис запускается из systemd с произвольным WorkingDirectory).
        @return Path | None
        @belief [INVARIANT: ca_bundle_wins] если путь задан, он приоритетнее MAX_TLS_INSECURE.
        """
        raw = self.max_ca_bundle.strip()
        if not raw:
            return None
        path = Path(raw).expanduser()
        return path if path.is_absolute() else (PROJECT_ROOT / path)

    @property
    def token_present(self) -> bool:
        """True, если токен задан. Само значение наружу не отдаётся."""
        return bool(self.max_bot_token.strip())

    @property
    def api_auth_enabled(self) -> bool:
        """@contract True, если API_TOKEN задан (тогда /profile/* и /documents/* требуют Bearer)."""
        return bool(self.api_token.strip())

    @property
    def api_fns_enabled(self) -> bool:
        """@contract True, если ключ api-fns задан (иначе шаг ИНН деградирует в ручной ввод)."""
        return bool(self.api_fns_key.strip())

    @property
    def is_prod(self) -> bool:
        """@contract True для APP_ENV=prod/production (без учёта регистра и пробелов)."""
        return self.app_env.strip().lower() in {"prod", "production"}


def ensure_prod_ready(settings: Settings) -> None:
    """
    @contract Прод-гейт обязательных настроек, проверяемый на старте процесса (lifespan).
    @pre Settings уже собраны (пустой HASH_SALT в prod падает раньше — в валидаторе).
    @post В prod при любом нарушении поднимается RuntimeError; в dev/local — только WARNING.
    @param settings Действующие настройки.
    @return None
    @throws RuntimeError если APP_ENV=prod и хотя бы одно требование не выполнено.
    @belief [INVARIANT: prod_gate] прод не стартует с пустым секретом вебхука,
            коротким ключом HMAC, отсутствующим CA-бандлом или выключенной проверкой TLS.
    @belief [AUDIT] сообщения содержат имена переменных, но не их значения.
    """
    problems: list[str] = []
    if len(settings.hash_salt.strip()) < 32:
        problems.append("HASH_SALT: нужен ключ не короче 32 символов")
    if not settings.max_webhook_secret.strip():
        problems.append("MAX_WEBHOOK_SECRET: пустой секрет вебхука (fail-closed в prod)")
    if settings.max_tls_insecure:
        problems.append("MAX_TLS_INSECURE=1 запрещён в prod (используйте MAX_CA_BUNDLE)")
    bundle = settings.ca_bundle_path
    if bundle is None:
        problems.append("MAX_CA_BUNDLE: не задан PEM-бандл доверенных CA")
    elif not bundle.exists():
        problems.append(f"MAX_CA_BUNDLE: файл не найден ({bundle.name})")
    if not settings.token_present:
        problems.append("MAX_BOT_TOKEN: не задан")
    if len(settings.profile_master_key.strip()) < 32:
        problems.append("PROFILE_MASTER_KEY: нужен ключ не короче 32 символов (шифрование профиля at-rest)")
    if len(settings.api_token.strip()) < 16:
        problems.append("API_TOKEN: нужен Bearer-токен не короче 16 символов (авторизация /profile/* и /documents/*)")
    public_url = settings.public_base_url.strip().rstrip("/")
    if not public_url or public_url == DEFAULT_PUBLIC_BASE_URL:
        problems.append(
            "PUBLIC_BASE_URL: в prod нужен явный URL (https://ваш-домен или http://127.0.0.1:<порт>), "
            "дефолтный https://mvp.garant-plus.pro указывает на чужой сервер"
        )
    elif not (public_url.startswith("https://") or public_url.startswith("http://127.0.0.1")):
        problems.append("PUBLIC_BASE_URL: допустим только https://... или http://127.0.0.1:<порт>")
    # Прод-специфичные запреты (в dev MAX_DRY_RUN=1 — штатный режим, не шумим WARNING-ом):
    # боты не должны молча работать в dry-run; включённый канал обязан иметь токен.
    if settings.is_prod:
        if settings.max_dry_run:
            problems.append("MAX_DRY_RUN=1 запрещён в prod (сообщения клиентам не отправляются, только лог)")
        if settings.run_tg and not settings.telegram_bot_token.strip():
            problems.append("TELEGRAM_BOT_TOKEN: не задан, хотя RUN_TG!=0 (канал Telegram включён по умолчанию)")
    if not problems:
        return
    if settings.is_prod:
        raise RuntimeError("prod config invalid: " + "; ".join(problems))
    for problem in problems:
        _CONFIG_LOG.warning("prod-gate (dev, не блокирует): %s", problem)


def _read_env_file(path: Path) -> dict[str, str]:
    """
    @contract Разбирает простой `.env` (KEY=VALUE) в словарь, снимая UTF-8 BOM.
    @pre Файл может отсутствовать (тогда {}); строки-комментарии начинаются с '#'.
    @post Ключи и значения без обрамляющих кавычек и пробелов; inline-комментарии не поддерживаются
          (значение берётся до конца строки — это важно для токенов с символами '#').
    @param path Путь к файлу `.env`.
    @return dict[str, str] c ключами в нижнем регистре.
    @throws OSError если файл существует, но недоступен для чтения.
    @belief [INVARIANT] BOM в начале файла не ломает первый ключ (реальный .env сохранён с BOM).
    """
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    # utf-8-sig снимает BOM, если он есть.
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        cleaned = value.strip().strip("'").strip('"')
        values[key.strip().lower()] = cleaned
    return values


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """
    @contract Возвращает кэшированный экземпляр Settings (один на процесс).
    @pre Вызывается после загрузки `.env` (файл создаётся вручную, в git не входит).
    @post Приоритет источников: переменные окружения процесса > файл `.env` > дефолты класса.
          Повторный вызов возвращает тот же объект; значения не перечитываются.
    @return Settings с разрешёнными абсолютными путями.
    @throws pydantic.ValidationError если ENV содержит значение неверного типа.
    @belief [INVARIANT] секретные значения не логируются и не имеют дефолта в коде.
    @belief [INVARIANT: env_precedence] `MAX_DRY_RUN=1` из шелла перекрывает значение из `.env`.
    """
    file_values = _read_env_file(ENV_FILE)
    external_keys = {key.lower() for key in os.environ}
    overrides = {key: value for key, value in file_values.items() if key not in external_keys}
    return Settings(**overrides)
