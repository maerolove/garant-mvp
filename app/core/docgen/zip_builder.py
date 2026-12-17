# MODULE: core.docgen.zip_builder
# PURPOSE: Оркестрация сборки комплекта (B6): реестр + рендер + README + ZIP в var/builds с TTL 15 мин.
# CONTRACT: build() рендерит все docx в память; при нехватке шаблона/плейсхолдера поднимает
#           BuildFailed(missing=[...]) и не создаёт частичный ZIP. Токен выдачи случайный >=128 бит;
#           в БД и имя файла — только sha256(token). download(token) одноразовый, с проверкой TTL.
# DEPENDENCIES: app.core.docgen.{registry,render}, app.core.tariffs, app.db.repositories, stdlib
# GRACE-MARKUP: v21.0
"""Сборка и выдача ZIP: TTL-хранилище, одноразовая ссылка /d/{token}, дисклеймер в README."""

from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import sqlite3
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Mapping
from urllib.parse import urlsplit

from docx.opc.exceptions import PackageNotFoundError

from app.config import Settings
from app.core.docgen.registry import TemplateRegistry, load_docset_config
from app.core.docgen.render import BuildFailed, load_labels, os_label, render_docx, resolve_values
from app.core.log import block, get_logger
from app.core.svg.llm import request_suggestion
from app.core.svg.schema import build_layout, build_schema, describe_layout, validate_suggestion
from app.core.tariffs import TariffBook
from app.db.repositories import Repository, RepositoryBusy

_LOG = get_logger("core.docgen.zip_builder")

ARCHIVE_NAME: Final[str] = "garant_documents.zip"
README_NAME: Final[str] = "README.txt"
SCHEMA_NAME: Final[str] = "schema.svg"


class DownloadUnavailable(RuntimeError):
    """
    @class DownloadUnavailable
    @contract Временная недоступность выдачи (БД занята после коротких ретраев claim_build) -> 503.
    @dependencies нет
    @grace-markup v21.0
    """


DISCLAIMER: Final[str] = (
    "Дисклеймер: шаблоны, подлежат адаптации, не юридическая консультация. "
    "Документы не являются аттестацией, аудитом защищённости или технической защитой; "
    "подписывает и подаёт их клиент."
)
_PRICE_SKU: Final[str] = "package_once"
_ALLOWED_LLM_HOSTS: Final[frozenset[str]] = frozenset({"openrouter.ai", "api.arena.ai"})


def _llm_host_allowed(url: str) -> bool:
    """
    @contract Allowlist хоста SVG_LLM_BASE_URL для prod (Minor #17).
    @pre url — строка URL эндпоинта chat/completions.
    @post True только для https://openrouter.ai/... или https://api.arena.ai/... (хост из allowlist, TLS).
    @param url Значение SVG_LLM_BASE_URL.
    @return bool
    @belief [INVARIANT] в prod ключ OpenRouter не уходит на произвольный хост; иначе фолбэк + WARN.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme == "https" and (parts.hostname or "").lower() in _ALLOWED_LLM_HOSTS


def _now() -> datetime:
    """@contract Текущее UTC-время (единый формат для TTL)."""
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    """@contract ISO-8601 UTC без микросекунд (формат created_at/expires_at)."""
    return moment.astimezone(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class BuildResult:
    """
    @class BuildResult
    @contract Итог успешной сборки: ссылка с токеном, состав, предупреждения и TTL.
    @dependencies нет
    @grace-markup v21.0
    """

    token: str
    token_hash: str
    url: str
    documents: int
    codes: tuple[str, ...]
    warnings: tuple[str, ...]
    unfilled: tuple[str, ...]
    expires_at: str
    expires_in_s: int
    zip_sha256: str
    archive: str
    has_schema: bool = False


@dataclass(frozen=True, slots=True)
class DownloadResult:
    """
    @class DownloadResult
    @contract Содержимое ZIP для отдачи по одноразовой ссылке.
    @dependencies нет
    @grace-markup v21.0
    """

    content: bytes
    archive: str


class DocGenService:
    """
    @class DocGenService
    @contract Владелец сборки комплектов: реестр шаблонов, карта комплектов, тарифы, TTL-хранилище ZIP.
    @dependencies Settings, Repository, TemplateRegistry, TariffBook
    @grace-markup v21.0
    """

    def __init__(self, settings: Settings, repository: Repository) -> None:
        self._settings = settings
        self._repo = repository
        self._registry = TemplateRegistry.load(
            settings.templates_registry, templates_dir=settings.templates_dir
        )
        self._docset = load_docset_config(settings.docset_map_path)
        self._tariffs = TariffBook.load(settings.tariffs_path)
        self._labels = load_labels(settings.scenario_path)
        self._builds_dir = settings.builds_path

    @property
    def registry(self) -> TemplateRegistry:
        """@contract Реестр очищенных шаблонов (только templates_clean)."""
        return self._registry

    @property
    def builds_dir(self) -> Path:
        """@contract Каталог временных ZIP (TTL-хранилище)."""
        return self._builds_dir

    # --- сборка -----------------------------------------------------------
    def build(
        self,
        *,
        org: Mapping[str, Any] | None,
        answers: Mapping[str, str] | None,
        subject_kind: str = "session",
        subject_id: str = "",
        now: datetime | None = None,
    ) -> BuildResult:
        """
        @contract Собирает комплект документов и кладёт ZIP в TTL-хранилище.
        @pre org — публичные реквизиты (confirm org обязателен); answers — allowlist-ответы анкеты.
        @post Коды комплекта выбраны по org_type и answers.os (win* -> D03+D04; linux/astra ->
              D11+D04; mixed -> D03+D11+D04; нет os -> windows); все ready-шаблоны отрендерены,
              ZIP записан атомарно, строка builds создана, в аудит добавлен факт build_created.
        @param org Публичные реквизиты организации.
        @param answers Ответы анкеты (org_type задаёт базовый docset, os — вариант протокола ЕТК).
        @param subject_kind session | client.
        @param subject_id Идентификатор сессии/профиля.
        @param now Момент сборки (для тестов; None -> сейчас).
        @return BuildResult
        @throws BuildFailed если тип организации неизвестен, нет ready-шаблонов, файл шаблона
                отсутствует, остался неизвестный или обязательный незаполненный плейсхолдер.
        @belief [INVARIANT: no_partial_zip] при любой нехватке ZIP не создаётся и строка builds не пишется.
        @belief [INVARIANT: token_hash_only] открытый токен не сохраняется в БД/логах — только sha256.
        """
        moment = now or _now()
        self.purge_expired()
        answers_map = {str(key): str(value) for key, value in (answers or {}).items()}
        org_type = str(answers_map.get("org_type") or "").strip()
        os_value = str(answers_map.get("os") or "").strip()
        codes = self._docset.codes_for(org_type, os_value)
        if not codes:
            raise BuildFailed([f"docset:{org_type or 'unknown'}"])
        os_text = os_label(os_value, self._labels)
        entries, warnings = self._registry.select(codes)
        if not entries:
            raise BuildFailed(list(warnings) or list(codes))
        values = resolve_values(
            org or {},
            answers_map,
            price=self._tariffs.price_for(_PRICE_SKU),
            today=moment.date(),
            labels=self._labels,
        )
        rendered: list[tuple[str, bytes]] = []
        missing: list[str] = []
        unfilled: set[str] = set()
        for entry in entries:
            file_name = Path(entry.file).name
            try:
                outcome = render_docx(self._registry.root / file_name, values)
            except (FileNotFoundError, PackageNotFoundError, zipfile.BadZipFile, KeyError):
                _LOG.warning(block("core.docgen", "build", "FAIL", f"template code={entry.code} unavailable"))
                missing.append(entry.code)
                continue
            missing.extend(outcome.unknown)
            missing.extend(outcome.missing_required)
            unfilled.update(outcome.unfilled)
            rendered.append((file_name, outcome.content))
        if missing:
            raise BuildFailed(missing)
        warnings_final = list(warnings)
        schema_svg: str | None = None
        try:
            schema_svg = self.build_schema_svg(org or {}, answers_map)
        except Exception as exc:  # noqa: BLE001 — схема не должна ронять сборку комплекта
            _LOG.warning(block("core.docgen", "build", "WARN", f"svg_failed {type(exc).__name__}"))
            warnings_final.append("svg_failed")
        warnings_tuple = tuple(warnings_final)
        unfilled_sorted = tuple(sorted(unfilled))
        zip_bytes = self._pack_zip(
            rendered,
            org_type,
            warnings_tuple,
            unfilled_sorted,
            moment,
            schema_svg=schema_svg,
            os_text=os_text,
        )
        zip_sha = hashlib.sha256(zip_bytes).hexdigest()
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self._store_zip(token_hash, zip_bytes)
        ttl = max(1, int(self._settings.build_ttl_s))
        expires_at = _iso(moment + timedelta(seconds=ttl))
        created_at = _iso(moment)
        ready_codes = tuple(entry.code for entry in entries)
        self._repo.create_build(
            token_hash=token_hash,
            subject_kind=subject_kind,
            subject_id=subject_id,
            archive=ARCHIVE_NAME,
            sha256=zip_sha,
            docs_count=len(rendered),
            size_bytes=len(zip_bytes),
            created_at=created_at,
            expires_at=expires_at,
            warnings_json=json.dumps(list(warnings_tuple), ensure_ascii=False),
        )
        self._repo.audit(
            "build_created",
            token_hash,
            {
                "documents": len(rendered),
                "warnings": len(warnings_tuple),
                "schema": schema_svg is not None,
                "size_bytes": len(zip_bytes),
            },
        )
        _LOG.info(
            block(
                "core.docgen",
                "build",
                "END",
                f"docs={len(rendered)} warnings={len(warnings_tuple)} unfilled={len(unfilled_sorted)} "
                f"schema={schema_svg is not None} token={token_hash[:8]}",
            )
        )
        return BuildResult(
            token=token,
            token_hash=token_hash,
            url=self._build_url(token),
            documents=len(rendered),
            codes=ready_codes,
            warnings=warnings_tuple,
            unfilled=unfilled_sorted,
            expires_at=expires_at,
            expires_in_s=ttl,
            zip_sha256=zip_sha,
            archive=ARCHIVE_NAME,
            has_schema=schema_svg is not None,
        )

    def build_schema_svg(self, org: Mapping[str, Any] | None, answers: Mapping[str, str] | None) -> str:
        """
        @contract Генерирует SVG-схему инфраструктуры: детерминированная база + опц. LLM-компоновка.
        @pre org/answers — публичные данные; SVG_LLM_ENABLED=1 + OPENROUTER_API_KEY + SVG_LLM_MODEL для LLM.
        @post SVG прошёл sanitize_svg; при выключенном флаге/ошибке/таймауте LLM — детерминированный вариант.
        @param org Публичные реквизиты организации.
        @param answers Ответы анкеты.
        @return str — валидный SVG (viewBox, без script/внешних ссылок).
        @throws SvgSanitizeError/исключение рендера, если детерминированная база не построена
                (build -> warning svg_failed, ZIP без схемы).
        @belief [INVARIANT: llm_fallback] плохой ответ LLM не ломает и не искажает разметку — только фолбэк.
        """
        use_llm = (
            self._settings.svg_llm_enabled
            and bool(self._settings.openrouter_api_key.strip())
            and bool(self._settings.svg_llm_model.strip())
        )
        if not use_llm:
            return build_schema(org, answers, self._labels)
        try:
            layout = build_layout(org, answers, self._labels)
            base_url = self._settings.svg_llm_base_url.strip() or "https://openrouter.ai/api/v1/chat/completions"
            if self._settings.is_prod and not _llm_host_allowed(base_url):
                _LOG.warning(
                    block("core.svg", "build_schema_svg", "WARN", "llm_fallback reason=host_not_allowed")
                )
                return build_schema(org, answers, self._labels)
            suggestion = request_suggestion(
                describe_layout(layout),
                api_key=self._settings.openrouter_api_key.strip(),
                model=self._settings.svg_llm_model.strip(),
                base_url=base_url,
                timeout=self._settings.svg_llm_timeout_s,
                retries=self._settings.svg_llm_retries,
            )
            if suggestion is not None:
                valid, reason = validate_suggestion(suggestion)
                if not valid:
                    # D6: недоверенный ответ LLM с опасной конструкцией отбрасываем целиком.
                    _LOG.warning(
                        block("core.svg", "build_schema_svg", "WARN", f"llm_fallback reason={reason}")
                    )
                    return build_schema(org, answers, self._labels)
                return build_schema(org, answers, self._labels, suggestion=suggestion)
        except Exception as exc:  # noqa: BLE001 — LLM опционален: всегда фолбэк на детерминированный SVG
            _LOG.warning(
                block("core.svg", "build_schema_svg", "WARN", f"llm_fallback reason={type(exc).__name__}")
            )
        return build_schema(org, answers, self._labels)

    def _build_url(self, token: str) -> str:
        """
        @contract URL выдачи ZIP: абсолютный от public_base_url либо относительный /d/{token}.
        @pre token — одноразовый токен выдачи.
        @post Пустой PUBLIC_BASE_URL даёт относительную ссылку (удобно для WebUI/локального стенда).
        @param token Токен выдачи.
        @return str
        @belief [INVARIANT] в URL не попадают иные параметры (ни chat_id, ни client_id).
        """
        base = (self._settings.public_base_url or "").strip().rstrip("/")
        path = f"/d/{token}"
        return f"{base}{path}" if base else path

    def _pack_zip(
        self,
        rendered: list[tuple[str, bytes]],
        org_type: str,
        warnings: tuple[str, ...],
        unfilled: tuple[str, ...],
        moment: datetime,
        *,
        schema_svg: str | None = None,
        os_text: str = "",
    ) -> bytes:
        """
        @contract Упаковывает docx + (опц.) schema.svg + README.txt с дисклеймером в ZIP в памяти.
        @pre rendered — непустой список (имя файла, байты); все docx уже отрендерены.
        @post Возвращает байты ZIP (ZIP_DEFLATED), без записи на диск.
        @param rendered Отрендеренные документы.
        @param org_type Тип организации (для README).
        @param warnings Коды missing-шаблонов (+ svg_failed при сбое схемы).
        @param unfilled Незаполненные плейсхолдеры (заменены прочерком).
        @param moment Момент сборки.
        @param schema_svg SVG-схема инфраструктуры (None -> в ZIP не добавляется).
        @param os_text Подпись ОС для шапки README ('' -> «не указана»).
        @return bytes
        @belief [INVARIANT: readme_disclaimer] README всегда содержит дисклеймер о шаблонах.
        """
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for file_name, content in rendered:
                archive.writestr(file_name, content)
            if schema_svg is not None:
                archive.writestr(SCHEMA_NAME, schema_svg.encode("utf-8"))
            archive.writestr(
                README_NAME,
                self._readme(
                    rendered,
                    org_type,
                    warnings,
                    unfilled,
                    moment,
                    has_schema=schema_svg is not None,
                    os_text=os_text,
                ),
            )
        return buffer.getvalue()

    def _readme(
        self,
        rendered: list[tuple[str, bytes]],
        org_type: str,
        warnings: tuple[str, ...],
        unfilled: tuple[str, ...],
        moment: datetime,
        *,
        has_schema: bool = False,
        os_text: str = "",
    ) -> str:
        """
        @contract Текст README.txt: состав комплекта, пропущенные шаблоны, незаполненные поля, дисклеймер.
        @pre rendered — документы, вошедшие в ZIP.
        @post Возвращает UTF-8-текст без ПДн (коды, заголовки, ОС, пометки протокола и служебные строки).
        @param rendered Документы комплекта.
        @param org_type Тип организации.
        @param warnings Коды missing-шаблонов.
        @param unfilled Незаполненные плейсхолдеры.
        @param moment Момент сборки.
        @param has_schema Добавлена ли схема schema.svg.
        @param os_text Подпись ОС («Windows 10», «Linux», «Windows / Linux (смешанно)»); '' -> «не указана».
        @return str
        @belief [INVARIANT] README не содержит реквизитов организации и иных персональных данных.
        """
        lines: list[str] = [
            "Комплект документов — конструктор документов ГАРАНТ",
            f"Сформировано: {moment.strftime('%d.%m.%Y %H:%M')} UTC",
            f"Тип комплекта: {org_type}",
            f"ОС: {os_text or 'не указана'}",
            "",
            "Состав комплекта:",
        ]
        titles = {entry.code: entry.title for entry in self._registry.entries}
        by_file = {Path(entry.file).name: entry.code for entry in self._registry.entries if entry.file}
        proto_marks = {"D03": " (Windows-протокол)", "D11": " (Linux-протокол)"}
        for file_name, _content in rendered:
            code = by_file.get(file_name, "")
            mark = proto_marks.get(code, "")
            lines.append(f" - {code} {titles.get(code, '')} ({file_name}){mark}".replace("  ", " ").rstrip())
        if has_schema:
            lines.append(f" - {SCHEMA_NAME} — схема инфраструктуры (открывается в браузере)")
        if warnings:
            lines.append("")
            lines.append("Не вошли в комплект (шаблоны ещё не изготовлены):")
            for code in warnings:
                lines.append(f" - {code} {titles.get(code, '')}".rstrip())
        if unfilled:
            lines.append("")
            lines.append("Поля без данных (в документе заменены прочерком «—», заполните вручную):")
            lines.append(" - " + ", ".join(unfilled))
        lines.extend(
            [
                "",
                "Ссылка на архив действует 15 минут и выдаётся один раз.",
                DISCLAIMER,
                "",
            ]
        )
        return "\n".join(lines)

    def _store_zip(self, token_hash: str, content: bytes) -> None:
        """
        @contract Атомарно пишет ZIP в builds_path под именем <sha256(token)>.zip.
        @pre token_hash — sha256 токена; content — байты ZIP.
        @post Файл доступен целиком (temp + os.replace); каталог создан при необходимости.
        @param token_hash sha256 токена выдачи.
        @param content Байты ZIP.
        @return None
        @throws OSError при сбое записи (пробрасывается — сборка не считается успешной).
        @belief [INVARIANT] имя файла не содержит открытый токен и реквизиты клиента.
        """
        self._builds_dir.mkdir(parents=True, exist_ok=True)
        target = self._builds_dir / f"{token_hash}.zip"
        temp = self._builds_dir / f".{token_hash}.tmp"
        temp.write_bytes(content)
        os.replace(temp, target)

    # --- выдача / TTL -----------------------------------------------------
    def download(self, token: str) -> DownloadResult | None:
        """
        @contract Одноразовая выдача ZIP по токену с проверкой TTL и атомарным claim.
        @pre token — токен из ссылки /d/{token}; БД подключена.
        @post Право на файл получает ровно один вызов (claim_build: UPDATE ... WHERE used_at IS NULL
              AND expires_at > now); победитель читает файл и удаляет его с диска. Если файл пропал —
              used_at уже выставлен claim-ом, возвращается None (404). Остальные — None (404).
        @param token Одноразовый токен.
        @return DownloadResult | None (None -> 404: неизвестен, истёк, уже использован или файл пропал)
        @throws DownloadUnavailable если БД занята (SQLITE_BUSY) после коротких ретраев claim_build -> 503.
        @belief [INVARIANT: one_time_link] при параллельных запросах ровно один получает 200, остальные 404.
        @belief [INVARIANT: ttl_enforced] после expires_at claim не проходит (ссылка мертва).
        @belief [INVARIANT: busy_not_500] занятость БД не роняет процесс: короткие ретраи, затем 503.
        """
        if not token or len(token) > 256:
            return None
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        try:
            row = self._repo.get_build(token_hash)
            if row is None or row.get("used_at"):
                return None
            moment = _now()
            now_iso = _iso(moment)
            claimed = self._repo.claim_build(token_hash, now_iso)
        except (sqlite3.OperationalError, RepositoryBusy) as exc:
            _LOG.warning(block("core.docgen", "download", "BUSY", f"token={token_hash[:8]} {type(exc).__name__}"))
            raise DownloadUnavailable("database is busy") from exc
        if not claimed:
            # Claim не прошёл: либо истёк TTL, либо параллельный запрос уже забрал ссылку.
            # Просроченный файл убираем сразу (даже до фонового purge).
            if str(row.get("expires_at", "")) <= now_iso:
                self._remove_zip(token_hash)
            return None
        path = self._builds_dir / f"{token_hash}.zip"
        try:
            content = path.read_bytes()
        except OSError:
            # Файл пропал после claim: ссылка уже погашена (used_at), отдаём 404 без исключения.
            self._remove_zip(token_hash)
            _LOG.warning(block("core.docgen", "download", "WARN", f"file_missing token={token_hash[:8]}"))
            return None
        self._remove_zip(token_hash)
        self._repo.audit("build_downloaded", token_hash, {"documents": int(row.get("docs_count", 0))})
        _LOG.info(
            block(
                "core.docgen",
                "download",
                "END",
                f"token={token_hash[:8]} size={len(content)}",
            )
        )
        return DownloadResult(content=content, archive=str(row.get("archive") or ARCHIVE_NAME))

    def purge_expired(self) -> int:
        """
        @contract Удаляет истёкшие/использованные сборки из БД и их файлы с диска.
        @pre БД подключена; каталог сборок может отсутствовать.
        @post Строки builds с expires_at <= now или used_at IS NOT NULL удалены;
              файлы <token_hash>.zip и осиротевшие *.tmp/*.zip старше TTL удалены.
        @return int — число удалённых файлов
        @belief [INVARIANT: ttl_cleanup] после TTL в builds_path не остаётся файлов комплекта.
        """
        moment = _now()
        removed = 0
        rows = self._repo.purge_expired_builds(_iso(moment))
        for row in rows:
            if self._remove_zip(str(row.get("token_hash", ""))):
                removed += 1
        if self._builds_dir.is_dir():
            cutoff = moment.timestamp() - max(1, int(self._settings.build_ttl_s))
            for path in self._builds_dir.iterdir():
                try:
                    if not path.is_file() or path.suffix not in (".zip", ".tmp"):
                        continue
                    if path.stat().st_mtime <= cutoff:
                        path.unlink()
                        removed += 1
                except OSError:
                    continue
        return removed

    def _remove_zip(self, token_hash: str) -> bool:
        """@contract Удаляет файл сборки <token_hash>.zip; True, если файл существовал."""
        if not token_hash:
            return False
        path = self._builds_dir / f"{token_hash}.zip"
        try:
            if path.exists():
                path.unlink()
                return True
        except OSError:
            _LOG.warning(block("core.docgen", "_remove_zip", "WARN", f"token={token_hash[:8]}"))
        return False
