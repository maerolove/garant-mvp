# MODULE: tests.test_b6_flow
# PURPOSE: B6: доставка ZIP (/d/{token}, TTL, purge), POST /documents/build, чат-флоу MAX и TG,
#          BuildFailed в чате, изоляция сборок в tmp.
# CONTRACT: «подтвердить» -> итог сборки в том же сообщении; повтор -> «Комплект уже собирается…» без второй сборки;
#           ссылка одноразовая (200 -> 404), no-store, TTL; BuildFailed -> текст и 0 строк builds/файлов.
# DEPENDENCIES: tests.conftest.{harness,wizard}, app.channels.tg_router, app.api.documents
# GRACE-MARKUP: v21.0
"""Сквозные сценарии B6: чат (MAX/TG), ссылка /d, сборка по API. Сеть не используется."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import shutil
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree

from app.channels.tg_router import TgUpdateRouter
from app.config import PROJECT_ROOT
from app.core.docgen.zip_builder import ARCHIVE_NAME, README_NAME, SCHEMA_NAME

TEMPLATES_DIR = PROJECT_ROOT / "templates_clean"
PROFILE_ENV = {
    "PROFILE_MASTER_KEY": "test-master-key-0123456789abcdef0123456789abcdef",
    "HASH_SALT": "test-salt-0123456789abcdef0123456789abcdef",
}
ROUTE = ["6_20", "education", "win10", "vipnet", "none", "uz3", "no", "пропустить"]
URL_RE = re.compile(r"https://mvp\.garant-plus\.pro/d/([A-Za-z0-9_\-]+)")


def _complete(h, wizard, chat: int, org_type: str = "university") -> None:
    """@contract Анкета до подтверждения (без отправки «подтвердить»)."""
    wizard.enter_questions(h, chat, org="ООО Ромашка")
    wizard.send(h, chat, org_type)
    for value in ROUTE:
        wizard.send(h, chat, value)


def _rows(h, sql: str, params: tuple = ()) -> list[dict]:
    """@contract Чтение тестовой БД (имена колонок как в SQLite)."""
    import sqlite3

    conn = sqlite3.connect(str(h.db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _token(text: str) -> str:
    """@contract Извлекает токен выдачи из текста со ссылкой /d/{token}."""
    match = URL_RE.search(text)
    assert match, f"в тексте нет ссылки /d/<token>: {text[:200]}"
    return match.group(1)


# --- 4. Чат MAX: сборка после «подтвердить» -----------------------------------
def test_chat_confirm_builds_zip_and_appends_outcome(harness, wizard) -> None:
    """
    @contract После «подтвердить» итог сборки дописывается в то же сообщение:
              «Готово: 9 документов, ссылка: …/d/… (действует 15 мин)» (university = D01–D09); строка builds одна.
    @belief [INVARIANT] ссылка выдаётся в том же ответе, что и подтверждение анкеты (без второго сообщения).
    """
    with harness() as h:
        _complete(h, wizard, 1001)
        before = len(h.sends)

        response = wizard.send(h, 1001, "подтвердить")

        assert response.json() == {"ok": True, "state": "build"}
        assert len(h.sends) - before == 1, "итог сборки должен быть дописан в то же сообщение"
        reply = h.sends[-1]["text"]
        assert "Принял анкету" in reply and "Готово: 9 документов, ссылка: " in reply
        assert "(действует 15 мин)" in reply
        token = _token(reply)

        builds = _rows(h, "SELECT token_hash, docs_count, size_bytes, subject_kind, used_at FROM builds")
        assert len(builds) == 1
        row = builds[0]
        assert row["token_hash"] == hashlib.sha256(token.encode("utf-8")).hexdigest()
        assert row["docs_count"] == 9 and row["size_bytes"] > 0 and row["used_at"] is None
        assert row["subject_kind"] == "session"
        assert token not in json.dumps(row), "сырой токен не должен храниться в builds"


def test_repeat_confirm_does_not_build_second_zip(harness, wizard) -> None:
    """@contract Повторное «подтвердить» -> «Комплект уже собирается…» без второй сборки (1 строка builds)."""
    with harness() as h:
        _complete(h, wizard, 1001)
        first = wizard.send(h, 1001, "подтвердить")
        assert "Готово: 9 документов" in h.sends[-1]["text"]
        token = _token(h.sends[-1]["text"])
        first_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

        second = wizard.send(h, 1001, "подтвердить")

        assert second.json() == {"ok": True, "state": "build"}
        reply = h.sends[-1]["text"]
        assert reply.startswith("Комплект уже собирается")
        assert "Готово:" not in reply and "/d/" not in reply
        builds = _rows(h, "SELECT token_hash FROM builds")
        assert len(builds) == 1 and builds[0]["token_hash"] == first_hash
        files = list(h.app.state.docgen.builds_dir.iterdir())
        assert [path.name for path in files] == [f"{first_hash}.zip"]


def test_build_failed_in_chat_when_template_missing(harness, wizard, tmp_path) -> None:
    """
    @contract Нет файла шаблона D03 -> «Не могу собрать: не хватает D03»; 0 строк builds, 0 файлов.
    @belief [INVARIANT: fail_loud] частичный ZIP без главного документа не выдаётся.
    """
    partial = tmp_path / "templates_partial"
    shutil.copytree(TEMPLATES_DIR, partial)
    (partial / "D03_protokol_etk_arm.docx").unlink()

    with harness(env={"TEMPLATES_DIR": str(partial)}) as h:
        _complete(h, wizard, 1001)

        response = wizard.send(h, 1001, "подтвердить")

        assert response.json() == {"ok": True, "state": "build"}
        reply = h.sends[-1]["text"]
        assert "Не могу собрать: не хватает D03" in reply
        assert "Готово:" not in reply and "/d/" not in reply
        assert _rows(h, "SELECT COUNT(*) AS n FROM builds")[0]["n"] == 0
        builds_dir = h.app.state.docgen.builds_dir
        assert not builds_dir.exists() or list(builds_dir.iterdir()) == []

        # Повторное «подтвердить» после неудачи не запускает вторую попытку и не создаёт записей.
        again = wizard.send(h, 1001, "подтвердить")
        assert again.json() == {"ok": True, "state": "build"}
        assert _rows(h, "SELECT COUNT(*) AS n FROM builds")[0]["n"] == 0


# --- 3. Выдача ZIP по одноразовой ссылке --------------------------------------
def test_download_link_one_time_and_headers(harness, wizard) -> None:
    """
    @contract GET /d/{token}: 200 application/zip, Cache-Control: no-store, attachment garant_documents.zip;
              sha256 тела совпадает с builds.sha256; повторный запрос -> 404.
    """
    with harness() as h:
        _complete(h, wizard, 1001)
        wizard.send(h, 1001, "подтвердить")
        token = _token(h.sends[-1]["text"])
        row = _rows(h, "SELECT sha256, size_bytes FROM builds")[0]

        response = h.client.get(f"/d/{token}")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/zip")
        assert response.headers["cache-control"] == "no-store"
        assert "attachment" in response.headers["content-disposition"]
        assert ARCHIVE_NAME in response.headers["content-disposition"]
        assert hashlib.sha256(response.content).hexdigest() == row["sha256"]
        assert len(response.content) == row["size_bytes"]

        again = h.client.get(f"/d/{token}")
        assert again.status_code == 404
        assert again.json()["reason"] == "not_found_or_expired"
        assert _rows(h, "SELECT used_at FROM builds")[0]["used_at"] is not None

        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = archive.namelist()
            docx_names = [name for name in names if name.endswith(".docx")]
            assert len(docx_names) == 9, names
            assert README_NAME in names
            # B7 уже влит: в ZIP 10 записей — 8 docx + README.txt + schema.svg.
            assert SCHEMA_NAME in names, f"ожидался {SCHEMA_NAME} в ZIP: {names}"
            assert len(names) == 11, names
            schema_svg = archive.read(SCHEMA_NAME).decode("utf-8")
            parsed = ElementTree.fromstring(schema_svg)
            assert parsed.tag.endswith("svg"), parsed.tag
            assert "<script" not in schema_svg.lower(), "в SVG-схеме не должно быть скриптов"
            assert "{{" not in schema_svg, "в SVG-схеме не должно быть остатков плейсхолдеров"
            assert "onload" not in schema_svg.lower(), "в SVG-схеме не должно быть inline-обработчиков"
            assert len(schema_svg) > 200, "схема должна быть содержательной, а не пустой заготовкой"
            lowered = schema_svg.lower()
            assert "<rect" in lowered or "<text" in lowered, "в схеме должны быть элементы/подписи"
            for bad in ("foreignobject", "javascript:", "data:", "<image"):
                assert bad not in lowered, f"в схеме найдено запрещённое: {bad}"


def test_unknown_token_is_404(harness) -> None:
    """@contract Неизвестный/пустой токен -> 404 (без утечки подробностей)."""
    with harness() as h:
        assert h.client.get("/d/nonexistent-token-value").status_code == 404


def test_expired_link_returns_404_and_removes_file(harness) -> None:
    """
    @contract Ссылка с истёкшим expires_at -> 404 и файл удаляется (даже до purge).
    @belief [INVARIANT: ttl_enforced] TTL проверяется при выдаче, а не только фоновой уборкой.
    """
    with harness() as h:
        service = h.app.state.docgen
        answers = {
            "org_type": "university", "arm_count": "6_20", "arm_purpose": "education", "os": "win10",
            "szi": "vipnet", "fstek_license": "none", "uz_level": "uz3", "frdo": "no", "email_kp": "-",
        }
        old = datetime.now(UTC) - timedelta(seconds=h.settings.build_ttl_s + 5)
        result = service.build(org={"name_short": "ООО Ромашка"}, answers=answers, now=old)
        stored = service.builds_dir / f"{result.token_hash}.zip"
        assert stored.is_file(), "файл просроченной сборки лежит до первой проверки"

        response = h.client.get(f"/d/{result.token}")

        assert response.status_code == 404
        assert not stored.exists(), "просроченный файл должен быть удалён при попытке скачать"


def test_purge_expired_removes_expired_keeps_active(harness) -> None:
    """@contract purge_expired удаляет просроченные строки и файлы, активную сборку не трогает."""
    with harness() as h:
        service = h.app.state.docgen
        answers = {
            "org_type": "commercial", "arm_count": "1_5", "arm_purpose": "accounting", "os": "win10",
            "szi": "vipnet", "fstek_license": "none", "uz_level": "uz3", "frdo": "no", "email_kp": "-",
        }
        active = service.build(org={"name_short": "ООО Ромашка"}, answers=answers)
        old = datetime.now(UTC) - timedelta(seconds=h.settings.build_ttl_s + 60)
        expired = service.build(org={"name_short": "ООО Ромашка"}, answers=answers, now=old)
        assert (service.builds_dir / f"{expired.token_hash}.zip").is_file()

        removed = service.purge_expired()

        assert removed >= 1
        remaining = [r["token_hash"] for r in _rows(h, "SELECT token_hash FROM builds")]
        assert remaining == [active.token_hash]
        assert not (service.builds_dir / f"{expired.token_hash}.zip").exists()
        assert (service.builds_dir / f"{active.token_hash}.zip").is_file()
        assert h.client.get(f"/d/{active.token}").status_code == 200


# --- 3. POST /documents/build -------------------------------------------------
def test_documents_build_api_by_client_id(harness, wizard) -> None:
    """@contract POST /documents/build по client_id -> 200 с url/documents=9/warnings=[]/codes/expires_at/ttl_s."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, 1001)
        wizard.send(h, 1001, "подтвердить")
        client_id = _rows(h, "SELECT client_id FROM client_profiles")[0]["client_id"]

        response = h.client.post("/documents/build", json={"client_id": client_id})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        assert body["documents"] == 9
        assert body["codes"] == ["D01", "D02", "D03", "D04", "D05", "D06", "D07", "D08", "D09"]
        assert body["warnings"] == []
        assert body["ttl_s"] == h.settings.build_ttl_s
        assert body["expires_at"] > datetime.now(UTC).isoformat(timespec="seconds")
        token = _token(body["url"])
        assert h.client.get(f"/d/{token}").status_code == 200


def test_documents_build_api_by_session_id(harness, wizard) -> None:
    """@contract POST /documents/build по session_id -> 200 (сессия чата с ответами и организацией)."""
    with harness() as h:
        _complete(h, wizard, 1001)
        wizard.send(h, 1001, "подтвердить")
        session_id = _rows(h, "SELECT id FROM sessions")[0]["id"]

        response = h.client.post("/documents/build", json={"session_id": session_id})

        assert response.status_code == 200, response.text
        assert response.json()["documents"] == 9


def test_documents_build_api_errors(harness, wizard) -> None:
    """
    @contract Ошибки POST /documents/build: 404 неизвестный субъект, 400 без id/битый JSON,
              422 build_failed для неизвестного org_type.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, 1001)
        wizard.send(h, 1001, "подтвердить")
        client_id = _rows(h, "SELECT client_id FROM client_profiles")[0]["client_id"]

        assert h.client.post("/documents/build", json={"client_id": "cli_unknown"}).status_code == 404
        assert h.client.post("/documents/build", json={"session_id": "ses_unknown"}).status_code == 404
        empty = h.client.post("/documents/build", json={})
        assert empty.status_code == 400
        assert empty.json()["reason"] == "client_id_or_session_id_required"
        bad = h.client.post("/documents/build", content=b"{not json",
                            headers={"Content-Type": "application/json"})
        assert bad.status_code == 400 and bad.json()["reason"] == "invalid_json"

        h.execute("UPDATE client_profiles SET answers_json = ? WHERE client_id = ?",
                  (json.dumps({"org_type": "kindergarten"}, ensure_ascii=False), client_id))
        failed = h.client.post("/documents/build", json={"client_id": client_id})
        assert failed.status_code == 422
        assert failed.json()["reason"] == "build_failed"
        assert "docset:kindergarten" in failed.json()["missing"]


# --- 4. Чат TG ------------------------------------------------------------------
class _FakeTgClient:
    """@contract Заглушка Telegram-клиента: копит отправленные тексты, сети нет."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, chat_id: int, text: str, **kwargs) -> dict:
        self.sent.append(text)
        return {"ok": True}

    async def send_chat_action(self, chat_id: int, *args, **kwargs) -> None:
        return None


def _tg_update(update_id: int, chat_id: int, text: str) -> dict:
    """@contract Апдейт Telegram формата getUpdates с текстовым сообщением."""
    return {"update_id": update_id, "message": {"chat": {"id": chat_id}, "text": text}}


def test_tg_confirm_builds_and_appends_outcome(harness) -> None:
    """
    @contract Telegram-канал ведёт себя как MAX: подтверждение -> итог сборки в том же сообщении;
              повторное подтверждение не запускает вторую сборку.
    @belief [INVARIANT: same_engine] оба канала используют один DialogEngine/профиль/docgen.
    """
    with harness() as h:
        client = _FakeTgClient()
        router = TgUpdateRouter(
            engine=h.app.state.engine,
            repository=h.app.state.repo,
            client=client,
            settings=h.settings,
            profiles=h.app.state.profiles,
            docgen=h.app.state.docgen,
        )
        chat = 777001
        seq = ["/start", "принимаю", "ООО Ромашка", "верно", "commercial", *ROUTE]
        counter = {"update_id": 1000}

        async def run(texts: list[str]) -> list[dict]:
            results = []
            for item in texts:
                counter["update_id"] += 1
                results.append(
                    await router.handle_update(_tg_update(counter["update_id"], chat, item))
                )
            return results

        asyncio.run(run(seq))
        assert "Анкета заполнена" in client.sent[-1]

        first = asyncio.run(run(["подтвердить"]))
        assert first[-1]["state"] == "build", "подтверждение должно быть новым апдейтом, не duplicate"
        last = client.sent[-1]
        assert "Готово: 8 документов, ссылка: " in last and "(действует 15 мин)" in last
        token = _token(last)
        assert len(_rows(h, "SELECT token_hash FROM builds")) == 1

        # Повторное «подтвердить» — новыми update_id (иначе дедуп вернёт duplicate и тест станет вакуумным).
        again = asyncio.run(run(["подтвердить", "подтвердить"]))
        assert all(item.get("duplicate") is not True for item in again), again
        assert all("Комплект уже собирается" in text for text in client.sent[-2:])
        assert len(_rows(h, "SELECT token_hash FROM builds")) == 1, "вторая сборка не должна создаваться"
        assert h.client.get(f"/d/{token}").status_code == 200


# --- 6. Изоляция и приватность -------------------------------------------------
def test_builds_dir_lives_in_tmp_and_live_env_var_unchanged(harness, wizard, tmp_path) -> None:
    """
    @contract Каталог сборок — внутри tmp_path теста; живой `.env` и файлы `var/` тестами не меняются.
    @belief [INVARIANT: tmp_isolation] `var/run_bots.log` и `var/uvicorn.log` пишут параллельные процессы
           (не тесты), поэтому они исключены из снимка; остальные файлы `var/` меняться не должны.
    """
    env_file = PROJECT_ROOT / ".env"
    var_dir = PROJECT_ROOT / "var"
    noisy = {"run_bots.log", "uvicorn.log"}
    env_before = hashlib.sha256(env_file.read_bytes()).hexdigest()
    var_before = sorted(
        (path.name, path.stat().st_size, path.stat().st_mtime_ns)
        for path in var_dir.iterdir()
        if path.is_file() and path.name not in noisy
    )

    with harness() as h:
        builds_dir = h.app.state.docgen.builds_dir
        assert str(builds_dir).startswith(str(tmp_path)), builds_dir
        assert str(h.db_path).startswith(str(tmp_path))
        _complete(h, wizard, 1001)
        wizard.send(h, 1001, "подтвердить")
        token = _token(h.sends[-1]["text"])
        assert h.client.get(f"/d/{token}").status_code == 200
        assert list(builds_dir.iterdir()) == [], "после выдачи ZIP удалён"

    assert hashlib.sha256(env_file.read_bytes()).hexdigest() == env_before, "живой .env изменён"
    var_after = sorted(
        (path.name, path.stat().st_size, path.stat().st_mtime_ns)
        for path in var_dir.iterdir()
        if path.is_file() and path.name not in noisy
    )
    assert var_after == var_before, "в живом var/ появились или изменились файлы"


def test_chat_reply_has_no_upload_token_in_db_or_logs(harness, wizard) -> None:
    """@contract Токен выдачи не попадает в БД и логи (только sha256-префикс и хеш в builds)."""
    with harness() as h:
        _complete(h, wizard, 1001)
        wizard.send(h, 1001, "подтвердить")
        token = _token(h.sends[-1]["text"])
        assert token not in h.log_text
        assert token not in json.dumps(_rows(h, "SELECT * FROM builds"), default=str)
        for path in h.db_files():
            raw = path.read_bytes().decode("latin-1", errors="ignore")
            assert token not in raw, f"{path.name}: открытый токен в файлах БД"
