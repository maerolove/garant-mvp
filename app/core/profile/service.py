# MODULE: core.profile.service
# PURPOSE: Профиль клиента: сохранение/версии, экспорт с кодом из чата, импорт с diff, удаление, TTL.
# CONTRACT: сервис не хранит и не логирует код шифрования; наружу отдаёт только карточку без ПДн.
#           Файл профиля — `garant-profile/2`: AES-256-GCM, ключ из scrypt(code, salt).
#           Повторный импорт того же файла даёт пустой diff и версию +1 (идемпотентность по содержимому).
# DEPENDENCIES: app.config, app.db.repositories, app.core.profile.crypto
# GRACE-MARKUP: v21.0
"""Профиль клиента. Режим A — серверный (SQLite), режим B — переносимый зашифрованный файл."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Mapping

from app.config import Settings
from app.core.log import block, get_logger
from app.core.profile.crypto import (
    KDF_N,
    KDF_P,
    KDF_R,
    SCHEMA_V2,
    SALT_BYTES,
    MasterCipher,
    derive_key,
    new_code,
    normalize_code,
    seal,
    unseal,
)
from app.db.repositories import Repository

_LOG = get_logger("core.profile.service")

NO_VALUE: Final[str] = "(нет)"
MAX_DIFF_KEYS: Final[int] = 32
EXPORT_TTL_S: Final[int] = 900  # файл, отдаваемый по ссылке, живёт 15 минут
MAX_PENDING_TICKETS: Final[int] = 1000  # cap на незавершённые импорты в памяти (защита от раздувания)
MAX_PENDING_EXPORTS: Final[int] = 1000  # cap на кэш экспортов в памяти


def _token_tag(token: str) -> str:
    """@contract Короткий тег токена для логов: sha256(token)[:8] (открытый токен не логируется)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:8]


class ProfileError(RuntimeError):
    """
    @class ProfileError
    @contract Ошибка операции с профилем: код причины + остаток попыток ввода кода.
    @dependencies нет
    @grace-markup v21.0
    """

    def __init__(self, code: str, attempts_left: int = 0) -> None:
        super().__init__(code)
        self.code = code
        self.attempts_left = attempts_left


@dataclass(frozen=True, slots=True)
class ProfileCard:
    """
    @class ProfileCard
    @contract Карточка профиля для чата/API: публичные реквизиты и метаданные версии.
    @dependencies нет
    @grace-markup v21.0
    """

    client_id: str
    name: str
    inn: str
    version: int
    updated_at: str
    answers: Mapping[str, str]
    answers_hash: str
    docset: tuple[str, ...]
    org: Mapping[str, Any]
    templates_version: int = 1


@dataclass(frozen=True, slots=True)
class ExportResult:
    """
    @class ExportResult
    @contract Результат экспорта: имя файла, одноразовый код, зашифрованное содержимое и
              токен одноразовой ссылки /e/{token} (в БД хранится только его sha256).
    @dependencies нет
    @grace-markup v21.0
    """

    client_id: str
    filename: str
    code: str
    payload: Mapping[str, Any]
    token: str = ""
    ttl_s: int = 0


@dataclass(slots=True)
class ImportTicket:
    """
    @class ImportTicket
    @contract Состояние импорта: токен, остаток попыток, diff и флаг конфликта привязки.
    @dependencies нет
    @grace-markup v21.0
    """

    token: str
    attempts_left: int
    deadline: float
    needs_code: bool = True
    client_id: str = ""
    profile_version: int = 0
    diff: dict[str, tuple[str, str]] = field(default_factory=dict)
    conflict: bool = False
    decoded: dict[str, Any] | None = None
    raw: dict[str, Any] | None = None


class ProfileService:
    """
    @class ProfileService
    @contract Единственный владелец логики профиля: БД, крипто, версии, аудит, TTL.
    @dependencies Repository, Settings, MasterCipher
    @grace-markup v21.0
    """

    def __init__(self, settings: Settings, repository: Repository, cipher: MasterCipher | None = None) -> None:
        self._settings = settings
        self._repo = repository
        self._cipher = cipher or MasterCipher(settings.profile_master_key)
        self._tickets: dict[str, ImportTicket] = {}
        self._exports: dict[str, tuple[float, str, dict[str, Any]]] = {}

    # --- утилиты ----------------------------------------------------------
    @staticmethod
    def canonical(data: Mapping[str, Any]) -> str:
        """
        @contract Канонический JSON (sorted keys, UTF-8, без пробелов) для чек-сумм.
        @pre data — сериализуемый объект.
        @post Одинаковые данные дают одинаковую строку на любой машине.
        @param data Данные.
        @return str
        @belief [INVARIANT] checksum/answers_hash считаются только по канонической форме.
        """
        return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def answers_hash(cls, answers: Mapping[str, str]) -> str:
        """
        @contract sha256 канонических ответов анкеты.
        @pre answers — allowlist-словарь.
        @post Возвращает hex-дайджест; пустой набор тоже даёт детерминированный хеш.
        @param answers Ответы.
        @return str
        @belief [INVARIANT] answers_hash позволяет сравнивать версии без раскрытия ответов.
        """
        return hashlib.sha256(cls.canonical(answers).encode("utf-8")).hexdigest()

    def _checksum(self, inner: Mapping[str, Any]) -> str:
        """@contract sha256 канонического содержимого без поля checksum."""
        body = {key: value for key, value in inner.items() if key != "checksum"}
        return hashlib.sha256(self.canonical(body).encode("utf-8")).hexdigest()

    # --- чтение -----------------------------------------------------------
    @staticmethod
    def _card_from_row(row: Mapping[str, Any]) -> ProfileCard:
        """
        @contract Собирает ProfileCard из строки client_profiles.
        @pre row содержит колонки схемы.
        @post Битый JSON трактуется как пустое значение; ПДн в карточке нет по построению.
        @param row Строка профиля.
        @return ProfileCard
        """
        org = _load_json(row.get("org_json"), {})
        answers = _load_json(row.get("answers_json"), {})
        docset = _load_json(row.get("docset_json"), [])
        return ProfileCard(
            client_id=str(row["client_id"]),
            name=str(org.get("name_short") or org.get("name_full") or "________"),
            inn=str(org.get("inn", "")),
            version=int(row.get("profile_version", 1)),
            updated_at=str(row.get("updated_at", "")),
            answers={str(key): str(value) for key, value in answers.items()},
            answers_hash=str(row.get("answers_hash", "")),
            docset=tuple(str(item) for item in docset) if isinstance(docset, list) else (),
            org=org,
            templates_version=int(row.get("templates_version", 1)),
        )

    def by_chat_ref(self, chat_ref: str) -> ProfileCard | None:
        """
        @contract Находит профиль по HMAC чата.
        @pre chat_ref непустой.
        @post Возвращает карточку или None (первый вход).
        @param chat_ref HMAC(HASH_SALT, chat_id).
        @return ProfileCard | None
        @belief [INVARIANT] узнавание клиента идёт только по псевдониму чата.
        """
        row = self._repo.profile_by_chat_ref(chat_ref)
        return self._card_from_row(row) if row else None

    def by_id(self, client_id: str) -> ProfileCard | None:
        """
        @contract Находит профиль по client_id.
        @pre client_id непустой.
        @post Возвращает карточку или None.
        @param client_id Идентификатор профиля.
        @return ProfileCard | None
        """
        row = self._repo.profile_by_id(client_id)
        return self._card_from_row(row) if row else None

    # --- сохранение -------------------------------------------------------
    def _inner(self, card_fields: Mapping[str, Any]) -> dict[str, Any]:
        """
        @contract Формирует внутренний payload профиля (без checksum).
        @pre Поля уже прошли allowlist-проверку.
        @post Возвращает словарь схемы garant-profile/2 c answers_hash.
        @param card_fields org/answers/docset/templates_version/client_id/profile_version.
        @return dict[str, Any]
        @belief [INVARIANT] никаких ПДн, кодов и chat_ref внутри payload нет.
        """
        answers = dict(card_fields.get("answers") or {})
        return {
            "schema": SCHEMA_V2,
            "client_id": card_fields.get("client_id", ""),
            "profile_version": int(card_fields.get("profile_version", 1)),
            "org": dict(card_fields.get("org") or {}),
            "answers": answers,
            "docset": list(card_fields.get("docset") or []),
            "templates_version": int(card_fields.get("templates_version", 1)),
            "answers_hash": self.answers_hash(answers),
        }

    def _snapshot(self, inner: Mapping[str, Any]) -> str:
        """@contract Шифрует (если есть ключ) снимок профиля для хранения."""
        return self._cipher.seal_text(self.canonical(inner))

    def save(
        self,
        *,
        chat_ref: str | None,
        org: Mapping[str, Any],
        answers: Mapping[str, str],
        docset: list[str] | tuple[str, ...],
        templates_version: int = 1,
        force_version: bool = False,
        client_id: str | None = None,
    ) -> ProfileCard:
        """
        @contract Создаёт или обновляет профиль (версия +1 при изменении содержимого).
        @pre org — публичные реквизиты; answers — allowlist-ответы; chat_ref — HMAC или None.
        @post Профиль сохранён, снимок версии записан в profile_versions, аудит пополнен.
              Если содержимое не изменилось — версия не растёт, возвращается текущая карточка.
        @param chat_ref HMAC чата (None для импорта без привязки).
        @param org Публичные реквизиты организации.
        @param answers Ответы анкеты.
        @param docset Состав комплекта (коды/метки).
        @param templates_version Версия шаблонов.
        @param force_version True для импорта: версия растёт даже при идентичном содержимом.
        @return ProfileCard
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT: version_on_change] версия растёт только при реальном изменении.
        @belief [INVARIANT] открытый chat_id в БД не попадает.
        """
        existing = self._repo.profile_by_chat_ref(chat_ref) if chat_ref else None
        if existing is None and client_id:
            existing = self._repo.profile_by_id(client_id)
        answers_hash = self.answers_hash(answers)
        docset_list = [str(item) for item in docset]
        if existing is not None:
            same = (
                str(existing["answers_hash"]) == answers_hash
                and _load_json(existing["docset_json"], []) == docset_list
                and _load_json(existing["org_json"], {}) == dict(org)
            )
            if same and not force_version:
                return self._card_from_row(existing)
            version = int(existing["profile_version"]) + 1
            client_id = str(existing["client_id"])
        else:
            version = 1
            client_id = client_id or f"cli_{uuid.uuid4().hex}"
        inner = self._inner(
            {
                "client_id": client_id,
                "profile_version": version,
                "org": dict(org),
                "answers": dict(answers),
                "docset": docset_list,
                "templates_version": templates_version,
            }
        )
        inactive_until = (
            datetime.now(UTC) + timedelta(days=self._settings.profile_inactive_ttl_days)
        ).isoformat(timespec="seconds")
        self._repo.upsert_profile(
            client_id=client_id,
            chat_ref=chat_ref,
            org_json=self.canonical(dict(org)),
            answers_json=self.canonical(dict(answers)),
            docset_json=self.canonical(docset_list),
            answers_hash=answers_hash,
            templates_version=templates_version,
            profile_version=version,
            payload_enc=self._snapshot(inner),
            inactive_until=inactive_until,
        )
        self._repo.save_profile_snapshot(client_id, version, self._snapshot(inner))
        self._repo.audit("profile_saved", client_id, {"version": version, "answers": len(answers)})
        _LOG.info(block("core.profile.service", "save", "END", f"client={client_id[:12]} version={version}"))
        row = self._repo.profile_by_id(client_id)
        if row is None:
            raise ProfileError("save_failed")
        return self._card_from_row(row)

    # --- экспорт ----------------------------------------------------------
    def export(self, client_id: str) -> ExportResult:
        """
        @contract Готовит зашифрованный файл профиля и одноразовый код.
        @pre Профиль существует.
        @post Файл содержит только schema/kdf/nonce/ciphertext/tag/created_at; код не сохраняется.
        @param client_id Идентификатор профиля.
        @return ExportResult
        @throws ProfileError("not_found") если профиля нет.
        @belief [INVARIANT] код показывается один раз: в БД и логи он не попадает.
        """
        row = self._repo.profile_by_id(client_id)
        if row is None:
            raise ProfileError("not_found")
        card = self._card_from_row(row)
        inner = self._inner(
            {
                "client_id": card.client_id,
                "profile_version": card.version,
                "org": dict(card.org),
                "answers": dict(card.answers),
                "docset": list(card.docset),
                "templates_version": card.templates_version,
            }
        )
        inner["checksum"] = self._checksum(inner)
        code = new_code()
        salt = secrets.token_bytes(SALT_BYTES)
        sealed = seal(derive_key(code, salt), self.canonical(inner).encode("utf-8"))
        payload: dict[str, Any] = {
            "schema": SCHEMA_V2,
            "kdf": {
                "algo": "scrypt",
                "salt": base64.b64encode(salt).decode("ascii"),
                "N": KDF_N,
                "r": KDF_R,
                "p": KDF_P,
            },
            "nonce": sealed["nonce"],
            "ciphertext": sealed["ciphertext"],
            "tag": sealed["tag"],
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        digest = hashlib.sha256(self.canonical(payload).encode("utf-8")).hexdigest()
        self._repo.record_profile_file(f"file_{uuid.uuid4().hex}", client_id, digest)
        self._repo.audit("profile_export", client_id, {"version": card.version})
        day = datetime.now(UTC).strftime("%Y%m%d")
        inn = card.inn or "org"
        filename = f"garant-profile-{inn}-{day}.json"
        # Файл держим в памяти (TTL 15 минут), чтобы legacy GET /profile/{id}/export отдал ровно тот
        # файл, код к которому показан в чате: иначе ссылка генерировала бы новый код.
        self._prune_exports()
        if len(self._exports) >= MAX_PENDING_EXPORTS:
            oldest = min(self._exports, key=lambda key: self._exports[key][0])
            self._exports.pop(oldest, None)
        self._exports[client_id] = (time.monotonic(), filename, payload)
        # Одноразовая ссылка /e/{token} (B9): токен >=128 бит, в БД только sha256 + TTL.
        ttl = self._export_ttl_s()
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        moment = datetime.now(UTC)
        try:
            self._repo.purge_expired_exports(moment.isoformat(timespec="seconds"))
            self._repo.create_profile_export(
                token_hash=token_hash,
                client_id=client_id,
                filename=filename,
                payload_json=json.dumps(payload, ensure_ascii=False),
                created_at=moment.isoformat(timespec="seconds"),
                expires_at=(moment + timedelta(seconds=ttl)).isoformat(timespec="seconds"),
            )
        except Exception as exc:  # noqa: BLE001 — legacy-экспорт не должен падать из-за ссылки
            _LOG.error(block("core.profile.service", "export", "ERROR", f"link_failed {type(exc).__name__}"))
        _LOG.info(
            block(
                "core.profile.service",
                "export",
                "END",
                f"client={client_id[:12]} token={_token_tag(token)}",
            )
        )
        return ExportResult(
            client_id=client_id,
            filename=filename,
            code=code,
            payload=payload,
            token=token,
            ttl_s=ttl,
        )

    def _export_ttl_s(self) -> int:
        """@contract TTL экспортной ссылки/кэша в секундах (EXPORT_TTL_S из настроек, дефолт 900)."""
        return max(1, int(getattr(self._settings, "export_ttl_s", EXPORT_TTL_S)))

    def download_by_token(self, token: str) -> tuple[str, dict[str, Any]] | None:
        """
        @contract Одноразовая выдача зашифрованного файла профиля по токену ссылки /e/{token}.
        @pre token — токен из ссылки (в БД только sha256(token)); TTL проверяется атомарным claim.
        @post Победитель получает (filename, payload) — ровно тот файл, код к которому показан в чате;
              строка ссылки удаляется (повторный GET -> None). Истёкшие/использованные ссылки чистятся.
        @param token Одноразовый токен ссылки экспорта.
        @return tuple[str, dict] | None (None -> 404: неизвестен, истёк, использован)
        @throws RepositoryBusy если БД занята после коротких ретраев (-> 503).
        @belief [INVARIANT: one_time_export] при параллельных запросах ровно один получает 200.
        @belief [AUDIT] в логи попадает только sha256(token)[:8], открытый токен не логируется.
        """
        if not token or len(token) > 256:
            return None
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        moment = datetime.now(UTC)
        now_iso = moment.isoformat(timespec="seconds")
        row = self._repo.claim_profile_export(token_hash, now_iso)
        if row is None:
            self._repo.purge_expired_exports(now_iso)
            return None
        self._repo.delete_profile_export(token_hash)
        try:
            payload = json.loads(str(row.get("payload_json") or ""))
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        client_id = str(row.get("client_id") or "")
        filename = str(row.get("filename") or f"garant-profile-{client_id or 'org'}.json")
        self._repo.audit("profile_export_download", client_id, {"via": "e_token"})
        _LOG.info(
            block(
                "core.profile.service",
                "download_by_token",
                "END",
                f"client={client_id[:12]} token={_token_tag(token)}",
            )
        )
        return filename, payload

    def purge_expired_exports(self) -> int:
        """
        @contract Удаляет истёкшие/использованные одноразовые ссылки экспорта (TTL 15 мин).
        @pre БД подключена.
        @post Строки profile_exports с expires_at <= now или used_at IS NOT NULL удалены.
        @return int — число удалённых строк.
        @belief [INVARIANT: export_ttl_cleanup] зашифрованный файл не хранится в БД дольше TTL.
        """
        return self._repo.purge_expired_exports(datetime.now(UTC).isoformat(timespec="seconds"))

    def download(self, client_id: str) -> tuple[str, dict[str, Any]]:
        """
        @contract Отдаёт зашифрованный файл, созданный последним export() этого профиля.
        @pre Профиль существует; export вызывался не позже TTL (15 минут).
        @post Возвращает (имя файла, payload) — ровно тот файл, код к которому показан в чате.
        @param client_id Идентификатор профиля.
        @return tuple[str, dict[str, Any]]
        @throws ProfileError("no_export") если файл не готов или истёк срок хранения.
        @belief [INVARIANT: same_file] код из чата расшифровывает именно этот файл.
        """
        cached = self._exports.get(client_id)
        if cached is None:
            raise ProfileError("no_export")
        created, filename, payload = cached
        if time.monotonic() - created > self._export_ttl_s():
            self._exports.pop(client_id, None)
            raise ProfileError("no_export")
        return filename, payload

    # --- импорт -----------------------------------------------------------
    def begin_import(self, raw: bytes) -> ImportTicket:
        """
        @contract Принимает файл профиля и создаёт тикет импорта (ожидает код).
        @pre raw — JSON-файл ≤ profile_max_file_bytes.
        @post Тикет создан со сроком жизни profile_import_ttl_s и 3 попытками.
        @param raw Содержимое файла.
        @return ImportTicket
        @throws ProfileError("too_big"|"invalid_file"|"bad_schema"|"bad_kdf") при отказе.
        @belief [INVARIANT] до ввода кода содержимое не расшифровывается и не сохраняется.
        """
        if len(raw) > self._settings.profile_max_file_bytes:
            raise ProfileError("too_big")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ProfileError("invalid_file") from None
        if not isinstance(payload, dict) or payload.get("schema") != SCHEMA_V2:
            raise ProfileError("bad_schema")
        kdf = payload.get("kdf")
        if not isinstance(kdf, dict) or not all(key in kdf for key in ("salt", "N", "r", "p")):
            raise ProfileError("bad_kdf")
        try:
            base64.b64decode(str(kdf["salt"]), validate=True)
            params = (int(kdf["N"]), int(kdf["r"]), int(kdf["p"]))
        except (ValueError, TypeError):
            raise ProfileError("bad_kdf") from None
        # KDF-DoS: параметры берём ТОЛЬКО из констант crypto.py; файл с другими N/r/p отвергается
        # без расшифровки (иначе r=99999 из недоверенного файла = OOM/CPU-исчерпание).
        if params != (KDF_N, KDF_R, KDF_P):
            raise ProfileError("bad_kdf")
        for key in ("nonce", "ciphertext", "tag"):
            if not isinstance(payload.get(key), str) or not payload[key]:
                raise ProfileError("invalid_file")
        token = f"imp_{secrets.token_hex(16)}"
        self._prune_tickets()
        if len(self._tickets) >= MAX_PENDING_TICKETS:
            oldest = min(self._tickets, key=lambda key: self._tickets[key].deadline)
            self._tickets.pop(oldest, None)
        self._tickets[token] = ImportTicket(
            token=token,
            attempts_left=self._settings.profile_import_attempts,
            deadline=time.monotonic() + self._settings.profile_import_ttl_s,
            raw=payload,
        )
        self._repo.audit("profile_import_started", "", {"bytes": len(raw)})
        _LOG.info(block("core.profile.service", "begin_import", "END", f"token={_token_tag(token)}"))
        return self._tickets[token]

    def _prune_tickets(self) -> None:
        """@contract Удаляет просроченные тикеты импорта (TTL 5 минут)."""
        now = time.monotonic()
        expired = [token for token, ticket in self._tickets.items() if ticket.deadline < now]
        for token in expired:
            self._tickets.pop(token, None)

    def _prune_exports(self) -> None:
        """@contract Удаляет просроченные экспорты из памяти (TTL 15 минут)."""
        now = time.monotonic()
        expired = [key for key, cached in self._exports.items() if now - cached[0] > EXPORT_TTL_S]
        for key in expired:
            self._exports.pop(key, None)

    def ticket(self, token: str) -> ImportTicket:
        """
        @contract Возвращает активный тикет импорта.
        @pre token получен из begin_import.
        @post Просроченный/неизвестный токен -> ProfileError("expired").
        @param token Идентификатор тикета.
        @return ImportTicket
        @throws ProfileError("expired") если тикета нет или истёк TTL.
        @belief [INVARIANT] после истечения TTL нужен новый экспорт файла.
        """
        self._prune_tickets()
        ticket = self._tickets.get(token)
        if ticket is None:
            raise ProfileError("expired")
        return ticket

    def submit_code(self, token: str, code: str, *, chat_ref: str) -> ImportTicket:
        """
        @contract Проверяет код, расшифровывает файл и считает diff с текущим профилем.
        @pre Тикет активен; code — пользовательский ввод.
        @post Успех -> decoded/diff/conflict заполнены; ошибка кода уменьшает попытки.
        @param token Идентификатор тикета.
        @param code Код из чата.
        @param chat_ref HMAC чата (для diff и определения конфликта привязки).
        @return ImportTicket
        @throws ProfileError("expired"|"bad_code"|"bad_checksum"|"bad_payload").
        @belief [INVARIANT] неверный код не даёт никакой информации о содержимом файла.
        """
        ticket = self.ticket(token)
        payload = getattr(ticket, "raw", None) or {}
        kdf = payload.get("kdf", {})
        try:
            salt = base64.b64decode(str(kdf.get("salt", "")), validate=True)
            params = (int(kdf.get("N", 0)), int(kdf.get("r", 0)), int(kdf.get("p", 0)))
        except (ValueError, TypeError):
            raise ProfileError("bad_kdf") from None
        if params != (KDF_N, KDF_R, KDF_P):
            raise ProfileError("bad_kdf")
        # Параметры KDF — только константы crypto.py (KDF_N/R/P); значения из файла проигнорированы.
        key = derive_key(normalize_code(code), salt)
        opened = unseal(key, str(payload.get("nonce")), str(payload.get("ciphertext")), str(payload.get("tag")))
        if opened is None:
            ticket.attempts_left -= 1
            if ticket.attempts_left <= 0:
                self._tickets.pop(token, None)
                raise ProfileError("attempts_exhausted")
            raise ProfileError("bad_code", ticket.attempts_left)
        inner = self._decode_inner(opened)
        ticket.decoded = inner
        ticket.needs_code = False
        ticket.client_id = str(inner.get("client_id", ""))
        ticket.profile_version = int(inner.get("profile_version", 1))
        current = self.by_chat_ref(chat_ref) if chat_ref else None
        ticket.diff = self._diff(current.answers if current else {}, inner.get("answers", {}))
        existing = self._repo.profile_by_id(ticket.client_id) if ticket.client_id else None
        ticket.conflict = bool(existing and existing.get("chat_ref") not in (None, "", chat_ref))
        return ticket

    def _decode_inner(self, raw: bytes) -> dict[str, Any]:
        """
        @contract Разбирает расшифрованный payload и проверяет целостность.
        @pre raw — результат расшифровки.
        @post Возвращает внутренний словарь профиля.
        @param raw Открытые байты.
        @return dict[str, Any]
        @throws ProfileError("bad_payload"|"bad_checksum") при нарушении формата/подмене.
        @belief [INVARIANT] подмена answers_hash/checksum отсекается без записи в БД.
        """
        try:
            inner = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ProfileError("bad_payload") from None
        if not isinstance(inner, dict) or inner.get("schema") != SCHEMA_V2:
            raise ProfileError("bad_payload")
        checksum = str(inner.get("checksum", ""))
        if checksum != self._checksum(inner):
            raise ProfileError("bad_checksum")
        answers = inner.get("answers")
        if not isinstance(answers, dict) or self.answers_hash(answers) != str(inner.get("answers_hash", "")):
            raise ProfileError("bad_checksum")
        return inner

    @staticmethod
    def _diff(current: Mapping[str, str], incoming: Mapping[str, str]) -> dict[str, tuple[str, str]]:
        """
        @contract Сравнивает ответы по ключам и возвращает только различия.
        @pre Оба словаря — allowlist-ответы.
        @post dict «key -> (было, стало)», не более MAX_DIFF_KEYS; пустой, если совпадает.
        @param current Текущие ответы.
        @param incoming Присланные ответы.
        @return dict[str, tuple[str, str]]
        @belief [INVARIANT] одинаковый файл даёт пустой diff (критерий приёмки §6.3).
        """
        diff: dict[str, tuple[str, str]] = {}
        for key in sorted(set(current) | set(incoming)):
            old = current.get(key)
            new = incoming.get(key)
            if old != new:
                diff[key] = (old if old is not None else NO_VALUE, new if new is not None else NO_VALUE)
        return dict(list(diff.items())[:MAX_DIFF_KEYS])

    def apply_import(self, token: str, *, chat_ref: str, bind: bool = False) -> ProfileCard:
        """
        @contract Применяет расшифрованный импорт как новую версию профиля.
        @pre Код уже проверен (ticket.decoded заполнен); при конфликте требуется bind=True.
        @post Профиль сохранён с версией +1; при bind чужой существующий профиль привязывается
              к чату (старый профиль чата отвязывается, chat_ref = NULL, остаётся историей;
              версия чужого профиля не меняется, если содержимое совпадает); аудит пополнен.
        @param token Идентификатор тикета.
        @param chat_ref HMAC текущего чата.
        @param bind Разрешение привязать чужой профиль к этому чату.
        @return ProfileCard
        @throws ProfileError("needs_code"|"conflict"|"expired").
        @belief [INVARIANT] без явного подтверждения чужой профиль не перезаписывается.
        @belief [INVARIANT: bind_no_dup] bind переносит существующий профиль, а не создаёт дубль.
        @belief [INVARIANT: rebind_history] старый профиль чата остаётся в БД с chat_ref = NULL.
        """
        ticket = self.ticket(token)
        if ticket.decoded is None:
            raise ProfileError("needs_code", ticket.attempts_left)
        if ticket.conflict and not bind:
            raise ProfileError("conflict")
        inner = ticket.decoded
        answers = {str(key): str(value) for key, value in dict(inner.get("answers", {})).items()}
        org = dict(inner.get("org", {}))
        docset = [str(item) for item in inner.get("docset", [])]
        templates_version = int(inner.get("templates_version", 1))
        target = self._repo.profile_by_id(ticket.client_id) if (bind and ticket.client_id) else None
        # API-импорт без чата (chat_ref="") тоже идёт через rebind: иначе save() создал бы дубль.
        if target is not None and (not chat_ref or str(target.get("chat_ref") or "") != chat_ref):
            card = self._rebind_profile(
                target=target,
                chat_ref=chat_ref,
                org=org,
                answers=answers,
                docset=docset,
                templates_version=templates_version,
            )
        else:
            card = self.save(
                chat_ref=chat_ref,
                org=org,
                answers=answers,
                docset=docset,
                templates_version=templates_version,
                force_version=True,
            )
        self._tickets.pop(token, None)
        self._repo.audit(
            "profile_imported",
            card.client_id,
            {"version": card.version, "changed": len(ticket.diff), "bound": bool(bind)},
        )
        _LOG.info(
            block("core.profile.service", "apply_import", "END", f"client={card.client_id[:12]} v={card.version}")
        )
        return card

    def _rebind_profile(
        self,
        *,
        target: Mapping[str, Any],
        chat_ref: str,
        org: Mapping[str, Any],
        answers: Mapping[str, str],
        docset: list[str],
        templates_version: int,
    ) -> ProfileCard:
        """
        @contract Привязывает существующий чужой профиль к чату (подтверждённый bind).
        @pre target — строка client_profiles чужого профиля; chat_ref — HMAC текущего чата.
        @post Старый профиль чата отвязан (chat_ref = NULL, в БД остаётся); target привязан к чату;
              содержимое обновлено, только если отличается (иначе версия target не меняется);
              в audit_log: profile_rebind (+ profile_bound/profile_detached).
        @param target Строка чужого профиля (по client_id из файла).
        @param chat_ref HMAC чата-получателя.
        @param org Публичные реквизиты из файла.
        @param answers Ответы из файла.
        @param docset Состав комплекта из файла.
        @param templates_version Версия шаблонов из файла.
        @return ProfileCard — карточка привязанного профиля.
        @throws ProfileError("save_failed") если строка исчезла между чтением и обновлением.
        @belief [INVARIANT: no_unique_crash] chat_ref освобождается до привязки — UNIQUE не падает.
        @belief [INVARIANT: version_stable_on_rebind] при совпадающем содержимом версия не растёт.
        """
        target_id = str(target["client_id"])
        detached = self._repo.detach_chat_profiles(chat_ref, keep_client_id=target_id) if chat_ref else []
        same = (
            str(target.get("answers_hash", "")) == self.answers_hash(answers)
            and _load_json(target.get("org_json"), {}) == dict(org)
            and _load_json(target.get("docset_json"), []) == list(docset)
        )
        if same:
            if chat_ref:
                self._repo.set_profile_chat_ref(target_id, chat_ref)
            fresh = self._repo.profile_by_id(target_id)
            if fresh is None:
                raise ProfileError("save_failed")
            card = self._card_from_row(fresh)
        else:
            card = self.save(
                chat_ref=chat_ref or None,
                org=org,
                answers=answers,
                docset=docset,
                templates_version=templates_version,
                force_version=True,
                client_id=target_id,
            )
        self._repo.audit("profile_rebind", target_id, {"detached": len(detached), "to": "chat_ref"})
        for old in detached:
            self._repo.audit("profile_detached", str(old.get("client_id", "")), {"reason": "rebind"})
        if chat_ref:
            self._repo.audit("profile_bound", target_id, {"to": "chat_ref"})
        return card

    # --- удаление и TTL ---------------------------------------------------
    def delete(self, client_id: str) -> bool:
        """
        @contract Удаляет профиль клиента и пишет факт в аудит.
        @pre client_id непустой.
        @post Строки профиля/версий/файлов удалены; в аудите — факт удаления без содержимого.
        @param client_id Идентификатор профиля.
        @return bool (False, если профиля не было)
        @throws sqlite3.Error при сбое записи.
        @belief [INVARIANT] аудит не содержит удалённых данных.
        """
        deleted = self._repo.delete_profile(client_id)
        self._repo.audit("profile_deleted", client_id, {"deleted": deleted})
        _LOG.info(block("core.profile.service", "delete", "END", f"client={client_id[:12]} deleted={deleted}"))
        return deleted

    def purge_inactive(self) -> int:
        """
        @contract Удаляет профили без активности дольше PROFILE_INACTIVE_TTL_DAYS (+ истёкшие экспорт-ссылки).
        @pre Настройки загружены.
        @post Для каждого кандидата атомарный DELETE с условием TTL (purge_inactive_profile): аудит
              profile_inactive + profile_purged пишет только процесс-победитель (rowcount == 1) —
              при одновременной очистке web-юнитом и ботами дублей аудита нет.
        @return int — сколько профилей реально удалено этим вызовом.
        @belief [INVARIANT] молчаливого удаления нет: два события аудита на профиль.
        @belief [INVARIANT: purge_once] проигравший гонку процесс не пишет аудит и не считает профиль.
        """
        border = (datetime.now(UTC) - timedelta(days=self._settings.profile_inactive_ttl_days)).isoformat(
            timespec="seconds"
        )
        self.purge_expired_exports()
        rows = self._repo.inactive_profiles(border)
        removed = 0
        for row in rows:
            client_id = str(row["client_id"])
            if not self._repo.purge_inactive_profile(client_id, border):
                continue  # профиль уже удалён другим процессом — без дубля аудита
            self._repo.audit("profile_inactive", client_id, {"ttl_days": self._settings.profile_inactive_ttl_days})
            self._repo.audit("profile_purged", client_id, {"reason": "inactive"})
            removed += 1
        if removed:
            _LOG.info(block("core.profile.service", "purge_inactive", "END", f"purged={removed}"))
        return removed

    def card_dict(self, card: ProfileCard) -> dict[str, Any]:
        """
        @contract Сериализует карточку для API/чата (без chat_ref и без кодов).
        @pre card получена из сервиса.
        @post Возвращает JSON-совместимый словарь: публичные поля и метаданные версии.
        @param card Карточка профиля.
        @return dict[str, Any]
        @belief [INVARIANT] в ответе нет ПДн, chat_ref и секретов.
        """
        return {
            "client_id": card.client_id,
            "name": card.name,
            "inn": card.inn,
            "profile_version": card.version,
            "templates_version": card.templates_version,
            "updated_at": card.updated_at,
            "answers_hash": card.answers_hash,
            "docset": list(card.docset),
            "answers_count": len(card.answers),
        }


def _load_json(raw: object, fallback: Any) -> Any:
    """
    @contract Безопасно разбирает JSON-колонку.
    @pre raw — строка/None; fallback — значение по умолчанию.
    @post Битый JSON -> fallback.
    @param raw Значение колонки.
    @param fallback Значение по умолчанию.
    @return Any
    @belief [INVARIANT] битые данные не роняют чтение профиля.
    """
    try:
        data = json.loads(str(raw or ""))
    except ValueError:
        return fallback
    return data if isinstance(data, type(fallback)) else fallback
