-- MODULE: db/schema
-- PURPOSE: Схема SQLite для garant-mvp (B5). Только метаданные: без ПДн и без тел сообщений.
-- CONTRACT: sessions хранит HMAC внешней ссылки и состояние FSM; events даёт идемпотентность
--           по update_id; consents фиксирует факт согласия (IP/UA только хешами);
--           client_profiles/profile_versions/profile_files — профиль клиента (публичные данные,
--           снимок профиля шифруется мастер-ключом), audit_log — факты без содержимого.
-- DEPENDENCIES: sqlite3 (WAL)
-- GRACE-MARKUP: v21.0

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Активная сессия канала. chat_id_hash = HMAC(salt:channel:chat_id).
-- dialog_json — служебное состояние диалога вне анкеты (например, импорт профиля), nullable.
CREATE TABLE IF NOT EXISTS sessions (
    id           TEXT PRIMARY KEY,
    channel      TEXT NOT NULL,
    chat_id_hash TEXT NOT NULL,
    state        TEXT NOT NULL,
    answers_json TEXT NOT NULL DEFAULT '{}',
    dialog_json  TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

-- Одна активная сессия на чат в канале.
CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_channel_chat
    ON sessions (channel, chat_id_hash);

CREATE INDEX IF NOT EXISTS idx_sessions_updated_at
    ON sessions (updated_at);

-- Журнал обработанных update_id: повторная доставка апдейта не приводит к действиям.
-- update_id — TEXT (числовые id MAX не превращаются в INTEGER), длина ограничена 200 символами.
CREATE TABLE IF NOT EXISTS events (
    update_id   TEXT PRIMARY KEY CHECK (length(update_id) BETWEEN 1 AND 200),
    received_at TEXT NOT NULL
);

-- Факт согласия. IP/UA только в виде sha256 (в канале MAX могут отсутствовать — пустые строки).
CREATE TABLE IF NOT EXISTS consents (
    session_id  TEXT NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    version     TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    ip_hash     TEXT NOT NULL DEFAULT '',
    ua_hash     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (session_id, version)
);

-- Кэш публичных данных ЕГРЮЛ/ЕГРИП по ИНН. Ключ — HMAC ИНН (открытый ИНН в ключе не хранится).
CREATE TABLE IF NOT EXISTS inn_cache (
    inn_hash   TEXT PRIMARY KEY,
    org_json   TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

-- Выбранная организация сессии. Все реквизиты — одним JSON, чтобы в схеме не было
-- колонок вида inn/name (публичные данные не должны выглядеть как ПДн-поля).
CREATE TABLE IF NOT EXISTS org_profiles (
    session_id TEXT PRIMARY KEY REFERENCES sessions (id) ON DELETE CASCADE,
    org_json   TEXT NOT NULL DEFAULT '{}',
    source     TEXT NOT NULL DEFAULT '',
    confirmed  INTEGER NOT NULL DEFAULT 0,
    inn_hash   TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Профиль клиента (режим A). chat_ref = HMAC(chat_id) — единственная привязка к каналу,
-- открытый chat_id не хранится. payload_enc — зашифрованный снимок профиля (AES-GCM,
-- PROFILE_MASTER_KEY); колонки org_json/answers_json/docset_json содержат публичные данные
-- из allowlist и используются для запросов. ПДн и сканов здесь нет по построению.
CREATE TABLE IF NOT EXISTS client_profiles (
    client_id         TEXT PRIMARY KEY,
    chat_ref          TEXT,
    org_json          TEXT NOT NULL DEFAULT '{}',
    answers_json      TEXT NOT NULL DEFAULT '{}',
    docset_json       TEXT NOT NULL DEFAULT '[]',
    answers_hash      TEXT NOT NULL DEFAULT '',
    templates_version INTEGER NOT NULL DEFAULT 1,
    profile_version   INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    inactive_until    TEXT,
    payload_enc       TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_client_profiles_chat_ref
    ON client_profiles (chat_ref) WHERE chat_ref IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_client_profiles_updated
    ON client_profiles (updated_at);

-- История версий профиля: снимок хранится зашифрованным (без ключа не читается).
CREATE TABLE IF NOT EXISTS profile_versions (
    client_id     TEXT NOT NULL REFERENCES client_profiles (client_id) ON DELETE CASCADE,
    version       INTEGER NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (client_id, version)
);

-- Метаданные выгруженных/импортированных файлов профиля (без содержимого и без кода).
CREATE TABLE IF NOT EXISTS profile_files (
    file_id    TEXT PRIMARY KEY,
    client_id  TEXT,
    sha256     TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Одноразовые ссылки экспорта профиля (B9, /e/{token}, TTL 15 мин): в БД только sha256 токена
-- (открытый токен не хранится), client_id, срок и сам зашифрованный файл garant-profile/2.
CREATE TABLE IF NOT EXISTS profile_exports (
    token_hash   TEXT PRIMARY KEY,
    client_id    TEXT NOT NULL,
    filename     TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    used_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_profile_exports_expires_at
    ON profile_exports (expires_at);

CREATE INDEX IF NOT EXISTS idx_profile_exports_client
    ON profile_exports (client_id);

-- Аудит фактов (удаление/импорт/TTL): без содержимого профиля и без ПДн.
CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY,
    event      TEXT NOT NULL,
    subject    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    meta_json  TEXT NOT NULL DEFAULT '{}'
);

-- Собранные комплекты документов (B6 docgen). Сам ZIP живёт в var/builds ограниченное TTL;
-- в БД хранится только sha256 одноразового токена (открытый токен не хранится) и метаданные.
CREATE TABLE IF NOT EXISTS builds (
    token_hash    TEXT PRIMARY KEY,
    subject_kind  TEXT NOT NULL DEFAULT '',   -- session | client
    subject_id    TEXT NOT NULL DEFAULT '',   -- id сессии/профиля (не ПДн)
    archive       TEXT NOT NULL DEFAULT 'garant_documents.zip',
    sha256        TEXT NOT NULL DEFAULT '',   -- sha256 содержимого ZIP
    docs_count    INTEGER NOT NULL DEFAULT 0,
    size_bytes    INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    used_at       TEXT,
    warnings_json TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_builds_expires_at
    ON builds (expires_at);
