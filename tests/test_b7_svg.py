# MODULE: tests.test_b7_svg
# PURPOSE: B7: SVG-схема инфраструктуры — детерминизм layout, валидность и экранирование, санитайз,
#          LLM-улучшайзер (флаг/фолбэк/лимит), schema.svg в ZIP, эндпоинт GET /documents/schema.svg, приватность.
# CONTRACT: одинаковый вход -> байт-в-байт тот же SVG; только whitelisted-теги и экранированный текст;
#           sanitize_svg отвергает script/on*/javascript:/data:/foreignObject/image/DOCTYPE/внешние ссылки;
#           LLM только координаты/подписи, при любой ошибке — детерминированный фолбэк; сеть в тестах запрещена.
# DEPENDENCIES: app.core.svg.{schema,sanitize,llm}, app.core.docgen.zip_builder, tests.conftest
# GRACE-MARKUP: v21.0
"""SVG-схема B7: unit-тесты layout/санитайза/LLM + сквозные проверки ZIP и эндпоинта (сеть подменена)."""

from __future__ import annotations

import io
import json
import re
import urllib.error
import zipfile
from xml.etree import ElementTree

import pytest

from app.config import SCENARIO_FILE
from app.core.docgen import zip_builder as zip_builder_module
from app.core.docgen.render import load_labels
from app.core.docgen.zip_builder import README_NAME, SCHEMA_NAME
from app.core.svg import llm as llm_module
from app.core.svg.sanitize import ALLOWED_TAGS, SvgSanitizeError, sanitize_svg
from app.core.svg.schema import (
    ANNOTATION_MAX,
    CANVAS_H,
    CANVAS_W,
    MOVABLE_IDS,
    apply_improvements,
    build_layout,
    build_schema,
    describe_layout,
)

LABELS = load_labels(SCENARIO_FILE)
SVG_NS = "{http://www.w3.org/2000/svg}"
ORG = {
    "name_full": "ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ «РОМАШКА»",
    "name_short": "ООО «РОМАШКА»",
    "inn": "7736050003",
    "ogrn": "1027700132195",
    "kpp": "773601001",
    "address": "119034, г. Москва, ул. Пречистенка, д. 10",
}
ANSWERS = {
    "org_type": "university", "arm_count": "6_20", "arm_purpose": "education", "os": "win10",
    "szi": "vipnet", "fstek_license": "fstek", "fstek_number": "12345", "uz_level": "uz3",
    "frdo": "no", "email_kp": "-",
}
ROUTE = ["6_20", "education", "win10", "vipnet", "none", "uz3", "no", "пропустить"]
PROFILE_ENV = {
    "PROFILE_MASTER_KEY": "test-master-key-0123456789abcdef0123456789abcdef",
    "HASH_SALT": "test-salt-0123456789abcdef0123456789abcdef",
}
LLM_ENV = {
    "SVG_LLM_ENABLED": "1",
    "OPENROUTER_API_KEY": "test-openrouter-key",
    "SVG_LLM_MODEL": "test/free-model",
    "SVG_LLM_BASE_URL": "https://openrouter.invalid/api/v1/chat/completions",
    "SVG_LLM_RETRIES": "0",
    "SVG_LLM_TIMEOUT_S": "5",
}
ARM_LABELS = {"1_5": "1–5", "6_20": "6–20", "21_50": "21–50", "50_plus": "более 50"}
URL_RE = re.compile(r"https://mvp\.garant-plus\.pro/d/([A-Za-z0-9_\-]+)")


# --- вспомогательное ----------------------------------------------------------
def _local(tag: str) -> str:
    """@contract Локальное имя XML-тега без namespace."""
    return tag.rsplit("}", 1)[-1].lower()


def _texts(svg: str) -> list[str]:
    """@contract Все текстовые узлы <text> разобранного SVG."""
    root = ElementTree.fromstring(svg)
    return [node.text or "" for node in root.iter(f"{SVG_NS}text")]


def _rows(h, sql: str, params: tuple = ()) -> list[dict]:
    """@contract Чтение тестовой БД (имена колонок как в SQLite)."""
    import sqlite3

    conn = sqlite3.connect(str(h.db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _complete_and_confirm(h, wizard, chat: int, org: str = "ООО Ромашка") -> str:
    """@contract Полный проход анкеты + «подтвердить» -> токен ZIP из ответа бота."""
    wizard.enter_questions(h, chat, org=org)
    wizard.send(h, chat, "university")
    for value in ROUTE:
        wizard.send(h, chat, value)
    assert wizard.send(h, chat, "подтвердить").json()["state"] == "build"
    reply = h.sends[-1]["text"]
    match = URL_RE.search(reply)
    assert match, reply[:200]
    return match.group(1)


def _download_zip(h, token: str) -> zipfile.ZipFile:
    """@contract Скачивает ZIP по одноразовой ссылке и открывает его из памяти."""
    response = h.client.get(f"/d/{token}")
    assert response.status_code == 200, response.text
    return zipfile.ZipFile(io.BytesIO(response.content))


class _FakeHTTPResponse:
    """@contract Минимальный ответ urlopen: read() + контекст-менеджер."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


def _openrouter_body(content: str) -> bytes:
    """@contract Тело ответа OpenRouter с заданным content модели."""
    return json.dumps({"choices": [{"message": {"content": content}}]}, ensure_ascii=False).encode("utf-8")


def _install_urlopen(monkeypatch, *, body: bytes | None = None, exc: BaseException | None = None) -> list[dict]:
    """@contract Подменяет urllib.request.urlopen: пишет вызовы, отдаёт тело или исключение."""
    calls: list[dict] = []

    def fake(request, timeout=None):
        calls.append({
            "url": request.full_url,
            "headers": {name.lower(): value for name, value in request.header_items()},
            "data": request.data,
            "timeout": timeout,
        })
        if exc is not None:
            raise exc
        return _FakeHTTPResponse(body if body is not None else b"{}")

    monkeypatch.setattr(llm_module.urllib.request, "urlopen", fake)
    return calls


def _suggestion_payload(positions: dict | None = None, annotations: dict | None = None) -> dict:
    """@contract Предложение LLM в формате, который понимает apply_improvements."""
    payload: dict = {}
    if positions is not None:
        payload["positions"] = positions
    if annotations is not None:
        payload["annotations"] = annotations
    return payload


# --- 1. Детерминизм и содержимое layout ---------------------------------------
def test_schema_is_byte_for_byte_deterministic() -> None:
    """@contract Одинаковые org+answers -> байт-в-байт одинаковый SVG и одинаковый layout."""
    first = build_schema(ORG, ANSWERS, LABELS)
    second = build_schema(dict(ORG), dict(ANSWERS), LABELS)

    assert first == second
    assert first.encode("utf-8") == second.encode("utf-8")
    assert build_layout(ORG, ANSWERS, LABELS) == build_layout(ORG, ANSWERS, LABELS)
    assert len(first.encode("utf-8")) > 200


def test_schema_valid_xml_viewbox_and_no_placeholders() -> None:
    """@contract SVG парсится ElementTree: корень svg, viewBox 1200x760, только whitelisted-теги, без '{{'."""
    svg = build_schema(ORG, ANSWERS, LABELS)

    root = ElementTree.fromstring(svg)
    assert _local(root.tag) == "svg"
    assert root.attrib.get("viewBox") == f"0 0 {CANVAS_W} {CANVAS_H}"
    tags = {_local(node.tag) for node in root.iter()}
    assert tags <= set(ALLOWED_TAGS), tags - set(ALLOWED_TAGS)
    assert {"svg", "rect", "text", "line", "path"} <= tags
    assert "{{" not in svg and "}}" not in svg
    assert "<script" not in svg.lower()


@pytest.mark.parametrize("arm_value", list(ARM_LABELS))
def test_arm_count_range_labels_without_invented_numbers(arm_value: str) -> None:
    """
    @contract Число АРМ показывается только диапазоном из ответа (1–5/6–20/21–50/более 50);
              точное число АРМ не выдумывается — других «N АРМ» в схеме нет.
    """
    answers = dict(ANSWERS, arm_count=arm_value)
    svg = build_schema(ORG, answers, LABELS)
    texts = _texts(svg)

    expected = f"{ARM_LABELS[arm_value]} АРМ"
    assert any(expected in text for text in texts), texts
    assert any("назначение: учебный процесс" in text for text in texts)
    found: set[str] = set()
    for text in texts:
        if text.strip() == "АРМ":
            continue  # заголовок блока, не число
        found.update(re.findall(r"(?:более \d+|\d+(?:[–-]\d+)?)\s*АРМ", text))
    assert found == {expected}, f"в схеме появились другие числа АРМ: {found}"


def test_arm_count_change_changes_schema() -> None:
    """@contract Разный arm_count -> разный SVG (схема не «залипает» на одном диапазоне)."""
    first = build_schema(ORG, dict(ANSWERS, arm_count="1_5"), LABELS)
    second = build_schema(ORG, dict(ANSWERS, arm_count="50_plus"), LABELS)

    assert first != second
    assert "1–5 АРМ" in " ".join(_texts(first))
    assert "более 50 АРМ" in " ".join(_texts(second))


@pytest.mark.parametrize(("org_type", "label"), [("university", "Вуз"), ("school", "Школа"), ("dpo", "ДПО")])
def test_org_type_subtitle_present(org_type: str, label: str) -> None:
    """@contract Тип организации из ответа попадает в подзаголовок схемы («Тип организации: …»)."""
    svg = build_schema(ORG, dict(ANSWERS, org_type=org_type), LABELS)
    assert f"Тип организации: {label}" in _texts(svg)


def test_org_type_change_changes_schema() -> None:
    """@contract Другой org_type -> другой SVG."""
    assert build_schema(ORG, dict(ANSWERS, org_type="university"), LABELS) != build_schema(
        ORG, dict(ANSWERS, org_type="commercial"), LABELS
    )


@pytest.mark.parametrize(("os_value", "os_label"), [("linux", "Linux"), ("astra", "Astra Linux"), ("win11", "Windows 11")])
def test_os_label_present(os_value: str, os_label: str) -> None:
    """@contract Подпись ОС из ответа присутствует в схеме."""
    svg = build_schema(ORG, dict(ANSWERS, os=os_value), LABELS)
    assert os_label in _texts(svg)


@pytest.mark.parametrize(
    ("szi_value", "szi_label"),
    [("secret_net", "Secret Net"), ("cryptopro", "КриптоПро CSP"), ("none", "нет (не установлены)")],
)
def test_szi_label_present(szi_value: str, szi_label: str) -> None:
    """@contract Подпись СЗИ из ответа присутствует в схеме; «нет» -> «нет (не установлены)»."""
    svg = build_schema(ORG, dict(ANSWERS, szi=szi_value), LABELS)
    assert szi_label in _texts(svg)


def test_os_and_szi_change_changes_schema() -> None:
    """@contract Смена ОС и СЗИ меняет SVG."""
    base = build_schema(ORG, ANSWERS, LABELS)
    assert base != build_schema(ORG, dict(ANSWERS, os="astra"), LABELS)
    assert base != build_schema(ORG, dict(ANSWERS, szi="cryptopro"), LABELS)


def test_org_requisites_and_facts_are_in_schema() -> None:
    """@contract Реквизиты организации (название, ИНН, ОГРН) и факты (УЗ, лицензия, ФРДО) — в текстах схемы."""
    svg = build_schema(ORG, ANSWERS, LABELS)
    joined = re.sub(r"\s+", " ", "\n".join(_texts(svg)))

    assert ORG["name_full"] in joined
    assert "ИНН: 7736050003" in joined
    assert "1027700132195" in joined
    assert "Уровень защищённости: УЗ-3" in joined
    assert "Лицензия ФСТЭК/ФСБ: есть ФСТЭК (№ 12345)" in joined
    assert "Комплект ФРДО: нет" in joined
    assert "защищённый контур" in joined


def test_empty_answers_still_render_valid_schema() -> None:
    """@contract Пустые org/answers -> валидная схема с «не указано»/«Организация не указана»/«ИНН: —»."""
    svg = build_schema({}, {}, LABELS)
    ElementTree.fromstring(svg)
    joined = " ".join(_texts(svg))
    assert "Организация не указана" in joined
    assert "ИНН: —" in joined
    assert "АРМ: не указано" in joined or "не указано" in joined
    assert "{{" not in svg


# --- 2. XSS-экранирование -----------------------------------------------------
def test_org_name_xss_is_escaped() -> None:
    """
    @contract Название организации с <script>, кавычками и & экранируется: сырых тегов нет,
              on* не становится атрибутом, SVG остаётся валидным и проходит санитайз.
    @belief [INVARIANT: escape_all_text] html.escape применяется к каждому текстовому узлу.
    """
    xss_name = 'ООО "<script>alert(1)</script>" & <img src=x onerror=alert(1)>'
    org = dict(ORG, name_full=xss_name, name_short=xss_name)

    svg = build_schema(org, ANSWERS, LABELS)
    sanitize_svg(svg)  # не должно поднимать ошибку

    lowered = svg.lower()
    assert "<script" not in lowered
    assert "<img" not in lowered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in svg
    assert "&amp;" in svg

    root = ElementTree.fromstring(svg)
    for node in root.iter():
        assert _local(node.tag) in ALLOWED_TAGS
        for attr in node.attrib:
            assert not _local(attr).startswith("on"), f"обработчик стал атрибутом: {attr}"
    joined = "\n".join(t for t in _texts(svg))
    assert "<script>alert(1)</script>" in joined, "в тексте (после декодирования) исходная строка сохраняется"
    assert "onerror=alert(1)" in joined


# --- 3. Санитайз ---------------------------------------------------------------
def test_sanitize_accepts_legit_svg_with_all_allowed_tags() -> None:
    """@contract Легитимный SVG со всеми whitelisted-тегами и внутренними ссылками проходит без изменений."""
    legit = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        "<defs><marker id=\"arr\"><path d=\"M 0 0 L 10 5 z\"/></marker></defs>"
        "<g><rect x=\"1\" y=\"1\" width=\"10\" height=\"10\" fill=\"url(#grad)\"/>"
        "<circle cx=\"5\" cy=\"5\" r=\"3\"/><line x1=\"0\" y1=\"0\" x2=\"5\" y2=\"5\" marker-end=\"url(#arr)\"/>"
        "<polyline points=\"0,0 5,5\"/><path d=\"M 0 0 L 1 1\" href=\"#arr\"/>"
        "<text x=\"2\" y=\"2\">ok &amp; fine</text></g></svg>"
    )
    assert sanitize_svg(legit) == legit


def test_sanitize_keeps_generated_schema_unchanged() -> None:
    """@contract Сгенерированная схема уже санитизирована: sanitize_svg(svg) == svg (идемпотентно)."""
    svg = build_schema(ORG, ANSWERS, LABELS)
    assert sanitize_svg(svg) == svg
    assert sanitize_svg(sanitize_svg(svg)) == svg


BAD_SVGS = [
    ("script_tag", "<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"),
    ("script_nested", "<svg xmlns='http://www.w3.org/2000/svg'><g><rect/><script>alert(1)</script></g></svg>"),
    ("onload_attr", "<svg xmlns='http://www.w3.org/2000/svg'><rect onload='x'/></svg>"),
    ("onclick_attr", "<svg xmlns='http://www.w3.org/2000/svg'><text onclick='x()'>a</text></svg>"),
    ("onmouseover_attr", "<svg xmlns='http://www.w3.org/2000/svg'><rect onmouseover='alert(1)'/></svg>"),
    ("javascript_href", "<svg xmlns='http://www.w3.org/2000/svg'><rect href='javascript:alert(1)'/></svg>"),
    (
        "style_javascript",
        "<svg xmlns='http://www.w3.org/2000/svg' style='background:url(javascript:alert(1))'><rect/></svg>",
    ),
    (
        "style_data_uri",
        "<svg xmlns='http://www.w3.org/2000/svg'><rect style='fill:url(data:image/svg+xml;base64,AAAA)'/></svg>",
    ),
    (
        "external_xlink_href",
        "<svg xmlns='http://www.w3.org/2000/svg' xmlns:xlink='http://www.w3.org/1999/xlink'>"
        "<rect xlink:href='http://evil.example/x.svg'/></svg>",
    ),
    ("external_href", "<svg xmlns='http://www.w3.org/2000/svg'><rect href='https://evil.example/'/></svg>"),
    ("src_attr", "<svg xmlns='http://www.w3.org/2000/svg'><rect src='http://evil.example/x.png'/></svg>"),
    ("data_uri", "<svg xmlns='http://www.w3.org/2000/svg'><rect href='data:image/png;base64,AAAA'/></svg>"),
    ("foreign_object", "<svg xmlns='http://www.w3.org/2000/svg'><foreignObject><div/></foreignObject></svg>"),
    ("image_tag", "<svg xmlns='http://www.w3.org/2000/svg'><image href='#x'/></svg>"),
    ("style_tag", "<svg xmlns='http://www.w3.org/2000/svg'><style>rect{fill:red}</style><rect/></svg>"),
    ("use_tag", "<svg xmlns='http://www.w3.org/2000/svg'><use href='#a'/></svg>"),
    ("a_tag", "<svg xmlns='http://www.w3.org/2000/svg'><a href='#x'><text>t</text></a></svg>"),
    ("animate_tag", "<svg xmlns='http://www.w3.org/2000/svg'><rect><animate attributeName='x' to='10'/></rect></svg>"),
    ("iframe_tag", "<svg xmlns='http://www.w3.org/2000/svg'><iframe src='#x'/></svg>"),
    ("doctype", "<!DOCTYPE svg PUBLIC '-//W3C//DTD SVG 1.1//EN' 'http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd'>"
                "<svg xmlns='http://www.w3.org/2000/svg'/>"),
    ("entity", "<!ENTITY xxe SYSTEM 'file:///etc/passwd'><svg xmlns='http://www.w3.org/2000/svg'/>"),
    ("external_css_url", "<svg xmlns='http://www.w3.org/2000/svg'><rect fill='url(http://evil.example/x.svg#a)'/></svg>"),
    ("malformed_url", "<svg xmlns='http://www.w3.org/2000/svg'><rect fill='url('/></svg>"),
    ("empty", ""),
    ("not_xml", "просто текст"),
    ("root_not_svg", "<html xmlns='http://www.w3.org/1999/xhtml'><body/></html>"),
]


@pytest.mark.parametrize(("name", "bad_svg"), BAD_SVGS, ids=[item[0] for item in BAD_SVGS])
def test_sanitize_rejects_forbidden_constructs(name: str, bad_svg: str) -> None:
    """@contract Каждый запрещённый конструктив отвергается SvgSanitizeError (и ничего не отдаётся наружу)."""
    with pytest.raises(SvgSanitizeError):
        sanitize_svg(bad_svg)


def test_sanitize_allows_internal_refs_only() -> None:
    """@contract Внутренние ссылки (#…) и url(#…) разрешены, внешние — нет (позитив/негатив пара)."""
    internal = ('<svg xmlns="http://www.w3.org/2000/svg"><rect fill="url(#g)" href="#a" '
                'marker-end="url(#arrow)"/></svg>')
    assert sanitize_svg(internal) == internal
    for external in (
        '<svg xmlns="http://www.w3.org/2000/svg"><rect fill="url(http://x/g)"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><rect href="//evil.example/x"/></svg>',
    ):
        with pytest.raises(SvgSanitizeError):
            sanitize_svg(external)


def test_sanitize_allows_scheme_like_strings_in_text_nodes() -> None:
    """
    @contract «javascript:» и «data:» в ТЕКСТОВОМ узле — инертные данные, а не URI: sanitize_svg пропускает.
    @belief [INVARIANT: schemes_only_in_attributes] опасные схемы запрещены только в значениях атрибутов
           (href/xlink:href/src/style/url()), поэтому экранированный текст не ломает схему.
    """
    for payload in ("javascript:alert(1)", "data:image/png;base64,AAAA"):
        svg = (
            "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 10 10'>"
            f"<text x='1' y='5'>{payload}</text></svg>"
        )
        assert sanitize_svg(svg) == svg
        root = ElementTree.fromstring(svg)
        for node in root.iter():
            for value in node.attrib.values():
                lowered = value.lower()
                assert "javascript:" not in lowered and "data:" not in lowered, value
        assert [node.text for node in root.iter(f"{SVG_NS}text")] == [payload]
        assert f">{payload}</text>" in svg, "опасная строка осталась только текстом внутри <text>"


# --- 4. LLM-улучшайзер ---------------------------------------------------------
def test_llm_disabled_makes_no_network_call(harness, monkeypatch) -> None:
    """
    @contract SVG_LLM_ENABLED=0 (по умолчанию) -> сеть не вызывается вовсе; схема детерминированная.
    @belief [INVARIANT: llm_off_by_default] без явного флага никаких внешних запросов.
    """
    with harness() as h:
        assert h.settings.svg_llm_enabled is False
        calls = _install_urlopen(monkeypatch, exc=AssertionError("network call forbidden"))

        svg = h.app.state.docgen.build_schema_svg(ORG, ANSWERS)

        assert calls == [], "при выключенном флаге urlopen не должен вызываться"
        assert svg == build_schema(ORG, ANSWERS, LABELS)


def test_llm_flag_on_without_key_or_model_makes_no_call(harness, monkeypatch) -> None:
    """@contract Флаг включён, но нет ключа/модели -> LLM не вызывается (безопасный фолбэк)."""
    with harness(env={"SVG_LLM_ENABLED": "1"}) as h:
        calls = _install_urlopen(monkeypatch, exc=AssertionError("network call forbidden"))
        svg = h.app.state.docgen.build_schema_svg(ORG, ANSWERS)
        assert calls == []
        assert svg == build_schema(ORG, ANSWERS, LABELS)


def test_llm_improvements_applied_and_svg_valid(harness, monkeypatch) -> None:
    """
    @contract С флагом и валидным ответом LLM применяются только координаты/подписи:
              блоки сдвинуты в пределах холста, подписи добавлены, SVG валиден и санитизирован;
              на одну сборку — ровно один запрос; ключ уходит только в заголовке и не логируется.
    """
    suggestion = _suggestion_payload(
        positions={"arms": [80, 420], "os": [450, 420], "szi": [820, 420]},
        annotations={"arms": "6–20 АРМ в учебном процессе", "org": "Подпись организации"},
    )
    baseline = build_schema(ORG, ANSWERS, LABELS)
    with harness(env=LLM_ENV) as h:
        calls = _install_urlopen(monkeypatch, body=_openrouter_body(json.dumps(suggestion, ensure_ascii=False)))

        svg = h.app.state.docgen.build_schema_svg(ORG, ANSWERS)

        assert len(calls) == 1, "ровно один запрос на сборку"
        sent = json.loads(calls[0]["data"].decode("utf-8"))
        assert sent["model"] == "test/free-model"
        assert calls[0]["url"] == LLM_ENV["SVG_LLM_BASE_URL"]
        assert calls[0]["headers"]["authorization"] == "Bearer test-openrouter-key"
        assert "movable" in sent["messages"][1]["content"]

        assert svg != baseline, "улучшения LLM должны изменить компоновку"
        assert sanitize_svg(svg) == svg
        root = ElementTree.fromstring(svg)
        assert _local(root.tag) == "svg"
        texts = _texts(svg)
        assert "6–20 АРМ в учебном процессе" in texts
        assert "Подпись организации" in texts
        assert 'y="450"' in svg, "блоки сдвинуты на y=420 (заголовок блока на +30)"
        assert 'y="280"' not in svg, "старая позиция заголовков блоков (250+30) не должна остаться"
        assert "test-openrouter-key" not in h.log_text


def test_llm_annotation_markup_is_escaped(harness, monkeypatch) -> None:
    """@contract Разметка в подписи LLM (<script>) экранируется на рендере: тегов в SVG нет, санитайз проходит."""
    suggestion = _suggestion_payload(annotations={"arms": "<script>alert(1)</script>"})
    with harness(env=LLM_ENV) as h:
        _install_urlopen(monkeypatch, body=_openrouter_body(json.dumps(suggestion, ensure_ascii=False)))

        svg = h.app.state.docgen.build_schema_svg(ORG, ANSWERS)

        assert "<script" not in svg.lower()
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in svg
        sanitize_svg(svg)
        ElementTree.fromstring(svg)


DANGEROUS_ANNOTATIONS = [
    ("javascript_scheme", "javascript:alert(1)"),
    ("event_handler", "onclick = alert(1)"),
    ("data_scheme", "data:text/html;base64,PGh0bWw+"),
    ("onload_spaced", "onload = x()"),
    ("int_not_str", 123),
    ("list_not_str", ["x"]),
]


@pytest.mark.parametrize(("name", "payload"), DANGEROUS_ANNOTATIONS, ids=[item[0] for item in DANGEROUS_ANNOTATIONS])
def test_llm_dangerous_annotation_falls_back_to_deterministic(harness, monkeypatch, name, payload) -> None:
    """
    @contract Недоверенный ответ модели с опасной подписью (схема javascript:/data:, обработчик on*=,
              нестроковое значение) отбрасывается целиком: сборка откатывается на детерминированную схему,
              в лог пишется llm_fallback, в SVG нет опасных конструкций.
    @belief [INVARIANT: llm_fallback] недоверенный ответ модели не влияет на выдаваемую схему.
    @belief [REGRESSION: D6] До фикса подпись применялась как экранированный текст.
    """
    suggestion = _suggestion_payload(annotations={"arms": payload})
    baseline = build_schema(ORG, ANSWERS, LABELS)
    with harness(env=LLM_ENV) as h:
        calls = _install_urlopen(monkeypatch, body=_openrouter_body(json.dumps(suggestion, ensure_ascii=False)))

        svg = h.app.state.docgen.build_schema_svg(ORG, ANSWERS)

        assert svg == baseline, f"{name}: ожидался фолбэк на детерминированную схему"
        assert len(calls) == 1
        lowered = svg.lower()
        for bad in ("javascript:", "data:text/html", "onclick", "onload"):
            assert bad not in lowered, f"{name}: в SVG осталась опасная конструкция {bad}"
        assert "llm_fallback" in h.log_text, f"{name}: нет WARNING llm_fallback"


@pytest.mark.parametrize(
    ("name", "suggestion"),
    [
        ("string", "not-a-dict"),
        ("int", 123),
        ("list", ["arms"]),
        ("annotations_not_dict", {"annotations": "arms: text"}),
        ("positions_not_dict", {"positions": "80,420"}),
        ("annotations_list", {"annotations": ["<script>"]}),
    ],
    ids=["string", "int", "list", "annotations_not_dict", "positions_not_dict", "annotations_list"],
)
def test_llm_non_dict_suggestion_falls_back(harness, monkeypatch, name, suggestion) -> None:
    """
    @contract Не-dict предложение (или не-dict секции positions/annotations) от LLM -> фолбэк на
              детерминированную схему + WARNING llm_fallback (недоверенный ответ не применяется).
    """
    baseline = build_schema(ORG, ANSWERS, LABELS)
    with harness(env=LLM_ENV) as h:
        monkeypatch.setattr(zip_builder_module, "request_suggestion", lambda *a, **kw: suggestion)

        svg = h.app.state.docgen.build_schema_svg(ORG, ANSWERS)

        assert svg == baseline, f"{name}: ожидался фолбэк"
        assert "llm_fallback" in h.log_text, f"{name}: нет WARNING llm_fallback"


def test_llm_markup_keys_are_ignored(harness, monkeypatch) -> None:
    """@contract Ответ LLM с полем «svg»/«html» (разметка) игнорируется: принимаются только positions/annotations."""
    content = json.dumps({"svg": "<svg onload='alert(1)'></svg>", "html": "<b>x</b>"})
    baseline = build_schema(ORG, ANSWERS, LABELS)
    with harness(env=LLM_ENV) as h:
        calls = _install_urlopen(monkeypatch, body=_openrouter_body(content))

        svg = h.app.state.docgen.build_schema_svg(ORG, ANSWERS)

        assert svg == baseline
        assert len(calls) == 1
        assert "onload" not in svg.lower()


def test_apply_improvements_clamps_and_rolls_back_bad_positions() -> None:
    """
    @contract Координаты LLM валидируются: мусор игнорируется, выход за холст обрезается,
              наложение на другой блок/факт откатывает блок на исходную позицию, неизвестные id игнорируются.
    """
    layout = build_layout(ORG, ANSWERS, LABELS)
    original = {block["id"]: (block["x"], block["y"]) for block in layout["blocks"]}

    clamped = apply_improvements(layout, {"positions": {"os": [9999, 420]}})
    os_block = next(b for b in clamped["blocks"] if b["id"] == "os")
    assert (os_block["x"], os_block["y"]) == (CANVAS_W - 300, 420)

    garbage = apply_improvements(layout, {"positions": {"arms": ["<script>", 1], "nope": [10, 10]}})
    arms_block = next(b for b in garbage["blocks"] if b["id"] == "arms")
    assert (arms_block["x"], arms_block["y"]) == original["arms"]

    overlap = apply_improvements(layout, {"positions": {"arms": [80, 420], "os": [80, 420]}})
    by_id = {b["id"]: b for b in overlap["blocks"]}
    assert (by_id["arms"]["x"], by_id["arms"]["y"]) == (80, 420)
    assert (by_id["os"]["x"], by_id["os"]["y"]) == original["os"], "наложение откатывает блок"

    on_fact = apply_improvements(layout, {"positions": {"arms": [60, 620]}})
    arms_on_fact = next(b for b in on_fact["blocks"] if b["id"] == "arms")
    assert (arms_on_fact["x"], arms_on_fact["y"]) == original["arms"], "блок не наезжает на факты"

    long_text = apply_improvements(layout, {"annotations": {"arms": "я" * 200, "unknown": "x"}})
    arms_annot = next(b for b in long_text["blocks"] if b["id"] == "arms")
    assert arms_annot["lines"][-1] == "я" * ANNOTATION_MAX
    assert len(arms_annot["lines"]) == len(next(b for b in layout["blocks"] if b["id"] == "arms")["lines"]) + 1


def test_describe_layout_is_json_for_llm_only() -> None:
    """@contract describe_layout -> JSON с canvas/blocks(id,title,lines,x,y,w,h)/facts/contour/movable."""
    layout = build_layout(ORG, ANSWERS, LABELS)
    described = json.loads(describe_layout(layout))

    assert described["canvas"] == {"w": CANVAS_W, "h": CANVAS_H}
    assert described["movable"] == list(MOVABLE_IDS)
    assert [b["id"] for b in described["blocks"]] == ["org", "arms", "os", "szi"]
    assert all(set(b) == {"id", "title", "lines", "x", "y", "w", "h"} for b in described["blocks"])
    assert described["contour"]["label"] == "защищённый контур"
    assert len(described["facts"]) == 3


@pytest.mark.parametrize(
    ("name", "body", "exc"),
    [
        ("http_500", None, urllib.error.HTTPError("https://openrouter.invalid", 500, "Server Error", {}, None)),
        ("timeout", None, TimeoutError("timed out")),
        ("broken_json_body", b"<html>oops</html>", None),
        ("content_not_json", _openrouter_body("извините, не могу помочь"), None),
        ("empty_choices", b'{"choices": []}', None),
    ],
    ids=["http_500", "timeout", "broken_json", "content_not_json", "empty_choices"],
)
def test_llm_errors_fall_back_to_deterministic(harness, monkeypatch, name, body, exc) -> None:
    """
    @contract 500/таймаут/битый JSON/мусор от LLM -> фолбэк на детерминированную схему и WARNING в лог;
              при SVG_LLM_RETRIES=0 делается ровно один запрос.
    """
    baseline = build_schema(ORG, ANSWERS, LABELS)
    with harness(env=LLM_ENV) as h:
        calls = _install_urlopen(monkeypatch, body=body, exc=exc)

        svg = h.app.state.docgen.build_schema_svg(ORG, ANSWERS)

        assert svg == baseline
        assert len(calls) == 1, f"{name}: при retries=0 ожидался один запрос"
        assert ("WARN" in h.log_text) or ("llm_fallback" in h.log_text)
        assert LLM_ENV["OPENROUTER_API_KEY"] not in h.log_text


def test_llm_retry_limit_is_bounded(harness, monkeypatch) -> None:
    """@contract При SVG_LLM_RETRIES=1 и ошибке делается не более 2 попыток (1 + retries), затем фолбэк."""
    baseline = build_schema(ORG, ANSWERS, LABELS)
    env = dict(LLM_ENV, SVG_LLM_RETRIES="1")
    with harness(env=env) as h:
        calls = _install_urlopen(monkeypatch, body=b"<html>oops</html>")

        svg = h.app.state.docgen.build_schema_svg(ORG, ANSWERS)

        assert svg == baseline
        assert len(calls) == 2, "1 попытка + 1 ретрай"


# --- 5. ZIP и устойчивость сборки ---------------------------------------------
def test_zip_contains_valid_schema_svg(harness, wizard) -> None:
    """@contract В ZIP лежит schema.svg: валиден, без запретов и совпадает с детерминированной схемой."""
    with harness() as h:
        token = _complete_and_confirm(h, wizard, 1001)
        with _download_zip(h, token) as archive:
            names = archive.namelist()
            assert SCHEMA_NAME in names, names
            schema = archive.read(SCHEMA_NAME).decode("utf-8")

        org = json.loads(_rows(h, "SELECT org_json FROM org_profiles")[0]["org_json"])
        answers = json.loads(_rows(h, "SELECT answers_json FROM sessions")[0]["answers_json"])
        expected = build_schema(org, answers, LABELS)

        assert schema == expected
        assert sanitize_svg(schema) == schema
        root = ElementTree.fromstring(schema)
        assert _local(root.tag) == "svg"
        assert root.attrib.get("viewBox") == f"0 0 {CANVAS_W} {CANVAS_H}"
        lowered = schema.lower()
        for bad in ("<script", "foreignobject", "javascript:", "data:", "onload", "<image", "{{"):
            assert bad not in lowered, bad


def test_svg_failure_does_not_break_build(harness, wizard, monkeypatch) -> None:
    """
    @contract Сбой генерации схемы не роняет сборку: ZIP без schema.svg, warning «svg_failed»
              в builds.warnings_json и в README, ответ пользователю — успешный «Готово: 9 документов…» (university = D01–D09).
    @belief [INVARIANT] схема — необязательная часть комплекта (деградация, а не отказ).
    """

    def boom(*args, **kwargs):
        raise RuntimeError("svg boom")

    monkeypatch.setattr(zip_builder_module, "build_schema", boom)

    with harness() as h:
        token = _complete_and_confirm(h, wizard, 1001)
        assert "Готово: 9 документов" in h.sends[-1]["text"]

        with _download_zip(h, token) as archive:
            names = archive.namelist()
            readme = archive.read(README_NAME).decode("utf-8")

        assert SCHEMA_NAME not in names
        assert sum(1 for name in names if name.endswith(".docx")) == 9
        assert "svg_failed" in readme

        warnings = json.loads(_rows(h, "SELECT warnings_json FROM builds")[0]["warnings_json"])
        assert warnings == ["svg_failed"], "единственное предупреждение — сбой схемы (шаблоны D01–D09 готовы)"
        assert _rows(h, "SELECT docs_count FROM builds")[0]["docs_count"] == 9


# --- 6. Эндпоинт GET /documents/schema.svg ------------------------------------
def test_schema_endpoint_returns_svg_for_session_and_client(harness, wizard) -> None:
    """
    @contract GET /documents/schema.svg?session_id=… и ?client_id=… -> 200 image/svg+xml,
              Cache-Control: no-store, тело — валидный SVG, совпадающий с детерминированной схемой.
    """
    with harness(env=PROFILE_ENV) as h:
        _complete_and_confirm(h, wizard, 1001)
        session_id = _rows(h, "SELECT id FROM sessions")[0]["id"]
        client_id = _rows(h, "SELECT client_id FROM client_profiles")[0]["client_id"]

        by_session = h.client.get("/documents/schema.svg", params={"session_id": session_id})
        by_client = h.client.get("/documents/schema.svg", params={"client_id": client_id})

        for response in (by_session, by_client):
            assert response.status_code == 200, response.text
            assert response.headers["content-type"].startswith("image/svg+xml")
            assert response.headers["cache-control"] == "no-store"
            root = ElementTree.fromstring(response.text)
            assert _local(root.tag) == "svg"
            assert "<script" not in response.text.lower()
            assert "{{" not in response.text

        answers = json.loads(_rows(h, "SELECT answers_json FROM sessions")[0]["answers_json"])
        org = json.loads(_rows(h, "SELECT org_json FROM org_profiles")[0]["org_json"])
        assert by_session.text == build_schema(org, answers, LABELS)

        profile_answers = json.loads(_rows(h, "SELECT answers_json FROM client_profiles")[0]["answers_json"])
        profile_org = json.loads(_rows(h, "SELECT org_json FROM client_profiles")[0]["org_json"])
        assert by_client.text == build_schema(profile_org, profile_answers, LABELS)


def test_schema_endpoint_errors(harness) -> None:
    """@contract Нет параметров -> 400; неизвестные session_id/client_id -> 404 (без трейсов)."""
    with harness() as h:
        empty = h.client.get("/documents/schema.svg")
        assert empty.status_code == 400
        assert empty.json()["reason"] == "client_id_or_session_id_required"

        unknown_session = h.client.get("/documents/schema.svg", params={"session_id": "ses_unknown"})
        assert unknown_session.status_code == 404
        unknown_client = h.client.get("/documents/schema.svg", params={"client_id": "cli_unknown"})
        assert unknown_client.status_code == 404


# --- Регресс D5 (исправлен): «data:»/«javascript:» в тексте не ломают схему ----------
def test_legit_text_with_data_prefix_does_not_kill_schema() -> None:
    """
    @contract Название организации с подстрокой «Data:» — обычный текст: после html.escape он инертен
              и не ломает генерацию схемы; опасные схемы проверяются только в атрибутах, а не в тексте.
    @belief [REGRESSION: D5] Раньше sanitize_svg искал 'data:' по всему сырому тексту и ронял схему
           (SvgSanitizeError('forbidden:data:')); теперь текст допустим, атрибуты с опасными схемами — нет.
    """
    svg = build_schema({"name_short": "Data:Lab LLC", "inn": "7736050003"}, ANSWERS, LABELS)

    root = ElementTree.fromstring(svg)
    assert _local(root.tag) == "svg"
    assert "Data:Lab LLC" in " ".join(_texts(svg))
    assert "data:lab llc" in svg.lower(), "отпечаток старого поведения: текст с «Data:» теперь есть в схеме"
    for node in root.iter():
        for value in node.attrib.values():
            lowered = value.lower()
            assert "data:" not in lowered and "javascript:" not in lowered, f"опасная схема в атрибуте: {value}"
    assert sanitize_svg(svg) == svg


def test_data_prefix_in_org_name_keeps_schema_in_zip(harness, wizard) -> None:
    """
    @contract Организация «Data:Lab LLC» в чате: сборка успешна, в ZIP есть schema.svg, warning
              svg_failed отсутствует, схема содержит название и не содержит опасных схем в атрибутах.
    @belief [REGRESSION: D5] Раньше здесь были ZIP без schema.svg и warning svg_failed.
    """
    with harness() as h:
        token = _complete_and_confirm(h, wizard, 1001, org="Data:Lab LLC")

        assert "Готово: 9 документов" in h.sends[-1]["text"]
        with _download_zip(h, token) as archive:
            names = archive.namelist()
            schema = archive.read(SCHEMA_NAME).decode("utf-8") if SCHEMA_NAME in names else ""

        assert SCHEMA_NAME in names, f"схема должна быть в ZIP: {names}"
        assert sum(1 for name in names if name.endswith(".docx")) == 9

        warnings = json.loads(_rows(h, "SELECT warnings_json FROM builds")[0]["warnings_json"])
        assert "svg_failed" not in warnings, warnings
        assert warnings == [], "в edu-комплекте все 9 шаблонов готовы"; warnings
        assert "svg_failed" not in h.log_text

        root = ElementTree.fromstring(schema)
        assert _local(root.tag) == "svg"
        assert "Data:Lab LLC" in " ".join(_texts(schema))
        assert sanitize_svg(schema) == schema
        for node in root.iter():
            for value in node.attrib.values():
                lowered = value.lower()
                assert "data:" not in lowered and "javascript:" not in lowered, value


# --- 7. Приватность ------------------------------------------------------------
def test_svg_and_logs_have_no_open_ids_inn_or_token(harness, wizard) -> None:
    """
    @contract SVG не содержит открытых chat_id/user_id; в логах нет ИНН и токена выдачи
              (в самом SVG ИНН — публичный реквизит организации и присутствует по назначению).
    """
    chat_id = 987654321012
    with harness() as h:
        token = _complete_and_confirm(h, wizard, chat_id)
        with _download_zip(h, token) as archive:
            chat_schema = archive.read(SCHEMA_NAME).decode("utf-8")

        assert str(chat_id) not in chat_schema
        assert str(chat_id) not in h.log_text
        assert token not in h.log_text

        # Прямая сборка с ИНН: ИНН есть в схеме (публичный реквизит), но не в логах.
        result = h.app.state.docgen.build(org=ORG, answers=ANSWERS)
        direct_schema = h.app.state.docgen.build_schema_svg(ORG, ANSWERS)
        assert "ИНН: 7736050003" in " ".join(_texts(direct_schema))
        assert "7736050003" not in h.log_text, "ИНН не должен попадать в логи"
        assert result.token not in h.log_text
        assert result.token not in direct_schema
