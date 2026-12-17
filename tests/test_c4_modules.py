# MODULE: tests.test_c4_modules
# PURPOSE: C4 (REBUILD_MAP_PLAN §2): реестр включаемых модулей (app/core/modules.py) и разбор ENV
#          GARANT_MODULES: MODULES (12), parse_enabled(), enabled_ids(), module_list(), WARN на
#          неизвестный id, интеграция с Settings/ENV (GARANT_MODULES, LEADS_*, MAP_CONTENT_PATH).
# CONTRACT: по умолчанию включены все 12 модулей; ''/'all' -> все; 'none' -> ∅; CSV, '+id'/'-id',
#           'all,-docs'; регистр/пробелы нормализуются; неизвестный id игнорируется с WARN (id в логе
#           безопасный, ≤32 символов); module_list -> 12 элементов фиксированного порядка.
# DEPENDENCIES: app.core.modules, app.config.{Settings,get_settings}
# GRACE-MARKUP: v21.0
"""Реестр модулей и GARANT_MODULES: чистая логика без поднятия приложения."""

from __future__ import annotations

import dataclasses
import logging
from types import SimpleNamespace

import pytest

from app.config import PROJECT_ROOT, Settings, get_settings
from app.core.modules import (
    DEFAULT_ENABLED,
    MODULE_IDS,
    MODULES,
    ModuleInfo,
    enabled_ids,
    module_list,
    parse_enabled,
)

ALL_IDS = ("map", "laws", "docs", "reporting", "kii", "audit", "methodist", "manager", "bots", "ai", "arm", "profile")
ALL_SET = frozenset(ALL_IDS)


def _warn_lines(caplog) -> list[str]:
    """@contract Только WARN-записи логгера garant.core.modules из caplog."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "garant.core.modules" and record.levelno == logging.WARNING
    ]


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    """@contract Сброс lru_cache настроек до и после теста (ENV/кэш не протекают между тестами)."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --- 1. Реестр -------------------------------------------------------------------------
def test_modules_registry_has_12_unique_default_enabled_modules() -> None:
    """
    @contract MODULES: ровно 12 модулей в фиксированном порядке map, laws, docs, reporting, kii, audit,
              methodist, manager, bots, ai, arm, profile; id уникальны; все default_enabled=True;
              title/description — непустые строки; ModuleInfo неизменяем (frozen).
    """
    assert [item.id for item in MODULES] == list(ALL_IDS)
    assert len({item.id for item in MODULES}) == 12
    assert MODULE_IDS == ALL_SET
    assert DEFAULT_ENABLED == ALL_SET
    for item in MODULES:
        assert isinstance(item, ModuleInfo)
        assert item.default_enabled is True
        assert item.title.strip() and item.description.strip()
    assert len({item.title for item in MODULES}) == 12, "заголовки модулей должны различаться"
    with pytest.raises(dataclasses.FrozenInstanceError):
        MODULES[0].id = "hacked"  # type: ignore[misc]


# --- 2. parse_enabled: база ------------------------------------------------------------
@pytest.mark.parametrize("raw", ["", "   ", ",", " , ", "all", "ALL", "All", "all,", " all ", "ALL,"])
def test_parse_enabled_empty_or_all_means_everything(raw: str) -> None:
    """@contract Пусто, только запятые/пробелы и 'all' (любой регистр) -> все 12 модулей (frozenset)."""
    result = parse_enabled(raw)

    assert isinstance(result, frozenset)
    assert result == ALL_SET


@pytest.mark.parametrize("raw", ["none", "NONE", "None", " none ", "none,", " ,none, "])
def test_parse_enabled_none_means_nothing(raw: str) -> None:
    """@contract 'none' (любой регистр/пробелы) -> пустой набор: ни один модуль не включён."""
    assert parse_enabled(raw) == frozenset()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("map", {"map"}),
        ("map,laws", {"map", "laws"}),
        (" Map , Laws ", {"map", "laws"}),
        ("MAP,LAWS,DOCS", {"map", "laws", "docs"}),
        ("docs,docs", {"docs"}),
        ("docs, docs ", {"docs"}),
        ("none,map", {"map"}),
        ("none,+map", {"map"}),
        ("+manager", {"manager"}),
        ("+docs,+map", {"docs", "map"}),
        ("all,-docs", ALL_SET - {"docs"}),
        ("ALL,-DOCS", ALL_SET - {"docs"}),
        ("all,-docs,+docs", ALL_SET),
        ("none,+map,-map", set()),
        ("all,-map,-laws,-docs", ALL_SET - {"map", "laws", "docs"}),
        ("all,all", ALL_SET),
        ("none,none", set()),
        # без 'all'/'none' префикс '-' убирает из пустой базы: описано в docstring parse_enabled
        ("-docs", set()),
        ("map,-map", set()),
    ],
)
def test_parse_enabled_csv_and_prefixes(raw: str, expected: set[str]) -> None:
    """
    @contract CSV/пробелы/регистр/префиксы: перечисление без 'all' включает только перечисленное;
              '+id' добавляет к базе (none/перечисление), '-id' убирает; 'all,-docs' = все кроме docs;
              порядок и дубликаты токенов не важны.
    """
    assert parse_enabled(raw) == frozenset(expected)


# --- 3. parse_enabled: неизвестные id --------------------------------------------------
def test_parse_enabled_unknown_ids_ignored_with_warn(caplog) -> None:
    """
    @contract Неизвестный id не попадает в набор и логируется WARN:
              '[core.modules][parse_enabled][WARN] unknown_module id=<id>'; 'map,bogus-id' -> {'map'};
              опечатка 'bogus' даёт пустой набор (не «все»); 'all,bogus' -> все; 'all,-bogus' -> все.
    @belief [INVARIANT: unknown_ids_ignored] опечатка в GARANT_MODULES не включает несуществующий модуль.
    """
    with caplog.at_level(logging.WARNING, logger="garant.core.modules"):
        assert parse_enabled("map,bogus-id") == frozenset({"map"})
        assert parse_enabled("bogus") == frozenset()
        assert parse_enabled("all,bogus") == ALL_SET
        assert parse_enabled("all,-bogus") == ALL_SET
        assert parse_enabled("none,-bogus") == frozenset()

    warns = _warn_lines(caplog)
    assert len(warns) == 5, warns
    assert all(line.startswith("[core.modules][parse_enabled][WARN] unknown_module id=") for line in warns)
    assert "unknown_module id='bogus-id'" in warns[0]
    assert "unknown_module id='bogus'" in warns[1]
    assert "bogus-id" not in parse_enabled("map,bogus-id")


def test_parse_enabled_unknown_token_log_is_safe(caplog) -> None:
    """
    @contract В лог неизвестного id попадает безопасное представление: управляющие символы вырезаны,
              длина ≤32 символа (длинный токен обрезается), значение не эхом в результат.
    @belief [INVARIANT] произвольный мусор из ENV не ломает лог и не раздувает его.
    """
    long_token = "x" * 60
    with caplog.at_level(logging.WARNING, logger="garant.core.modules"):
        assert parse_enabled(f"map,{long_token},evil\x01\x02id") == frozenset({"map"})

    warns = _warn_lines(caplog)
    assert len(warns) == 2, warns
    assert "unknown_module id='xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'" in warns[0]
    assert long_token not in warns[0], "токен должен обрезаться до 32 символов"
    assert "unknown_module id='evilid'" in warns[1], warns[1]
    assert "\x01" not in warns[1] and "\x02" not in warns[1]


def test_parse_enabled_does_not_warn_for_known_tokens(caplog) -> None:
    """@contract Корректные ENV (пусто, all, none, CSV, +/-) не порождают WARN в логе модулей."""
    with caplog.at_level(logging.WARNING, logger="garant.core.modules"):
        for raw in ("", "all", "none", "map,laws", "all,-docs", "none,+map", "+manager", "-docs"):
            parse_enabled(raw)

    assert _warn_lines(caplog) == []


# --- 4. enabled_ids --------------------------------------------------------------------
def test_enabled_ids_accepts_string_settings_and_other_sources() -> None:
    """
    @contract enabled_ids: строка -> parse_enabled; Settings -> settings.garant_modules;
              иной объект без поля/с None/число -> все модули (как пустой GARANT_MODULES).
    """
    assert enabled_ids("") == ALL_SET
    assert enabled_ids("none") == frozenset()
    assert enabled_ids("map,laws") == frozenset({"map", "laws"})
    assert enabled_ids("all,-docs") == ALL_SET - {"docs"}

    settings = Settings(garant_modules="all,-docs,-manager")
    assert enabled_ids(settings) == ALL_SET - {"docs", "manager"}
    assert enabled_ids(Settings()) == ALL_SET
    assert enabled_ids(SimpleNamespace(garant_modules="none,+map")) == frozenset({"map"})
    assert enabled_ids(SimpleNamespace(garant_modules=None)) == ALL_SET
    assert enabled_ids(object()) == ALL_SET
    assert enabled_ids(5) == ALL_SET
    assert enabled_ids({"garant_modules": "none"}) == ALL_SET, "dict не Settings: читается только атрибут"


def test_enabled_ids_none_reads_current_settings_env(monkeypatch) -> None:
    """
    @contract enabled_ids(None)/enabled_ids() читают get_settings().garant_modules (ENV GARANT_MODULES);
              кэш настроек сбрасывается — смена ENV сразу видна.
    """
    monkeypatch.setenv("GARANT_MODULES", "none")
    get_settings.cache_clear()
    assert enabled_ids(None) == frozenset()
    assert enabled_ids() == frozenset()

    monkeypatch.setenv("GARANT_MODULES", "all,-docs")
    get_settings.cache_clear()
    assert enabled_ids(None) == ALL_SET - {"docs"}

    monkeypatch.setenv("GARANT_MODULES", "")
    get_settings.cache_clear()
    assert enabled_ids(None) == ALL_SET


# --- 5. module_list --------------------------------------------------------------------
def test_module_list_shape_order_and_flags() -> None:
    """
    @contract module_list(source) -> 12 словарей в порядке MODULES, ключи ровно
              {id, title, description, enabled}; enabled по source; новые списки на каждый вызов
              (мутация результата не влияет на следующий вызов).
    """
    items = module_list("")

    assert [item["id"] for item in items] == list(ALL_IDS)
    assert all(set(item) == {"id", "title", "description", "enabled"} for item in items)
    assert all(item["enabled"] is True for item in items)
    assert all(isinstance(item["title"], str) and item["title"] for item in items)
    assert all(isinstance(item["description"], str) and item["description"] for item in items)
    assert [item["title"] for item in items] == [m.title for m in MODULES]

    off = module_list("all,-docs,-manager")
    flags = {item["id"]: item["enabled"] for item in off}
    assert flags["docs"] is False and flags["manager"] is False
    assert sum(1 for value in flags.values() if value) == 10

    assert all(item["enabled"] is False for item in module_list("none"))
    assert [item["id"] for item in module_list("map") if item["enabled"]] == ["map"]
    assert len(module_list("map")) == 12, "список всегда содержит все 12 модулей"

    items[0]["enabled"] = False
    assert module_list("")[0]["enabled"] is True, "module_list отдаёт свежий список"


def test_module_list_reads_env_when_source_none(monkeypatch) -> None:
    """@contract module_list(None) берёт флаги из текущих настроек (ENV GARANT_MODULES=none -> все False)."""
    monkeypatch.setenv("GARANT_MODULES", "none")
    get_settings.cache_clear()

    items = module_list(None)

    assert len(items) == 12 and all(item["enabled"] is False for item in items)


# --- 6. Settings / ENV интеграция ------------------------------------------------------
def test_settings_defaults_for_modules_leads_and_content() -> None:
    """
    @contract Дефолты Settings: garant_modules='', leads_channel='', leads_chat_id='';
              map_content_path указывает на app/content/map_2027.json и файл существует.
    """
    settings = Settings()

    assert settings.garant_modules == ""
    assert settings.leads_channel == "" and settings.leads_chat_id == ""
    assert settings.map_content_path == PROJECT_ROOT / "app" / "content" / "map_2027.json"
    assert settings.map_content_path.is_file()


def test_settings_reads_c4_env_vars(monkeypatch) -> None:
    """
    @contract ENV GARANT_MODULES/LEADS_CHANNEL/LEADS_CHAT_ID/MAP_CONTENT_PATH читаются в Settings;
              относительный MAP_CONTENT_PATH разрешается от корня проекта.
    """
    monkeypatch.setenv("GARANT_MODULES", "all,-docs")
    monkeypatch.setenv("LEADS_CHANNEL", "max")
    monkeypatch.setenv("LEADS_CHAT_ID", "123456789")
    monkeypatch.setenv("MAP_CONTENT_PATH", "app/content/map_2027.json")
    get_settings.cache_clear()

    settings = get_settings()

    assert settings.garant_modules == "all,-docs"
    assert enabled_ids(settings) == ALL_SET - {"docs"}
    assert settings.leads_channel == "max"
    assert settings.leads_chat_id == "123456789"
    assert settings.map_content_path == PROJECT_ROOT / "app" / "content" / "map_2027.json"
    assert settings.map_content_path.is_absolute()
