# MODULE: tests.test_b4_privacy
# PURPOSE: Пункт 7: allowlist ключей answers_json; отсутствие ПДн и открытых id в БД (-wal/-shm) и логах;
#          неприкосновенность живых `.env` и `var/` во время прогона.
# CONTRACT: в answers_json только id вопросов сценария; e-mail хранится маркером; ни телефон, ни ФИО,
#           ни СНИЛС/паспорт, ни открытые chat_id/user_id не попадают в файлы БД и логи.
# DEPENDENCIES: tests.conftest.{harness,wizard}
# GRACE-MARKUP: v21.0
"""Приватность B4: сканы файлов и логов после полного прохождения анкеты."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCENARIO = PROJECT_ROOT / "app" / "scenarios" / "152_ord.json"
ENV_FILE = PROJECT_ROOT / ".env"
VAR_DIR = PROJECT_ROOT / "var"

CHAT_ID = 987654321012  # 12 цифр: попадает в диапазон, который проверяет скан
USER_ID = 123456789012
PHONE = "+7 999 123-45-67"
SNILS = "123-456-789 00"
PASSPORT = "4510 123456"
FIO = "Иванов Иван Иванович"
EMAIL = "ivanov@example.com"
ORG = "ООО Ромашка"

DIGITS_10_12 = re.compile(r"\d{10,12}")
HEX_RUN = re.compile(r"[0-9a-fA-F]{32,}")
CHANNEL_ID = re.compile(r"max:(?:mid:)?[\w\-.]+")
FIO_PATTERN = re.compile(r"[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+(?:ович|евич|овна|евна)")


def _text_values(db_path: Path) -> list[str]:
    """@contract Все текстовые значения БД теста (по схеме, а не по сырым байтам)."""
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        values: list[str] = []
        for table in tables:
            for row in conn.execute(f"SELECT * FROM {table}"):
                values.extend(str(cell) for cell in row if cell is not None)
        return values
    finally:
        conn.close()


def _question_ids() -> list[str]:
    """@contract id вопросов из сценария — allowlist ключей answers_json."""
    data = json.loads(SCENARIO.read_text(encoding="utf-8"))
    return [item["id"] for item in data["questions"]["items"]]


def _mask(text: str) -> str:
    """@contract Убирает псевдонимы (HMAC/uuid) и id канала, чтобы скан не давал ложных срабатываний."""
    return CHANNEL_ID.sub(" ", HEX_RUN.sub(" ", text))


def _env_snapshot() -> str:
    """@contract sha256 живого `.env` (должен не меняться во время тестов)."""
    return hashlib.sha256(ENV_FILE.read_bytes()).hexdigest()


def _var_snapshot() -> list[tuple[str, int, int]]:
    """@contract Снимок живого `var/`: имя, размер, mtime (файлы тестов не должны появляться)."""
    if not VAR_DIR.exists():
        return []
    return sorted(
        (path.name, path.stat().st_size, path.stat().st_mtime_ns) for path in VAR_DIR.iterdir() if path.is_file()
    )


@pytest.fixture
def privacy_run(harness, wizard):
    """
    @contract Полный прогон B4 с «грязным» вводом: телефон/СНИЛС/ФИО/паспорт отклоняются,
              e-mail сохраняется маркером, анкета доходит до сборки.
    @post Возвращает поднятый Harness; БД и логи содержат результаты сценария.
    """
    with harness() as h:
        assert Path(str(h.db_path)).parent != VAR_DIR, "тестовая БД должна быть вне живого var/"

        chat = CHAT_ID
        wizard.send(h, chat, "/start")
        wizard.send(h, chat, "принимаю")
        # ПДн в ручном названии организации -> отказ, организация вводится корректно.
        rejected = wizard.send(h, chat, FIO)
        assert "персональные данные" in h.sends[-1]["text"], rejected.text
        wizard.send(h, chat, ORG)
        wizard.send(h, chat, "верно")

        wizard.send(h, chat, "university")
        wizard.send(h, chat, "6_20")
        wizard.send(h, chat, "education")
        wizard.send(h, chat, "win10")
        wizard.send(h, chat, "vipnet")
        wizard.send(h, chat, "fstek")           # открывает свободное поле «номер лицензии»
        for sample in (PHONE, SNILS, PASSPORT):
            wizard.send(h, chat, sample)        # каждое значение отклоняется pii_guard
        wizard.send(h, chat, "-")               # маркер пропуска свободного поля
        wizard.send(h, chat, "uz3")
        wizard.send(h, chat, "no")
        wizard.send(h, chat, EMAIL)             # e-mail -> маркер, не значение
        wizard.send(h, chat, "подтвердить")
        assert h.rows("SELECT state FROM sessions")[0][0] == "build"
        yield h


def test_answers_keys_are_allowlist_only(privacy_run) -> None:
    """@contract В answers_json только id вопросов сценария — без посторонних ключей."""
    answers = json.loads(privacy_run.rows("SELECT answers_json FROM sessions")[0][0])
    allowed = set(_question_ids())
    assert set(answers) <= allowed, f"посторонние ключи: {set(answers) - allowed}"
    assert "email_kp" in answers and answers["email_kp"] == "__ephemeral__"
    assert answers["fstek_number"] == "-", "маркер пропуска свободного поля"


def test_answers_contain_no_pii_values(privacy_run) -> None:
    """@contract Значения ответов не содержат ПДн: ни телефона, ни СНИЛС/паспорта, ни ФИО, ни e-mail."""
    answers_json = privacy_run.rows("SELECT answers_json FROM sessions")[0][0]
    for sample in (PHONE, SNILS, PASSPORT, FIO, EMAIL, "9991234567", "4510123456"):
        assert sample not in answers_json, f"ПДн в answers_json: {sample}"
    assert "@" not in answers_json
    assert FIO_PATTERN.findall(answers_json) == []


def test_no_pii_in_db_files(privacy_run) -> None:
    """@contract Скан `.db`/`-wal`/`-shm` на телефон/СНИЛС/паспорт/ФИО/e-mail -> 0 совпадений."""
    files = privacy_run.db_files()
    names = {path.name for path in files}
    assert "garant_mvp.db-wal" in names, "WAL обязателен для осмысленного скана"
    hits: list[str] = []
    for path in files:
        raw = path.read_bytes().decode("latin-1", errors="ignore")
        for needle in (PHONE, SNILS, PASSPORT, FIO, EMAIL, "9991234567", "4510123456", "Иванов"):
            if needle in raw:
                hits.append(f"{path.name}: {needle}")
    assert hits == [], f"найдены ПДн в файлах БД: {hits}"


def test_db_text_values_have_no_pii(privacy_run) -> None:
    """
    @contract Текстовые значения БД (по схеме) не содержат '@', телефона, ФИО, СНИЛС, паспорта.
    @belief [INVARIANT] сырые байты для '@' не проверяются: 0x40 встречается в служебных полях SQLite
           и даёт ложные срабатывания — проверка идёт по значениям, а не по бинарнику.
    """
    values = _text_values(privacy_run.db_path)
    assert values, "список значений пуст — проверка была бы тривиальной"
    joined = "\n".join(values)
    assert "@" not in joined
    for needle in (PHONE, SNILS, PASSPORT, FIO, "9991234567", "4510123456", "Иванов"):
        assert needle not in joined, f"ПДн в значении БД: {needle}"
    assert FIO_PATTERN.findall(joined) == []


def test_db_has_no_numeric_pii(privacy_run) -> None:
    """@contract После маскировки HMAC/id канала в файлах БД нет 10–12-значных чисел (ИНН/телефон)."""
    hits: list[str] = []
    for path in privacy_run.db_files():
        raw = path.read_bytes().decode("latin-1", errors="ignore")
        hits.extend(f"{path.name}: {match}" for match in DIGITS_10_12.findall(_mask(raw)))
    assert hits == [], f"числовые ПДн в БД: {hits}"


def test_logs_have_no_pii_or_ids(privacy_run) -> None:
    """
    @contract Логи: нет телефона/СНИЛС/паспорта/ФИО/e-mail, нет открытых chat_id/user_id, нет '@'.
    @belief [INVARIANT] в логах остаются только коды правил pii_guard (phone/snils/passport/fio).
    """
    text = privacy_run.log_text
    assert privacy_run.logs, "перехват логов пуст — проверка была бы тривиальной"
    for needle in (PHONE, SNILS, PASSPORT, FIO, EMAIL, "Иванов", str(CHAT_ID), str(USER_ID), "@"):
        assert needle not in text, f"в логах найдено: {needle!r}"
    assert "pii=" in text, "ожидались коды правил pii_guard в логах"


def test_org_name_is_not_logged(privacy_run) -> None:
    """@contract Название организации (вводится вручную) в логи не пишется — только действие."""
    assert ORG not in privacy_run.log_text


def test_open_ids_absent_from_storage(privacy_run) -> None:
    """@contract Открытые chat_id/user_id не встречаются ни в БД, ни в логах."""
    for path in privacy_run.db_files():
        raw = path.read_bytes().decode("latin-1", errors="ignore")
        assert str(CHAT_ID) not in raw, f"{path.name}: открытый chat_id"
        assert str(USER_ID) not in raw, f"{path.name}: открытый user_id"
    assert str(CHAT_ID) not in privacy_run.log_text
    assert str(USER_ID) not in privacy_run.log_text


def test_live_env_and_var_untouched_by_run(harness, wizard) -> None:
    """
    @contract Прогон B4 не меняет живой `.env` и не создаёт файлов в `var/`.
    @belief [INVARIANT: tmp_isolation] все данные теста живут в tmp_path.
    """
    env_before = _env_snapshot()
    var_before = _var_snapshot()

    with harness() as h:
        chat = 9500
        wizard.send(h, chat, "/start")
        wizard.send(h, chat, "принимаю")
        wizard.send(h, chat, ORG)
        wizard.send(h, chat, "верно")
        wizard.send(h, chat, "commercial")
        assert Path(str(h.db_path)).is_absolute()

    assert _env_snapshot() == env_before, "живой .env изменён"
    assert _var_snapshot() == var_before, "в живом var/ появились или изменились файлы"
