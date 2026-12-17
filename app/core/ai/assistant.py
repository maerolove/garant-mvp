# MODULE: core.ai.assistant
# PURPOSE: ИИ-помощник для чата (B9): быстрые детерминированные ответы FAQ + опциональный OpenRouter.
# CONTRACT: answer() никогда не поднимает исключений: PII в вопросе -> отказ (LLM не вызывается);
#           частые вопросы -> детерминированный ответ из ui.faq/реестра (без сети);
#           иначе OpenRouter (OPENROUTER_API_KEY, OPENROUTER_MODEL, таймаут 15 с, 1 ретрай),
#           при отсутствии ключа/ошибке/лимите AI_DAILY_LIMIT -> фолбэк-текст с меню.
#           В LLM уходит только очищенный вопрос (без реквизитов/ПДн); в логах только хеши/длины.
# DEPENDENCIES: urllib.request, json, yaml, app.config, app.core.pii_guard, app.core.dialog.ui_texts
# GRACE-MARKUP: v21.0
"""ИИ-помощник: детерминированные FAQ + OpenRouter с фолбэком и дневным лимитом на чат."""

from __future__ import annotations

import asyncio
import hashlib
import json
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import yaml

from app.config import Settings
from app.core.dialog.ui_texts import load_ui, ui_text
from app.core.log import block, get_logger
from app.core.pii_guard import labels as pii_labels
from app.core.pii_guard import scan as pii_scan

_LOG = get_logger("core.ai")
DEFAULT_MODEL: Final[str] = "nvidia/nemotron-3.5-lightning:free"
DEFAULT_BASE_URL: Final[str] = "https://openrouter.ai/api/v1/chat/completions"
MAX_QUESTION_CHARS: Final[int] = 500
MAX_ANSWER_CHARS: Final[int] = 1500
SYSTEM_PROMPT: Final[str] = (
    "Ты ИИ-помощник сервиса-конструктора документов «ГАРАНТ-ПЛЮС». Отвечай кратко, по делу, на русском. "
    "Не давай юридических гарантий, не выдумывай номера нормативных актов и цены, не обещай аттестацию, "
    "аудит защищённости, техническую защиту или защиту КИИ. Не запрашивай персональные данные. "
    "Если не знаешь ответа — предложи выбрать действие в меню или связаться с менеджером."
)
# Детерминированные правила FAQ: ключ ui.faq <- подстроки вопроса (нижний регистр).
FAQ_RULES: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("what", ("что входит", "какие документы", "состав комплект", "что получу", "какой комплект")),
    ("etk", ("етк", "техническ", "контрол")),
    ("ord", ("орд", "организационно-распорядит")),
    ("frdo", ("фрдо", "реестр сведений")),
    ("152fz", ("152", "персональн", "пдн")),
    ("terms", ("срок", "долго", "быстро", "когда будет", "когда придёт")),
    ("how", ("как получить", "скачать", "ссылк", "zip", "архив")),
    ("update", ("обновит", "изменит", "профил", "повторно")),
)
_FALLBACK_FAQ: Final[dict[str, str]] = {
    "what": "Состав комплекта зависит от типа организации и ОС; готовые шаблоны — D01–D09.",
    "etk": "ЕТК — ежегодный технический контроль АРМ; сервис готовит проекты документов для его проведения.",
    "ord": "ОРД — комплект организационно-распорядительных документов организации по защите ПДн.",
    "frdo": (
        "ФРДО — федеральный реестр сведений о документах об образовании; для образовательных "
        "организаций есть приказ и регламент."
    ),
    "152fz": "152-ФЗ регулирует обработку персональных данных; сервис готовит шаблоны документов, это не аттестация.",
    "terms": "Комплект собирается сразу после подтверждения анкеты; ссылка на ZIP действует 15 минут и одноразовая.",
    "how": "Пройдите анкету, нажмите «Подтвердить» и скачайте ZIP по одноразовой ссылке (15 минут).",
    "update": (
        "Профиль сохраняется; обновить ответы можно повторным прохождением анкеты, "
        "экспорт и импорт — командами /profile_export и /profile_import."
    ),
}


def _question_hash(question: str) -> str:
    """@contract Короткий хеш вопроса для логов (сам текст вопроса не логируется)."""
    return hashlib.sha256(question.encode("utf-8")).hexdigest()[:8]


def _request_completion(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    """
    @contract POST в OpenRouter chat/completions (stdlib urllib; подменяется в тестах).
    @pre url — https-эндпоинт; payload/headers сериализуемы.
    @post Возвращает JSON-объект ответа.
    @param url Адрес эндпоинта.
    @param payload Тело запроса.
    @param headers Заголовки (включая Authorization; не логируются).
    @param timeout Таймаут, с.
    @return dict[str, Any]
    @throws Exception при сетевых ошибках/невалидном JSON.
    @belief [INVARIANT] ключ передаётся только в заголовке и не пишется в лог.
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("response_not_object")
    return parsed


def _extract_content(response: dict[str, Any]) -> str | None:
    """@contract Достаёт choices[0].message.content из ответа OpenRouter."""
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    return content.strip() if isinstance(content, str) and content.strip() else None


class Assistant:
    """
    @class Assistant
    @contract ИИ-помощник: PII-фильтр → детерминированный FAQ → OpenRouter/фолбэк.
    @dependencies Settings, pii_guard, ui_texts, реестр шаблонов (для «что входит»)
    @grace-markup v21.0
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._ui = load_ui(settings.scenario_path)
        self._pii_labels: dict[str, str] = {}
        self._docset_labels: dict[str, str] = {}
        self._docset: dict[str, tuple[str, ...]] = {}
        self._titles: dict[str, str] = {}
        self._ready: set[str] = set()
        self._load_scenario_meta(Path(settings.scenario_path))
        self._load_docgen_meta(settings)
        # chat_hash -> (YYYY-MM-DD, count) — счётчик LLM-запросов в сутки (в памяти процесса)
        self._daily: dict[str, tuple[str, int]] = {}

    def _load_scenario_meta(self, path: Path) -> None:
        """@contract Читает pii_labels и подписи docset из сценария (битый файл игнорируется)."""
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        questions = raw.get("questions") if isinstance(raw.get("questions"), dict) else {}
        labels_raw = questions.get("pii_labels") if isinstance(questions, dict) else None
        if isinstance(labels_raw, dict):
            self._pii_labels = {str(k): str(v) for k, v in labels_raw.items()}
        docset_raw = questions.get("docset") if isinstance(questions, dict) else None
        if isinstance(docset_raw, dict):
            for key, value in docset_raw.items():
                if isinstance(value, dict):
                    self._docset_labels[str(key)] = str(value.get("label", key))

    def _load_docgen_meta(self, settings: Settings) -> None:
        """@contract Читает docset_map.json и REGISTRY.yaml для ответа «что входит» (ошибки -> пусто)."""
        try:
            mapping_raw = json.loads(Path(settings.docset_map_path).read_text(encoding="utf-8-sig"))
            mapping = mapping_raw.get("map") if isinstance(mapping_raw, dict) else None
            if isinstance(mapping, dict):
                self._docset = {str(k): tuple(str(c) for c in v) for k, v in mapping.items() if isinstance(v, list)}
        except (OSError, ValueError):
            self._docset = {}
        try:
            raw = yaml.safe_load(Path(settings.templates_registry).read_text(encoding="utf-8-sig"))
            entries = raw.get("templates") if isinstance(raw, dict) else None
            for entry in entries if isinstance(entries, list) else []:
                if isinstance(entry, dict) and entry.get("code"):
                    code = str(entry["code"])
                    self._titles[code] = str(entry.get("title", code))
                    if entry.get("status") == "ready":
                        self._ready.add(code)
        except (OSError, yaml.YAMLError):
            self._titles, self._ready = {}, set()

    def docs_answer(self, org_type: str | None) -> str:
        """
        @contract Текст «Что входит в комплект» по типу организации (из docset_map + REGISTRY).
        @pre org_type — код из ответов анкеты либо None/''.
        @post Список готовых шаблонов с заголовками; при неизвестном типе — подсказка выбрать тип.
        @param org_type Тип организации (school/college/university/dpo/commercial).
        @return str
        @belief [INVARIANT] без ПДн и без цен; состав берётся из docset_map/REGISTRY, не выдумывается.
        """
        ui = self._ui
        org_key = str(org_type or "").strip()
        codes = self._docset.get(org_key) if org_key else None
        if not codes:
            return ui_text(ui, "what_empty")
        label = self._docset_labels.get(org_key, org_key)
        ready_codes = [code for code in codes if code in self._ready]
        lines = [ui_text(ui, "what_header", label=label, ready=str(len(ready_codes)))]
        for code in ready_codes:
            lines.append(f"• {code} — {self._titles.get(code, code)}")
        lines.append(ui_text(ui, "what_note"))
        return "\n".join(lines)

    def contact_answer(self) -> str:
        """
        @contract Текст «Связаться»: контакт оператора из legal/ (реальный e-mail, если он там указан).
        @pre settings.legal_dir может существовать; email-плейсхолдер {{EMAIL}} не считается адресом.
        @post Текст с контактом или формулировкой «уточняется, ответьте на сообщение».
        @return str
        @belief [INVARIANT: no_invented_email] e-mail не выдумывается: без реального адреса — менеджер свяжется.
        """
        ui = self._ui
        email = ui_text(ui, "contact_email_unknown")
        legal_dir = Path(self._settings.legal_dir)
        for name in ("privacy_policy.md", "consent_v2.md"):
            path = legal_dir / name
            if not path.is_file():
                continue
            try:
                text_body = path.read_text(encoding="utf-8-sig")
            except OSError:
                continue
            import re as _re

            found = _re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,10}", text_body)
            if found and "{{" not in found.group(0):
                email = found.group(0)
                break
        return ui_text(ui, "contact", email=email)

    def _faq_key(self, question: str) -> str | None:
        """@contract Определяет ключ FAQ по подстрокам вопроса (None — не частый вопрос)."""
        lowered = question.lower()
        for key, needles in FAQ_RULES:
            if any(needle in lowered for needle in needles):
                return key
        return None

    def _faq_answer(self, key: str, org_type: str | None) -> str:
        """@contract Детерминированный ответ FAQ (из ui.faq с фолбэком) + дисклеймер для «что входит»."""
        if key == "what":
            return self.docs_answer(org_type)
        faq = self._ui.get("faq") or {}
        text = str(faq.get(key) or _FALLBACK_FAQ.get(key) or "")
        return text

    def _with_disclaimer(self, answer: str) -> str:
        """@contract Добавляет дисклеймер «Не юридическая консультация.» и ограничивает длину."""
        text = answer.strip()[:MAX_ANSWER_CHARS]
        disclaimer = ui_text(self._ui, "ai_disclaimer")
        if disclaimer and disclaimer not in text:
            text = f"{text}\n\n{disclaimer}"
        return text

    def _limit_ok(self, chat_hash: str) -> bool:
        """@contract Проверяет дневной лимит LLM-запросов для чата (день UTC)."""
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        stored_day, count = self._daily.get(chat_hash, (day, 0))
        if stored_day != day:
            count = 0
        return count < max(0, int(self._settings.ai_daily_limit))

    def _bump(self, chat_hash: str) -> None:
        """@contract Увеличивает счётчик LLM-запросов чата за текущие сутки."""
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        stored_day, count = self._daily.get(chat_hash, (day, 0))
        count = 0 if stored_day != day else count
        self._daily[chat_hash] = (day, count + 1)
        if len(self._daily) > 10000:  # защита от неограниченного роста памяти
            self._daily.clear()

    async def _ask_llm(self, question: str, chat_hash: str) -> str | None:
        """
        @contract Запрос к OpenRouter с 1 ретраем (в threadpool, чтобы не блокировать loop).
        @pre question уже прошёл PII-фильтр и лимит; ключ может быть пуст — тогда None.
        @post Текст ответа модели либо None при отсутствии ключа/ошибке/таймауте.
        @param question Очищенный вопрос пользователя.
        @param chat_hash HMAC чата (для логов только хеш).
        @return str | None
        @belief [AUDIT] в логи попадают только хеш вопроса/чата, длина и тип ошибки.
        """
        api_key = self._settings.openrouter_api_key.strip()
        if not api_key:
            return None
        model = self._settings.openrouter_model.strip() or DEFAULT_MODEL
        base_url = self._settings.openrouter_base_url.strip() or DEFAULT_BASE_URL
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": question},
            ],
            "temperature": 0.3,
            "max_tokens": 400,
        }
        headers = {"Authorization": f"Bearer {api_key}", "X-Title": "garant-mvp-assistant"}
        attempts = max(1, int(self._settings.ai_retries) + 1)
        qtag = _question_hash(question)
        for attempt in range(1, attempts + 1):
            try:
                response = await asyncio.to_thread(
                    _request_completion, base_url, payload, headers, float(self._settings.ai_timeout_s)
                )
                content = _extract_content(response)
                if content:
                    _LOG.info(
                        block(
                            "core.ai",
                            "_ask_llm",
                            "END",
                            f"chat={chat_hash[:8]} q={qtag} len={len(content)} attempt={attempt}",
                        )
                    )
                    return content
                _LOG.warning(block("core.ai", "_ask_llm", "WARN", f"empty_answer attempt={attempt} q={qtag}"))
            except Exception as exc:  # noqa: BLE001 — ИИ опционален, любая ошибка = фолбэк
                _LOG.warning(
                    block(
                        "core.ai",
                        "_ask_llm",
                        "WARN",
                        f"{type(exc).__name__} attempt={attempt} chat={chat_hash[:8]} q={qtag}",
                    )
                )
        return None

    async def answer(self, question: str, *, chat_hash: str, org_type: str | None = None) -> str:
        """
        @contract Ответ ИИ-помощника на свободный текст: PII-фильтр → FAQ → OpenRouter/фолбэк.
        @pre question — текст пользователя (не логируется); chat_hash — HMAC чата.
        @post Возвращает текст ответа (с дисклеймером); при PII — отказ без вызова LLM;
              при отсутствии ключа/ошибке/лимите — фолбэк-текст с меню.
        @param question Вопрос пользователя.
        @param chat_hash HMAC-псевдоним чата (ключ дневного лимита и логов).
        @param org_type Тип организации из ответов анкеты (для «что входит»).
        @return str
        @throws ничего: любые ошибки превращаются в фолбэк-текст.
        @belief [INVARIANT: pii_not_sent] вопрос с ПДн не уходит в LLM и не логируется.
        @belief [INVARIANT: ai_daily_limit] не более AI_DAILY_LIMIT LLM-запросов на чат в сутки.
        """
        ui = self._ui
        clean = " ".join(str(question or "").split())[:MAX_QUESTION_CHARS]
        if not clean:
            return ui_text(ui, "ai_fallback")
        rules = pii_scan(clean)
        if rules:
            kinds = pii_labels(rules, self._pii_labels)
            _LOG.info(block("core.ai", "answer", "BLOCK", f"pii={','.join(rules)} chat={chat_hash[:8]}"))
            return ui_text(ui, "ai_pii", kinds=kinds)
        faq_key = self._faq_key(clean)
        if faq_key is not None:
            _LOG.info(block("core.ai", "answer", "FAQ", f"key={faq_key} chat={chat_hash[:8]}"))
            return self._with_disclaimer(self._faq_answer(faq_key, org_type))
        if not self._settings.openrouter_api_key.strip():
            _LOG.info(block("core.ai", "answer", "FALLBACK", f"no_key chat={chat_hash[:8]}"))
            return ui_text(ui, "ai_fallback")
        if not self._limit_ok(chat_hash):
            _LOG.info(block("core.ai", "answer", "LIMIT", f"chat={chat_hash[:8]}"))
            return ui_text(ui, "ai_limit", limit=str(self._settings.ai_daily_limit))
        self._bump(chat_hash)
        content = await self._ask_llm(clean, chat_hash)
        if content is None:
            return ui_text(ui, "ai_fallback")
        return self._with_disclaimer(content)
