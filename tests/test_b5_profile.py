# MODULE: tests.test_b5_profile
# PURPOSE: B5 (SPEC_PROFILE §2–§7): узнавание профиля, меню, экспорт garant-profile/2, импорт с кодом,
#          подмена файла, конфликт client_id.
# CONTRACT: повторный /start -> меню; экспорт -> зашифрованный файл без открытых реквизитов, код один раз;
#           импорт -> diff и версия +1; подмена -> отказ без записи; чужой профиль без подтверждения не перезаписывается.
# DEPENDENCIES: tests.conftest.{harness,wizard}, app.core.profile.crypto
# GRACE-MARKUP: v21.0
"""Профиль клиента B5 через вебхук. Сеть не используется: MAX_DRY_RUN=1, api-fns выключен."""

from __future__ import annotations

import base64
import hashlib
import json
import re

import pytest

from app.core.hashing import hash_ref
from app.core.profile import service as profile_service_module
from app.core.profile.crypto import derive_key, seal, unseal

PROFILE_ENV = {
    "PROFILE_MASTER_KEY": "test-master-key-0123456789abcdef0123456789abcdef",
    "HASH_SALT": "test-salt-0123456789abcdef0123456789abcdef",
}
CHAT_A = 1001
CHAT_B = 2002
ORG = "ООО Ромашка"
# Маршрут без условных вопросов (szi=vipnet, fstek=none): 9 ответов.
ROUTE = ["1_5", "accounting", "win10", "vipnet", "none", "uz3", "no", "пропустить"]
CODE_RE = re.compile(r"[A-Z2-7]{4}-[A-Z2-7]{4}-[A-Z2-7]{4}")
FILE_KEYS = {"schema", "kdf", "nonce", "ciphertext", "tag", "created_at"}


def _canonical(data) -> str:
    """@contract Независимая реализация канонического JSON (для сверки checksum/answers_hash)."""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _canon_hash(value) -> str:
    """@contract sha256 канонической формы (независимо от ProfileService.answers_hash)."""
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _complete(h, wizard, chat: int, org_type: str = "commercial", answers: dict | None = None) -> None:
    """@contract Проходит анкету до подтверждения: профиль создаётся с версией 1."""
    wizard.enter_questions(h, chat, org=ORG)
    wizard.send(h, chat, org_type)
    for value in (ROUTE if answers is None else answers):
        wizard.send(h, chat, value)
    response = wizard.send(h, chat, "подтвердить")
    assert response.json() == {"ok": True, "state": "build"}


def _row(h) -> dict:
    """@contract Единственная строка client_profiles тестовой БД (по колонкам)."""
    cols = [
        "client_id", "chat_ref", "org_json", "answers_json", "docset_json", "answers_hash",
        "templates_version", "profile_version", "created_at", "updated_at", "inactive_until", "payload_enc",
    ]
    rows = h.rows(f"SELECT {','.join(cols)} FROM client_profiles")
    assert len(rows) == 1, f"ожидался один профиль, получено {len(rows)}"
    return dict(zip(cols, rows[0], strict=True))


def _export(h, wizard, chat: int) -> tuple[str, str]:
    """@contract /profile_export в чате -> (одноразовый код, client_id)."""
    wizard.send(h, chat, "/profile_export")
    text = h.sends[-1]["text"]
    match = CODE_RE.search(text)
    assert match, f"в ответе экспорта нет кода: {text}"
    return match.group(0), _row(h)["client_id"]


def _file_text(h, client_id: str) -> str:
    """@contract Зашифрованный файл профиля по ссылке (тот же, код к которому показан в чате)."""
    response = h.client.get(f"/profile/{client_id}/export")
    assert response.status_code == 200, response.text
    return response.text


def _import_flow(h, wizard, chat: int, file_text: str, code: str) -> str:
    """@contract Полный ввод файла и кода импорта в чате; возвращает последний ответ бота."""
    wizard.send(h, chat, "/profile_import")
    assert "Пришлите файл профиля" in h.sends[-1]["text"]
    wizard.send(h, chat, file_text)
    assert "Пришлите код" in h.sends[-1]["text"]
    wizard.send(h, chat, code)
    return h.sends[-1]["text"]


# --- 1. Узнавание профиля и меню ---------------------------------------------
def test_first_confirm_saves_profile_version_one(harness, wizard) -> None:
    """
    @contract Первое «подтвердить» создаёт профиль v1: только allowlist-ответы, HMAC chat_ref,
              docset, расшифровываемый payload_enc и снимок версии.
    @belief [INVARIANT: chat_ref_hmac] в БД хранится HMAC(chat_id), а не открытый идентификатор.
    """
    with harness(env=PROFILE_ENV) as h:
        assert h.rows("SELECT COUNT(*) FROM client_profiles")[0][0] == 0
        _complete(h, wizard, CHAT_A)

        row = _row(h)
        assert row["profile_version"] == 1
        assert row["chat_ref"] == hash_ref("max", CHAT_A, h.settings.hash_key)
        assert row["chat_ref"] != str(CHAT_A)
        assert row["templates_version"] == h.settings.templates_version

        answers = json.loads(row["answers_json"])
        assert answers == {
            "org_type": "commercial", "arm_count": "1_5", "arm_purpose": "accounting", "os": "win10",
            "szi": "vipnet", "fstek_license": "none", "uz_level": "uz3", "frdo": "no", "email_kp": "-",
        }
        assert row["answers_hash"] == _canon_hash(answers)
        docset = json.loads(row["docset_json"])
        assert docset[0] == "152_ord"
        assert "15 документов" in docset[1]

        # payload_enc — шифртекст (nonce.ct.tag), а не открытый JSON
        assert row["payload_enc"].count(".") == 2
        assert ORG not in row["payload_enc"] and "commercial" not in row["payload_enc"]

        snapshots = h.rows("SELECT version, snapshot_json FROM profile_versions")
        assert [snap[0] for snap in snapshots] == [1]
        assert ORG not in snapshots[0][1]


def test_repeat_start_recognizes_profile_and_offers_menu(harness, wizard) -> None:
    """
    @contract Повторный /start в том же чате -> приветствие + «Нашли профиль …» с тремя действиями;
              согласие повторно не запрашивается, ответы сессии очищаются.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        before = len(h.sends)

        response = wizard.send(h, CHAT_A, "/start")

        assert response.json()["state"] == "consent"
        assert len(h.sends) - before == 2, "ожидались приветствие и карточка-меню"
        welcome, menu = h.sends[before]["text"], h.sends[before + 1]["text"]
        assert "Здравствуйте" in welcome
        assert f"Нашли профиль: {ORG}, версия 1 от " in menu
        assert "1) Продолжить с сохранёнными ответами" in menu
        assert "2) Обновить (показать всё для правок)" in menu
        assert "3) Начать заново" in menu
        assert "принимаю" not in menu, "согласие у вернувшегося клиента не переспрашивается"
        assert json.loads(h.rows("SELECT answers_json FROM sessions")[0][0]) == {}


def test_menu_continue_restores_answers_without_reasking(harness, wizard) -> None:
    """
    @contract «1) Продолжить» -> сводка с сохранёнными ответами; вопросы заново не задаются;
              подтверждение без изменений не создаёт новую версию профиля.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        saved = json.loads(_row(h)["answers_json"])
        wizard.send(h, CHAT_A, "/start")

        response = wizard.send(h, CHAT_A, "1")

        assert response.json() == {"ok": True, "state": "questions"}
        reply = h.sends[-1]["text"]
        assert "Анкета заполнена" in reply
        assert "вопрос 1 из" not in reply, "сохранённые вопросы не переспрашиваются"
        assert json.loads(h.rows("SELECT answers_json FROM sessions")[0][0]) == saved

        wizard.send(h, CHAT_A, "подтвердить")
        assert _row(h)["profile_version"] == 1, "подтверждение без изменений не поднимает версию"


def test_menu_update_shows_summary_and_edits_via_back(harness, wizard) -> None:
    """
    @contract «2) Обновить» -> подсказка и сводка профиля; правка идёт через «назад» к одному вопросу,
              остальные 8 ответов сохраняются; после подтверждения версия +1 и новый answers_hash.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        wizard.send(h, CHAT_A, "/start")

        response = wizard.send(h, CHAT_A, "2")
        assert response.json() == {"ok": True, "state": "questions"}
        hint, text = h.sends[-2]["text"], h.sends[-1]["text"]
        assert "Ниже сводка из профиля" in hint
        assert "Анкета заполнена" in text
        assert "вопрос 1 из" not in text

        wizard.send(h, CHAT_A, "назад")
        assert "Куда прислать КП" in h.sends[-1]["text"], "правится последний вопрос анкеты"
        after_back = json.loads(h.rows("SELECT answers_json FROM sessions")[0][0])
        assert set(after_back) == set(json.loads(_row(h)["answers_json"])) - {"email_kp"}

        wizard.send(h, CHAT_A, "ivanov@example.com")
        summary = h.sends[-1]["text"]
        assert "указан (не сохраняется)" in summary
        wizard.send(h, CHAT_A, "подтвердить")

        row = _row(h)
        assert row["profile_version"] == 2
        answers = json.loads(row["answers_json"])
        assert answers["email_kp"] == "__ephemeral__"
        assert row["answers_hash"] == _canon_hash(answers)
        assert answers["arm_count"] == "1_5", "неизменённые ответы остались прежними"


def test_menu_restart_clears_session_and_goes_to_inn(harness, wizard) -> None:
    """@contract «3) Начать заново» -> state=inn, ответы сессии пусты, профиль не тронут."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        wizard.send(h, CHAT_A, "/start")

        response = wizard.send(h, CHAT_A, "3")

        assert response.json() == {"ok": True, "state": "inn"}
        assert "пришлите ИНН" in h.sends[-1]["text"]
        assert json.loads(h.rows("SELECT answers_json FROM sessions")[0][0]) == {}
        assert _row(h)["profile_version"] == 1


def test_start_without_profile_asks_consent(harness, wizard) -> None:
    """@contract В новом чате /start показывает текст согласия consent_v2 (из сценария/legal), а не меню профиля."""
    with harness(env=PROFILE_ENV) as h:
        response = wizard.send(h, 3003, "/start")
        assert response.json()["state"] == "consent"
        consent_text = h.app.state.engine.text("consent")
        assert h.sends[-1]["text"] == consent_text
        assert "СОГЛАСИЕ НА ОБРАБОТКУ ДАННЫХ" in consent_text and "consent_v2" in consent_text
        assert "Нашли профиль" not in h.log_text


# --- 2. Экспорт ----------------------------------------------------------------
def test_export_file_schema_and_no_plaintext(harness, wizard) -> None:
    """
    @contract /profile_export -> код в чате и файл garant-profile/2: scrypt(N=2^15,r=8,p=1), salt 16,
              nonce 12, tag 16; открытых названия/ответов/docset в файле нет; код расшифровывает файл.
    @belief [INVARIANT] файл читается только кодом: AES-256-GCM, ключ = scrypt(code, salt).
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        answers = json.loads(_row(h)["answers_json"])

        code, client_id = _export(h, wizard, CHAT_A)
        message = h.sends[-1]["text"]
        assert f"Код (показывается один раз, сохраните): {code}" in message
        # B9: ссылка одноразовая /e/{token} (без Bearer), TTL 15 минут, отдельная строка-предупреждение.
        link = re.search(r"https://mvp\.garant-plus\.pro/e/[A-Za-z0-9_\-]{20,}", message)
        assert link, f"в сообщении нет одноразовой ссылки /e/<token>: {message}"
        assert "Ссылка одноразовая и действует 15 минут." in message

        response = h.client.get(f"/profile/{client_id}/export")
        assert response.status_code == 200
        assert "attachment" in response.headers["content-disposition"]
        assert "garant-profile-" in response.headers["content-disposition"]

        payload = json.loads(response.text)
        assert set(payload) == FILE_KEYS
        assert payload["schema"] == "garant-profile/2"
        kdf = payload["kdf"]
        assert kdf["algo"] == "scrypt"
        assert (kdf["N"], kdf["r"], kdf["p"]) == (2 ** 15, 8, 1)
        salt = base64.b64decode(kdf["salt"])
        assert len(salt) == 16
        assert len(base64.b64decode(payload["nonce"])) == 12
        assert len(base64.b64decode(payload["tag"])) == 16

        for needle in (ORG, "Ромашка", "commercial", "152_ord", "accounting", "win10", "vipnet", "answers"):
            assert needle not in response.text, f"в файле экспорта найден открытый фрагмент: {needle}"

        # Расшифровка кодом даёт исходные ответы и сходящуюся чек-сумму.
        key = derive_key(code, salt)
        opened = unseal(key, payload["nonce"], payload["ciphertext"], payload["tag"])
        assert opened is not None
        inner = json.loads(opened.decode("utf-8"))
        assert inner["client_id"] == client_id
        assert inner["answers"] == answers
        assert inner["answers_hash"] == _canon_hash(answers)
        body = {k: v for k, v in inner.items() if k != "checksum"}
        assert inner["checksum"] == _canon_hash(body)


def test_each_export_generates_new_code_and_salt(harness, wizard) -> None:
    """@contract Повторный экспорт выдаёт новый код и новую соль; коды не попадают в логи."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        code1, client_id = _export(h, wizard, CHAT_A)
        file1 = json.loads(_file_text(h, client_id))

        code2, _ = _export(h, wizard, CHAT_A)
        file2 = json.loads(_file_text(h, client_id))

        assert code1 != code2
        assert file1["kdf"]["salt"] != file2["kdf"]["salt"]
        assert code1 not in h.log_text and code2 not in h.log_text


def test_http_export_without_chat_export_is_404(harness, wizard) -> None:
    """@contract Ссылка на экспорт без предшествующего /profile_export -> 404 no_export."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        client_id = _row(h)["client_id"]
        response = h.client.get(f"/profile/{client_id}/export")
        assert response.status_code == 404
        assert response.json()["reason"] == "no_export"


def test_http_profile_card_has_no_secrets(harness, wizard) -> None:
    """@contract GET /profile/{id} отдаёт карточку без chat_ref, кодов и ответов целиком."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        client_id = _row(h)["client_id"]
        response = h.client.get(f"/profile/{client_id}")
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        profile = body["profile"]
        assert set(profile) == {
            "client_id", "name", "inn", "profile_version", "templates_version",
            "updated_at", "answers_hash", "docset", "answers_count",
        }
        assert profile["name"] == ORG
        assert profile["answers_count"] == 9
        assert _row(h)["chat_ref"] not in response.text
        assert "accounting" not in response.text
        assert h.client.get("/profile/cli_unknown").status_code == 404


# --- 3. Импорт ----------------------------------------------------------------
def test_import_three_wrong_codes_then_exhausted(harness, wizard, monkeypatch) -> None:
    """
    @contract Два неверных кода -> «Осталось попыток: 2», затем «: 1»; третий неверный ->
              «сделайте новый экспорт»; профиль и версия не меняются.
    @belief [AUDIT] scrypt здесь заменён на n=2^12 (тот же алгоритм) ради скорости теста;
           реальные параметры N=2^15 проверяются в тестах экспорта/импорта.
    """
    real_derive = profile_service_module.derive_key

    def fast_derive(code, salt, *, n=2 ** 15, r=8, p=1):
        return real_derive(code, salt, n=2 ** 12, r=r, p=p)

    monkeypatch.setattr(profile_service_module, "derive_key", fast_derive)

    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id = _export(h, wizard, CHAT_A)
        file_text = _file_text(h, client_id)

        wizard.send(h, CHAT_A, "/profile_import")
        wizard.send(h, CHAT_A, file_text)
        assert "попыток: 3" in h.sends[-1]["text"]

        wizard.send(h, CHAT_A, "AAAA-BBBB-CCCC")
        assert "Код не подошёл. Осталось попыток: 2." in h.sends[-1]["text"]
        wizard.send(h, CHAT_A, "AAAA-BBBB-CCCC")
        assert "Код не подошёл. Осталось попыток: 1." in h.sends[-1]["text"]
        wizard.send(h, CHAT_A, "AAAA-BBBB-CCCC")
        assert "Попытки закончились — сделайте новый экспорт профиля." in h.sends[-1]["text"]

        assert _row(h)["profile_version"] == 1
        assert len(h.rows("SELECT version FROM profile_versions")) == 1
        assert h.rows("SELECT dialog_json FROM sessions")[0][0] is None, "режим импорта сброшен"

        # Новый импорт после исчерпания попыток снова даёт 3 попытки.
        wizard.send(h, CHAT_A, "/profile_import")
        wizard.send(h, CHAT_A, file_text)
        assert "попыток: 3" in h.sends[-1]["text"]
        assert code not in h.log_text


def test_import_same_file_applies_as_new_version_and_repeat_is_empty_diff(harness, wizard) -> None:
    """
    @contract Верный код -> «Изменений нет … Применить?»; «да» -> версия +1; повторный импорт
              того же файла -> снова пустой diff и версия +1 (история версий растёт).
    @belief [INVARIANT: empty_diff] одинаковый файл не даёт ложных различий.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id = _export(h, wizard, CHAT_A)
        file_text = _file_text(h, client_id)

        reply = _import_flow(h, wizard, CHAT_A, file_text, code)
        assert "Изменений нет — файл совпадает с текущими ответами. Применить как новую версию?" in reply
        wizard.send(h, CHAT_A, "да")
        assert "Импорт применён: версия 2." in h.sends[-1]["text"]
        assert _row(h)["profile_version"] == 2

        reply2 = _import_flow(h, wizard, CHAT_A, file_text, code)
        assert "Изменений нет" in reply2
        wizard.send(h, CHAT_A, "да")
        assert "Импорт применён: версия 3." in h.sends[-1]["text"]

        versions = [int(row[0]) for row in h.rows("SELECT version FROM profile_versions ORDER BY version")]
        assert versions == [1, 2, 3]
        assert _row(h)["profile_version"] == 3


def test_import_cancel_keeps_profile_untouched(harness, wizard) -> None:
    """@contract «нет» на подтверждении импорта -> «Импорт отменён», версия и ответы прежние."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id = _export(h, wizard, CHAT_A)
        file_text = _file_text(h, client_id)

        _import_flow(h, wizard, CHAT_A, file_text, code)
        wizard.send(h, CHAT_A, "нет")

        assert "Импорт отменён. Текущий профиль не изменён." in h.sends[-1]["text"]
        assert _row(h)["profile_version"] == 1
        assert len(h.rows("SELECT version FROM profile_versions")) == 1
        assert h.rows("SELECT dialog_json FROM sessions")[0][0] is None


def test_import_modified_answer_shows_diff_and_applies(harness, wizard) -> None:
    """
    @contract Файл с изменённым ответом -> diff «arm_count: 1_5 → 6_20»; «да» -> версия +1,
              новый ответ применён, остальные сохранены.
    @belief [INVARIANT] diff считается по ключам allowlist, изменённый ответ доезжает до профиля.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id = _export(h, wizard, CHAT_A)
        payload = json.loads(_file_text(h, client_id))

        # Расшифровываем кодом, меняем один ответ, пересчитываем answers_hash/checksum и шифруем снова.
        salt = base64.b64decode(payload["kdf"]["salt"])
        key = derive_key(code, salt)
        inner = json.loads(unseal(key, payload["nonce"], payload["ciphertext"], payload["tag"]).decode("utf-8"))
        inner["answers"]["arm_count"] = "6_20"
        inner["answers_hash"] = _canon_hash(inner["answers"])
        inner["checksum"] = _canon_hash({k: v for k, v in inner.items() if k != "checksum"})
        resealed = seal(key, _canonical(inner).encode("utf-8"))
        modified = dict(payload, nonce=resealed["nonce"], ciphertext=resealed["ciphertext"], tag=resealed["tag"])

        reply = _import_flow(h, wizard, CHAT_A, json.dumps(modified, ensure_ascii=False), code)
        assert "Изменения (1):" in reply
        assert "- arm_count: 1_5 → 6_20" in reply
        assert "Применить? да/нет" in reply

        wizard.send(h, CHAT_A, "да")
        assert "Импорт применён: версия 2." in h.sends[-1]["text"]
        row = _row(h)
        answers = json.loads(row["answers_json"])
        assert answers["arm_count"] == "6_20"
        assert answers["org_type"] == "commercial"
        assert row["answers_hash"] == _canon_hash(answers)
        assert row["profile_version"] == 2


# --- 4. Подмена и битые файлы ------------------------------------------------
@pytest.mark.parametrize("field", ["ciphertext", "tag"])
def test_tampered_ciphertext_or_tag_is_rejected(harness, wizard, field: str) -> None:
    """
    @contract Изменённый один байт ciphertext или тега -> «Код не подошёл» (GCM не подтвердил),
              версия профиля и история версий не меняются, запись не создаётся.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id = _export(h, wizard, CHAT_A)
        payload = json.loads(_file_text(h, client_id))
        answers_before = _row(h)["answers_json"]

        raw = bytearray(base64.b64decode(payload[field]))
        raw[-1] ^= 0x01
        payload[field] = base64.b64encode(bytes(raw)).decode("ascii")

        reply = _import_flow(h, wizard, CHAT_A, json.dumps(payload, ensure_ascii=False), code)

        assert "Код не подошёл" in reply, reply
        assert _row(h)["profile_version"] == 1
        assert _row(h)["answers_json"] == answers_before
        assert len(h.rows("SELECT version FROM profile_versions")) == 1


@pytest.mark.parametrize("variant", ["answers_only", "answers_with_checksum", "answers_hash_only"])
def test_tampered_inner_integrity_is_rejected_without_write(harness, wizard, variant: str) -> None:
    """
    @contract Подмена внутри расшифрованного JSON (ответ без пересчёта, ответ с новым checksum,
              но старым answers_hash, либо только answers_hash) -> «Файл не принят: bad_checksum»;
              профиль не изменён, снимков версий не прибавилось.
    @belief [INVARIANT] целостность проверяется после расшифровки (checksum + answers_hash).
    """
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id = _export(h, wizard, CHAT_A)
        payload = json.loads(_file_text(h, client_id))

        salt = base64.b64decode(payload["kdf"]["salt"])
        key = derive_key(code, salt)
        inner = json.loads(unseal(key, payload["nonce"], payload["ciphertext"], payload["tag"]).decode("utf-8"))
        inner["answers"]["arm_count"] = "50_plus"
        if variant == "answers_with_checksum":
            inner["checksum"] = _canon_hash({k: v for k, v in inner.items() if k != "checksum"})
        elif variant == "answers_hash_only":
            inner["answers"]["arm_count"] = "1_5"
            inner["answers_hash"] = "0" * 64
        resealed = seal(key, _canonical(inner).encode("utf-8"))
        tampered = dict(payload, nonce=resealed["nonce"], ciphertext=resealed["ciphertext"], tag=resealed["tag"])

        reply = _import_flow(h, wizard, CHAT_A, json.dumps(tampered, ensure_ascii=False), code)

        assert "Файл не принят: bad_checksum" in reply, reply
        row = _row(h)
        assert row["profile_version"] == 1
        assert json.loads(row["answers_json"])["arm_count"] == "1_5"
        assert len(h.rows("SELECT version FROM profile_versions")) == 1
        assert h.rows("SELECT dialog_json FROM sessions")[0][0] is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("hello world", "Пришлите файл профиля"),          # не JSON — повтор приглашения
        ('{"schema":"garant-profile/1","x":1}', "Файл не принят: bad_schema."),
        ('{"schema":"garant-profile/2"}', "Файл не принят: bad_kdf."),
        ('{"schema":"garant-profile/2","kdf":{"salt":"AAAA","N":32768,"r":8,"p":1},'
         '"nonce":"","ciphertext":"","tag":""}', "Файл не принят: invalid_file."),
        ('{"schema":"garant-profile/2","kdf":{"salt":"!!!","N":32768,"r":8,"p":1},'
         '"nonce":"AA","ciphertext":"AA","tag":"AA"}', "Файл не принят: bad_kdf."),
    ],
)
def test_malformed_outer_file_is_rejected(harness, wizard, raw: str, expected: str) -> None:
    """@contract Битый/чужой файл снаружи отклоняется с причиной; профиль не создаётся."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        wizard.send(h, CHAT_A, "/profile_import")
        wizard.send(h, CHAT_A, raw)
        assert expected in h.sends[-1]["text"], h.sends[-1]["text"]
        assert _row(h)["profile_version"] == 1


def test_oversized_file_is_rejected(harness, wizard) -> None:
    """@contract Файл больше PROFILE_MAX_FILE_BYTES (64 КБ) -> «Файл не принят: too_big»."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        big = '{"pad":"' + "x" * (h.settings.profile_max_file_bytes + 100) + '"}'
        wizard.send(h, CHAT_A, "/profile_import")
        wizard.send(h, CHAT_A, big)
        assert "Файл не принят: too_big." in h.sends[-1]["text"]


def test_http_import_validates_file(harness, wizard) -> None:
    """@contract POST /profile/import: валидный файл -> token/attempts_left=3; битый -> 400 с причиной."""
    with harness(env=PROFILE_ENV) as h:
        _complete(h, wizard, CHAT_A)
        code, client_id = _export(h, wizard, CHAT_A)
        file_text = _file_text(h, client_id)

        ok = h.client.post("/profile/import", content=file_text.encode("utf-8"),
                           headers={"Content-Type": "application/json"})
        assert ok.status_code == 200
        body = ok.json()
        assert body["ok"] is True and body["attempts_left"] == 3 and body["token"].startswith("imp_")
        assert code not in ok.text

        bad = h.client.post("/profile/import", content=b'{"schema":"x"}',
                            headers={"Content-Type": "application/json"})
        assert bad.status_code == 400
        assert bad.json() == {"ok": False, "reason": "bad_schema"}


# --- 5. Конфликт чужого client_id ---------------------------------------------
def _foreign_import_setup(h, wizard):
    """@contract Профиль в чате A и попытка импорта его файла в чат B (согласие в B принято)."""
    _complete(h, wizard, CHAT_A)
    code, client_id = _export(h, wizard, CHAT_A)
    file_text = _file_text(h, client_id)
    chat_ref_a = _row(h)["chat_ref"]

    wizard.send(h, CHAT_B, "/start")
    wizard.send(h, CHAT_B, "принимаю")
    reply = _import_flow(h, wizard, CHAT_B, file_text, code)
    return code, client_id, file_text, chat_ref_a, reply


def test_foreign_profile_asks_bind_without_overwrite(harness, wizard) -> None:
    """
    @contract Файл с чужим client_id -> вопрос «Привязать его к этому чату?»; до подтверждения
              чужой профиль не перезаписан, в чате B профиля нет.
    @belief [INVARIANT] импорт не перезаписывает чужой профиль без явного согласия.
    """
    with harness(env=PROFILE_ENV) as h:
        _, client_id, _, chat_ref_a, reply = _foreign_import_setup(h, wizard)

        assert f"Это профиль другого чата ({ORG})" in reply
        assert "Привязать его к этому чату?" in reply
        assert "да/нет" in reply
        row = _row(h)
        assert row["client_id"] == client_id
        assert row["chat_ref"] == chat_ref_a, "привязка не должна меняться до подтверждения"
        assert row["profile_version"] == 1
        assert h.rows("SELECT chat_ref FROM client_profiles WHERE chat_ref = ?",
                      (hash_ref("max", CHAT_B, h.settings.hash_key),)) == []


def _export_in_chat(h, wizard, chat: int) -> tuple[str, str]:
    """@contract /profile_export в конкретном чате -> (код, client_id этого чата) при нескольких профилях."""
    wizard.send(h, chat, "/profile_export")
    match = CODE_RE.search(h.sends[-1]["text"])
    assert match, h.sends[-1]["text"]
    chat_ref = hash_ref("max", chat, h.settings.hash_key)
    rows = h.rows("SELECT client_id FROM client_profiles WHERE chat_ref = ?", (chat_ref,))
    assert len(rows) == 1, rows
    return match.group(0), str(rows[0][0])


def _applied_reply(h, version: int) -> str:
    """@contract Фактический текст «импорт применён» из движка для указанной версии."""
    return h.app.state.engine.text("import_applied").format(version=str(version))


def _events(h) -> list[tuple[str, str]]:
    """@contract Пары (event, subject) из audit_log в порядке записи."""
    return [(str(row[0]), str(row[1])) for row in h.rows("SELECT event, subject FROM audit_log ORDER BY id")]


def test_foreign_bind_confirmation_binds_profile(harness, wizard) -> None:
    """
    @contract «да» при конфликте привязывает чужой профиль к этому чату: одна запись профиля (без дубля),
              chat_ref = HMAC чата B; версия НЕ растёт (содержимое файла совпадает: привязка — не правка);
              аудит profile_rebind + profile_bound + profile_imported; profile_detached нет
              (у чата B своего профиля не было).
    @arbitration Версия — версия содержимого (org/answers): bind её не меняет
           (`version_stable_on_rebind`), факт привязки фиксируется аудитом.
    @belief [INVARIANT: bind_no_dup] привязка переносит существующий профиль, а не создаёт второй.
    """
    with harness(env=PROFILE_ENV) as h:
        _, client_id, _, chat_ref_a, _ = _foreign_import_setup(h, wizard)

        wizard.send(h, CHAT_B, "да")

        reply = h.sends[-1]["text"]
        assert reply == _applied_reply(h, 1), reply
        assert "версия 1" in reply.lower(), f"ожидался текст про версию 1: {reply}"

        rows = h.rows("SELECT client_id, chat_ref, profile_version FROM client_profiles")
        assert len(rows) == 1, rows
        assert rows[0][0] == client_id
        assert rows[0][1] == hash_ref("max", CHAT_B, h.settings.hash_key)
        assert rows[0][2] == 1, "версия содержимого при bind не меняется (version_stable_on_rebind)"
        assert h.rows("SELECT COUNT(*) FROM profile_versions")[0][0] == 1, "новая версия не создаётся"
        assert h.rows("SELECT COUNT(*) FROM client_profiles WHERE chat_ref = ?", (chat_ref_a,))[0][0] == 0, \
            "профиль больше не привязан к старому чату"

        events = _events(h)
        assert ("profile_rebind", client_id) in events
        assert ("profile_bound", client_id) in events
        assert ("profile_imported", client_id) in events
        assert all(event != "profile_detached" for event, _ in events), "у чата B своего профиля не было"
        chat_hash_b = hash_ref("max", CHAT_B, h.settings.hash_key)
        dialog_b = h.rows("SELECT dialog_json FROM sessions WHERE chat_id_hash = ?", (chat_hash_b,))[0][0]
        assert dialog_b is None, "режим импорта чата B должен быть сброшен после применения"


def test_rebind_detaches_previous_chat_profile_and_keeps_it(harness, wizard) -> None:
    """
    @contract У чата B был свой профиль: bind чужого профиля отвязывает прежний (chat_ref = NULL,
              строка и её версии остаются в БД — не удаляются), чужий профиль получает chat_ref чата B;
              аудит: profile_rebind + profile_bound + profile_detached (прежний профиль B) + profile_imported;
              версия привязанного профиля не растёт (содержимое совпадает с файлом).
    @belief [INVARIANT: rebind_history] история прежнего профиля чата сохраняется.
    @belief [INVARIANT: no_unique_crash] UNIQUE(client_profiles.chat_ref) не нарушается.
    """
    other_route = ["6_20", "hr", "win11", "secret_net", "none", "uz2", "yes", "-"]
    with harness(env=PROFILE_ENV) as h:
        # 1. У чата B — собственный профиль (школа, другой маршрут ответов).
        _complete(h, wizard, CHAT_B, org_type="school", answers=other_route)
        chat_ref_b = hash_ref("max", CHAT_B, h.settings.hash_key)
        old_b = str(h.rows("SELECT client_id FROM client_profiles WHERE chat_ref = ?", (chat_ref_b,))[0][0])

        # 2. У чата A — свой профиль и его экспорт.
        _complete(h, wizard, CHAT_A)
        code, client_id_a = _export_in_chat(h, wizard, CHAT_A)
        file_text = _file_text(h, client_id_a)
        assert client_id_a != old_b

        # 3. Чат B импортирует файл чата A и подтверждает привязку.
        reply = _import_flow(h, wizard, CHAT_B, file_text, code)
        assert "Это профиль другого чата" in reply and "Привязать его к этому чату?" in reply
        wizard.send(h, CHAT_B, "да")

        assert h.sends[-1]["text"] == _applied_reply(h, 1), h.sends[-1]["text"]

        rows = {str(r[0]): (r[1], int(r[2])) for r in h.rows(
            "SELECT client_id, chat_ref, profile_version FROM client_profiles"
        )}
        assert set(rows) == {client_id_a, old_b}, "обе записи остаются в БД"
        assert rows[client_id_a] == (chat_ref_b, 1), "чужой профиль привязан к чату B, версия не выросла"
        assert rows[old_b] == (None, 1), "прежний профиль чата B отвязан (chat_ref IS NULL), но не удалён"

        assert h.rows("SELECT COUNT(*) FROM profile_versions WHERE client_id = ?", (old_b,))[0][0] == 1
        assert h.rows("SELECT COUNT(*) FROM profile_versions WHERE client_id = ?", (client_id_a,))[0][0] == 1

        events = _events(h)
        assert ("profile_rebind", client_id_a) in events
        assert ("profile_bound", client_id_a) in events
        assert ("profile_detached", old_b) in events
        assert ("profile_imported", client_id_a) in events

        # Дальше чат B узнаётся по привязанному профилю.
        wizard.send(h, CHAT_B, "/profile")
        assert "Версия: 1" in h.sends[-1]["text"]
