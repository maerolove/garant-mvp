# MODULE: core.docgen.registry
# PURPOSE: Реестр очищенных шаблонов (templates_clean/REGISTRY.yaml) и карта комплектов по типу организации.
# CONTRACT: TemplateRegistry.load(path) fail-loud при отсутствии/битом YAML/дублях кодов;
#           select(codes) делит коды на ready (шаблон есть) и warnings (missing/нет файла);
#           load_docset_map(path) fail-loud при отсутствии/битом JSON; неизвестный тип -> DocsetError.
# DEPENDENCIES: PyYAML, pathlib, json
# GRACE-MARKUP: v21.0
"""Реестр шаблонов: единственный источник правды о том, какие docx можно ставить в комплект."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Iterable, Mapping

import yaml

STATUS_READY: Final[str] = "ready"
STATUS_MISSING: Final[str] = "missing"
# service — сервисный юртекст (не клиентский шаблон: consent_v2/политика/уведомление в legal/),
# в клиентский комплект не попадает (is_ready=False, select() при попадании в docset даст warning).
STATUS_SERVICE: Final[str] = "service"
_VALID_STATUSES: Final[frozenset[str]] = frozenset({STATUS_READY, STATUS_MISSING, STATUS_SERVICE})


class RegistryError(RuntimeError):
    """
    @class RegistryError
    @contract Ошибка реестра шаблонов/карты комплектов: отсутствует файл, битый YAML/JSON,
              дубли кодов или запись без обязательных полей.
    @dependencies нет
    @grace-markup v21.0
    """


class DocsetError(RuntimeError):
    """
    @class DocsetError
    @contract Тип организации отсутствует в карте комплектов (fail-loud, без молчаливой подмены).
    @dependencies нет
    @grace-markup v21.0
    """


@dataclass(frozen=True, slots=True)
class TemplateEntry:
    """
    @class TemplateEntry
    @contract Запись реестра: код Dxx, заголовок, файл в templates_clean, статус и плейсхолдеры.
    @dependencies нет
    @grace-markup v21.0
    """

    code: str
    title: str
    file: str
    version: int
    status: str
    placeholders: tuple[str, ...]
    notes: str = ""

    @property
    def is_ready(self) -> bool:
        """@contract True, если шаблон изготовлен (status=ready и файл задан)."""
        return self.status == STATUS_READY and bool(self.file)


class TemplateRegistry:
    """
    @class TemplateRegistry
    @contract Неизменяемый реестр шаблонов; загружается один раз из REGISTRY.yaml.
    @dependencies TemplateEntry
    @grace-markup v21.0
    """

    def __init__(self, entries: Mapping[str, TemplateEntry], root: Path) -> None:
        self._entries = dict(entries)
        self._root = root

    @property
    def root(self) -> Path:
        """@contract Каталог templates_clean, относительно которого разрешаются file."""
        return self._root

    @property
    def entries(self) -> tuple[TemplateEntry, ...]:
        """@contract Все записи реестра в порядке файла."""
        return tuple(self._entries.values())

    def get(self, code: str) -> TemplateEntry | None:
        """@contract Запись по коду Dxx или None."""
        return self._entries.get(code)

    def ready_codes(self) -> tuple[str, ...]:
        """@contract Коды шаблонов со статусом ready (файл задан)."""
        return tuple(code for code, entry in self._entries.items() if entry.is_ready)

    def missing_codes(self) -> tuple[str, ...]:
        """@contract Коды шаблонов, которые не готовы к клиентской сборке (missing/service)."""
        return tuple(code for code, entry in self._entries.items() if not entry.is_ready)

    def select(self, codes: Iterable[str]) -> tuple[tuple[TemplateEntry, ...], tuple[str, ...]]:
        """
        @contract Делит коды комплекта на готовые шаблоны и предупреждения.
        @pre codes — коды Dxx из docset_map (могут содержать missing/неизвестные коды).
        @post ready — записи ready (в порядке codes); warnings — коды missing/без файла/неизвестные.
        @param codes Коды документов комплекта.
        @return (ready_entries, warning_codes)
        @belief [INVARIANT] missing-код никогда не попадает в ready и не подставляется в ZIP.
        """
        ready: list[TemplateEntry] = []
        warnings: list[str] = []
        for code in codes:
            entry = self._entries.get(str(code))
            if entry is None or not entry.is_ready:
                warnings.append(str(code))
                continue
            ready.append(entry)
        return tuple(ready), tuple(warnings)

    @classmethod
    def load(cls, registry_path: Path, *, templates_dir: Path | None = None) -> "TemplateRegistry":
        """
        @contract Загружает и валидирует REGISTRY.yaml.
        @pre registry_path указывает на YAML-реестр (по умолчанию templates_clean/REGISTRY.yaml).
        @post Возвращает реестр; templates_dir по умолчанию — каталог файла реестра.
        @param registry_path Путь к REGISTRY.yaml.
        @param templates_dir Каталог docx (None -> родительский каталог реестра).
        @return TemplateRegistry
        @throws RegistryError если файл отсутствует, YAML битый, нет списка templates,
                дубли кодов, неизвестный статус или пустые обязательные поля.
        @belief [INVARIANT: fail_loud_registry] сервис не стартует и не собирает комплект с битым реестром.
        """
        path = Path(registry_path)
        if not path.is_file():
            raise RegistryError(f"registry not found: {path.name}")
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
        except (OSError, yaml.YAMLError) as exc:
            raise RegistryError(f"registry unreadable: {type(exc).__name__}") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("templates"), list) or not raw["templates"]:
            raise RegistryError("registry has no templates list")
        entries: dict[str, TemplateEntry] = {}
        for index, item in enumerate(raw["templates"]):
            entry = _parse_entry(item, index)
            if entry.code in entries:
                raise RegistryError(f"duplicate template code: {entry.code}")
            entries[entry.code] = entry
        root = Path(templates_dir) if templates_dir is not None else path.parent
        return cls(entries, root)


def _parse_entry(item: Any, index: int) -> TemplateEntry:
    """
    @contract Разбирает одну запись templates[] с проверкой обязательных полей.
    @pre item — элемент списка YAML.
    @post Возвращает TemplateEntry либо поднимает RegistryError.
    @param item Элемент списка.
    @param index Позиция в списке (для сообщения об ошибке).
    @return TemplateEntry
    @throws RegistryError при нарушении формата.
    @belief [INVARIANT] неизвестный status отвергается: иначе missing-шаблон мог бы попасть в ZIP.
    """
    if not isinstance(item, dict):
        raise RegistryError(f"template entry #{index} is not an object")
    code = str(item.get("code") or "").strip()
    title = str(item.get("title") or "").strip()
    if not code or not title:
        raise RegistryError(f"template entry #{index}: code/title required")
    status = str(item.get("status") or "").strip()
    if status not in _VALID_STATUSES:
        raise RegistryError(f"template {code}: unknown status {status!r}")
    raw_file = item.get("file")
    file_name = str(raw_file).strip() if raw_file not in (None, "") else ""
    raw_version = item.get("version", 1)
    try:
        version = int(raw_version)
    except (TypeError, ValueError) as exc:
        raise RegistryError(f"template {code}: version must be integer") from exc
    placeholders = item.get("placeholders") or []
    if not isinstance(placeholders, list):
        raise RegistryError(f"template {code}: placeholders must be list")
    return TemplateEntry(
        code=code,
        title=title,
        file=file_name,
        version=version,
        status=status,
        placeholders=tuple(str(value) for value in placeholders),
        notes=str(item.get("notes") or ""),
    )


@dataclass(frozen=True, slots=True)
class DocsetConfig:
    """
    @class DocsetConfig
    @contract Карта комплектов + OS-правила: codes_for(org_type, os) -> итоговый кортеж кодов.
    @dependencies нет
    @grace-markup v21.0
    """

    map: Mapping[str, tuple[str, ...]]
    os_rules: Mapping[str, str] = field(default_factory=dict)
    os_sets: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    os_default: str = ""

    def codes_for(self, org_type: str, os_value: str = "") -> tuple[str, ...]:
        """
        @contract Итоговый список кодов: map[org_type] с заменой OS-кодов на os_sets[вариант].
        @pre org_type — ключ map; os_value — ответ анкеты os (может быть пустым/неизвестным).
        @post Пустой кортеж для неизвестного org_type; порядок кодов стабилен
              (D01, D02, D03|D11, D04, D05…); os отсутствует/неизвестен -> os_default.
        @param org_type Тип организации из анкеты.
        @param os_value Значение ответа os (win7/win10/win11/linux/astra/mixed).
        @return tuple[str, ...]
        @belief [INVARIANT] legacy-конфиг без os_sets возвращает map[org_type] без изменений.
        @belief [INVARIANT] D04 (ОРД) входит во все OS-наборы, D09 остаётся только у образовательных.
        """
        base = self.map.get(str(org_type or "").strip())
        if not base:
            return ()
        managed = {code for codes in self.os_sets.values() for code in codes}
        if not self.os_sets or not any(code in managed for code in base):
            return tuple(base)
        variant_key = self.os_rules.get(str(os_value or "").strip().lower(), self.os_default)
        variant = self.os_sets.get(variant_key)
        if not variant:
            variant = self.os_sets.get(self.os_default)
        if not variant:
            return tuple(base)
        result: list[str] = []
        inserted = False
        for code in base:
            if code in managed:
                if not inserted:
                    result.extend(variant)
                    inserted = True
                continue
            result.append(code)
        if not inserted:
            result.extend(variant)
        return tuple(result)


def _read_docset_raw(path: Path) -> dict[str, Any]:
    """@contract Читает JSON карты комплектов; fail-loud при отсутствии/битом корне."""
    file_path = Path(path)
    if not file_path.is_file():
        raise RegistryError(f"docset map not found: {file_path.name}")
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise RegistryError(f"docset map unreadable: {type(exc).__name__}") from exc
    if not isinstance(raw, dict):
        raise RegistryError("docset map has no 'map' object")
    return raw


def _parse_codes_map(mapping: Any) -> dict[str, tuple[str, ...]]:
    """@contract Валидирует map «org_type -> непустой список кодов» и возвращает кортежи."""
    if not isinstance(mapping, dict) or not mapping:
        raise RegistryError("docset map has no 'map' object")
    result: dict[str, tuple[str, ...]] = {}
    for org_type, codes in mapping.items():
        if not isinstance(codes, list) or not codes:
            raise RegistryError(f"docset map: empty codes for {org_type!r}")
        result[str(org_type)] = tuple(str(code).strip() for code in codes if str(code).strip())
    return result


def _parse_os_rules(raw: dict[str, Any]) -> tuple[dict[str, str], dict[str, tuple[str, ...]], str]:
    """@contract Разбирает os_sets/os_rules/os_default (отсутствие os_sets -> legacy-режим)."""
    raw_sets = raw.get("os_sets")
    if raw_sets is None:
        return {}, {}, ""
    if not isinstance(raw_sets, dict) or not raw_sets:
        raise RegistryError("docset map: 'os_sets' must be a non-empty object")
    os_sets: dict[str, tuple[str, ...]] = {}
    for variant, codes in raw_sets.items():
        if not isinstance(codes, list) or not codes:
            raise RegistryError(f"docset map: empty os_set for {variant!r}")
        cleaned = tuple(str(code).strip() for code in codes if str(code).strip())
        if not cleaned:
            raise RegistryError(f"docset map: empty os_set for {variant!r}")
        os_sets[str(variant)] = cleaned
    raw_rules = raw.get("os_rules")
    if not isinstance(raw_rules, dict):
        raise RegistryError("docset map: 'os_rules' must be an object")
    os_rules: dict[str, str] = {}
    for os_value, variant in raw_rules.items():
        variant_name = str(variant)
        if variant_name not in os_sets:
            raise RegistryError(f"docset map: os_rules[{os_value!r}] -> unknown variant {variant_name!r}")
        os_rules[str(os_value).strip().lower()] = variant_name
    default = str(raw.get("os_default") or "")
    if default not in os_sets:
        raise RegistryError(f"docset map: os_default {default!r} is not in os_sets")
    return os_rules, os_sets, default


def load_docset_map(path: Path) -> dict[str, tuple[str, ...]]:
    """
    @contract Загружает карту «тип организации -> коды документов» (app/scenarios/docset_map.json).
    @pre path — JSON вида {"map": {"school": ["D01", ...], ...}}.
    @post Возвращает словарь тип -> кортеж кодов (порядок сохранён); os_sets/os_rules не влияют
          на этот базовый map (обратная совместимость).
    @param path Путь к JSON.
    @return dict[str, tuple[str, ...]]
    @throws RegistryError если файл отсутствует/битый или map пуст/некорректен.
    @belief [INVARIANT] метки комплекта из 152_ord.json не используются как коды документов.
    """
    return _parse_codes_map(_read_docset_raw(path).get("map"))


def load_docset_config(path: Path) -> DocsetConfig:
    """
    @contract Загружает карту комплектов вместе с OS-правилами (os_rules/os_sets/os_default).
    @pre path — JSON docset_map.json; битый map/os_sets/os_rules/os_default -> RegistryError.
    @post Возвращает DocsetConfig; при отсутствии os_sets os-замены не выполняются.
    @param path Путь к JSON.
    @return DocsetConfig
    @throws RegistryError при нарушении структуры/неизвестном варианте в os_rules.
    @belief [INVARIANT: fail_loud_config] битая OS-конфигурация не подменяется молча windows-набором.
    """
    raw = _read_docset_raw(path)
    mapping = _parse_codes_map(raw.get("map"))
    os_rules, os_sets, os_default = _parse_os_rules(raw)
    return DocsetConfig(map=mapping, os_rules=os_rules, os_sets=os_sets, os_default=os_default)
