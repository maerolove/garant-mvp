# MODULE: tests.test_b9_content
# PURPOSE: B9 (контент D09/D10/legal): шаблон D09 (приказ ФРДО), {{CITY}}/{{FIO}} в рендере,
#          согласие consent_v2 в MAX/TG из legal/consent_v2.md, публичные /legal/* эндпоинты,
#          идемпотентность tools/sanitize_templates.py (D09 sha256 не меняется).
# CONTRACT: D09 — ready, только в edu-комплекте (не в commercial); {{CITY}} из org.city/region,
#           иначе «—» + unfilled; {{FIO}} без ПДн -> «—» + unfilled; consent в чате == legal/consent_v2.md
#           (версия consent_v2 в consents); /legal/notice|consent|policy доступны без Bearer и в prod.
# DEPENDENCIES: app.core.docgen.{zip_builder,render,registry}, app.channels.tg_router, tests.conftest.{harness,wizard,repo}
# GRACE-MARKUP: v21.0
"""Контент B9: D09/{{CITY}}/consent_v2/legal-эндпоинты/идемпотентность санитайзера. Сеть не используется."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import docx
import pytest
import yaml

from app.channels.tg_router import TgUpdateRouter
from app.config import PROJECT_ROOT, SCENARIO_FILE, Settings
from app.core.docgen.registry import TemplateRegistry
from app.core.docgen.render import EM_DASH, resolve_values, load_labels
from app.core.docgen.zip_builder import README_NAME, DocGenService

TEMPLATES_DIR = PROJECT_ROOT / "templates_clean"
REGISTRY_PATH = TEMPLATES_DIR / "REGISTRY.yaml"
DOCSET_MAP_PATH = PROJECT_ROOT / "app" / "scenarios" / "docset_map.json"
LEGAL_DIR = PROJECT_ROOT / "legal"
TOOLS_DIR = PROJECT_ROOT / "tools"
CONSENT_BLOCK_RE = re.compile(r"<!-- BEGIN TEXT -->\s*(.*?)\s*<!-- END TEXT -->", re.S)
FORBIDDEN_MARKERS = (
    "77-АТ", "АТ-2026", "50500-", "4412-2024", "формы 209", "209/265",
    "ФСТЭК № 117", "ФСТЭК 117", "НАВИГАТО", "РТК-ЦОД",
)
LABELS = load_labels(SCENARIO_FILE)
SCENARIO = json.loads(SCENARIO_FILE.read_text(encoding="utf-8"))

ORG = {
    "name_full": "ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ «РОМАШКА»",
    "name_short": "ООО «РОМАШКА»",
    "inn": "7736050003",
    "ogrn": "1027700132195",
    "kpp": "773601001",
    "address": "119034, г. Москва, ул. Пречистенка, д. 10",
    "status": "Действует",
    "region": "г. Москва",
}
ANSWERS = {
    "org_type": "university", "arm_count": "6_20", "arm_purpose": "education", "os": "win10",
    "szi": "vipnet", "fstek_license": "fstek", "fstek_number": "12345", "uz_level": "uz3",
    "frdo": "no", "email_kp": "__ephemeral__",
}
PROFILE_ENV = {
    "PROFILE_MASTER_KEY": "test-master-key-0123456789abcdef0123456789abcdef",
    "HASH_SALT": "test-salt-0123456789abcdef0123456789abcdef",
}


# --- помощники ----------------------------------------------------------------
def _settings(tmp_path: Path, **overrides) -> Settings:
    """@contract Настройки docgen в tmp: сборки в tmp_path, шаблоны — реальные (только чтение)."""
    base: dict = {
        "app_env": "dev",
        "hash_salt": "unit-salt-0123456789abcdef0123456789",
        "db_path": tmp_path / "var" / "docgen.db",
        "templates_dir": TEMPLATES_DIR,
        "templates_registry": REGISTRY_PATH,
        "docset_map_path": DOCSET_MAP_PATH,
        "tariffs_path": LEGAL_DIR / "tariffs.yaml",
        "scenario_path": SCENARIO_FILE,
        "public_base_url": "https://mvp.garant-plus.pro",
        "build_ttl_s": 900,
    }
    base.update(overrides)
    return Settings(**base)


def _service(tmp_path: Path, repo) -> DocGenService:
    """@contract DocGenService на временной БД и реальных шаблонах templates_clean."""
    return DocGenService(_settings(tmp_path), repo)


def _build(service: DocGenService, *, org_type: str = "university", os_value: str = "win10",
           org: dict | None = None):
    """@contract Сборка комплекта по типу организации (org и os переопределяемы)."""
    answers = dict(ANSWERS, org_type=org_type, os=os_value)
    return service.build(org=org or ORG, answers=answers)


def _zip_parts(service: DocGenService, result) -> dict[str, bytes]:
    """@contract Все записи ZIP сборки (имя -> байты)."""
    path = service.builds_dir / f"{result.token_hash}.zip"
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _docx_text(content: bytes) -> str:
    """@contract Видимый текст DOCX (тело, таблицы, колонтитулы)."""
    document = docx.Document(io.BytesIO(content))
    chunks = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                chunks.append(cell.text)
    for section in document.sections:
        chunks.extend(p.text for p in section.header.paragraphs)
        chunks.extend(p.text for p in section.footer.paragraphs)
    return "\n".join(chunks)


def _docx_all_xml(content: bytes) -> str:
    """@contract Все XML-части DOCX одной строкой (для сканов остатков/реквизитов)."""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return "".join(
            archive.read(name).decode("utf-8", "ignore")
            for name in archive.namelist()
            if name.endswith(".xml")
        )


def _legal_text(filename: str) -> str:
    """@contract Текст файла legal/ (UTF-8, strip) — эталон для эндпоинтов и consent."""
    return (LEGAL_DIR / filename).read_text(encoding="utf-8-sig").strip()


def _consent_block() -> str:
    """@contract Текст согласия между маркерами <!-- BEGIN TEXT -->…<!-- END TEXT -->."""
    raw = (LEGAL_DIR / "consent_v2.md").read_text(encoding="utf-8-sig")
    match = CONSENT_BLOCK_RE.search(raw)
    assert match is not None, "в legal/consent_v2.md нет блока текста согласия"
    return match.group(1).strip()


def _rows(h, sql: str, params: tuple = ()) -> list[dict]:
    """@contract Чтение тестовой БД (имена колонок как в SQLite)."""
    conn = sqlite3.connect(str(h.db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _prod_env(tmp_path: Path) -> dict[str, str]:
    """@contract Валидный прод-ENV: приложение стартует в APP_ENV=prod (для /legal/* в prod)."""
    pem = tmp_path / "bundle.pem"
    pem.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    return {
        "APP_ENV": "prod",
        "HASH_SALT": "p" * 40,
        "MAX_WEBHOOK_SECRET": "prod-webhook-secret",
        "MAX_TLS_INSECURE": "0",
        "MAX_CA_BUNDLE": str(pem),
        "API_TOKEN": "test-api-token-0123456789abcdef",
        "PROFILE_MASTER_KEY": "m" * 40,
        "PUBLIC_BASE_URL": "https://garant.example.ru",
        "PURGE_INTERVAL_S": "0",
        "MAX_DRY_RUN": "0",
        "TELEGRAM_BOT_TOKEN": "tg-token",
        "RUN_TG": "1",
        "RUN_MAX": "1",
    }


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


# --- 1. D09: шаблон приказа ФРДО ----------------------------------------------
def test_d09_template_is_ready_and_clean() -> None:
    """
    @contract D09_prikaz_frdo.docx есть в templates_clean, status ready, placeholders включают
              {{CITY}}/{{FIO}}; check_templates_clean: exit 0 и 0 остатков по D09;
              в шаблоне нет вымышленных реквизитов/реальных названий организаций.
    """
    d09 = TEMPLATES_DIR / "D09_prikaz_frdo.docx"
    assert d09.is_file(), "нет шаблона D09_prikaz_frdo.docx"
    registry = TemplateRegistry.load(REGISTRY_PATH, templates_dir=TEMPLATES_DIR)
    entry = registry.get("D09")
    assert entry is not None and entry.status == "ready" and entry.file == "D09_prikaz_frdo.docx"
    assert "{{CITY}}" in entry.placeholders and "{{FIO}}" in entry.placeholders

    xml_text = _docx_all_xml(d09.read_bytes())
    assert "{{CITY}}" in xml_text and "{{FIO}}" in xml_text
    for marker in FORBIDDEN_MARKERS:
        assert marker not in xml_text, f"D09: найден запрещённый маркер {marker!r}"

    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(TOOLS_DIR / "check_templates_clean.py")],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, f"check_templates_clean rc={result.returncode}: {result.stdout[-500:]}"
    assert re.search(r"D09_prikaz_frdo\.docx\s*\|\s*0\s*\|", result.stdout), "D09 должен иметь 0 совпадений"
    assert "Остатков: 0" in result.stdout


def test_d09_in_school_zip_but_not_commercial(tmp_path: Path, repo) -> None:
    """
    @contract school: D09_prikaz_frdo.docx в ZIP и README; commercial: D09 отсутствует.
              В отрендеренном D09 нет '{{' и вымышленных реквизитов; реквизиты — из org;
              {{FIO}} без ПДн -> «—» + unfilled, {{CITY}} из region.
    @belief [INVARIANT] D09 (ФРДО) относится только к образовательным организациям.
    """
    service = _service(tmp_path, repo)
    school = _build(service, org_type="school")
    school_parts = _zip_parts(service, school)
    readme = school_parts[README_NAME].decode("utf-8")

    assert "D09_prikaz_frdo.docx" in school_parts
    assert "D09_prikaz_frdo.docx" in readme
    assert "{{FIO}}" in school.unfilled
    assert "{{CITY}}" not in school.unfilled, "CITY берётся из ORG.region"

    d09_text = _docx_text(school_parts["D09_prikaz_frdo.docx"])
    d09_xml = _docx_all_xml(school_parts["D09_prikaz_frdo.docx"])
    assert "{{" not in d09_text and "{{" not in d09_xml
    for marker in FORBIDDEN_MARKERS:
        assert marker not in d09_text, f"в отрендеренном D09 найден маркер {marker!r}"
    assert ORG["name_full"] in d09_text or ORG["name_short"] in d09_text
    assert ORG["inn"] in d09_text and ORG["kpp"] in d09_text and ORG["ogrn"] in d09_text
    assert "г. Москва" in d09_text, "{{CITY}} должен подставиться из ORG.region"
    assert "ФИС ФРДО" in d09_text
    assert " / — /" in d09_text, "{{FIO}} без данных подставляется прочерком"

    commercial = _build(service, org_type="commercial")
    commercial_parts = _zip_parts(service, commercial)
    commercial_readme = commercial_parts[README_NAME].decode("utf-8")
    assert "D09_prikaz_frdo.docx" not in commercial_parts, "D09 не входит в commercial-комплект"
    assert "D09_prikaz_frdo.docx" not in commercial_readme


def test_d09_city_from_org_city_and_missing_city_becomes_dash(tmp_path: Path, repo) -> None:
    """
    @contract {{CITY}}: org.city приоритетнее region; при отсутствии city/region -> «—» и unfilled
              (сборка не падает, {{CITY}} известный плейсхолдер).
    """
    org_city = dict(ORG, city="Санкт-Петербург", address="190000, г. Санкт-Петербург, Невский пр., д. 1")
    assert resolve_values(org_city, ANSWERS, labels=LABELS)["CITY"] == "Санкт-Петербург"
    assert resolve_values(ORG, ANSWERS, labels=LABELS)["CITY"] == "г. Москва", "fallback на region"

    service = _service(tmp_path, repo)
    with_city = _build(service, org_type="school", org=org_city)
    parts = _zip_parts(service, with_city)
    d09_text = _docx_text(parts["D09_prikaz_frdo.docx"])
    assert "г. Санкт-Петербург" in d09_text
    assert "г. Москва" not in d09_text, "city приоритетнее region"
    assert "{{CITY}}" not in with_city.unfilled

    org_no_city = {key: value for key, value in ORG.items() if key not in ("city", "region")}
    no_city = _build(service, org_type="school", org=org_no_city)
    no_city_parts = _zip_parts(service, no_city)
    no_city_text = _docx_text(no_city_parts["D09_prikaz_frdo.docx"])
    assert "{{CITY}}" in no_city.unfilled, "без city/region CITY уходит в unfilled"
    assert f"г. {EM_DASH}" in no_city_text
    assert "{{" not in no_city_text
    assert "{{FIO}}" in no_city.unfilled


@pytest.mark.parametrize("marker", ["-", "__ephemeral__"])
def test_resolve_values_city_skip_markers_are_absent(marker: str) -> None:
    """@contract org.city/region = '-' или '__ephemeral__' трактуются как отсутствие города."""
    org = dict(ORG, city=marker, region=marker)
    values = resolve_values(org, ANSWERS, labels=LABELS)
    assert "CITY" not in values


def test_sanitize_templates_is_idempotent_for_d09(tmp_path: Path) -> None:
    """
    @contract Повторный прогон tools/sanitize_templates.py (--out в tmp) не меняет sha256
              D09_prikaz_frdo.docx (source=None -> только проверка), сохраняет D09 ready и D10 service
              в REGISTRY.yaml; D11 остаётся ready; файл в templates_clean не затрагивается.
    """
    out = tmp_path / "out"
    shutil.copytree(TEMPLATES_DIR, out)
    original_d09 = TEMPLATES_DIR / "D09_prikaz_frdo.docx"
    original_sha = hashlib.sha256(original_d09.read_bytes()).hexdigest()

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(TOOLS_DIR / "sanitize_templates.py"), "--out", str(out)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )

    def registry_entries() -> dict[str, tuple[str, str]]:
        raw = yaml.safe_load((out / "REGISTRY.yaml").read_text(encoding="utf-8"))
        return {
            str(item["code"]): (str(item["status"]), str(item.get("file") or ""))
            for item in raw["templates"]
            if item["code"] in ("D09", "D10", "D11")
        }

    first = run()
    assert first.returncode == 0, f"sanitize rc={first.returncode}: {first.stdout[-500:]}\n{first.stderr[-500:]}"
    first_sha = hashlib.sha256((out / "D09_prikaz_frdo.docx").read_bytes()).hexdigest()
    first_entries = registry_entries()
    assert first_sha == original_sha, "готовый D09 не должен перезаписываться"
    assert first_entries["D09"] == ("ready", "D09_prikaz_frdo.docx")
    assert first_entries["D10"] == ("service", "")
    assert first_entries["D11"] == ("ready", "D11_protokol_etk_arm_linux.docx")

    second = run()
    assert second.returncode == 0, f"повторный sanitize rc={second.returncode}"
    second_sha = hashlib.sha256((out / "D09_prikaz_frdo.docx").read_bytes()).hexdigest()
    assert second_sha == first_sha, "повторный прогон не меняет sha256 D09"
    assert registry_entries() == first_entries
    assert hashlib.sha256(original_d09.read_bytes()).hexdigest() == original_sha, "templates_clean не тронут"


# --- 2. Согласие consent_v2: файл, MAX, TG ------------------------------------
def test_legal_consent_v2_file_matches_scenario_engine() -> None:
    """
    @contract Текст consent_v2 в legal/consent_v2.md (блок между маркерами) совпадает с
              texts.consent сценария 152_ord.json; версия consent_v2, 882 знака, sha256 из шапки файла.
    """
    block = _consent_block()
    raw = (LEGAL_DIR / "consent_v2.md").read_text(encoding="utf-8")
    assert block == SCENARIO["texts"]["consent"], "текст согласия в чате и в legal/ разошёлся"
    assert SCENARIO["consent"]["version"] == "consent_v2"
    assert len(block) == 882
    header_sha = re.search(r"^text_sha256:\s*([0-9a-f]{64})\s*$", raw, re.M)
    assert header_sha is not None and header_sha.group(1) == hashlib.sha256(block.encode("utf-8")).hexdigest()
    assert "consent_v2" in block and "{{EMAIL}}" in block, "контакт оператора остаётся плейсхолдером"


def test_max_start_shows_consent_v2_and_accept_records_version(harness, wizard) -> None:
    """
    @contract MAX: первый /start показывает текст consent_v2 (== legal/consent_v2.md);
              «принимаю» -> state=inn и запись consents с version=consent_v2, без IP/UA (ip_hash/ua_hash='').
    @belief [INVARIANT] согласие фиксируется в БД только после явного принятия.
    """
    block = _consent_block()
    with harness(env=PROFILE_ENV) as h:
        start = wizard.send(h, 4001, "/start")
        assert start.json()["state"] == "consent"
        assert h.sends[-1]["text"] == block, "в чат уходит точный текст legal/consent_v2.md"
        assert h.app.state.engine.text("consent") == block
        assert h.app.state.engine.consent_version == "consent_v2"
        assert _rows(h, "SELECT COUNT(*) AS n FROM consents")[0]["n"] == 0, "до принятия согласия нет"

        accepted = wizard.send(h, 4001, "принимаю")
        assert accepted.json()["state"] == "inn"
        rows = _rows(h, "SELECT version, accepted_at, ip_hash, ua_hash FROM consents")
        assert len(rows) == 1
        assert rows[0]["version"] == "consent_v2"
        assert rows[0]["accepted_at"]
        assert rows[0]["ip_hash"] == "" and rows[0]["ua_hash"] == "", "IP/UA не сохраняются"
        sessions = _rows(h, "SELECT state FROM sessions WHERE channel = 'max'")
        assert sessions == [{"state": "inn"}]


def test_tg_start_shows_same_consent_v2_and_accept_records_version(harness) -> None:
    """
    @contract Telegram: первый /start отправляет тот же текст consent_v2 (== legal/consent_v2.md);
              «принимаю» -> state=inn, consents.version=consent_v2.
    @belief [INVARIANT: channel_parity] согласие в TG и MAX не расходится (единый DialogEngine/сценарий).
    """
    block = _consent_block()
    chat_tg = 777101
    with harness(env=PROFILE_ENV) as h:
        client = _FakeTgClient()
        router = TgUpdateRouter(
            engine=h.app.state.engine,
            repository=h.app.state.repo,
            client=client,
            settings=h.settings,
            profiles=h.app.state.profiles,
            docgen=h.app.state.docgen,
        )
        counter = {"id": 6000}

        async def tg(text: str) -> None:
            counter["id"] += 1
            await router.handle_update(_tg_update(counter["id"], chat_tg, text))

        asyncio.run(tg("/start"))
        assert client.sent, "TG-ответ на /start не отправлен"
        assert block in client.sent[-1], "текст согласия consent_v2 должен уйти в TG"
        assert _rows(h, "SELECT COUNT(*) AS n FROM consents")[0]["n"] == 0

        asyncio.run(tg("принимаю"))
        sessions = _rows(h, "SELECT state FROM sessions WHERE channel = 'tg'")
        assert sessions == [{"state": "inn"}]
        rows = _rows(h, "SELECT version, ip_hash, ua_hash FROM consents")
        assert len(rows) == 1 and rows[0]["version"] == "consent_v2"
        assert rows[0]["ip_hash"] == "" and rows[0]["ua_hash"] == ""


# --- 3. Публичные /legal/* эндпоинты ------------------------------------------
def test_legal_endpoints_public_and_match_files(harness) -> None:
    """
    @contract GET /legal/notice, /legal/consent, /legal/policy и /policy -> 200 text/plain (UTF-8),
              Cache-Control: no-store, без Authorization; текст совпадает с legal/*.md.
    """
    notice = _legal_text("notice.md")
    consent = _consent_block()
    policy = _legal_text("privacy_policy.md")
    assert "не хранит" in notice and "паспорт" in notice

    with harness(env=PROFILE_ENV) as h:
        for path, expected in (
            ("/legal/notice", notice),
            ("/legal/consent", consent),
            ("/legal/policy", policy),
            ("/policy", policy),
        ):
            response = h.client.get(path)  # без Authorization
            assert response.status_code == 200, f"{path}: {response.status_code} {response.text[:200]}"
            assert response.headers["content-type"].startswith("text/plain")
            assert "utf-8" in response.headers["content-type"].lower()
            assert response.headers.get("cache-control") == "no-store"
            assert response.text == expected, f"{path}: текст не совпадает с legal/"


def test_legal_endpoints_available_in_prod_without_auth(harness, tmp_path: Path) -> None:
    """
    @contract В APP_ENV=prod /legal/notice, /legal/consent, /legal/policy, /policy отвечают 200 без Bearer
              (не 404 и не 401): уведомление и согласие показываются до согласия клиента.
    """
    notice = _legal_text("notice.md")
    consent = _consent_block()
    policy = _legal_text("privacy_policy.md")
    with harness(env=_prod_env(tmp_path), bot_token="prod-bot-token") as h:
        assert h.settings.is_prod is True
        for path, expected in (
            ("/legal/notice", notice),
            ("/legal/consent", consent),
            ("/legal/policy", policy),
            ("/policy", policy),
        ):
            response = h.client.get(path)
            assert response.status_code == 200, f"prod {path}: {response.status_code} {response.text[:200]}"
            assert response.text == expected
        assert h.client.get("/healthz").status_code == 200
