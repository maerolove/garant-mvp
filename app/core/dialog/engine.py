# MODULE: core.dialog.engine
# PURPOSE: FSM диалога (start -> consent -> inn -> questions -> build -> done), независимый от канала.
# CONTRACT: DialogEngine.handle_text(session, text, has_consent, org, answers) -> DialogResult;
#           движок НЕ знает про MAX/WebUI, не пишет в БД и не отправляет сообщения —
#           он вычисляет целевое состояние, тексты ответа и намерения (согласие, организация, ответы).
#           Внешний мир доступен только через инъекции Enricher (ИНН).
# DEPENDENCIES: json (сценарий), app.db.repositories.Session (чтение state),
#               app.core.enrich.{models,inn,service}, app.core.pii_guard
# GRACE-MARKUP: v21.0
"""Движок состояний диалога. B4: согласие -> ИНН -> анкета (10+ вопросов) -> сборка (заглушка)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Final, Mapping

from app.core.enrich.inn import inn_reject_reason, normalize_inn, validate_inn_strict
from app.core.enrich.models import STATUS_DISABLED, STATUS_NOT_FOUND, EnrichResult, OrgPublic
from app.core.enrich.service import Enricher
from app.core.log import block, get_logger
from app.core.pii_guard import MAX_FREE_TEXT, labels as pii_labels, normalize_text, safe_text, scan
from app.core.profile.service import ProfileCard
from app.db.repositories import Session

_LOG = get_logger("core.dialog.engine")

STATES: Final[tuple[str, ...]] = (
    "start",
    "consent",
    "profile_menu",
    "inn",
    "questions",
    "build",
    "done",
)
_REQUIRED_TEXTS: Final[tuple[str, ...]] = (
    "welcome",
    "consent",
    "consent_repeat",
    "reset",
    "inn_prompt",
    "inn_invalid",
    "inn_found",
    "inn_not_found",
    "inn_unavailable",
    "manual_prompt",
    "manual_saved",
    "org_change",
    "question_prompt",
    "question_options",
    "question_footer_back",
    "question_footer_skip",
    "question_invalid",
    "question_note",
    "pii_rejected",
    "back_done",
    "back_empty",
    "summary",
    "summary_hint",
    "summary_line",
    "summary_docs_unknown",
    "summary_skipped",
    "summary_ephemeral",
    "build_started",
    "build_repeat",
    "not_implemented",
    "profile_found",
    "profile_update_hint",
    "profile_card",
    "profile_absent",
    "export_ready",
    "export_failed",
    "import_prompt",
    "import_code_prompt",
    "import_bad_code",
    "import_exhausted",
    "import_diff",
    "import_no_changes",
    "import_applied",
    "import_conflict",
    "import_cancelled",
    "import_error",
    "delete_confirm",
    "delete_done",
    "delete_absent",
)
_TOKEN_GROUPS: Final[tuple[str, ...]] = ("confirm_tokens", "change_tokens", "manual_tokens")
_PROFILE_TOKEN_GROUPS: Final[tuple[str, ...]] = (
    "continue_tokens",
    "update_tokens",
    "restart_tokens",
    "yes_tokens",
    "no_tokens",
)
_QUESTIONS_TOKEN_GROUPS: Final[tuple[str, ...]] = ("back_tokens", "confirm_tokens", "skip_tokens")
_QUESTION_TYPES: Final[tuple[str, ...]] = ("choice", "text", "email")
_MIN_ORG_NAME_LEN: Final[int] = 2
_MAX_ORG_NAME_LEN: Final[int] = 200
SKIP_PLACEHOLDER: Final[str] = "-"
EPHEMERAL_PLACEHOLDER: Final[str] = "__ephemeral__"
_EMAIL_RE: Final[re.Pattern[str]] = re.compile(r"^[\w.+-]+@[\w-]+(?:\.[\w-]+)+$")
REASON_CHOICE: Final[str] = "выберите вариант номером или названием"
REASON_TEXT: Final[str] = "нужен текст до {limit} символов"
REASON_TOO_LONG: Final[str] = "слишком длинно: {length} символов, максимум {limit}"
REASON_EMAIL: Final[str] = "нужен корректный e-mail или «пропустить»"


class _SafeDict(dict):
    """@contract Словарь подстановок: отсутствующий плейсхолдер превращается в пустую строку."""

    def __missing__(self, key: str) -> str:  # noqa: D105 — тривиальная реализация
        return ""


@dataclass(frozen=True, slots=True)
class Option:
    """
    @class Option
    @contract Вариант ответа на кнопочный вопрос: код, подпись и опциональная заметка.
    @dependencies нет
    @grace-markup v21.0
    """

    value: str
    label: str
    note: str = ""


@dataclass(frozen=True, slots=True)
class Question:
    """
    @class Question
    @contract Вопрос анкеты: id (ключ answers_json), тип, текст, варианты, условие показа.
    @dependencies Option
    @grace-markup v21.0
    """

    id: str
    type: str
    text: str
    summary: str
    options: tuple[Option, ...] = ()
    when: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    optional: bool = False
    ephemeral: bool = False
    max_len: int = MAX_FREE_TEXT


@dataclass(frozen=True, slots=True)
class QuestionsSpec:
    """
    @class QuestionsSpec
    @contract Декларативная анкета: список вопросов, служебные токены, карта комплектов и подписи ПДн.
    @dependencies Question
    @grace-markup v21.0
    """

    items: tuple[Question, ...]
    back_tokens: frozenset[str]
    confirm_tokens: frozenset[str]
    skip_tokens: frozenset[str]
    max_free_text: int
    docset: Mapping[str, Mapping[str, str]]
    pii_labels: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class ProfileSpec:
    """
    @class ProfileSpec
    @contract Токены меню профиля: продолжить/обновить/заново и да/нет для подтверждений.
    @dependencies нет
    @grace-markup v21.0
    """

    continue_tokens: frozenset[str]
    update_tokens: frozenset[str]
    restart_tokens: frozenset[str]
    yes_tokens: frozenset[str]
    no_tokens: frozenset[str]


@dataclass(frozen=True, slots=True)
class Scenario:
    """
    @class Scenario
    @contract Неизменяемый декларативный сценарий: тексты, версия согласия, токены шагов и анкета.
    @dependencies app/scenarios/*.json
    @grace-markup v21.0
    """

    name: str
    version: str
    package: str
    consent_version: str
    accept_tokens: frozenset[str]
    confirm_tokens: frozenset[str]
    change_tokens: frozenset[str]
    manual_tokens: frozenset[str]
    questions: QuestionsSpec
    profile: ProfileSpec
    texts: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class OrgUpdate:
    """
    @class OrgUpdate
    @contract Намерение движка по организации сессии: сохранить, подтвердить или очистить.
    @dependencies OrgPublic
    @grace-markup v21.0
    """

    action: str  # "save" | "confirm" | "clear"
    org: OrgPublic | None = None


@dataclass(frozen=True, slots=True)
class DialogResult:
    """
    @class DialogResult
    @contract Намерение движка: состояние, ответы, согласие, организация и правки анкеты.
    @dependencies OrgUpdate
    @grace-markup v21.0
    """

    state: str
    replies: tuple[str, ...]
    record_consent: bool = False
    clear_answers: bool = False
    org_update: OrgUpdate | None = None
    answers_set: Mapping[str, str] | None = None
    answers_unset: tuple[str, ...] = ()
    answers_replace: Mapping[str, str] | None = None
    profile_save: bool = False


def _command_token(text: str) -> str:
    """
    @contract Выделяет командный токен из текста сообщения.
    @pre text — произвольная строка (может быть пустой).
    @post Берётся первое слово в нижнем регистре; суффикс `@bot` отбрасывается.
    @param text Текст сообщения.
    @return str (пустая строка, если текста нет)
    @belief [INVARIANT] `/starter` не считается `/start`: сравнение идёт по целому токену.
    """
    stripped = text.strip()
    if not stripped:
        return ""
    first = stripped.split()[0].lower()
    return first.split("@", 1)[0]


def _normalized(text: str) -> str:
    """@contract Нижний регистр + схлопнутые пробелы (для сравнения с токенами и подписями)."""
    return " ".join(str(text or "").lower().split())


def _options(raw: object) -> tuple[Option, ...]:
    """
    @contract Разбирает варианты ответа вопроса в порядке сценария.
    @pre raw — значение поля options из JSON (list | None).
    @post Отсутствующее/пустое поле -> пустой кортеж; иначе — кортеж Option без дублей value.
    @param raw Значение поля options.
    @return tuple[Option, ...]
    @throws ValueError если элемент не объект, value/label пустые или value дублируются.
    @belief [INVARIANT] порядок вариантов = порядок в JSON (нумерация 1..N в подсказке).
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("scenario question options must be a list")
    options: list[Option] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"scenario question option #{index} must be an object")
        value = str(item.get("value", "")).strip()
        label = str(item.get("label", "")).strip()
        if not value or not label:
            raise ValueError(f"scenario question option #{index} requires non-empty value and label")
        if value in seen:
            raise ValueError(f"scenario question option value is duplicated: {value!r}")
        seen.add(value)
        options.append(Option(value=value, label=label, note=str(item.get("note", "") or "").strip()))
    return tuple(options)


def _when(raw: object) -> Mapping[str, tuple[str, ...]]:
    """
    @contract Разбирает условие показа вопроса (ветвление анкеты).
    @pre raw — значение поля when из JSON (dict | None).
    @post None/пусто -> {}; иначе неизменяемая карта «id вопроса -> допустимые значения».
    @param raw Значение поля when.
    @return Mapping[str, tuple[str, ...]]
    @throws ValueError если ключ пустой, значение не непустой список строк или есть дубли.
    @belief [INVARIANT] вопрос виден, только если по всем ключам answers[key] входит в values.
    """
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, dict):
        raise ValueError("scenario question when must be an object")
    when: dict[str, tuple[str, ...]] = {}
    for key, values in raw.items():
        name = str(key).strip()
        if not name:
            raise ValueError("scenario question when key must be a non-empty string")
        if not isinstance(values, list) or not values:
            raise ValueError(f"scenario question when[{name}] must be a non-empty list")
        cleaned: list[str] = []
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"scenario question when[{name}] values must be non-empty strings")
            text = value.strip()
            if text in cleaned:
                raise ValueError(f"scenario question when[{name}] has duplicate value {text!r}")
            cleaned.append(text)
        when[name] = tuple(cleaned)
    return MappingProxyType(when)


def _looks_like_org_name(text: str) -> bool:
    """
    @pre text — произвольная строка.
    @post True для строки 2..200 символов с хотя бы одной буквой, не начинающейся с '/'.
    @param text Ввод пользователя.
    @return bool
    @belief [INVARIANT] команды (`/start`, `/reset`) названием организации не считаются.
    """
    value = text.strip()
    if not (_MIN_ORG_NAME_LEN <= len(value) <= _MAX_ORG_NAME_LEN):
        return False
    if value.startswith("/"):
        return False
    return any(char.isalpha() for char in value)


class DialogEngine:
    """
    @class DialogEngine
    @contract Переход состояний диалога; одинаковый вход и одинаковые внешние ответы дают
              одинаковый результат. Персистентность и транспорт — у внешнего слоя (router/API).
    @dependencies Scenario, Enricher (опционально)
    @grace-markup v21.0
    """

    def __init__(self, scenario: Scenario, enricher: Enricher | None = None) -> None:
        self._scenario = scenario
        self._enricher = enricher

    # --- загрузка сценария ------------------------------------------------
    @classmethod
    def load(cls, path: Path, enricher: Enricher | None = None) -> "DialogEngine":
        """
        @contract Загружает и валидирует JSON-сценарий (тексты, согласие, ИНН, анкета).
        @pre Файл существует и является корректным JSON-объектом.
        @post Движок содержит все обязательные тексты, версию согласия, токены и вопросы анкеты.
        @param path Путь к JSON-сценарию (SCENARIO_PATH).
        @param enricher Обогащение по ИНН (None = шаг ИНН деградирует в ручной ввод).
        @return DialogEngine
        @throws FileNotFoundError если файл отсутствует (fail loud, без «тихого» дефолта).
        @throws ValueError если структура/тексты/токены/вопросы сценария неполные.
        @belief [INVARIANT] тексты и вопросы берутся только из сценария — в Python их нет.
        """
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("scenario root must be an object")
        sections = cls._sections(raw)
        texts_raw = sections["texts"]
        missing = [key for key in _REQUIRED_TEXTS if not str(texts_raw.get(key, "")).strip()]
        if missing:
            raise ValueError(f"scenario texts are missing: {missing}")
        inn_groups = cls._token_groups(sections["inn"], _TOKEN_GROUPS, "inn")
        questions = cls._questions_spec(sections["questions"])
        profile_groups = cls._token_groups(sections["profile"], _PROFILE_TOKEN_GROUPS, "profile")
        scenario = Scenario(
            name=str(raw.get("scenario", "unnamed")),
            version=str(raw.get("version", "")),
            package=str(raw.get("package", "152_ord")),
            consent_version=cls._consent_version(sections["consent"]),
            accept_tokens=frozenset(
                str(token).strip().lower() for token in sections["consent"].get("accept_tokens", [])
            ),
            confirm_tokens=inn_groups["confirm_tokens"],
            change_tokens=inn_groups["change_tokens"],
            manual_tokens=inn_groups["manual_tokens"],
            questions=questions,
            profile=ProfileSpec(
                continue_tokens=profile_groups["continue_tokens"],
                update_tokens=profile_groups["update_tokens"],
                restart_tokens=profile_groups["restart_tokens"],
                yes_tokens=profile_groups["yes_tokens"],
                no_tokens=profile_groups["no_tokens"],
            ),
            texts=MappingProxyType({key: str(value) for key, value in texts_raw.items()}),
        )
        _LOG.info(
            block(
                "core.dialog.engine",
                "load",
                "END",
                f"scenario={scenario.name} version={scenario.version} consent={scenario.consent_version} "
                f"questions={len(questions.items)}",
            )
        )
        return cls(scenario, enricher)

    @staticmethod
    def _sections(raw: dict[str, object]) -> dict[str, dict[str, object]]:
        """
        @contract Проверяет и возвращает обязательные разделы сценария.
        @pre raw — JSON-объект сценария.
        @post Для каждого раздела гарантирован dict.
        @param raw Разобранный JSON.
        @return dict с ключами texts/consent/inn/questions.
        @throws ValueError если какой-либо раздел отсутствует или имеет неверный тип.
        @belief [INVARIANT] сценарий без текстов/согласия/ИНН/анкеты не загружается.
        """
        names = ("texts", "consent", "inn", "questions", "profile")
        sections = {name: raw.get(name) for name in names}
        broken = [name for name, value in sections.items() if not isinstance(value, dict)]
        if broken:
            raise ValueError(f"scenario sections must be objects: {broken}")
        return {name: value for name, value in sections.items()}  # type: ignore[misc]

    @staticmethod
    def _consent_version(consent_raw: dict[str, object]) -> str:
        """
        @contract Возвращает непустую версию текста согласия.
        @pre consent_raw — раздел consent сценария.
        @post Значение обрезано по краям.
        @param consent_raw Раздел consent.
        @return str
        @throws ValueError если версия не задана (нельзя менять текст без смены версии).
        @belief [INVARIANT] версия согласия пишется в consents и должна быть неизменной.
        """
        version = str(consent_raw.get("version", "")).strip()
        if not version:
            raise ValueError("scenario consent.version is required")
        return version

    @staticmethod
    def _token_groups(
        section: dict[str, object],
        groups: tuple[str, ...],
        label: str,
    ) -> dict[str, frozenset[str]]:
        """
        @contract Проверяет и нормализует группы токенов раздела сценария.
        @pre section — раздел сценария; groups — имена обязательных групп.
        @post Каждая группа — непустой frozenset в нижнем регистре.
        @param section Раздел сценария (inn/questions).
        @param groups Имена групп.
        @param label Имя раздела для сообщения об ошибке.
        @return dict[str, frozenset[str]]
        @throws ValueError если группа отсутствует, пуста или имеет неверный тип.
        @belief [INVARIANT] пустые токены не попадают в набор (пустой ввод не считается командой).
        """
        result: dict[str, frozenset[str]] = {}
        for group in groups:
            tokens = section.get(group)
            if not isinstance(tokens, list) or not tokens:
                raise ValueError(f"scenario {label}.{group} must be a non-empty list")
            result[group] = frozenset(str(token).strip().lower() for token in tokens if str(token).strip())
        return result

    @classmethod
    def _questions_spec(cls, raw: dict[str, object]) -> QuestionsSpec:
        """
        @contract Разбирает раздел questions в типизированный QuestionsSpec.
        @pre raw — раздел questions сценария.
        @post Вопросы валидированы: уникальные id, известные типы, непустые подписи и варианты.
        @param raw Раздел questions.
        @return QuestionsSpec
        @throws ValueError при нарушении структуры анкеты.
        @belief [INVARIANT] id вопросов уникальны и годятся как ключи answers_json.
        """
        items_raw = raw.get("items")
        if not isinstance(items_raw, list) or not items_raw:
            raise ValueError("scenario questions.items must be a non-empty list")
        items = tuple(cls._question(item) for item in items_raw if isinstance(item, dict))
        if len({item.id for item in items}) != len(items):
            raise ValueError("scenario questions.items contain duplicate ids")
        tokens = cls._token_groups(raw, _QUESTIONS_TOKEN_GROUPS, "questions")
        return QuestionsSpec(
            items=items,
            back_tokens=tokens["back_tokens"],
            confirm_tokens=tokens["confirm_tokens"],
            skip_tokens=tokens["skip_tokens"],
            max_free_text=int(raw.get("max_free_text", MAX_FREE_TEXT)),
            docset=cls._docset_spec(raw.get("docset")),
            pii_labels=cls._labels_spec(raw.get("pii_labels")),
        )

    @staticmethod
    def _docset_spec(raw: object) -> Mapping[str, Mapping[str, str]]:
        """
        @contract Нормализует карту «тип организации -> комплект документов».
        @pre raw может быть None/не-dict (тогда карта пустая).
        @post Возвращает неизменяемую вложенную карту строк.
        @param raw Значение поля docset.
        @return Mapping[str, Mapping[str, str]]
        @belief [INVARIANT] битый docset не роняет загрузку сценария.
        """
        if not isinstance(raw, dict):
            return MappingProxyType({})
        return MappingProxyType(
            {
                str(key): MappingProxyType({str(k): str(v) for k, v in value.items()})
                for key, value in raw.items()
                if isinstance(value, dict)
            }
        )

    @staticmethod
    def _labels_spec(raw: object) -> Mapping[str, str]:
        """
        @contract Нормализует подписи категорий ПДн для сообщений пользователю.
        @pre raw может быть None/не-dict.
        @post Возвращает неизменяемую карту строк.
        @param raw Значение поля pii_labels.
        @return Mapping[str, str]
        @belief [INVARIANT] подписи — только статические строки сценария, без данных пользователя.
        """
        if not isinstance(raw, dict):
            return MappingProxyType({})
        return MappingProxyType({str(key): str(value) for key, value in raw.items()})

    @staticmethod
    def _question(raw: dict[str, object]) -> Question:
        """
        @contract Разбирает один вопрос анкеты.
        @pre raw — объект вопроса с id/type/text; choice требует options.
        @post Возвращает валидированный Question; неизвестные поля отбрасываются.
        @param raw Объект вопроса из JSON.
        @return Question
        @throws ValueError если тип неизвестен, id пустой или у choice нет вариантов.
        @belief [INVARIANT] id ограничен [a-z0-9_], чтобы не ломать allowlist ключей answers_json.
        """
        question_id = str(raw.get("id", "")).strip()
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", question_id):
            raise ValueError(f"scenario question id is invalid: {question_id!r}")
        qtype = str(raw.get("type", "choice")).strip().lower()
        if qtype not in _QUESTION_TYPES:
            raise ValueError(f"scenario question {question_id}: unknown type {qtype}")
        options = _options(raw.get("options"))
        if qtype == "choice" and not options:
            raise ValueError(f"scenario question {question_id}: choice requires options")
        return Question(
            id=question_id,
            type=qtype,
            text=str(raw.get("text", "")).strip(),
            summary=str(raw.get("summary", "")).strip() or question_id,
            options=options,
            when=_when(raw.get("when")),
            optional=bool(raw.get("optional", False)),
            ephemeral=bool(raw.get("ephemeral", False)),
            max_len=int(raw.get("max_len", MAX_FREE_TEXT)),
        )

    # --- свойства ---------------------------------------------------------
    @property
    def consent_version(self) -> str:
        """@contract Версия действующего текста согласия (гейт и таблица consents)."""
        return self._scenario.consent_version

    @property
    def has_enricher(self) -> bool:
        """@contract True, если обогащение по ИНН подключено (диагностика/readyz)."""
        return self._enricher is not None

    @property
    def package(self) -> str:
        """@contract Код пакета документов (152_ord) — используется на шаге сборки."""
        return self._scenario.package

    @property
    def question_count(self) -> int:
        """@contract Общее число вопросов в сценарии (диагностика/readyz)."""
        return len(self._scenario.questions.items)

    def text(self, key: str) -> str:
        """
        @contract Возвращает текст сценария по ключу.
        @pre key присутствует в сценарии (проверяется при load()).
        @post Текст не модифицируется.
        @param key Ключ текста.
        @return str
        @throws KeyError если ключа нет.
        @belief [PRECONDITION] набор ключей фиксирован _REQUIRED_TEXTS.
        """
        return self._scenario.texts[key]

    def _format(self, key: str, **values: str) -> str:
        """
        @contract Подставляет значения в текст сценария.
        @pre key существует; отсутствующие значения превращаются в пустую строку.
        @post Ошибка форматирования не роняет диалог (возвращается исходный шаблон).
        @param key Ключ текста.
        @param values Подстановки.
        @return str
        @belief [INVARIANT] в ответы не подставляются ПДн: только публичные данные и подписи.
        """
        template = self.text(key)
        try:
            return template.format_map(_SafeDict(values))
        except (ValueError, IndexError, KeyError):
            _LOG.warning(block("core.dialog.engine", "_format", "ERROR", f"template broken: {key}"))
            return template

    # --- главный вход ------------------------------------------------------
    async def handle_text(
        self,
        session: Session,
        text: str,
        *,
        has_consent: bool,
        org: OrgPublic | None = None,
        answers: Mapping[str, str] | None = None,
        profile: ProfileCard | None = None,
    ) -> DialogResult:
        """
        @contract Вычисляет переход FSM по тексту, согласию, организации и ответам анкеты.
        @pre session.state — одно из STATES; text — полученный текст (может быть пустым).
        @post /start -> 'consent' с очисткой; /reset -> 'start' с очисткой; без согласия —
              повтор согласия; 'inn' — организация; 'questions' — анкета; 'build' — идемпотентная заглушка.
        @param session Снимок сессии (используется только state).
        @param text Текст сообщения пользователя (не логируется и не сохраняется).
        @param has_consent Флаг из consents, посчитанный вызывающим слоем.
        @param org Организация сессии из org_profiles (None, если ещё не выбрана).
        @param answers Текущие ответы анкеты (только allowlist-ключи вопросов сценария).
        @return DialogResult
        @throws ValueError если session.state неизвестен.
        @belief [INVARIANT: consent_gate] без записи в consents шаг 'inn' недостижим.
        @belief [INVARIANT] в answers_json пишутся только id вопросов сценария.
        """
        if session.state not in STATES:
            raise ValueError(f"unknown session state: {session.state}")
        command = _command_token(text)
        if command == "/start":
            return self._on_start(profile, has_consent=has_consent)
        if command == "/reset":
            return self._on_reset()
        if not has_consent:
            return self._on_consent_expected(session, text.strip().lower())
        known = self._known_answers(answers)
        return await self._on_after_consent(session, text, org, known, profile)

    # --- шаги FSM ---------------------------------------------------------
    def _on_start(self, profile: ProfileCard | None = None, *, has_consent: bool) -> DialogResult:
        """
        @contract /start: приветствие + согласие либо меню профиля для вернувшегося клиента.
        @pre session.state — любое известное состояние.
        @post Без профиля или без согласия — прежний гейт согласия (state='consent').
              С профилем и принятым согласием — меню «продолжить/обновить/заново» (state='profile_menu').
              Во всех случаях ответы сессии очищаются (профиль хранится отдельно).
        @param profile Профиль чата (None при первом входе).
        @param has_consent Принято ли согласие в этой сессии.
        @return DialogResult
        @belief [INVARIANT] вернувшемуся клиенту не показывают согласие повторно.
        @belief [INVARIANT: profile_hint] подсказка профиля не раскрывает ПДн (только название/версию).
        """
        if profile is not None and has_consent:
            _LOG.info(
                block("core.dialog.engine", "_on_start", "DECISION", f"state=consent menu v={profile.version}")
            )
            return DialogResult(
                state="consent",
                replies=(
                    self.text("welcome"),
                    self._format("profile_found", **self._profile_fields(profile)),
                ),
                clear_answers=True,
            )
        _LOG.info(block("core.dialog.engine", "_on_start", "DECISION", "state=consent"))
        return DialogResult(
            state="consent",
            replies=(self.text("welcome"), self.text("consent")),
            clear_answers=True,
        )

    @staticmethod
    def _profile_fields(profile: ProfileCard) -> dict[str, str]:
        """
        @contract Подстановки карточки профиля для текстов сценария.
        @pre profile — карточка из сервиса профиля.
        @post Возвращает только публичные поля (название/ИНН/версия/дата/комплект).
        @param profile Карточка профиля.
        @return dict[str, str]
        @belief [INVARIANT] chat_ref и внутренние идентификаторы наружу не попадают.
        """
        return {
            "name": profile.name,
            "inn": profile.inn or "________",
            "version": str(profile.version),
            "date": profile.updated_at[:10],
            "docs": ", ".join(profile.docset) if profile.docset else "________",
        }

    def _on_profile_menu(
        self,
        text: str,
        profile: ProfileCard,
        answers: Mapping[str, str],
    ) -> DialogResult:
        """
        @contract Меню вернувшегося клиента: продолжить / обновить / начать заново.
        @pre state == 'profile_menu', профиль существует.
        @post «продолжить» -> анкета с ответами профиля; «обновить» -> сводка профиля с подсказкой;
              «заново» -> state='inn' с очисткой ответов; иное -> повтор меню.
        @param text Ввод пользователя.
        @param profile Профиль чата.
        @param answers Текущие ответы сессии (после /start пусты).
        @return DialogResult
        @belief [INVARIANT: no_reask] сохранённые ответы не переспрашиваются.
        """
        tokens = self._scenario.profile
        normalized = _normalized(text)
        saved = self._known_answers(profile.answers)
        restore = self._profile_org(profile)
        restore_update = OrgUpdate(action="save", org=restore) if restore is not None else None
        if normalized in tokens.restart_tokens:
            _LOG.info(block("core.dialog.engine", "_on_profile_menu", "DECISION", "restart"))
            return DialogResult(state="inn", replies=(self.text("inn_prompt"),), clear_answers=True)
        if normalized in tokens.update_tokens:
            _LOG.info(block("core.dialog.engine", "_on_profile_menu", "DECISION", "update"))
            result = self._enter_questions(saved)
            return DialogResult(
                state=result.state,
                replies=(self.text("profile_update_hint"), *result.replies),
                answers_replace=saved,
                org_update=restore_update,
            )
        if normalized in tokens.continue_tokens:
            _LOG.info(block("core.dialog.engine", "_on_profile_menu", "DECISION", "continue"))
            result = self._enter_questions(saved)
            return DialogResult(
                state=result.state,
                replies=result.replies,
                answers_replace=saved,
                org_update=restore_update,
            )
        return DialogResult(
            state="profile_menu",
            replies=(self._format("profile_found", **self._profile_fields(profile)),),
        )

    @staticmethod
    def _profile_org(profile: ProfileCard) -> OrgPublic | None:
        """
        @contract Восстанавливает публичные реквизиты организации из сохранённого профиля.
        @pre profile.org — словарь публичных полей из client_profiles.org_json.
        @post OrgPublic с allowlist-полями либо None, если реквизитов нет.
        @param profile Карточка профиля.
        @return OrgPublic | None
        @belief [INVARIANT] /start чистит org_profiles, поэтому продолжение из профиля
                обязано вернуть организацию в сессию (иначе сборка комплекта упадёт без ORG).
        """
        allowed = set(OrgPublic.__dataclass_fields__)
        values = {str(key): str(value) for key, value in (profile.org or {}).items() if str(key) in allowed}
        return OrgPublic(**values) if values else None

    @property
    def profile_tokens(self) -> ProfileSpec:
        """@contract Токены меню профиля (используются канальным слоем для yes/no)."""
        return self._scenario.profile

    def docset_snapshot(self, answers: Mapping[str, str]) -> tuple[str, ...]:
        """
        @contract Состав комплекта для сохранения в профиле.
        @pre answers — allowlist-ответы.
        @post Возвращает кортеж меток: пакет и комплект по типу организации.
        @param answers Ответы анкеты.
        @return tuple[str, ...]
        @belief [INVARIANT] профиль хранит ровно то, что показано пользователю в сводке.
        """
        return (self._scenario.package, self._docset(answers))

    def current_item(self, answers: Mapping[str, str]) -> tuple[Question | None, tuple[Question, ...]]:
        """
        @contract Текущий неотвеченный видимый вопрос анкеты и весь видимый список.
        @pre answers — allowlist-ответы (посторонние ключи игнорируются).
        @post (Question, items) либо (None, items), если все видимые вопросы отвечены.
        @param answers Ответы анкеты.
        @return tuple[Question | None, tuple[Question, ...]]
        @belief [INVARIANT] используется UI-слоем для кнопок; логика та же, что в FSM.
        """
        known = self._known_answers(answers)
        items = self._visible(known)
        return self._current(items, known), items

    def render_step(self, answers: Mapping[str, str]) -> tuple[str, str, Question | None]:
        """
        @contract Текущий шаг анкеты в виде ("question"|"summary", текст, вопрос|None).
        @pre answers — allowlist-ответы; согласие и организация уже подтверждены.
        @post Для вопроса возвращает текст prompt и Question; для заполненной анкеты — текст сводки.
        @param answers Ответы анкеты.
        @return tuple[str, str, Question | None]
        @belief [INVARIANT] кнопка «Подготовить комплект» показывает тот же шаг, что и обычный ввод.
        """
        known = self._known_answers(answers)
        items = self._visible(known)
        current = self._current(items, known)
        if current is None:
            return "summary", self._summary(known, items).replies[0], None
        return "question", self._prompt(current, items), current

    def _on_reset(self) -> DialogResult:
        """@contract /reset: сброс в 'start' с очисткой ответов и организации (согласие сохраняется)."""
        _LOG.info(block("core.dialog.engine", "_on_reset", "DECISION", "state=start"))
        return DialogResult(state="start", replies=(self.text("reset"),), clear_answers=True)

    def _on_consent_expected(self, session: Session, command: str) -> DialogResult:
        """@contract Гейт согласия: принимает токен только в состоянии 'consent', иначе повторяет текст."""
        accepted = session.state == "consent" and command in self._scenario.accept_tokens
        if accepted:
            _LOG.info(block("core.dialog.engine", "_on_consent_expected", "DECISION", "consent=accepted"))
            return DialogResult(
                state="inn",
                replies=(self.text("inn_prompt"),),
                record_consent=True,
            )
        _LOG.info(block("core.dialog.engine", "_on_consent_expected", "SKIP", "consent=missing"))
        return DialogResult(state="consent", replies=(self.text("consent_repeat"),))

    async def _on_after_consent(
        self,
        session: Session,
        text: str,
        org: OrgPublic | None,
        answers: Mapping[str, str],
        profile: ProfileCard | None = None,
    ) -> DialogResult:
        """
        @contract Маршрутизирует шаг после согласия по текущему состоянию.
        @pre has_consent=True.
        @post 'profile_menu' -> меню профиля; 'start'/'consent' -> 'inn'; 'inn' -> организация;
              'questions' -> анкета; 'build' -> идемпотентная заглушка; прочее -> not_implemented.
        @return DialogResult
        @belief [INVARIANT: no_silent_reset] неизвестный текст не сбрасывает состояние назад.
        @belief [INVARIANT: build_idempotent] повторное «подтвердить» не запускает сборку дважды.
        """
        if session.state == "profile_menu" and profile is not None:
            return self._on_profile_menu(text, profile, answers)
        if session.state in ("start", "consent"):
            tokens = self._scenario.profile
            if profile is not None and _normalized(text) in (
                tokens.continue_tokens | tokens.update_tokens | tokens.restart_tokens
            ):
                return self._on_profile_menu(text, profile, answers)
            return DialogResult(state="inn", replies=(self.text("inn_prompt"),))
        if session.state == "inn":
            return await self._on_inn(text, org, answers)
        if session.state == "questions":
            return self._on_questions(text, answers)
        if session.state == "build":
            return DialogResult(state="build", replies=(self.text("build_repeat"),))
        return DialogResult(state=session.state, replies=(self.text("not_implemented"),))

    async def _on_inn(self, text: str, org: OrgPublic | None, answers: Mapping[str, str]) -> DialogResult:
        """
        @contract Шаг ИНН: подтверждение/смена организации, ввод ИНН или названия вручную.
        @pre has_consent=True, session.state == 'inn'.
        @post До подтверждения состояние 'inn'; после подтверждения — 'questions' с первым вопросом.
        @param text Ввод пользователя.
        @param org Организация сессии (ожидающая подтверждения) или None.
        @param answers Текущие ответы анкеты (для входа в анкету).
        @return DialogResult
        @belief [INVARIANT: no_partial_state] без подтверждения state не переходит в 'questions'.
        @belief [INVARIANT] для невалидного ИНН возвращается причина без эха введённых цифр.
        """
        normalized = text.strip().lower()
        if org is not None:
            if normalized in self._scenario.confirm_tokens:
                _LOG.info(block("core.dialog.engine", "_on_inn", "DECISION", "org=confirmed"))
                return self._enter_questions(answers, org_update=OrgUpdate(action="confirm"))
            if normalized in self._scenario.change_tokens:
                _LOG.info(block("core.dialog.engine", "_on_inn", "DECISION", "org=changed"))
                return DialogResult(
                    state="inn",
                    replies=(self.text("org_change"),),
                    org_update=OrgUpdate(action="clear"),
                )

        if normalized in self._scenario.manual_tokens:
            return DialogResult(state="inn", replies=(self.text("manual_prompt"),))

        raw = text.strip()
        # D2: цифровые ПДн с разделителями («123-456-789 00», «4510 123456») отсекаются
        # ДО ветки ИНН, иначе пользователь видит ошибку формата ИНН вместо просьбы убрать ПДн.
        # Чистые цифры без разделителей — кандидат в ИНН (публичные данные), их не блокируем.
        if not raw.isdigit():
            rules = scan(raw)
            if rules:
                _LOG.info(block("core.dialog.engine", "_on_inn", "BLOCK", f"pii={','.join(rules)}"))
                kinds = pii_labels(rules, dict(self._scenario.questions.pii_labels))
                return DialogResult(state="inn", replies=(self._format("pii_rejected", kinds=kinds),))

        candidate = normalize_inn(text)
        if candidate.isdigit():
            if not validate_inn_strict(candidate):
                reason = inn_reject_reason(candidate)
                return DialogResult(state="inn", replies=(self._format("inn_invalid", reason=reason),))
            return await self._on_lookup(candidate)

        return self._on_manual_org(text)

    def _on_manual_org(self, text: str) -> DialogResult:
        """
        @contract Ручной ввод названия организации с защитой от ПДн.
        @pre session.state == 'inn', ввод не является цифрами/командой.
        @post При найденных ПДн ввод НЕ сохраняется, состояние остаётся 'inn'.
        @param text Ввод пользователя.
        @return DialogResult
        @belief [INVARIANT: no_pii] ручное название не попадает в БД, если похоже на ПДн.
        """
        value, rules = safe_text(text, max_len=_MAX_ORG_NAME_LEN)
        if rules:
            _LOG.info(block("core.dialog.engine", "_on_manual_org", "BLOCK", f"pii={','.join(rules)}"))
            kinds = pii_labels(rules, dict(self._scenario.questions.pii_labels))
            return DialogResult(
                state="inn",
                replies=(self._format("pii_rejected", kinds=kinds),),
            )
        normalized = normalize_text(text)
        if len(normalized) > _MAX_ORG_NAME_LEN:
            reason = REASON_TOO_LONG.format(length=len(normalized), limit=_MAX_ORG_NAME_LEN)
            return DialogResult(state="inn", replies=(self._format("inn_invalid", reason=reason),))
        value = normalized
        if not _looks_like_org_name(value):
            reason = inn_reject_reason(text)
            return DialogResult(state="inn", replies=(self._format("inn_invalid", reason=reason),))
        manual = OrgPublic(name_short=value, source="manual")
        _LOG.info(block("core.dialog.engine", "_on_manual_org", "DECISION", "org=manual"))
        return DialogResult(
            state="inn",
            replies=(self._format("manual_saved", name=manual.display_name),),
            org_update=OrgUpdate(action="save", org=manual),
        )

    async def _on_lookup(self, inn: str) -> DialogResult:
        """
        @contract Обогащает валидный ИНН и формирует ответ по статусу обогащения.
        @pre inn прошёл validate_inn.
        @post ok -> карточка + намерение сохранить; not_found/unavailable/disabled -> ручной ввод.
        @param inn Валидный ИНН.
        @return DialogResult
        @throws ничего: Enricher по контракту не поднимает исключений.
        @belief [INVARIANT] ИНН не попадает в текст ответа и в логи (только хеш в EnrichService).
        """
        result: EnrichResult
        if self._enricher is None:
            result = EnrichResult(status=STATUS_DISABLED, reason="enricher_absent")
        else:
            result = await self._enricher.lookup(inn)

        if result.ok and result.org is not None:
            found = result.org
            _LOG.info(block("core.dialog.engine", "_on_lookup", "DECISION", "org=found"))
            return DialogResult(
                state="inn",
                replies=(
                    self._format(
                        "inn_found",
                        name=found.display_name,
                        ogrn=found.ogrn or "________",
                        status=found.status or "________",
                        region=found.region or "________",
                    ),
                ),
                org_update=OrgUpdate(action="save", org=found),
            )
        if result.status == STATUS_NOT_FOUND:
            _LOG.info(block("core.dialog.engine", "_on_lookup", "DECISION", "org=not_found"))
            return DialogResult(state="inn", replies=(self.text("inn_not_found"),))
        _LOG.info(block("core.dialog.engine", "_on_lookup", "DECISION", "org=degraded"))
        return DialogResult(state="inn", replies=(self.text("inn_unavailable"),))

    # --- анкета -----------------------------------------------------------
    def _known_answers(self, answers: Mapping[str, str] | None) -> dict[str, str]:
        """
        @contract Оставляет только ответы с id вопросов сценария и строковыми значениями.
        @pre answers может быть None/мусором из БД.
        @post Словарь безопасен для логики анкеты (нет посторонних ключей).
        @param answers Ответы из answers_json.
        @return dict[str, str]
        @belief [INVARIANT: allowlist_keys] посторонние ключи в answers_json игнорируются.
        """
        allowed = {item.id for item in self._scenario.questions.items}
        return {
            str(key): str(value)
            for key, value in (answers or {}).items()
            if str(key) in allowed and isinstance(value, str)
        }

    def _visible(self, answers: Mapping[str, str]) -> tuple[Question, ...]:
        """
        @contract Список видимых вопросов с учётом ветвлений (when).
        @pre answers прошли _known_answers.
        @post Вопрос с when виден только при совпадении ответа с одним из значений.
        @param answers Ответы анкеты.
        @return tuple[Question, ...]
        @belief [INVARIANT] вопросы без when видны всегда (базовая анкета).
        """
        visible: list[Question] = []
        for item in self._scenario.questions.items:
            if item.when:
                matched = all(answers.get(key) in values for key, values in item.when.items())
                if not matched:
                    continue
            visible.append(item)
        return tuple(visible)

    @staticmethod
    def _current(items: tuple[Question, ...], answers: Mapping[str, str]) -> Question | None:
        """@contract Первый неотвеченный видимый вопрос либо None (анкета заполнена)."""
        for item in items:
            if item.id not in answers:
                return item
        return None

    def _prompt(self, item: Question, items: tuple[Question, ...], *, prefix: str = "") -> str:
        """
        @contract Собирает текст вопроса с прогрессом, вариантами и подсказкой навигации.
        @pre item входит в items; answers уже учтены при построении items.
        @post Ответ содержит «вопрос N из M», варианты (для choice) и footer.
        @param item Текущий вопрос.
        @param items Видимый список вопросов.
        @param prefix Текст-предупреждение перед вопросом (например, причина отказа).
        @return str
        @belief [INVARIANT] прогресс считается по видимым вопросам, а не по всему файлу.
        """
        number = items.index(item) + 1
        options = ""
        if item.type == "choice":
            rendered = "; ".join(
                f"{index}) {option.label}" for index, option in enumerate(item.options, start=1)
            )
            options = self._format("question_options", options=rendered)
        footer = self.text("question_footer_skip" if item.optional else "question_footer_back")
        body = self._format(
            "question_prompt",
            n=str(number),
            m=str(len(items)),
            text=item.text,
            options=options,
            footer=footer,
        )
        return f"{prefix}{body}" if prefix else body

    def _enter_questions(self, answers: Mapping[str, str], *, org_update: OrgUpdate | None = None) -> DialogResult:
        """
        @contract Вход в анкету: показывает первый неотвеченный вопрос (или сводку).
        @pre согласие принято и организация подтверждена.
        @post state='questions'; если все вопросы отвечены — сводка.
        @param answers Ответы анкеты.
        @param org_update Намерение по организации (confirm при подтверждении карточки).
        @return DialogResult
        @belief [INVARIANT] прогресс всегда «вопрос 1 из M» при пустой анкете.
        """
        items = self._visible(answers)
        current = self._current(items, answers)
        if current is None:
            return self._summary(answers, items, org_update=org_update)
        return DialogResult(
            state="questions",
            replies=(self._prompt(current, items),),
            org_update=org_update,
        )

    def _on_questions(self, text: str, answers: Mapping[str, str]) -> DialogResult:
        """
        @contract Шаг анкеты: назад, ответ на текущий вопрос, сводка и подтверждение.
        @pre state == 'questions'.
        @post Состояние 'questions' до подтверждения; после — 'build'.
        @param text Ввод пользователя.
        @param answers Текущие ответы.
        @return DialogResult
        @belief [INVARIANT: back_one] «назад» откатывает ровно один ответ и очищает его.
        @belief [INVARIANT] ответы сохраняются только по allowlist-ключам вопросов.
        """
        normalized = _normalized(text)
        items = self._visible(answers)
        current = self._current(items, answers)

        if current is None:
            return self._on_summary(normalized, answers, items)
        if normalized in self._scenario.questions.back_tokens:
            return self._back(answers, items)
        return self._answer(current, text, answers, items)

    def _on_summary(self, normalized: str, answers: Mapping[str, str], items: tuple[Question, ...]) -> DialogResult:
        """
        @contract Обрабатывает шаг сводки: подтверждение или возврат к правке.
        @pre все видимые вопросы отвечены.
        @post «подтвердить» -> 'build' (идемпотентно), «назад» -> правка последнего ответа.
        @param normalized Нормализованный ввод.
        @param answers Ответы анкеты.
        @param items Видимый список вопросов.
        @return DialogResult
        @belief [INVARIANT: build_idempotent] повторный вызов подтверждения даёт тот же ответ.
        """
        if normalized in self._scenario.questions.confirm_tokens:
            docs = self._docset(answers)
            _LOG.info(block("core.dialog.engine", "_on_summary", "DECISION", f"state=build docs={docs}"))
            return DialogResult(
                state="build",
                replies=(self._format("build_started", docs=docs),),
                profile_save=True,
            )
        if normalized in self._scenario.questions.back_tokens:
            return self._back(answers, items)
        return DialogResult(state="questions", replies=(self.text("summary_hint"),))

    def _back(self, answers: Mapping[str, str], items: tuple[Question, ...]) -> DialogResult:
        """
        @contract Откатывает один ответ анкеты и повторяет вопрос.
        @pre state == 'questions'.
        @post Последний отвеченный вопрос удалён из answers; state остаётся 'questions'.
        @param answers Ответы анкеты.
        @param items Видимый список вопросов.
        @return DialogResult
        @belief [INVARIANT: back_one] откат ровно на один вопрос, остальные ответы не меняются.
        """
        answered = [item for item in items if item.id in answers]
        if not answered:
            current = self._current(items, answers)
            if current is None:
                return DialogResult(state="questions", replies=(self.text("back_empty"),))
            return DialogResult(
                state="questions",
                replies=(f"{self.text('back_empty')}\n\n{self._prompt(current, items)}",),
            )
        target = answered[-1]
        remaining = {key: value for key, value in answers.items() if key != target.id}
        new_items = self._visible(remaining)
        prompt = self._prompt(target, new_items if target in new_items else items)
        _LOG.info(block("core.dialog.engine", "_back", "DECISION", "step-1"))
        return DialogResult(
            state="questions",
            replies=(f"{self.text('back_done')}\n\n{prompt}",),
            answers_unset=(target.id,),
        )

    def _answer(
        self,
        item: Question,
        text: str,
        answers: Mapping[str, str],
        items: tuple[Question, ...],
    ) -> DialogResult:
        """
        @contract Проверяет ответ на текущий вопрос и переходит к следующему.
        @pre item — текущий вопрос анкеты.
        @post Валидный ответ пишется в answers_set (кроме эфемерного), затем показывается следующий
              вопрос или сводка; невалидный — вопрос повторяется с причиной.
        @param item Текущий вопрос.
        @param text Ввод пользователя.
        @param answers Текущие ответы.
        @param items Видимый список вопросов.
        @return DialogResult
        @belief [INVARIANT: pii_blocked] свободный текст с ПДн не сохраняется.
        @belief [INVARIANT: ephemeral_not_stored] e-mail КП хранится только как маркер.
        """
        value, note, error, rules = self._validate(item, text)
        if rules:
            _LOG.info(block("core.dialog.engine", "_answer", "BLOCK", f"pii={','.join(rules)}"))
            kinds = pii_labels(rules, dict(self._scenario.questions.pii_labels))
            return DialogResult(state="questions", replies=(self._format("pii_rejected", kinds=kinds),))
        if error:
            prefix = f"{self._format('question_invalid', reason=error)}\n\n"
            return DialogResult(state="questions", replies=(self._prompt(item, items, prefix=prefix),))

        updated = dict(answers)
        updated[item.id] = value
        next_items = self._visible(updated)
        following = self._current(next_items, updated)
        note_text = self._format("question_note", note=note) if note else ""
        if following is None:
            summary = self._summary(updated, next_items)
            replies = (f"{note_text}\n\n{summary.replies[0]}" if note_text else summary.replies[0],)
            return DialogResult(
                state="questions",
                replies=replies,
                answers_set={item.id: value},
            )
        prompt = self._prompt(following, next_items)
        replies = (f"{note_text}\n\n{prompt}",) if note_text else (prompt,)
        return DialogResult(
            state="questions",
            replies=replies,
            answers_set={item.id: value},
        )

    def _validate(self, item: Question, text: str) -> tuple[str, str, str, tuple[str, ...]]:
        """
        @contract Проверяет ввод под тип вопроса.
        @pre item — вопрос анкеты.
        @post Возвращает (значение, заметка, ошибка, правила ПДн); ошибка пустая при успехе.
        @param item Вопрос.
        @param text Ввод пользователя.
        @return (value, note, error, pii_rules)
        @belief [INVARIANT] для choice принимаются только значения/подписи/номера из сценария.
        """
        if item.type == "choice":
            option = self._match_option(item, text)
            if option is None:
                return "", "", REASON_CHOICE, ()
            return option.value, option.note, "", ()
        if item.type == "email":
            return self._validate_email(item, text)
        limit = min(item.max_len, self._scenario.questions.max_free_text)
        if item.optional and _normalized(text) in self._scenario.questions.skip_tokens:
            return SKIP_PLACEHOLDER, "", "", ()
        value = normalize_text(text)
        if len(value) > limit:
            return "", "", REASON_TOO_LONG.format(length=len(value), limit=limit), ()
        rules = scan(value)
        if rules:
            return value, "", "", rules
        if not value:
            return "", "", REASON_TEXT.format(limit=limit), ()
        return value, "", "", ()

    def _validate_email(self, item: Question, text: str) -> tuple[str, str, str, tuple[str, ...]]:
        """
        @contract Проверяет e-mail для КП и не сохраняет адрес.
        @pre item.type == 'email'.
        @post Корректный адрес -> маркер EPHEMERAL_PLACEHOLDER (адрес в БД не попадает);
              токен пропуска/пустой ввод -> SKIP_PLACEHOLDER (если вопрос опциональный).
        @param item Вопрос.
        @param text Ввод пользователя.
        @return (value, note, error, pii_rules)
        @belief [INVARIANT: ephemeral_not_stored] значение e-mail никогда не покидает этот метод.
        """
        value = text.strip()
        if value.lower() in self._scenario.questions.skip_tokens or not value:
            if item.optional:
                return SKIP_PLACEHOLDER, "", "", ()
            return "", "", REASON_EMAIL, ()
        if not _EMAIL_RE.match(value):
            return "", "", REASON_EMAIL, ()
        return EPHEMERAL_PLACEHOLDER, "", "", ()

    def _match_option(self, item: Question, text: str) -> Option | None:
        """
        @contract Сопоставляет ввод с вариантом ответа.
        @pre item.type == 'choice'.
        @post Принимает код, подпись (без учёта регистра/пробелов) или номер варианта.
        @param item Вопрос.
        @param text Ввод пользователя.
        @return Option | None
        @belief [INVARIANT] «1» — первый вариант, а не произвольный текст.
        """
        normalized = _normalized(text)
        for option in item.options:
            if normalized == _normalized(option.value) or normalized == _normalized(option.label):
                return option
        if normalized.isdigit():
            index = int(normalized) - 1
            if 0 <= index < len(item.options):
                return item.options[index]
        return None

    def _display_value(self, item: Question, value: str) -> str:
        """
        @contract Человекочитаемое значение ответа для сводки.
        @pre value — сохранённое значение из answers_json.
        @post Эфемерные и пропущенные ответы показываются специальными подписями.
        @param item Вопрос.
        @param value Значение ответа.
        @return str
        @belief [INVARIANT] в сводку не попадает e-mail (только маркер «не сохранён»).
        """
        if value == EPHEMERAL_PLACEHOLDER:
            return self.text("summary_ephemeral")
        if value == SKIP_PLACEHOLDER:
            return self.text("summary_skipped")
        if item.type == "choice":
            for option in item.options:
                if option.value == value:
                    return option.label
        return value

    def _docset(self, answers: Mapping[str, str]) -> str:
        """
        @contract Определяет комплект документов по типу организации (ветвление сценария).
        @pre answers может быть неполным.
        @post Возвращает «<docs> (<тип>)» либо текст-заглушку, если тип неизвестен.
        @param answers Ответы анкеты.
        @return str
        @belief [INVARIANT] состав комплекта зависит только от org_type (B6 расширит).
        """
        org_type = answers.get("org_type", "")
        entry = self._scenario.questions.docset.get(org_type)
        if not entry:
            return self.text("summary_docs_unknown")
        return f"{entry.get('docs', '')} ({entry.get('label', '')})".strip()

    def _summary(
        self,
        answers: Mapping[str, str],
        items: tuple[Question, ...],
        *,
        org_update: OrgUpdate | None = None,
    ) -> DialogResult:
        """
        @contract Собирает карточку-сводку анкеты.
        @pre state == 'questions'.
        @post Ответ содержит все отвеченные пункты и комплект; state остаётся 'questions'.
        @param answers Ответы анкеты.
        @param items Видимый список вопросов.
        @param org_update Намерение по организации (пробрасывается как есть).
        @return DialogResult
        @belief [INVARIANT] в сводку попадают только ответы из allowlist-ключей.
        """
        lines = [
            self._format(
                "summary_line",
                label=item.summary,
                value=self._display_value(item, answers[item.id]),
            )
            for item in items
            if item.id in answers
        ]
        return DialogResult(
            state="questions",
            replies=(self._format("summary", lines="\n".join(lines), docs=self._docset(answers)),),
            org_update=org_update,
        )
