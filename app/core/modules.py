# MODULE: core.modules
# PURPOSE: Реестр включаемых модулей сервера (карта требований, законы, документы, отчётность, КИИ,
#          аудит, методист, менеджер, боты, ИИ, АРМ, профиль) и разбор ENV GARANT_MODULES.
# CONTRACT: 12 модулей; по умолчанию включены все (default_enabled=True). parse_enabled(raw):
#           пусто/'all' -> все default_enabled; 'none' -> ∅; CSV с 'all,-docs' / '+manager' / '-docs';
#           регистр/пробелы нормализуются; неизвестные id игнорируются с WARN в лог (значение не эхо).
# DEPENDENCIES: stdlib (dataclasses, typing), app.core.log, app.config (Settings/get_settings)
# GRACE-MARKUP: v21.0
"""Включаемые модули: реестр ModuleInfo, parse_enabled(), enabled_ids(), module_list()."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from app.core.log import block, get_logger

_LOG = get_logger("core.modules")


@dataclass(frozen=True, slots=True)
class ModuleInfo:
    """
    @class ModuleInfo
    @contract Описание включаемого модуля: id, заголовок, описание, включён ли по умолчанию.
    @dependencies нет
    @grace-markup v21.0
    """

    id: str
    title: str
    description: str
    default_enabled: bool = True


MODULES: Final[tuple[ModuleInfo, ...]] = (
    ModuleInfo(
        "map",
        "Карта требований",
        "Интерактивная карта: 152-ФЗ, КИИ-2027, отчётность, аудит",
    ),
    ModuleInfo("laws", "Законы и НПА", "Реестр нормативных актов с реквизитами и источниками"),
    ModuleInfo("docs", "Конструктор документов", "Сборка комплекта DOCX (D01–D11) + схема + README"),
    ModuleInfo("reporting", "Гос отчётность и календарь", "Календарь 2027 и чек-листы"),
    ModuleInfo("kii", "КИИ · требования 2027", "Узлы домена КИИ"),
    ModuleInfo("audit", "Консалтинг и аудит", "Узлы домена консалтинга и аудита"),
    ModuleInfo("methodist", "Методист", "Уроки, гайды, FAQ"),
    ModuleInfo("manager", "Менеджер", "Заявка менеджеру (POST /leads)"),
    ModuleInfo("bots", "Чат-боты MAX/Telegram", "Каналы ботов"),
    ModuleInfo("ai", "ИИ-помощник", "Ответы ИИ-помощника"),
    ModuleInfo("arm", "Документы на АРМ", "Чек-лист и список рабочих мест"),
    ModuleInfo("profile", "Профиль клиента", "Портируемый профиль (garant-profile/2)"),
)
MODULE_IDS: Final[frozenset[str]] = frozenset(item.id for item in MODULES)
DEFAULT_ENABLED: Final[frozenset[str]] = frozenset(
    item.id for item in MODULES if item.default_enabled
)


def _safe_token(token: str) -> str:
    """@contract Безопасное представление неизвестного id для лога (без управляющих символов, ≤32)."""
    cleaned = "".join(ch for ch in token if ch.isprintable() and ch not in "\r\n\t")
    return cleaned[:32]


def _normalize_tokens(raw: str) -> list[str]:
    """@contract CSV -> список нормализованных токенов (lower/strip, пустые отброшены)."""
    return [part.strip().lower() for part in (raw or "").split(",") if part.strip()]


def _split_token(token: str) -> tuple[str, str]:
    """@contract Отделяет префикс +/- от имени модуля: ('-', 'docs') либо ('', 'docs')."""
    if token[0] in "+-":
        return token[0], token[1:]
    return "", token


def _apply_token(selected: set[str], token: str) -> None:
    """
    @contract Применяет один токен GARANT_MODULES к множеству выбранных модулей.
    @pre selected — изменяемое множество id; token — нормализованный токен (не пустой).
    @post '+'/без префикса добавляет известный id, '-' удаляет; 'all'/'none' пропускаются
          (база выбрана в parse_enabled); неизвестный id -> WARN и игнор.
    @param selected Накопитель выбранных модулей (мутируется).
    @param token Токен CSV.
    @return None
    @belief [INVARIANT: unknown_ids_ignored] опечатка в GARANT_MODULES не включает несуществующий модуль.
    """
    sign, name = _split_token(token)
    if name in {"all", "none"}:
        return
    if name not in MODULE_IDS:
        _LOG.warning(
            block("core.modules", "parse_enabled", "WARN", f"unknown_module id={_safe_token(name)!r}")
        )
        return
    if sign == "-":
        selected.discard(name)
    else:
        selected.add(name)


def parse_enabled(raw: str) -> frozenset[str]:
    """
    @contract Разбирает CSV-список включённых модулей из ENV GARANT_MODULES.
    @pre raw — строка (может быть пустой, с пробелами/разным регистром, с префиксами +/-).
    @post Пустая строка -> все default_enabled; 'all' -> все default_enabled (с учётом '-id');
          'none' -> пусто (с учётом '+id'); иначе только перечисленные id (с учётом 'all'/'none'
          и префиксов '+id'/'-id'). Неизвестные id игнорируются и логируются WARN (только безопасный
          префикс токена, ≤32 символов). Результат — frozenset id из MODULE_IDS.
    @param raw Значение GARANT_MODULES.
    @return frozenset[str]
    @belief [INVARIANT: unknown_ids_ignored] опечатка в GARANT_MODULES не включает несуществующий модуль.
    @belief [INVARIANT: empty_means_all] без ENV поведение сервиса прежнее — включены все модули.
    """
    tokens = _normalize_tokens(raw)
    if not tokens:
        return DEFAULT_ENABLED
    names = {part.lstrip("+-") for part in tokens}
    selected: set[str] = set(DEFAULT_ENABLED) if "all" in names else set()
    for token in tokens:
        _apply_token(selected, token)
    return frozenset(selected)


def enabled_ids(source: object = None) -> frozenset[str]:
    """
    @contract Возвращает множество включённых модулей по Settings, строке или текущим настройкам.
    @pre source — Settings (используется .garant_modules), строка CSV либо None (get_settings()).
    @post frozenset id из MODULE_IDS (см. parse_enabled).
    @param source Settings | str | None.
    @return frozenset[str]
    @belief [INVARIANT] неверный тип source трактуется как пустой список (все включены по умолчанию).
    """
    if source is None:
        from app.config import get_settings  # локальный импорт: избегаем цикла config -> modules

        raw = get_settings().garant_modules
    elif isinstance(source, str):
        raw = source
    else:
        raw = str(getattr(source, "garant_modules", "") or "")
    return parse_enabled(raw)


def module_list(source: object = None) -> list[dict[str, object]]:
    """
    @contract Список модулей для GET /modules: id, title, description, enabled.
    @pre source — Settings | str | None (см. enabled_ids).
    @post Порядок модулей фиксирован (MODULES); enabled вычисляется из source.
    @param source Settings | str | None.
    @return list[dict[str, object]]
    @belief [INVARIANT] список содержит все 12 модулей независимо от того, какие выключены.
    """
    enabled = enabled_ids(source)
    return [
        {
            "id": item.id,
            "title": item.title,
            "description": item.description,
            "enabled": item.id in enabled,
        }
        for item in MODULES
    ]
