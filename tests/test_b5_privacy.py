# MODULE: tests.test_b5_privacy
# PURPOSE: B5 (SPEC_PROFILE §2, §6.6–§6.7): приватность профиля, шифрование at-rest, TTL/удаление с аудитом,
#          неприкосновенность живых `.env`/`var/`.
# CONTRACT: в client_profiles/profile_versions/profile_files/audit_log нет ПДн и открытых id;
#           payload_enc и снимки версий читаются только с PROFILE_MASTER_KEY; код экспорта/импорта не в БД и логах;
#           удаление и TTL пишут факт в audit_log.
# DEPENDENCIES: tests.conftest.{harness,wizard}, app.core.profile.crypto.MasterCipher
# GRACE-MARKUP: v21.0
"""Приватность и жизненный цикл профиля B5: схема, значения, шифрование, аудит, TTL, изоляция."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from pathlib import Path

import pytest

from app.core.hashing import hash_ref
from app.core.profile.crypto import MasterCipher

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = PROJECT_ROOT / ".env"
VAR_DIR = PROJECT_ROOT / "var"

PROFILE_ENV = {
    "PROFILE_MASTER_KEY": "test-master-key-0123456789abcdef0123456789abcdef",
    "HASH_SALT": "test-salt-0123456789abcdef0123456789abcdef",
}
MASTER_KEY = PROFILE_ENV["PROFILE_MASTER_KEY"]
CHAT_ID = 987654321012  # 12 цифр: открытый id был бы заметен в сканах
USER_ID = 123456789012
ORG = "ООО Ромашка"
PHONE = "+7 999 123-45-67"
FIO = "Иванов Иван Иванович"
ROUTE = ["1_5", "accounting", "win10", "vipnet", "none", "uz3", "no", "-"]
CODE_RE = re.compile(r"[A-Z2-7]{4}-[A-Z2-7]{4}-[A-Z2-7]{4}")
FIO_PATTERN = re.compile(r"[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+(?:ович|евич|овна|евна)")
DIGITS_10_12 = re.compile(r"\d{10,12}")
HEX_RUN = re.compile(r"[0-9a-fA-F]{32,}")
CHANNEL_ID = re.compile(r"max:(?:mid:)?[\w\-.]+")

EXPECTED_COLUMNS = {
    "client_profiles": {
        "client_id", "chat_ref", "org_json", "answers_json", "docset_json", "answers_hash",
        "templates_version", "profile_version", "created_at", "updated_at", "inactive_until", "payload_enc",
    },
    "profile_versions": {"client_id", "version", "snapshot_json", "created_at"},
    "profile_files": {"file_id", "client_id", "sha256", "created_at"},
    "audit_log": {"id", "event", "subject", "created_at", "meta_json"},
}


def _complete(h, wizard, chat: int, org: str = ORG) -> None:
    """@contract Анкета до подтверждения: профиль создаётся с версией 1."""
    wizard.enter_questions(h, chat, org=org)
    wizard.send(h, chat, "commercial")
    for value in ROUTE:
        wizard.send(h, chat, value)
    assert wizard.send(h, chat, "подтвердить").json()["state"] == "build"


def _row(h, chat: int | None = None) -> dict:
    """@contract Строка(и) client_profiles по колонкам; chat=None -> единственная строка."""
    cols = [
        "client_id", "chat_ref", "org_json", "answers_json", "docset_json", "answers_hash",
        "profile_version", "inactive_until", "payload_enc",
    ]
    rows = h.rows(f"SELECT {','.join(cols)} FROM client_profiles")
    assert len(rows) == 1, f"ожидался один профиль, получено {len(rows)}"
    return dict(zip(cols, rows[0], strict=True))


def _export(h, wizard, chat: int) -> tuple[str, str]:
    """@contract /profile_export -> (код, client_id)."""
    wizard.send(h, chat, "/profile_export")
    match = CODE_RE.search(h.sends[-1]["text"])
    assert match, h.sends[-1]["text"]
    return match.group(0), _row(h)["client_id"]


def _file_text(h, client_id: str) -> str:
    """@contract Файл профиля по ссылке экспорта."""
    response = h.client.get(f"/profile/{client_id}/export")
    assert response.status_code == 200, response.text
    return response.text


def _db_files(h) -> list[Path]:
    """@contract Файлы SQLite теста: .db, -wal, -shm."""
    return h.db_files()


def _text_values(db_path: Path) -> list[str]:
    """@contract Все текстовые значения БД (по схеме, а не по сырым байтам)."""
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        values: list[str] = []
        for table in tables:
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                values.extend(str(cell) for cell in row if cell is not None)
        return values
    finally:
        conn.close()


def _mask(text: str) -> str:
    """@contract Убирает HMAC-дайджесты и id канала перед числовым сканом."""
    return CHANNEL_ID.sub(" ", HEX_RUN.sub(" ", text))


# --- 7. Приватность и шифрование ----------------------------------------------
@pytest.mark.parametrize("table", sorted(EXPECTED_COLUMNS))
def test_profile_table_columns_are_exact_allowlist(harness, wizard, table: str) -> None:
    """@contract Схема таблиц профиля совпадает с allowlist: колонок под ПДн нет."""
    with harness(env=PROFILE_ENV) as h:
        columns = {row[1] for row in h.rows(f"PRAGMA table_info({table})")}
        assert columns == EXPECTED_COLUMNS[table], f"{table}: {sorted(columns)}"
        forbidden = re.compile(r"(phone|email|passport|snils|fio|full_name|chat_id|user_id|address_residence)")
        for column in columns:
            assert not forbidden.search(column), f"{table}.{column} выглядит как ПДн-поле"


def test_profile_values_have_no_open_pii_or_chat_id(harness, wizard) -> None:
    """
    @contract После прогона с «грязным» вводом в БД нет ни ПДн, ни открытых chat_id/user_id;
              chat_ref — HMAC, а не идентификатор чата.
    @belief [INVARIANT] e-mail, телефон, ФИО в профиль не попадают даже как отклонённые попытки.
    """
    with harness(env=PROFILE_ENV) as h:
        # ПДн-попытки на шаге ИНН и в свободном вопросе (должны быть отклонены).
        wizard.send(h, CHAT_ID, "/start")
        wizard.send(h, CHAT_ID, "принимаю")
        wizard.send(h, CHAT_ID, FIO)
        assert "персональные данные" in h.sends[-1]["text"]
        wizard.send(h, CHAT_ID, ORG)
        wizard.send(h, CHAT_ID, "верно")
        wizard.send(h, CHAT_ID, "university")
        wizard.send(h, CHAT_ID, "6_20")
        wizard.send(h, CHAT_ID, "education")
        wizard.send(h, CHAT_ID, "win10")
        wizard.send(h, CHAT_ID, "vipnet")
        wizard.send(h, CHAT_ID, "fstek")
        wizard.send(h, CHAT_ID, PHONE)  # отклонено pii_guard
        assert "персональные данные" in h.sends[-1]["text"]
        wizard.send(h, CHAT_ID, "-")
        wizard.send(h, CHAT_ID, "uz3")
        wizard.send(h, CHAT_ID, "no")
        wizard.send(h, CHAT_ID, "ivanov@example.com")
        assert wizard.send(h, CHAT_ID, "подтвердить").json()["state"] == "build"

        row = _row(h)
        assert row["chat_ref"] == hash_ref("max", CHAT_ID, h.settings.hash_key)
        assert str(CHAT_ID) not in row["chat_ref"]

        values = "\n".join(_text_values(h.db_path))
        for needle in (PHONE, "999 123", "9991234567", FIO, "Иванов", "ivanov@example.com", "@",
                       str(CHAT_ID), str(USER_ID)):
            assert needle not in values, f"в значениях БД найдено: {needle!r}"
        assert FIO_PATTERN.findall(values) == []

        for path in _db_files(h):
            raw = path.read_bytes().decode("latin-1", errors="ignore")
            assert str(CHAT_ID) not in raw, f"{path.name}: открытый chat_id"
            assert str(USER_ID) not in raw, f"{path.name}: открытый user_id"
            assert FIO not in raw and "ivanov@example.com" not in raw

        assert str(CHAT_ID) not in h.log_text
        assert PHONE not in h.log_text and "ivanov@example.com" not in h.log_text


def test_payload_and_snapshots_are_encrypted_at_rest(harness, wizard) -> None:
    """
    @contract payload_enc и profile_versions.snapshot_json — шифртекст AES-GCM под PROFILE_MASTER_KEY:
              без ключа не читаются (open_text -> None), с ключом дают исходные ответы.
    @belief [INVARIANT] дамп БД без PROFILE_MASTER_KEY не раскрывает содержимое снимков профиля.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_ID)
        row = _row(h)
        answers = json.loads(row["answers_json"])

        payload_enc = row["payload_enc"]
        assert payload_enc.count(".") == 2
        for needle in (ORG, "commercial", "152_ord", "accounting"):
            assert needle not in payload_enc
        with pytest.raises(ValueError):
            json.loads(payload_enc)

        cipher = MasterCipher(MASTER_KEY)
        opened = cipher.open_text(payload_enc)
        assert opened is not None
        snapshot = json.loads(opened)
        assert snapshot["answers"] == answers
        assert snapshot["client_id"] == row["client_id"]

        wrong = MasterCipher("other-master-key-ffffffffffffffffffffffffffffffff")
        assert wrong.open_text(payload_enc) is None

        snapshot_enc = h.rows("SELECT snapshot_json FROM profile_versions")[0][0]
        assert "commercial" not in snapshot_enc and ORG not in snapshot_enc
        assert wrong.open_text(snapshot_enc) is None
        assert json.loads(cipher.open_text(snapshot_enc))["answers"] == answers


def test_export_and_import_code_never_reaches_db_or_logs(harness, wizard) -> None:
    """
    @contract Код экспорта/импорта не попадает в логи и файлы БД; в dialog_json хранится только токен импорта.
    @belief [INVARIANT: code_not_stored] код существует только в сообщении чата и в памяти процесса.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_ID)
        code, client_id = _export(h, wizard, CHAT_ID)
        file_text = _file_text(h, client_id)

        wizard.send(h, CHAT_ID, "/profile_import")
        wizard.send(h, CHAT_ID, file_text)
        dialog_json = h.rows("SELECT dialog_json FROM sessions")[0][0]
        assert dialog_json and "imp_" in dialog_json
        assert code not in dialog_json
        assert code.replace("-", "") not in dialog_json

        wizard.send(h, CHAT_ID, code)  # верный код: применяем
        wizard.send(h, CHAT_ID, "да")
        assert "Импорт применён" in h.sends[-1]["text"]

        assert code not in h.log_text
        assert code.replace("-", "").lower() not in h.log_text.lower()
        for path in _db_files(h):
            raw = path.read_bytes().decode("latin-1", errors="ignore")
            assert code not in raw, f"{path.name}: код экспорта в файлах БД"
            assert code.replace("-", "") not in raw, f"{path.name}: нормализованный код в файлах БД"


# --- 6. Удаление и TTL ---------------------------------------------------------
def test_delete_profile_asks_confirm_then_removes_everything_with_audit(harness, wizard) -> None:
    """
    @contract /delete_profile -> вопрос-подтверждение; «да, удалить» -> профиль, версии и файлы удалены,
              в audit_log записан факт profile_deleted без содержимого профиля.
    @belief [INVARIANT: audit_delete] удаление фиксируется в аудите (SPEC §3.5, §6.7).
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_ID)
        _, client_id = _export(h, wizard, CHAT_ID)
        assert h.rows("SELECT COUNT(*) FROM profile_files")[0][0] == 1

        wizard.send(h, CHAT_ID, "/delete_profile")
        ask = h.sends[-1]["text"]
        assert f"Удалить профиль {ORG} и историю версий?" in ask
        assert "«да, удалить» или «нет»" in ask
        assert h.rows("SELECT COUNT(*) FROM client_profiles")[0][0] == 1, "до подтверждения не удаляем"

        response = wizard.send(h, CHAT_ID, "да, удалить")
        assert response.json() == {"ok": True, "state": "build"}
        assert "Профиль удалён, факт записан в аудит." in h.sends[-1]["text"]

        assert h.rows("SELECT COUNT(*) FROM client_profiles")[0][0] == 0
        assert h.rows("SELECT COUNT(*) FROM profile_versions")[0][0] == 0
        assert h.rows("SELECT COUNT(*) FROM profile_files")[0][0] == 0

        audit = h.rows("SELECT event, subject, meta_json FROM audit_log ORDER BY id")
        deleted = [row for row in audit if row[0] == "profile_deleted"]
        assert len(deleted) == 1
        assert deleted[0][1] == client_id
        assert "ООО Ромашка" not in deleted[0][2] and "commercial" not in deleted[0][2], "аудит без содержимого"
        assert h.rows("SELECT dialog_json FROM sessions")[0][0] is None


def test_delete_cancel_keeps_profile(harness, wizard) -> None:
    """@contract «нет» на удалении -> профиль и версии остаются, режим удаления сброшен."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_ID)
        wizard.send(h, CHAT_ID, "/delete_profile")
        wizard.send(h, CHAT_ID, "нет")

        assert h.rows("SELECT COUNT(*) FROM client_profiles")[0][0] == 1
        assert h.rows("SELECT COUNT(*) FROM profile_versions")[0][0] == 1
        assert h.rows("SELECT dialog_json FROM sessions")[0][0] is None


def test_delete_without_profile_says_absent(harness, wizard) -> None:
    """@contract /delete_profile без профиля -> «Профиля для удаления нет» без записей в аудит об удалении."""
    with harness(env=PROFILE_ENV) as h:
        wizard.send(h, CHAT_ID, "/start")
        wizard.send(h, CHAT_ID, "принимаю")
        wizard.send(h, CHAT_ID, "/delete_profile")
        assert "Профиля для удаления нет." in h.sends[-1]["text"]
        events = [r[0] for r in h.rows("SELECT event FROM audit_log")]
        assert "profile_deleted" not in events


def test_profile_commands_require_consent(harness, wizard) -> None:
    """@contract Команды профиля без согласия не выполняются (гейт согласия един для всех путей)."""
    with harness(env=PROFILE_ENV) as h:
        for command in ("/profile", "/profile_export", "/profile_import", "/delete_profile"):
            response = wizard.send(h, CHAT_ID, command)
            assert response.status_code == 200
            assert "Пока согласие не принято" in h.sends[-1]["text"], command
        assert h.rows("SELECT COUNT(*) FROM client_profiles")[0][0] == 0


def test_purge_inactive_removes_stale_profile_with_audit(harness, wizard) -> None:
    """
    @contract Протухший inactive_until -> purge_inactive удаляет профиль, версии и файлы,
              пишет profile_inactive и profile_purged; свежий профиль не затрагивается.
    @belief [INVARIANT] TTL 365 дней: удаление только с аудитом (SPEC §3.5, §6.7).
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_ID)
        stale_id = _row(h)["client_id"]
        _complete(h, wizard, 555555555555)  # второй, свежий профиль
        h.execute("UPDATE client_profiles SET inactive_until = ? WHERE client_id = ?",
                  ("2020-01-01T00:00:00+00:00", stale_id))

        removed = h.app.state.profiles.purge_inactive()

        assert removed == 1
        remaining = [r[0] for r in h.rows("SELECT client_id FROM client_profiles")]
        assert stale_id not in remaining and len(remaining) == 1
        assert stale_id not in [r[0] for r in h.rows("SELECT client_id FROM profile_versions")]
        assert stale_id not in [r[0] for r in h.rows("SELECT client_id FROM profile_files")]

        events = [(r[0], r[1]) for r in h.rows("SELECT event, subject FROM audit_log ORDER BY id")]
        assert ("profile_inactive", stale_id) in events
        assert ("profile_purged", stale_id) in events
        assert all(subject != stale_id for event, subject in events if event == "profile_deleted")


def test_purge_inactive_runs_on_app_startup(harness, wizard) -> None:
    """
    @contract Просроченный профиль вычищается при старте приложения (lifespan -> purge_inactive),
              с записями аудита profile_inactive/profile_purged.
    @belief [INVARIANT] рестарт сервиса не копит «вечные» профили сверх TTL.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_ID)
        stale_id = _row(h)["client_id"]
        h.execute("UPDATE client_profiles SET inactive_until = ? WHERE client_id = ?",
                  ("2020-01-01T00:00:00+00:00", stale_id))
    # Второй запуск на той же tmp-БД: lifespan вызывает purge_inactive().
    with harness(env=PROFILE_ENV) as h2:
        assert h2.rows("SELECT COUNT(*) FROM client_profiles")[0][0] == 0
        events = [r[0] for r in h2.rows("SELECT event FROM audit_log")]
        assert "profile_inactive" in events and "profile_purged" in events


# --- 8. Изоляция ---------------------------------------------------------------
def _env_snapshot() -> str:
    return hashlib.sha256(ENV_FILE.read_bytes()).hexdigest()


def _var_snapshot() -> list[tuple[str, int, int]]:
    if not VAR_DIR.exists():
        return []
    return sorted(
        (path.name, path.stat().st_size, path.stat().st_mtime_ns) for path in VAR_DIR.iterdir() if path.is_file()
    )


def test_live_env_and_var_untouched_by_profile_flow(harness, wizard) -> None:
    """@contract Прогон экспорта/импорта/удаления не меняет живой `.env` и `var/`."""
    env_before = _env_snapshot()
    var_before = _var_snapshot()

    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_ID)
        code, client_id = _export(h, wizard, CHAT_ID)
        file_text = _file_text(h, client_id)
        wizard.send(h, CHAT_ID, "/profile_import")
        wizard.send(h, CHAT_ID, file_text)
        wizard.send(h, CHAT_ID, code)
        wizard.send(h, CHAT_ID, "да")
        wizard.send(h, CHAT_ID, "/delete_profile")
        wizard.send(h, CHAT_ID, "да, удалить")
        assert str(h.db_path).startswith(str(Path(str(h.db_path)).anchor))

    assert _env_snapshot() == env_before, "живой .env изменён"
    assert _var_snapshot() == var_before, "в живом var/ появились или изменились файлы"


def test_profile_service_logs_have_no_pii(harness, wizard, caplog) -> None:
    """@contract Логи профиля не содержат ПДн, кодов и открытого chat_id (только client_id-префикс/версии)."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_ID)
        code, client_id = _export(h, wizard, CHAT_ID)
        text = h.log_text
        assert h.logs, "перехват логов пуст"
        for needle in (PHONE, FIO, "ivanov@example.com", code, str(CHAT_ID), MASTER_KEY):
            assert needle not in text, f"в логах найдено: {needle!r}"
        assert client_id[:12] in text, "client_id должен логироваться префиксом"


def test_dev_without_master_key_stores_plaintext_but_prod_gate_blocks(harness, wizard, tmp_path) -> None:
    """
    @contract В dev без PROFILE_MASTER_KEY шифрование at-rest выключено (payload_enc — открытый JSON)
              и это громко пишется в лог prod-гейтом; при APP_ENV=prod пустой ключ -> RuntimeError.
    @belief [INVARIANT: prod_master_key] прод не стартует без ключа шифрования профиля (SPEC §7).
    """
    with harness(env={**PROFILE_ENV, "PROFILE_MASTER_KEY": ""}) as h:
        _complete(h, wizard, CHAT_ID)
        payload_enc = _row(h)["payload_enc"]
        assert "commercial" in payload_enc, "в dev без ключа снимок хранится как есть (осознанный фолбэк)"
        assert "PROFILE_MASTER_KEY" in h.log_text, "dev-предупреждение prod-гейта должно быть в логах"

    from app.config import Settings, ensure_prod_ready

    bundle = tmp_path / "bundle.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    settings = Settings(
        app_env="prod",
        hash_salt="p" * 40,
        max_webhook_secret="secret",
        max_bot_token="token",
        max_ca_bundle=str(bundle),
        profile_master_key="",
    )
    with pytest.raises(RuntimeError) as captured:
        ensure_prod_ready(settings)
    assert "PROFILE_MASTER_KEY" in str(captured.value)
