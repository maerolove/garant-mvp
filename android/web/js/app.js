/*
 * MODULE: GarantApp
 * PURPOSE: Клиентское приложение «ГАРАНТ»: hash-роутер, экраны (главная, обучение, квиз, каталог, помощник,
 *          ещё, визард, результат), онбординг, вызов API сборки комплекта и сохранение ZIP через AndroidApp.
 * CONTRACT: Без внешних CDN и сборщиков; весь пользовательский ввод выводится через textContent;
 *           localStorage — только через try/catch-обёртки; AndroidApp вызывается только через bridge-обёртку;
 *           ES2019 без optional chaining/nullish coalescing.
 * DEPENDENCIES: window.GARANT_CONFIG (js/config.js), window.GARANT_DATA (js/data.js), DOM index.html.
 * GRACE-MARKUP: v21.0
 */
(function () {
  "use strict";

  var D = window.GARANT_DATA || {};
  var CONFIG = window.GARANT_CONFIG || {};
  var APP = D.APP_INFO || {
    name: "ГАРАНТ", version: "1.0", tagline: "Конструктор документов",
    repo: "https://github.com/maerolove/garant-mvp",
    disclaimer: "Шаблоны и проекты документов подлежат адаптации; это не юридическая консультация, не аттестация и не аудит."
  };

  var KEYS = {
    onboarding: "garant.onboarding.v1",
    learn: "garant.learn.v1",
    profile: "garant.profile.v1",
    lastbuild: "garant.lastbuild.v1",
    settings: "garant.settings.v1"
  };
  var BUILD_TIMEOUT_MS = 25000;
  var HEALTH_TIMEOUT_MS = 5000;
  var MAX_QUESTIONS = 11;

  var ORG_FIELDS = [
    { name: "name_full", label: "Полное наименование", required: true, placeholder: "ООО «Ромашка»", maxLen: 200, autocomplete: "organization", hint: "Как в ЕГРЮЛ: организационно-правовая форма и название." },
    { name: "name_short", label: "Краткое наименование", required: false, placeholder: "ООО «Ромашка»", maxLen: 200, hint: "Если не заполнить, в документах будет использовано полное наименование." },
    { name: "inn", label: "ИНН", required: false, placeholder: "10 или 12 цифр", maxLen: 12, inputmode: "numeric", hint: "10 цифр у организаций, 12 — у ИП. Контрольное число проверяется по алгоритму ФНС." },
    { name: "ogrn", label: "ОГРН", required: false, placeholder: "13 или 15 цифр", maxLen: 15, inputmode: "numeric", hint: "ОГРН — 13 цифр, ОГРНИП — 15. Необязательно." },
    { name: "kpp", label: "КПП", required: false, placeholder: "9 цифр, например 770701001", maxLen: 9, inputmode: "numeric", hint: "Необязательно." },
    { name: "city", label: "Город", required: false, placeholder: "Москва", maxLen: 200, hint: "Подставляется в приказ D09." },
    { name: "address", label: "Адрес", required: false, placeholder: "Юридический адрес", maxLen: 200, hint: "Необязательно — если пусто, в документах будет прочерк «—»." }
  ];

  /* ======================= ИКОНКИ (инлайновые SVG) ======================= */

  var ICONS = {
    shield: '<path d="M12 3 4.5 6v5.2c0 4.4 3.1 8.2 7.5 9.8 4.4-1.6 7.5-5.4 7.5-9.8V6z"/><path d="m9 12 2.2 2.2L15.2 10"/>',
    check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
    checkCircle: '<circle cx="12" cy="12" r="9"/><path d="m8.3 12.3 2.5 2.5 4.9-5.3"/>',
    close: '<path d="M6 6l12 12M18 6 6 18"/>',
    alert: '<path d="M10.3 4.8 2.7 18a2 2 0 0 0 1.7 3h15.2a2 2 0 0 0 1.7-3L13.7 4.8a2 2 0 0 0-3.4 0z"/><path d="M12 9v4.5"/><path d="M12 17h.01"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><path d="M12 8h.01"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.2 2"/>',
    arrowLeft: '<path d="M19 12H5"/><path d="m11 6-6 6 6 6"/>',
    arrowRight: '<path d="M5 12h14"/><path d="m13 6 6 6-6 6"/>',
    chevronRight: '<path d="m9 6 6 6-6 6"/>',
    chevronDown: '<path d="m6 9 6 6 6-6"/>',
    book: '<path d="M4 4.5A1.5 1.5 0 0 1 5.5 3H20v15H5.5A1.5 1.5 0 0 0 4 19.5z"/><path d="M4 19.5A1.5 1.5 0 0 0 5.5 21H20"/><path d="M9 8h7M9 12h5"/>',
    docs: '<path d="M14 3H7a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V7z"/><path d="M14 3v4h4"/><path d="M9 12h6M9 16h6"/>',
    help: '<path d="M21 12a8 8 0 0 1-8 8H4l2.2-3.3A8 8 0 1 1 21 12z"/><path d="M9.6 9.4a2.5 2.5 0 1 1 3.5 2.3c-.7.4-1.1.9-1.1 1.8"/><path d="M12 16.6h.01"/>',
    chat: '<path d="M21 12a8 8 0 0 1-8 8H4l2.2-3.3A8 8 0 1 1 21 12z"/>',
    send: '<path d="M21 3 3 10.5l6.5 2.5L12 20z"/><path d="M9.5 13 21 3"/>',
    server: '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01"/>',
    external: '<path d="M14 4h6v6"/><path d="M20 4 10 14"/><path d="M9 6H6a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-3"/>',
    download: '<path d="M12 4v11"/><path d="m7.5 11 4.5 4.5 4.5-4.5"/><path d="M4.5 19.5h15"/>',
    refresh: '<path d="M20 11a8 8 0 0 0-14.4-4.2L4 8.5"/><path d="M4 4v4.5h4.5"/><path d="M4 13a8 8 0 0 0 14.4 4.2L20 15.5"/><path d="M20 20v-4.5h-4.5"/>',
    trash: '<path d="M4 7h16"/><path d="M9 7V4.5h6V7"/><path d="M6.5 7 7.5 20h9L17.5 7"/><path d="M10 11v5M14 11v5"/>',
    edit: '<path d="M4 20h4l10.5-10.5a2.1 2.1 0 0 0-3-3L5 17z"/><path d="m13.5 6.5 3 3"/>',
    search: '<circle cx="11" cy="11" r="6.5"/><path d="m16 16 4.5 4.5"/>',
    sparkles: '<path d="m11 3 1.9 5.1L18 10l-5.1 1.9L11 17l-1.9-5.1L4 10l5.1-1.9z"/><path d="m18.5 15 .8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8z"/>',
    lock: '<rect x="5" y="10.5" width="14" height="10" rx="2.5"/><path d="M8 10.5V7.5a4 4 0 0 1 8 0v3"/>',
    grid: '<rect x="3.5" y="3.5" width="7" height="7" rx="2"/><rect x="13.5" y="3.5" width="7" height="7" rx="2"/><rect x="3.5" y="13.5" width="7" height="7" rx="2"/><rect x="13.5" y="13.5" width="7" height="7" rx="2"/>',
    building: '<path d="M4 21V5a1 1 0 0 1 1-1h9a1 1 0 0 1 1 1v16"/><path d="M15 9h4a1 1 0 0 1 1 1v11"/><path d="M3 21h18"/><path d="M8 8h3M8 12h3M8 16h3"/>'
  };

  /* ======================= ОНБОРДИНГ ======================= */

  var ONBOARD_SLIDES = [
    {
      title: "Комплект документов под вашу инфраструктуру",
      text: "ГАРАНТ собирает проекты приказов, протоколов и регламентов для ЕТК, ОРД и ФРДО. На выходе — ZIP с документами DOCX, схемой инфраструктуры и README.",
      pills: [{ ic: "docs", text: "DOCX-документы" }, { ic: "grid", text: "schema.svg" }, { ic: "book", text: "README.txt" }],
      illo: "ob1"
    },
    {
      title: "От согласия до архива — 4 шага",
      text: "Примите согласие, заполните реквизиты, ответьте на 9–11 вопросов и проверьте сводку. Нажмите «Сформировать комплект» — архив сохранится в папку Download/GARANT.",
      pills: [{ ic: "shield", text: "consent_v2" }, { ic: "edit", text: "9–11 вопросов" }, { ic: "chat", text: "Боты MAX и Telegram" }],
      illo: "ob2"
    },
    {
      title: "Приватность по умолчанию",
      text: "Сервис не просит паспорт, СНИЛС и сканы документов. Обрабатываются только публичные реквизиты организации и ответы анкеты. Черновик и прогресс хранятся на этом устройстве.",
      pills: [{ ic: "lock", text: "ПДн не нужны" }, { ic: "shield", text: "Черновик — локально" }, { ic: "trash", text: "Удаление в один тап" }],
      illo: "ob3"
    }
  ];

  var ONBOARD_ILLO = {
    ob1: '<svg viewBox="0 0 320 180" class="ob-svg" aria-hidden="true" preserveAspectRatio="xMidYMid slice">' +
      '<defs><linearGradient id="ob1bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#0B1B33"/><stop offset=".55" stop-color="#17357A"/><stop offset="1" stop-color="#1D4ED8"/></linearGradient>' +
      '<linearGradient id="ob1doc" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#FFFFFF"/><stop offset="1" stop-color="#DCE7FA"/></linearGradient></defs>' +
      '<rect width="320" height="180" fill="url(#ob1bg)"/><circle cx="276" cy="28" r="52" fill="#ffffff" opacity=".08"/><circle cx="36" cy="158" r="64" fill="#ffffff" opacity=".06"/>' +
      '<g transform="rotate(-5 150 95)"><rect x="106" y="30" width="96" height="122" rx="12" fill="url(#ob1doc)"/>' +
      '<rect x="122" y="50" width="52" height="9" rx="4.5" fill="#17357A"/><rect x="122" y="69" width="64" height="5" rx="2.5" fill="#A9B9D6"/>' +
      '<rect x="122" y="82" width="56" height="5" rx="2.5" fill="#A9B9D6"/><rect x="122" y="95" width="64" height="5" rx="2.5" fill="#A9B9D6"/>' +
      '<rect x="122" y="108" width="44" height="5" rx="2.5" fill="#A9B9D6"/><rect x="122" y="127" width="34" height="12" rx="6" fill="#2563EB" opacity=".85"/></g>' +
      '<g transform="rotate(6 232 104)"><rect x="192" y="48" width="88" height="106" rx="12" fill="#F8FAFF" opacity=".97"/>' +
      '<rect x="206" y="66" width="46" height="8" rx="4" fill="#2563EB"/><rect x="206" y="83" width="58" height="5" rx="2.5" fill="#C3D0E6"/>' +
      '<rect x="206" y="96" width="50" height="5" rx="2.5" fill="#C3D0E6"/><rect x="206" y="109" width="56" height="5" rx="2.5" fill="#C3D0E6"/>' +
      '<rect x="206" y="128" width="40" height="12" rx="6" fill="#10B981" opacity=".85"/></g>' +
      '<circle cx="188" cy="130" r="24" fill="#10B981"/><path d="M177 130l8 8 14-16" fill="none" stroke="#fff" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>' +
      '<g transform="translate(52 34)"><rect width="56" height="24" rx="12" fill="#ffffff" opacity=".16"/><text x="28" y="16" text-anchor="middle" font-size="11" font-weight="700" fill="#fff" font-family="Arial, sans-serif">DOCX</text></g>' +
      '<g transform="translate(222 14)"><rect width="76" height="24" rx="12" fill="#ffffff" opacity=".16"/><text x="38" y="16" text-anchor="middle" font-size="11" font-weight="700" fill="#fff" font-family="Arial, sans-serif">schema.svg</text></g>' +
      '<g transform="translate(40 132)"><rect width="66" height="24" rx="12" fill="#ffffff" opacity=".16"/><text x="33" y="16" text-anchor="middle" font-size="11" font-weight="700" fill="#fff" font-family="Arial, sans-serif">README</text></g>' +
      '</svg>',
    ob2: '<svg viewBox="0 0 320 180" class="ob-svg" aria-hidden="true" preserveAspectRatio="xMidYMid slice">' +
      '<defs><linearGradient id="ob2bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#0B1B33"/><stop offset=".55" stop-color="#17357A"/><stop offset="1" stop-color="#1D4ED8"/></linearGradient></defs>' +
      '<rect width="320" height="180" fill="url(#ob2bg)"/><circle cx="290" cy="150" r="56" fill="#ffffff" opacity=".07"/><circle cx="20" cy="20" r="46" fill="#ffffff" opacity=".07"/>' +
      '<g font-family="Arial, sans-serif">' +
      '<rect x="28" y="26" width="124" height="52" rx="14" fill="#ffffff" opacity=".14"/><circle cx="52" cy="52" r="13" fill="#60A5FA"/><text x="52" y="56" text-anchor="middle" font-size="13" font-weight="700" fill="#0B1B33">1</text><text x="72" y="48" font-size="12.5" font-weight="700" fill="#fff">Согласие</text><text x="72" y="63" font-size="10" fill="#BFDBFE">consent_v2</text>' +
      '<rect x="168" y="26" width="124" height="52" rx="14" fill="#ffffff" opacity=".14"/><circle cx="192" cy="52" r="13" fill="#60A5FA"/><text x="192" y="56" text-anchor="middle" font-size="13" font-weight="700" fill="#0B1B33">2</text><text x="212" y="48" font-size="12.5" font-weight="700" fill="#fff">Реквизиты</text><text x="212" y="63" font-size="10" fill="#BFDBFE">название, ИНН</text>' +
      '<rect x="28" y="102" width="124" height="52" rx="14" fill="#ffffff" opacity=".14"/><circle cx="52" cy="128" r="13" fill="#60A5FA"/><text x="52" y="132" text-anchor="middle" font-size="13" font-weight="700" fill="#0B1B33">3</text><text x="72" y="124" font-size="12.5" font-weight="700" fill="#fff">Вопросы</text><text x="72" y="139" font-size="10" fill="#BFDBFE">9–11 шагов</text>' +
      '<rect x="168" y="102" width="124" height="52" rx="14" fill="#10B981"/><circle cx="192" cy="128" r="13" fill="#ffffff"/><text x="192" y="132" text-anchor="middle" font-size="13" font-weight="700" fill="#047857">4</text><text x="212" y="124" font-size="12.5" font-weight="700" fill="#fff">ZIP-архив</text><text x="212" y="139" font-size="10" fill="#D1FAE5">DOCX + README + SVG</text>' +
      '</g></svg>',
    ob3: '<svg viewBox="0 0 320 180" class="ob-svg" aria-hidden="true" preserveAspectRatio="xMidYMid slice">' +
      '<defs><linearGradient id="ob3bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#0B1B33"/><stop offset=".55" stop-color="#17357A"/><stop offset="1" stop-color="#1D4ED8"/></linearGradient>' +
      '<linearGradient id="ob3sh" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#BFDBFE"/><stop offset="1" stop-color="#60A5FA"/></linearGradient></defs>' +
      '<rect width="320" height="180" fill="url(#ob3bg)"/><circle cx="46" cy="36" r="44" fill="#ffffff" opacity=".07"/><circle cx="286" cy="150" r="58" fill="#ffffff" opacity=".07"/>' +
      '<path d="M160 30l48 18v36c0 26-19 46-48 56-29-10-48-30-48-56V48z" fill="url(#ob3sh)" opacity=".95"/>' +
      '<path d="M160 30l48 18v36c0 26-19 46-48 56z" fill="#93C5FD" opacity=".55"/>' +
      '<rect x="140" y="84" width="40" height="32" rx="8" fill="#0B1B33"/><path d="M148 84v-8a12 12 0 0 1 24 0v8" fill="none" stroke="#0B1B33" stroke-width="7" stroke-linecap="round"/>' +
      '<circle cx="160" cy="98" r="4.5" fill="#60A5FA"/><rect x="158" y="100" width="4" height="8" rx="2" fill="#60A5FA"/>' +
      '<g font-family="Arial, sans-serif" font-size="11" font-weight="700">' +
      '<g transform="translate(12 140)"><rect width="90" height="26" rx="13" fill="#ffffff" opacity=".16"/><text x="45" y="17" text-anchor="middle" fill="#fff">без паспорта</text></g>' +
      '<g transform="translate(112 140)"><rect width="92" height="26" rx="13" fill="#ffffff" opacity=".16"/><text x="46" y="17" text-anchor="middle" fill="#fff">без СНИЛС</text></g>' +
      '<g transform="translate(214 140)"><rect width="94" height="26" rx="13" fill="#ffffff" opacity=".16"/><text x="47" y="17" text-anchor="middle" fill="#fff">без сканов</text></g>' +
      '</g>' +
      '<g transform="translate(10 26)" font-family="Arial, sans-serif" font-size="10.5" font-weight="700">' +
      '<g transform="translate(0 0)"><rect width="90" height="24" rx="12" fill="#ffffff" opacity=".14"/><text x="45" y="16" text-anchor="middle" fill="#DBEAFE">только реквизиты</text></g>' +
      '<g transform="translate(0 30)"><rect width="96" height="24" rx="12" fill="#ffffff" opacity=".14"/><text x="48" y="16" text-anchor="middle" fill="#DBEAFE">данные — локально</text></g>' +
      '</g></svg>'
  };

  /* ======================= СОСТОЯНИЕ ======================= */

  var state = {
    route: { name: "home", param: null },
    routeKey: "",
    onboarding: null,
    onboardIndex: 0,
    learn: null,
    profile: null,
    lastbuild: null,
    settings: {},
    health: { status: "unknown", at: 0 },
    building: false,
    buildError: null,
    pendingSave: null,
    lastZip: null,
    quiz: null,
    faqQuery: "",
    faqOpen: []
  };

  /* ======================= DOM-ХЕЛПЕРЫ ======================= */

  function append(parent, child) {
    if (child === null || child === undefined || child === false || child === "") return;
    if (Array.isArray(child)) {
      for (var i = 0; i < child.length; i++) append(parent, child[i]);
      return;
    }
    if (typeof child === "string" || typeof child === "number") {
      parent.appendChild(document.createTextNode(String(child)));
      return;
    }
    if (child.nodeType) parent.appendChild(child);
  }

  /**
   * @contract Создаёт DOM-элемент: class/text/html/on/dataset/attrs/value/checked или обычные атрибуты.
   * @param {string} tag Имя тега.
   * @param {Object|null} props Свойства (html — только для доверенных SVG-констант ICONS).
   * @param {...*} children Дочерние узлы/строки/массивы (строки вставляются как текстовые узлы).
   * @return {HTMLElement} Созданный элемент.
   */
  function h(tag, props) {
    var node = document.createElement(tag);
    if (props) {
      Object.keys(props).forEach(function (k) {
        var v = props[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "class") { node.className = v; }
        else if (k === "text") { node.textContent = v; }
        else if (k === "html") { node.innerHTML = v; }
        else if (k === "on") {
          Object.keys(v).forEach(function (ev) { node.addEventListener(ev, v[ev]); });
        } else if (k === "dataset") {
          Object.keys(v).forEach(function (d) { node.dataset[d] = v[d]; });
        } else if (k === "attrs") {
          Object.keys(v).forEach(function (a) {
            var av = v[a];
            if (av === null || av === undefined || av === false) return;
            if (typeof av === "object") {
              // вложенная карта data-* атрибутов: attrs: { dataset: { action: "..." } }
              if (a === "dataset") {
                Object.keys(av).forEach(function (d) { node.dataset[d] = av[d]; });
              }
              return;
            }
            node.setAttribute(a, av === true ? "" : String(av));
          });
        } else if (k === "value") { node.value = v; }
        else if (k === "checked") { node.checked = !!v; }
        else if (v === true) { node.setAttribute(k, ""); }
        else if (typeof v === "string" || typeof v === "number") { node.setAttribute(k, String(v)); }
      });
    }
    for (var i = 2; i < arguments.length; i++) append(node, arguments[i]);
    return node;
  }

  function clear(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function icon(name, size) {
    var span = document.createElement("span");
    span.className = "ico";
    span.style.fontSize = (size || 22) + "px";
    span.setAttribute("aria-hidden", "true");
    span.innerHTML = '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" focusable="false">' + (ICONS[name] || "") + "</svg>";
    return span;
  }

  function scrollTop() {
    try { window.scrollTo(0, 0); } catch (e) {}
  }

  function plural(n, forms) {
    var abs = Math.abs(n) % 100;
    var last = abs % 10;
    if (abs > 10 && abs < 20) return forms[2];
    if (last > 1 && last < 5) return forms[1];
    if (last === 1) return forms[0];
    return forms[2];
  }

  /* ======================= ХРАНИЛИЩЕ И ДАТЫ ======================= */

  function readStore(key, fallback) {
    try {
      var raw = window.localStorage.getItem(key);
      if (!raw) return fallback;
      var val = JSON.parse(raw);
      return (val === null || val === undefined) ? fallback : val;
    } catch (e) {
      return fallback;
    }
  }

  function writeStore(key, value) {
    try { window.localStorage.setItem(key, JSON.stringify(value)); return true; } catch (e) { return false; }
  }

  function removeStore(key) {
    try { window.localStorage.removeItem(key); } catch (e) {}
  }

  function nowIso() { return new Date().toISOString(); }

  function pad2(n) { return n < 10 ? "0" + n : String(n); }

  function fmtDateTime(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    return pad2(d.getDate()) + "." + pad2(d.getMonth() + 1) + "." + d.getFullYear() + " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }

  function todayYmd() {
    var d = new Date();
    return String(d.getFullYear()) + pad2(d.getMonth() + 1) + pad2(d.getDate());
  }

  /* ======================= API / HEALTH / BRIDGE ======================= */

  function apiBase() { return String(CONFIG.API_BASE || "").replace(/\/+$/, ""); }
  function apiToken() { return String(CONFIG.API_TOKEN || ""); }

  function healthInfo() {
    var st = state.health.status;
    if (st === "ok") return { cls: "chip-ok", text: "Сервер доступен" };
    if (st === "fail") return { cls: "chip-warn", text: "Сервер недоступен — доступен бот" };
    return { cls: "chip-muted", text: "Проверяем сервер…" };
  }

  function healthChip() {
    var info = healthInfo();
    return h("span", { class: "chip " + info.cls, attrs: { "data-health": "1" }, dataset: { healthChip: "1" } },
      h("span", { class: "chip-dot" }),
      h("span", { class: "chip-text", text: info.text })
    );
  }

  function updateHealthUI() {
    var info = healthInfo();
    var nodes = document.querySelectorAll("[data-health-chip]");
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i];
      n.className = "chip " + info.cls;
      var txt = n.querySelector(".chip-text");
      if (txt) txt.textContent = info.text;
    }
  }

  function setHealth(status) {
    state.health.status = status;
    state.health.at = Date.now();
    if (status === "ok" || status === "fail") {
      state.settings.lastHealth = { ok: status === "ok", at: nowIso(), url: apiBase() };
      writeStore(KEYS.settings, state.settings);
    }
    updateHealthUI();
  }

  /**
   * @contract Пингует GET {API_BASE}/healthz с таймаутом 5 с; результат кладёт в state.health и обновляет чипы.
   * @pre Не блокирует UI; при отсутствии API_BASE или сетевой ошибке статус становится "fail".
   * @return {Promise<boolean>} true, если сервер ответил 2xx.
   */
  function pingHealth() {
    var base = apiBase();
    if (!base) { setHealth("fail"); return Promise.resolve(false); }
    healthSeq += 1;
    var seq = healthSeq;
    state.health.status = "checking";
    updateHealthUI();
    var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
    var timer = setTimeout(function () {
      if (ctrl) { try { ctrl.abort(); } catch (e) {} }
    }, HEALTH_TIMEOUT_MS);
    var opts = { method: "GET", cache: "no-store" };
    if (ctrl) opts.signal = ctrl.signal;
    return fetch(base + "/healthz", opts).then(function (resp) {
      clearTimeout(timer);
      if (seq !== healthSeq) return false;
      var ok = !!(resp && resp.ok);
      setHealth(ok ? "ok" : "fail");
      return ok;
    }, function () {
      clearTimeout(timer);
      if (seq !== healthSeq) return false;
      setHealth("fail");
      return false;
    });
  }
  var healthSeq = 0;

  function ensureHealth(maxAgeMs) {
    var hlt = state.health;
    if (hlt.status === "checking") return;
    if ((hlt.status === "ok" || hlt.status === "fail") && (Date.now() - hlt.at) < (maxAgeMs || 20000)) return;
    pingHealth();
  }

  function getBridge() {
    try {
      if (window.AndroidApp && (typeof window.AndroidApp === "object" || typeof window.AndroidApp === "function")) {
        return window.AndroidApp;
      }
    } catch (e) {}
    return null;
  }

  function openExternal(url) {
    var u = String(url || "");
    if (!u) return;
    var b = getBridge();
    if (b && typeof b.openExternal === "function") {
      try { b.openExternal(u); return; } catch (e) {}
    }
    try { window.open(u, "_blank", "noopener"); } catch (e) {}
  }

  function findBot(id) {
    var bots = D.BOTS || [];
    for (var i = 0; i < bots.length; i++) {
      if (bots[i].id === id) return bots[i];
    }
    return null;
  }

  function openBot(id) {
    var bot = findBot(id);
    if (bot) openExternal(bot.url);
  }

  function deviceInfo() {
    var b = getBridge();
    if (b && typeof b.info === "function") {
      try {
        var raw = b.info();
        var obj = (typeof raw === "string") ? JSON.parse(raw) : raw;
        if (obj && typeof obj === "object") return obj;
      } catch (e) {}
    }
    return null;
  }

  var toastTimer = null;
  function showToast(msg) {
    var el = document.getElementById("toast");
    if (!el) return;
    el.textContent = String(msg || "");
    el.classList.add("is-visible");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.classList.remove("is-visible"); }, 2800);
  }

  /**
   * @contract Нижний шит-подтверждение с двумя кнопками; возвращает Promise<boolean> (true — подтверждено).
   */
  function confirmDialog(opts) {
    return new Promise(function (resolve) {
      var layer = document.getElementById("sheet");
      if (!layer) { resolve(false); return; }
      clear(layer);
      layer.hidden = false;
      var done = false;
      function onKey(e) { if (e.key === "Escape" || e.keyCode === 27) close(false); }
      function close(val) {
        if (done) return;
        done = true;
        layer.hidden = true;
        clear(layer);
        layer.onclick = null;
        document.removeEventListener("keydown", onKey);
        resolve(val);
      }
      document.addEventListener("keydown", onKey);
      var cancelBtn = h("button", { class: "btn btn-outline", attrs: { type: "button" }, text: opts.cancelLabel || "Отмена", on: { click: function () { close(false); } } });
      var okBtn = h("button", { class: "btn " + (opts.danger ? "btn-danger" : "btn-primary"), attrs: { type: "button" }, text: opts.okLabel || "Подтвердить", on: { click: function () { close(true); } } });
      var sheet = h("div", { class: "sheet", attrs: { role: "dialog", "aria-modal": "true", "aria-labelledby": "sheet-title" } },
        h("div", { class: "sheet-grab", attrs: { "aria-hidden": "true" } }),
        h("h3", { class: "sheet-title", attrs: { id: "sheet-title" }, text: opts.title || "Подтвердите действие" }),
        opts.text ? h("p", { class: "sheet-text", text: opts.text }) : null,
        h("div", { class: "sheet-actions" }, cancelBtn, okBtn)
      );
      layer.appendChild(sheet);
      layer.onclick = function (e) { if (e.target === layer) close(false); };
      try { okBtn.focus(); } catch (e) {}
    });
  }

  /* ======================= ПРОФИЛЬ И ЧЕРНОВИК ======================= */

  function emptyOrg() {
    return { name_full: "", name_short: "", inn: "", ogrn: "", kpp: "", city: "", address: "" };
  }

  function newProfile() {
    return {
      v: 1,
      consent: { version: "consent_v2", accepted: false, acceptedAt: null },
      org: emptyOrg(),
      answers: {},
      wizard: { phase: "consent", qid: null },
      createdAt: nowIso(),
      updatedAt: nowIso()
    };
  }

  function sanitizeBranches(answers) {
    if (!answers) return answers;
    if (answers.szi !== "none") delete answers.szi_replace;
    if (answers.fstek_license !== "fstek" && answers.fstek_license !== "fsb") delete answers.fstek_number;
    return answers;
  }

  function normalizeProfile(p) {
    var base = newProfile();
    if (!p || typeof p !== "object") return base;
    if (p.consent && p.consent.accepted === true) {
      base.consent.accepted = true;
      base.consent.acceptedAt = (typeof p.consent.acceptedAt === "string") ? p.consent.acceptedAt : null;
    }
    if (p.org && typeof p.org === "object") {
      ORG_FIELDS.forEach(function (f) {
        var v = p.org[f.name];
        base.org[f.name] = (typeof v === "string") ? v.slice(0, f.maxLen || 200) : "";
      });
    }
    if (p.answers && typeof p.answers === "object") {
      (D.ANSWER_KEYS || []).forEach(function (k) {
        var v = p.answers[k];
        if (typeof v === "string" && v.length > 0 && v.length <= 200) base.answers[k] = v;
      });
      sanitizeBranches(base.answers);
    }
    if (p.wizard && typeof p.wizard === "object") {
      var phases = { consent: 1, org: 1, question: 1, summary: 1 };
      base.wizard.phase = (typeof p.wizard.phase === "string" && phases[p.wizard.phase]) ? p.wizard.phase : "consent";
      base.wizard.qid = (typeof p.wizard.qid === "string") ? p.wizard.qid : null;
    }
    if (typeof p.createdAt === "string") base.createdAt = p.createdAt;
    if (typeof p.updatedAt === "string") base.updatedAt = p.updatedAt;
    return base;
  }

  /**
   * @contract Возвращает профиль из памяти, при первом обращении — из localStorage (нормализованный).
   * @return {Object} Профиль (consent, org, answers, wizard, createdAt, updatedAt).
   */
  function ensureProfile() {
    if (!state.profile) state.profile = normalizeProfile(readStore(KEYS.profile, null));
    return state.profile;
  }

  /**
   * @contract Сохраняет профиль в localStorage и сбрасывает устаревшие состояние ошибки/ожидающего сохранения.
   * @post state.profile.updatedAt обновлён; state.buildError=null; state.pendingSave=null.
   */
  function persistProfile() {
    if (!state.profile) return;
    state.profile.updatedAt = nowIso();
    writeStore(KEYS.profile, state.profile);
    state.buildError = null;
    state.pendingSave = null;
  }

  function hasDraft(p) {
    if (!p) return false;
    if (p.consent && p.consent.accepted) return true;
    var org = p.org || {};
    for (var i = 0; i < ORG_FIELDS.length; i++) {
      if (String(org[ORG_FIELDS[i].name] || "").trim()) return true;
    }
    var keys = Object.keys(p.answers || {});
    for (var j = 0; j < keys.length; j++) {
      if (String(p.answers[keys[j]] || "").trim()) return true;
    }
    return false;
  }

  function countAnswered(answers) {
    var keys = D.ANSWER_KEYS || [];
    var n = 0;
    for (var i = 0; i < keys.length; i++) {
      var v = answers ? answers[keys[i]] : "";
      if (typeof v === "string" && v.trim()) n += 1;
    }
    return n;
  }

  function questionIndex(path, qid) {
    for (var i = 0; i < path.length; i++) {
      if (path[i].id === qid) return i;
    }
    return -1;
  }

  /**
   * @contract Определяет текущую фазу визарда с учётом согласия и фактического пути вопросов; правит p.wizard.
   * @return {string} "consent" | "org" | "question" | "summary".
   */
  function resolveWizardPhase() {
    var p = ensureProfile();
    if (!p.consent.accepted) { p.wizard.phase = "consent"; p.wizard.qid = null; return "consent"; }
    var ph = p.wizard.phase;
    if (ph === "question") {
      var path = D.visibleQuestions(p.answers);
      if (!path.length) { p.wizard.phase = "summary"; p.wizard.qid = null; return "summary"; }
      if (questionIndex(path, p.wizard.qid) < 0) p.wizard.qid = path[0].id;
      return "question";
    }
    if (ph === "org" || ph === "summary") return ph;
    p.wizard.phase = "org";
    p.wizard.qid = null;
    return "org";
  }

  function resetDraft() {
    var p = ensureProfile();
    p.org = emptyOrg();
    p.answers = {};
    p.wizard = { phase: p.consent.accepted ? "org" : "consent", qid: null };
    persistProfile();
  }

  /* ======================= ОБУЧЕНИЕ ======================= */

  function normalizeLearn(v) {
    var out = { read: [], quiz: null };
    var ids = {};
    (D.LESSONS || []).forEach(function (l) { ids[l.id] = true; });
    if (v && Array.isArray(v.read)) {
      v.read.forEach(function (id) {
        if (typeof id === "string" && ids[id] && out.read.indexOf(id) < 0) out.read.push(id);
      });
    }
    if (v && v.quiz && typeof v.quiz === "object") {
      var total = (D.QUIZ || []).length || 5;
      var clamp = function (x) {
        var n = parseInt(x, 10);
        if (!isFinite(n)) n = 0;
        if (n < 0) n = 0;
        if (n > total) n = total;
        return n;
      };
      var attempts = parseInt(v.quiz.attempts, 10);
      out.quiz = {
        best: clamp(v.quiz.best),
        last: clamp(v.quiz.last),
        at: (typeof v.quiz.at === "string") ? v.quiz.at : null,
        attempts: isFinite(attempts) && attempts > 0 ? attempts : 0
      };
    }
    return out;
  }

  function getLearn() {
    if (!state.learn) state.learn = normalizeLearn(readStore(KEYS.learn, null));
    return state.learn;
  }

  function isLessonRead(id) {
    return getLearn().read.indexOf(id) >= 0;
  }

  function markLessonRead(id, read) {
    var learn = getLearn();
    var pos = learn.read.indexOf(id);
    if (read && pos < 0) learn.read.push(id);
    if (!read && pos >= 0) learn.read.splice(pos, 1);
    writeStore(KEYS.learn, learn);
  }

  function resetQuiz() {
    state.quiz = { index: 0, selected: null, revealed: false, answers: [], done: false, score: 0 };
  }

  /* ======================= РОУТЕР ======================= */

  function parseRoute() {
    var raw = String(location.hash || "").replace(/^#\/?/, "");
    var parts = raw.split("/").filter(function (s) { return s.length > 0; });
    var name = (parts[0] || "home").toLowerCase();
    var param = null;
    if (parts.length > 1) {
      var joined = parts.slice(1).join("/");
      try { param = decodeURIComponent(joined); } catch (e) { param = joined; }
    }
    var known = { home: 1, learn: 1, quiz: 1, wizard: 1, catalog: 1, faq: 1, more: 1, result: 1 };
    if (!known[name]) { name = "home"; param = null; }
    return { name: name, param: param };
  }

  function navigate(hash) {
    if (location.hash === hash) { onRoute(); return; }
    location.hash = hash;
  }

  function tabFor(route) {
    if (route.name === "home") return "home";
    if (route.name === "learn" || route.name === "quiz") return "learn";
    if (route.name === "catalog") return "catalog";
    if (route.name === "faq") return "faq";
    if (route.name === "more") return "more";
    return null;
  }

  function updateTabs(active) {
    var tabs = document.querySelectorAll("#tabbar .tab");
    for (var i = 0; i < tabs.length; i++) {
      var t = tabs[i];
      var isActive = !!active && t.getAttribute("data-tab") === active;
      if (isActive) {
        t.classList.add("is-active");
        t.setAttribute("aria-current", "page");
      } else {
        t.classList.remove("is-active");
        t.removeAttribute("aria-current");
      }
    }
  }

  function wizardTitle() {
    var phase = resolveWizardPhase();
    if (phase === "consent") return "Согласие";
    if (phase === "org") return "Реквизиты организации";
    if (phase === "question") return "Анкета";
    return "Сводка";
  }

  function brandMarkup() {
    return h("div", { class: "appbar-brand" },
      h("span", { class: "brand-logo", attrs: { "aria-hidden": "true" } }, icon("shield", 24)),
      h("span", { class: "brand-text" },
        h("span", { class: "brand-name", text: "ГАРАНТ" }),
        h("span", { class: "brand-sub", text: "Конструктор документов" })
      )
    );
  }

  function backButton(onClick) {
    return h("button", { class: "appbar-back", attrs: { type: "button", "aria-label": "Назад" }, on: { click: onClick } }, icon("arrowLeft", 24));
  }

  function renderAppbar(route) {
    var bar = document.getElementById("appbar");
    if (!bar) return;
    clear(bar);
    var inner = h("div", { class: "appbar-inner" });
    var isTop = route.name === "home" || route.name === "more" || route.name === "faq" ||
      (route.name === "learn" && !route.param) || (route.name === "catalog" && !route.param);
    if (isTop) {
      inner.appendChild(brandMarkup());
    } else if (route.name === "learn") {
      inner.appendChild(backButton(function () { navigate("#/learn"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Урок" }));
    } else if (route.name === "quiz") {
      inner.appendChild(backButton(function () { navigate("#/learn"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Мини-квиз" }));
    } else if (route.name === "catalog") {
      var doc = D.findDoc ? D.findDoc(route.param) : null;
      inner.appendChild(backButton(function () { navigate("#/catalog"); }));
      var ct = "Документ";
      if (doc) ct = doc.kind === "client" ? ("Документ " + doc.code) : "Сервисный документ";
      inner.appendChild(h("span", { class: "appbar-title", text: ct }));
    } else if (route.name === "wizard") {
      inner.appendChild(backButton(wizBack));
      inner.appendChild(h("span", { class: "appbar-title", text: wizardTitle() }));
    } else if (route.name === "result") {
      inner.appendChild(backButton(function () { navigate("#/home"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Результат" }));
    }
    bar.appendChild(inner);
  }

  /**
   * @contract Полная перерисовка текущего экрана: онбординг, шапка, активный таб, контент.
   *           При исключении в рендере показывает карточку «Не удалось открыть экран» вместо пустоты.
   */
  function render() {
    var route = state.route;
    renderOnboarding();
    renderAppbar(route);
    var view = document.getElementById("view");
    if (!view) return;
    clear(view);
    view.classList.remove("screen");
    void view.offsetWidth;
    view.classList.add("screen");
    var tabbar = document.getElementById("tabbar");
    if (tabbar) tabbar.hidden = (route.name === "wizard");
    updateTabs(tabFor(route));
    try {
      if (route.name === "home") viewHome(view);
      else if (route.name === "learn") { if (route.param) viewLesson(view, route.param); else viewLearn(view); }
      else if (route.name === "quiz") viewQuiz(view);
      else if (route.name === "catalog") { if (route.param) viewCatalogDoc(view, route.param); else viewCatalog(view); }
      else if (route.name === "faq") viewFaq(view);
      else if (route.name === "more") viewMore(view);
      else if (route.name === "wizard") renderWizard(view);
      else if (route.name === "result") viewResult(view);
      else viewHome(view);
    } catch (err) {
      clear(view);
      view.appendChild(h("div", { class: "card", attrs: { "data-render-error": "1" } },
        h("h2", { class: "card-title", text: "Не удалось открыть экран" }),
        h("p", { class: "card-sub", text: "Обновите экран или вернитесь на главную." }),
        h("div", { class: "build-wrap" },
          h("button", { class: "btn btn-primary btn-block", attrs: { type: "button" }, text: "На главную", on: { click: function () { navigate("#/home"); } } })
        )
      ));
      if (window.console && console.error) console.error("garant: render error", err);
    }
    updateHealthUI();
  }

  /**
   * @contract Обработчик hashchange: разбирает маршрут, сбрасывает квиз при входе, рендерит экран,
   *           прокручивает страницу вверх и обновляет индикатор сервера на home/more.
   * @belief [INVARIANT: back_button] Каждый переход по hash создаёт запись истории → Android back вызывает history.back().
   */
  function onRoute() {
    var r = parseRoute();
    var key = r.name + "/" + (r.param || "");
    var prevKey = state.routeKey;
    state.route = r;
    state.routeKey = key;
    if (r.name === "quiz" && prevKey !== "quiz/") resetQuiz();
    if (r.name === "wizard") ensureProfile();
    render();
    scrollTop();
    if (r.name === "home" || r.name === "more") ensureHealth(15000);
  }

  function renderNotFound(view, title, text, btnText, btnHash) {
    view.appendChild(h("div", { class: "card empty-card" },
      h("div", { class: "empty-ic" }, icon("search", 28)),
      h("div", { class: "empty-title", text: title }),
      h("p", { class: "empty-text", text: text }),
      h("a", { class: "btn btn-primary", href: btnHash, text: btnText })
    ));
  }

  /* ======================= ОНБОРДИНГ ======================= */

  function onboardDone() {
    return !!(state.onboarding && state.onboarding.done === true);
  }

  function finishOnboarding() {
    state.onboarding = { done: true, completedAt: nowIso() };
    writeStore(KEYS.onboarding, state.onboarding);
    state.onboardIndex = 0;
    renderOnboarding();
  }

  function renderOnboarding() {
    var root = document.getElementById("onboarding");
    if (!root) return;
    if (onboardDone()) { root.hidden = true; clear(root); return; }
    var idx = state.onboardIndex || 0;
    if (idx < 0) idx = 0;
    if (idx >= ONBOARD_SLIDES.length) idx = ONBOARD_SLIDES.length - 1;
    var slide = ONBOARD_SLIDES[idx];
    var isLast = idx === ONBOARD_SLIDES.length - 1;
    clear(root);
    root.hidden = false;

    var dots = h("div", { class: "ob-dots", attrs: { "aria-hidden": "true" } });
    for (var i = 0; i < ONBOARD_SLIDES.length; i++) {
      dots.appendChild(h("span", { class: "ob-dot" + (i === idx ? " is-active" : "") }));
    }
    var pills = h("div", { class: "ob-highlights" });
    (slide.pills || []).forEach(function (p) {
      pills.appendChild(h("span", { class: "ob-pill" }, icon(p.ic, 15), p.text));
    });

    var nextBtn = h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "button", dataset: { action: "ob-next" } }, on: { click: function () {
      if (isLast) { finishOnboarding(); return; }
      state.onboardIndex = idx + 1;
      renderOnboarding();
      var nb = document.querySelector('[data-action="ob-next"]');
      if (nb) { try { nb.focus(); } catch (e) {} }
    } } }, isLast ? "Начать" : "Далее", icon("arrowRight", 20));

    var sheet = h("div", { class: "onboard-sheet", attrs: { role: "dialog", "aria-modal": "true", "aria-labelledby": "ob-title" } },
      isLast ? null : h("button", { class: "ob-skip", attrs: { type: "button", dataset: { action: "ob-skip" } }, text: "Пропустить", on: { click: finishOnboarding } }),
      h("div", { class: "ob-illo", html: ONBOARD_ILLO[slide.illo] || "" }),
      dots,
      h("h2", { class: "ob-title", attrs: { id: "ob-title" }, text: slide.title }),
      h("p", { class: "ob-text", text: slide.text }),
      pills,
      h("div", { class: "ob-actions" }, nextBtn),
      h("p", { class: "ob-hint", text: "Шаг " + (idx + 1) + " из " + ONBOARD_SLIDES.length })
    );
    root.appendChild(sheet);
    root.onclick = function (e) { if (e.target === root) finishOnboarding(); };
  }

  /* ======================= ЭКРАН: ГЛАВНАЯ ======================= */

  function tile(iconName, icClass, title, sub, hash) {
    return h("a", { class: "tile", href: hash },
      h("span", { class: "tile-ic " + icClass }, icon(iconName, 22)),
      h("span", { class: "tile-title", text: title }),
      h("span", { class: "tile-sub", text: sub })
    );
  }

  function viewHome(view) {
    var learn = getLearn();
    var lessons = D.LESSONS || [];
    var total = lessons.length || 9;
    var readCount = learn.read.length;
    var pct = total ? Math.round(readCount / total * 100) : 0;

    /* Герой-карточка */
    var fill = h("div", { class: "bar-fill", attrs: { "data-home-bar": "1" } });
    fill.style.width = pct + "%";
    var hero = h("section", { class: "hero", dataset: { hero: "1" } },
      h("span", { class: "hero-badge" }, h("span", { class: "dot" }), "B2B · A2A · C2C"),
      h("h1", { class: "hero-title", text: "Комплект документов под вашу инфраструктуру" }),
      h("p", { class: "hero-sub", text: "Ответьте на 11 вопросов — получите DOCX-комплект, схему и README" }),
      h("button", { class: "hero-cta", attrs: { type: "button", "data-cta": "wizard" }, on: { click: function () { navigate("#/wizard"); } } },
        h("span", { text: "Подобрать документы" }),
        h("span", { class: "hero-cta-ico" }, icon("arrowRight", 20))
      ),
      h("a", { class: "hero-progress", href: "#/learn", attrs: { "aria-label": "Обучение: " + readCount + " из " + total + " уроков" } },
        h("div", { class: "hero-progress-top" },
          h("span", { class: "hero-progress-label" }, icon("book", 17), h("span", { text: "Обучение: " + readCount + " из " + total + " уроков" })),
          h("span", { class: "hero-progress-right", text: pct + "%" })
        ),
        h("div", { class: "bar" }, fill)
      )
    );
    view.appendChild(hero);

    /* Индикатор сервера */
    view.appendChild(h("div", { class: "status-row", dataset: { serverRow: "1" } },
      h("span", { class: "status-ic" }, icon("server", 20)),
      h("span", { class: "status-text" },
        h("span", { class: "status-label", text: "Сервер сборки" }),
        h("span", { class: "status-sub", text: "Сборка ZIP по кнопке в конце анкеты" })
      ),
      healthChip()
    ));

    /* Черновик */
    var profile = ensureProfile();
    if (hasDraft(profile)) {
      var name = String(profile.org.name_full || "").trim();
      var answered = countAnswered(profile.answers);
      var draftCard = h("div", { class: "card", dataset: { draftCard: "1" } },
        h("div", { class: "file-row" },
          h("span", { class: "file-ic" }, icon("edit", 22)),
          h("div", { class: "file-body" },
            h("div", { class: "file-name", text: name ? ("Черновик: " + name) : "Черновик анкеты" }),
            h("div", { class: "file-path", text: "Сохранён " + fmtDateTime(profile.updatedAt) + " · ответов: " + answered + " из " + MAX_QUESTIONS })
          )
        ),
        h("div", { class: "btn-row", attrs: { style: null } },
          h("button", { class: "btn btn-primary btn-sm", attrs: { type: "button" }, text: "Продолжить", on: { click: function () { navigate("#/wizard"); } } }),
          h("button", { class: "btn btn-outline btn-sm", attrs: { type: "button" }, text: "Начать заново", on: { click: function () {
            confirmDialog({
              title: "Начать заново?",
              text: "Реквизиты и ответы текущего черновика будут удалены с этого устройства.",
              okLabel: "Начать заново",
              danger: true
            }).then(function (ok) {
              if (!ok) return;
              resetDraft();
              navigate("#/wizard");
            });
          } } })
        )
      );
      draftCard.querySelector(".btn-row").style.marginTop = "12px";
      view.appendChild(h("div", { class: "mt-12" }, draftCard));
    }

    /* Плитки 2×2 */
    var tiles = h("div", { class: "tiles" },
      tile("book", "ic-blue", "Обучение", "9 уроков и мини-квиз", "#/learn"),
      tile("docs", "ic-green", "Каталог документов", "D01–D11: что внутри", "#/catalog"),
      tile("help", "ic-violet", "Помощник", "Ответы на частые вопросы", "#/faq"),
      tile("chat", "ic-amber", "Боты", "MAX и Telegram", "#/more")
    );
    view.appendChild(tiles);
  }

  /* ======================= ЭКРАН: ОБУЧЕНИЕ ======================= */

  function viewLearn(view) {
    var learn = getLearn();
    var lessons = D.LESSONS || [];
    var total = lessons.length || 9;
    var readCount = learn.read.length;
    var pct = total ? Math.round(readCount / total * 100) : 0;

    var ring = h("div", { class: "ring" }, h("span", { text: pct + "%" }));
    ring.style.setProperty("--p", String(pct));
    var fill = h("div", { class: "bar-fill" });
    fill.style.width = pct + "%";
    view.appendChild(h("div", { class: "card progress-card", dataset: { learnProgress: "1" } },
      ring,
      h("div", { class: "progress-body" },
        h("div", { class: "progress-top" },
          h("span", { class: "progress-name", text: "Прогресс обучения" }),
          h("span", { class: "progress-num", text: readCount + " из " + total })
        ),
        h("div", { class: "bar" }, fill)
      )
    ));

    var sec = h("section", { class: "section" },
      h("div", { class: "section-head" },
        h("h2", { class: "section-title", text: "Уроки" }),
        h("span", { class: "eyebrow", text: "17 минут" })
      )
    );
    var list = h("div", { class: "lesson-list" });
    lessons.forEach(function (lesson, i) {
      var read = learn.read.indexOf(lesson.id) >= 0;
      list.appendChild(h("a", { class: "lesson-card", href: "#/learn/" + lesson.id, dataset: { lessonId: lesson.id } },
        h("span", { class: "lesson-num" + (read ? " is-done" : "") }, read ? icon("check", 20) : String(i + 1)),
        h("span", { class: "lesson-body" },
          h("span", { class: "lesson-title", text: lesson.title }),
          h("span", { class: "lesson-meta" },
            h("span", { class: "meta-item" }, icon("clock", 14), lesson.minutes + " мин"),
            read ? h("span", { class: "meta-item done-label" }, "Прочитано") : null
          )
        ),
        h("span", { class: "lesson-go" }, icon("chevronRight", 20))
      ));
    });
    sec.appendChild(list);
    view.appendChild(sec);

    var quizSec = h("section", { class: "section" });
    var qz = learn.quiz;
    var quizSub = "5 вопросов · проверьте себя";
    if (qz) quizSub = "Лучший результат: " + qz.best + " из 5 · попыток: " + qz.attempts;
    quizSec.appendChild(h("div", { class: "quiz-card", dataset: { quizCard: "1" } },
      h("div", { class: "quiz-head" },
        h("span", { class: "quiz-ic" }, icon("sparkles", 23)),
        h("div", {},
          h("div", { class: "quiz-title", text: "Мини-квиз" }),
          h("div", { class: "quiz-sub", text: quizSub })
        )
      ),
      h("a", { class: "btn btn-white btn-block", href: "#/quiz" }, qz ? "Пройти ещё раз" : "Начать квиз", icon("arrowRight", 20))
    ));
    view.appendChild(quizSec);
  }

  function appendLessonBlock(parent, block) {
    if (block.t === "p") {
      parent.appendChild(h("p", { text: block.x }));
    } else if (block.t === "ul") {
      if (block.title) parent.appendChild(h("h3", { class: "article-list-title", text: block.title }));
      parent.appendChild(h("ul", {}, (block.items || []).map(function (it) { return h("li", { text: it }); })));
    } else if (block.t === "ol") {
      if (block.title) parent.appendChild(h("h3", { class: "article-list-title", text: block.title }));
      parent.appendChild(h("ol", {}, (block.items || []).map(function (it) { return h("li", { text: it }); })));
    } else if (block.t === "warn") {
      parent.appendChild(h("div", { class: "callout callout-warn" }, icon("alert", 19), h("span", { text: block.x })));
    } else if (block.t === "tip") {
      parent.appendChild(h("div", { class: "callout callout-tip" }, icon("info", 18), h("span", { text: block.x })));
    } else if (block.t === "success") {
      parent.appendChild(h("div", { class: "callout callout-success" }, icon("checkCircle", 18), h("span", { text: block.x })));
    }
  }

  function viewLesson(view, id) {
    var lessons = D.LESSONS || [];
    var idx = -1;
    for (var i = 0; i < lessons.length; i++) {
      if (lessons[i].id === id) { idx = i; break; }
    }
    if (idx < 0) {
      renderNotFound(view, "Урок не найден", "Такого урока нет в программе обучения.", "К обучению", "#/learn");
      return;
    }
    var lesson = lessons[idx];
    var read = isLessonRead(lesson.id);
    var prev = idx > 0 ? lessons[idx - 1] : null;
    var next = idx < lessons.length - 1 ? lessons[idx + 1] : null;

    var article = h("article", { class: "card article", dataset: { lessonArticle: lesson.id } });
    article.appendChild(h("div", { class: "article-meta" },
      h("span", { class: "chip chip-blue" }, icon("clock", 14), h("span", { text: lesson.minutes + " мин" })),
      h("span", { class: "chip chip-muted", text: "Урок " + (idx + 1) + " из " + lessons.length }),
      read ? h("span", { class: "chip chip-ok" }, icon("check", 14), h("span", { text: "Прочитано" })) : null
    ));
    article.appendChild(h("h1", { class: "article-title", text: lesson.title }));
    article.appendChild(h("p", { class: "article-lead", text: lesson.summary }));
    (lesson.blocks || []).forEach(function (block) { appendLessonBlock(article, block); });

    if (lesson.catalogTip) {
      var tip = lesson.catalogTip;
      article.appendChild(h("div", { class: "catalog-tip" },
        icon("docs", 22),
        h("div", { class: "catalog-tip-text", text: tip.text }),
        h("a", { class: "catalog-tip-link", href: tip.code ? ("#/catalog/" + tip.code) : "#/catalog", text: tip.code ? ("Открыть " + tip.code) : "Каталог" })
      ));
    }
    view.appendChild(article);

    /* Действия */
    var nextHash = next ? ("#/learn/" + next.id) : "#/quiz";
    var actionCard = h("div", { class: "card mt-12" });
    if (!read) {
      actionCard.appendChild(h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "button", dataset: { action: "mark-read" } }, on: { click: function () {
        markLessonRead(lesson.id, true);
        showToast("Урок отмечен как прочитанный");
        render();
      } } }, icon("check", 20), "Отметить как прочитанный"));
      actionCard.appendChild(h("a", { class: "btn btn-ghost btn-block", href: nextHash, text: next ? "Далее →" : "Далее: мини-квиз →" }));
    } else {
      actionCard.appendChild(h("a", { class: "btn btn-primary btn-lg btn-block", href: nextHash },
        h("span", { text: next ? ("Далее: " + next.title) : "К мини-квизу" }), icon("arrowRight", 20)
      ));
      actionCard.appendChild(h("button", { class: "btn-link", attrs: { type: "button", style: null }, text: "Снять отметку о прочтении", on: { click: function () {
        markLessonRead(lesson.id, false);
        render();
      } } }));
      var unmark = actionCard.querySelector(".btn-link");
      if (unmark) unmark.style.margin = "4px auto 0";
    }
    view.appendChild(actionCard);

    /* Соседние уроки */
    var nav = h("div", { class: "lesson-nav" });
    if (prev) {
      nav.appendChild(h("a", { class: "lesson-nav-btn", href: "#/learn/" + prev.id },
        h("span", { class: "lesson-nav-label", text: "← Предыдущий" }),
        h("span", { class: "lesson-nav-title", text: prev.title })
      ));
    } else {
      nav.appendChild(h("span", { class: "lesson-nav-btn is-empty", attrs: { "aria-hidden": "true" } }));
    }
    if (next) {
      nav.appendChild(h("a", { class: "lesson-nav-btn right", href: "#/learn/" + next.id },
        h("span", { class: "lesson-nav-label", text: "Следующий →" }),
        h("span", { class: "lesson-nav-title", text: next.title })
      ));
    } else {
      nav.appendChild(h("a", { class: "lesson-nav-btn right", href: "#/quiz" },
        h("span", { class: "lesson-nav-label", text: "Дальше →" }),
        h("span", { class: "lesson-nav-title", text: "Мини-квиз" })
      ));
    }
    view.appendChild(nav);
  }

  /* ======================= ЭКРАН: КВИЗ ======================= */

  function finishQuiz() {
    var qz = state.quiz;
    var quiz = D.QUIZ || [];
    var score = 0;
    for (var i = 0; i < quiz.length; i++) {
      if (qz.answers[i] === quiz[i].correct) score += 1;
    }
    qz.score = score;
    qz.done = true;
    var learn = getLearn();
    var q = learn.quiz || { best: 0, last: 0, at: null, attempts: 0 };
    q.last = score;
    q.best = Math.max(q.best || 0, score);
    q.at = nowIso();
    q.attempts = (q.attempts || 0) + 1;
    learn.quiz = q;
    writeStore(KEYS.learn, learn);
    render();
    scrollTop();
  }

  function renderQuizResult(view, qz) {
    var quiz = D.QUIZ || [];
    var score = qz.score || 0;
    var total = quiz.length || 5;
    var pct = total ? Math.round(score / total * 100) : 0;
    var msg = score >= 5 ? "Отлично! Вы готовы собирать комплект."
      : score === 4 ? "Хорошо! Один вопрос стоит повторить."
      : score >= 3 ? "Неплохо, но уроки стоит перечитать."
      : "Рекомендуем пройти уроки ещё раз — это займёт около 17 минут.";

    var ring = h("div", { class: "ring" }, h("span", { text: score + " / " + total }));
    ring.style.setProperty("--p", String(pct));
    view.appendChild(h("div", { class: "card progress-card", dataset: { quizResult: "1" } },
      ring,
      h("div", { class: "progress-body" },
        h("div", { class: "progress-name", text: "Результат: " + score + " из " + total }),
        h("div", { class: "card-sub", text: msg })
      )
    ));

    var sec = h("section", { class: "section" },
      h("div", { class: "section-head" }, h("h2", { class: "section-title", text: "Разбор ответов" }))
    );
    var listCard = h("div", { class: "card" });
    quiz.forEach(function (item, i) {
      var user = qz.answers[i];
      var ok = user === item.correct;
      listCard.appendChild(h("div", { class: "sum-row" },
        h("span", { class: "chip " + (ok ? "chip-ok" : "chip-err") }, icon(ok ? "check" : "close", 13), String(i + 1)),
        h("div", { class: "sum-main" },
          h("div", { class: "sum-val", text: item.q }),
          h("div", { class: "sum-label", text: "Ваш ответ: " + ((user === null || user === undefined) ? "—" : item.options[user]) }),
          !ok ? h("div", { class: "sum-label", text: "Правильно: " + item.options[item.correct] }) : null,
          h("div", { class: "sum-label", text: item.explain })
        )
      ));
    });
    sec.appendChild(listCard);
    view.appendChild(sec);

    view.appendChild(h("div", { class: "btn-row-stack build-wrap" },
      h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "button", dataset: { action: "quiz-again" } }, on: { click: function () {
        resetQuiz();
        render();
        scrollTop();
      } } }, icon("refresh", 20), "Пройти ещё раз"),
      h("a", { class: "btn btn-outline btn-lg btn-block", href: "#/learn", text: "К урокам" }),
      h("a", { class: "btn btn-soft btn-block", href: "#/wizard", text: "Собрать комплект" })
    ));
  }

  function viewQuiz(view) {
    if (!state.quiz) resetQuiz();
    var qz = state.quiz;
    var quiz = D.QUIZ || [];
    var total = quiz.length || 5;
    if (qz.done) { renderQuizResult(view, qz); return; }
    var q = quiz[qz.index];
    if (!q) { finishQuiz(); return; }
    var isLast = qz.index === total - 1;

    var pct = Math.round((qz.index + (qz.revealed ? 1 : 0)) / total * 100);
    var fill = h("div", { class: "bar-fill" });
    fill.style.width = pct + "%";
    view.appendChild(h("div", { class: "card card-tight" },
      h("div", { class: "progress-top" },
        h("span", { class: "wiz-step-label", text: "Мини-квиз" }),
        h("span", { class: "wiz-step-count", text: "Вопрос " + (qz.index + 1) + " из " + total })
      ),
      h("div", { class: "bar bar-lg" }, fill)
    ));

    var card = h("section", { class: "card", dataset: { quizQuestion: String(qz.index + 1) } });
    card.appendChild(h("p", { class: "eyebrow", text: "Вопрос " + (qz.index + 1) }));
    card.appendChild(h("h1", { class: "q-title", attrs: { id: "quiz-title" }, text: q.q }));

    var opts = h("div", { class: "opts", attrs: { role: "radiogroup", "aria-labelledby": "quiz-title" } });
    q.options.forEach(function (label, i) {
      var isSel = qz.selected === i;
      var cls = "opt";
      if (qz.revealed) {
        if (i === q.correct) cls += " is-correct";
        else if (isSel) cls += " is-wrong";
        else cls += " is-dim";
      }
      var input = h("input", { attrs: { type: "radio", name: "quiz_opt", value: String(i) }, checked: isSel });
      if (qz.revealed) input.disabled = true;
      input.addEventListener("change", function () {
        if (qz.revealed) return;
        if (!input.checked) return;
        qz.selected = i;
        var chk = document.getElementById("quiz-check");
        if (chk) chk.disabled = false;
      });
      opts.appendChild(h("label", { class: cls },
        input,
        h("span", { class: "opt-card" },
          h("span", { class: "opt-dot", attrs: { "aria-hidden": "true" } }),
          h("span", { class: "opt-text" }, h("span", { class: "opt-label", text: label }))
        )
      ));
    });
    card.appendChild(opts);

    if (qz.revealed) {
      var correct = qz.selected === q.correct;
      card.appendChild(h("div", { class: "feedback " + (correct ? "feedback-ok" : "feedback-bad") },
        icon(correct ? "checkCircle" : "alert", 20),
        h("div", {},
          h("div", { class: "feedback-title", text: correct ? "Верно!" : "Неверно" }),
          h("div", { text: q.explain }),
          !correct ? h("div", { class: "feedback-correct", text: "Правильный ответ: " + q.options[q.correct] }) : null
        )
      ));
    }

    view.appendChild(card);

    if (!qz.revealed) {
      var checkBtn = h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "button", id: "quiz-check", dataset: { action: "quiz-check" } }, on: { click: function () {
        if (qz.selected === null || qz.selected === undefined) return;
        qz.revealed = true;
        qz.answers[qz.index] = qz.selected;
        render();
      } } }, "Проверить ответ");
      checkBtn.disabled = (qz.selected === null || qz.selected === undefined);
      view.appendChild(h("div", { class: "build-wrap" }, checkBtn));
    } else {
      var nextBtn = h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "button", dataset: { action: "quiz-next" } }, on: { click: function () {
        if (isLast) { finishQuiz(); return; }
        qz.index += 1;
        qz.selected = null;
        qz.revealed = false;
        render();
        scrollTop();
      } } }, isLast ? "Показать результат" : "Следующий вопрос", icon("arrowRight", 20));
      view.appendChild(h("div", { class: "build-wrap" }, nextBtn));
    }
  }

  /* ======================= ЭКРАН: КАТАЛОГ ======================= */

  function catalogCard(doc) {
    return h("a", { class: "lesson-card", href: "#/catalog/" + doc.code, dataset: { docCode: doc.code, docKind: doc.kind } },
      h("span", { class: "code-chip" + (doc.kind === "service" ? " is-service" : ""), text: doc.code === "consent_v2" ? "D10" : doc.code }),
      h("span", { class: "lesson-body" },
        h("span", { class: "lesson-title", text: doc.title }),
        h("span", { class: "doc-row-sub", text: doc.short }),
        h("span", { class: "lesson-meta" }, h("span", { class: "meta-item" }, icon("info", 14), doc.when))
      ),
      h("span", { class: "lesson-go" }, icon("chevronRight", 20))
    );
  }

  function viewCatalog(view) {
    var docs = D.DOCS || [];
    var client = docs.filter(function (d) { return d.kind === "client"; });
    var service = docs.filter(function (d) { return d.kind !== "client"; });

    view.appendChild(h("p", { class: "lead", text: "В клиентский комплект входят " + client.length + " шаблонов (D01–D09 и D11). К архиву автоматически добавляются README.txt и схема schema.svg." }));

    var list = h("div", { class: "lesson-list", attrs: { "data-catalog": "client" } });
    client.forEach(function (doc) { list.appendChild(catalogCard(doc)); });
    view.appendChild(list);

    var sec = h("section", { class: "section" },
      h("div", { class: "section-head" },
        h("h2", { class: "section-title", text: "Сервисные документы" }),
        h("span", { class: "eyebrow", text: "не в ZIP" })
      ),
      h("p", { class: "lead", text: "Тексты самого сервиса: согласие, политика, уведомление и тарифы. В клиентский архив они не входят." })
    );
    var list2 = h("div", { class: "lesson-list", attrs: { "data-catalog": "service" } });
    service.forEach(function (doc) { list2.appendChild(catalogCard(doc)); });
    sec.appendChild(list2);
    view.appendChild(sec);
  }

  function viewCatalogDoc(view, code) {
    var doc = D.findDoc ? D.findDoc(code) : null;
    if (!doc) {
      renderNotFound(view, "Документ не найден", "Проверьте код документа в каталоге.", "В каталог", "#/catalog");
      return;
    }
    var article = h("article", { class: "card article", dataset: { docPage: doc.code } });
    article.appendChild(h("div", { class: "article-meta" },
      h("span", { class: "code-chip" + (doc.kind === "service" ? " is-service" : ""), text: doc.code === "consent_v2" ? "D10" : doc.code }),
      h("span", { class: "chip " + (doc.kind === "client" ? "chip-ok" : "chip-blue"), text: doc.kind === "client" ? "Входит в комплект" : "Сервисный документ" })
    ));
    article.appendChild(h("h1", { class: "article-title", text: doc.title }));
    article.appendChild(h("p", { class: "article-lead", text: doc.short }));

    article.appendChild(h("h3", { class: "article-list-title", text: "Описание" }));
    (doc.desc || []).forEach(function (p) { article.appendChild(h("p", { text: p })); });

    article.appendChild(h("div", { class: "callout callout-info" }, icon("info", 18), h("span", { text: "Когда включается: " + doc.when })));

    article.appendChild(h("h3", { class: "article-list-title", text: "Какие поля подставляются" }));
    var fields = doc.fields || [];
    if (fields.length) {
      var labels = D.PLACEHOLDER_LABELS || {};
      fields.forEach(function (key) {
        article.appendChild(h("div", { class: "kv-row" },
          h("span", { class: "kv-key", text: labels[key] || key }),
          h("span", { class: "kv-val mono", text: "{{" + key + "}}" })
        ));
      });
    } else {
      article.appendChild(h("p", { text: "Поля не подставляются — документ содержит только текст сервиса." }));
    }

    if (doc.note) {
      article.appendChild(h("div", { class: "callout callout-tip" }, icon("alert", 18), h("span", { text: "Заметка: " + doc.note })));
    }
    view.appendChild(article);

    var actions = h("div", { class: "btn-row-stack build-wrap" });
    if (doc.kind === "client") {
      actions.appendChild(h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "button" }, text: "Подобрать комплект", on: { click: function () { navigate("#/wizard"); } } }));
    }
    actions.appendChild(h("a", { class: "btn btn-outline btn-block", href: "#/catalog", text: "← Все документы" }));
    view.appendChild(actions);
  }

  /* ======================= ЭКРАН: ПОМОЩНИК (FAQ) ======================= */

  function botButtons() {
    return h("div", { class: "btn-row" },
      h("button", { class: "btn btn-dark btn-sm", attrs: { type: "button" }, on: { click: function () { openBot("max"); } } }, icon("chat", 18), "Бот в MAX"),
      h("button", { class: "btn btn-outline btn-sm", attrs: { type: "button" }, on: { click: function () { openBot("tg"); } } }, icon("send", 18), "Бот в Telegram")
    );
  }

  function viewFaq(view) {
    var faq = D.FAQ || [];
    var listWrap = h("div", { class: "faq-list", attrs: { "data-faq-list": "1" } });
    var meta = h("div", { class: "faq-meta" });
    var input = h("input", { class: "input", attrs: {
      type: "search", id: "faq-search", placeholder: "Поиск по вопросам и ответам",
      "aria-label": "Поиск по часто задаваемым вопросам", autocomplete: "off", enterkeyhint: "search", spellcheck: "false"
    } });
    input.value = state.faqQuery || "";
    var clearBtn = h("button", { class: "search-clear", attrs: { type: "button", "aria-label": "Очистить поиск" }, on: { click: function () {
      state.faqQuery = "";
      input.value = "";
      renderList();
      try { input.focus(); } catch (e) {}
    } } }, icon("close", 18));

    function norm(s) {
      return String(s == null ? "" : s).toLowerCase().replace(/ё/g, "е");
    }

    function renderList() {
      var q = norm(state.faqQuery);
      var matched = faq.filter(function (item) {
        if (!q) return true;
        return norm(item.q + " " + item.a).indexOf(q) >= 0;
      });
      clear(listWrap);
      clearBtn.hidden = !q;
      meta.textContent = q ? ("Найдено: " + matched.length + " из " + faq.length) : ("Вопросов: " + faq.length);
      if (!matched.length) {
        listWrap.appendChild(h("div", { class: "card faq-empty" },
          h("div", { class: "empty-title", text: "Ничего не найдено" }),
          h("p", { class: "empty-text", text: "Попробуйте другой запрос или спросите ИИ-помощника в боте." }),
          h("button", { class: "btn btn-soft btn-sm", attrs: { type: "button" }, text: "Сбросить поиск", on: { click: function () {
            state.faqQuery = "";
            input.value = "";
            renderList();
          } } })
        ));
        return;
      }
      matched.forEach(function (item) {
        var isOpen = q ? true : (state.faqOpen.indexOf(item.id) >= 0);
        var body = h("div", { class: "acc-body", attrs: { id: "faq-body-" + item.id }, text: item.a });
        body.hidden = !isOpen;
        var acc = h("div", { class: "acc" + (isOpen ? " is-open" : ""), dataset: { faqId: item.id } });
        var head = h("button", { class: "acc-head", attrs: {
          type: "button", "aria-expanded": isOpen ? "true" : "false", "aria-controls": "faq-body-" + item.id
        }, on: { click: function () {
          var nowOpen = !body.hidden;
          body.hidden = nowOpen;
          acc.classList.toggle("is-open", !nowOpen);
          head.setAttribute("aria-expanded", !nowOpen ? "true" : "false");
          if (!q) {
            var pos = state.faqOpen.indexOf(item.id);
            if (!nowOpen) { if (pos < 0) state.faqOpen.push(item.id); }
            else if (pos >= 0) { state.faqOpen.splice(pos, 1); }
          }
        } } },
          h("span", { class: "acc-title", text: item.q }),
          h("span", { class: "acc-chev" }, icon("chevronDown", 20))
        );
        acc.appendChild(head);
        acc.appendChild(body);
        listWrap.appendChild(acc);
      });
    }

    input.addEventListener("input", function () {
      state.faqQuery = input.value || "";
      renderList();
    });

    view.appendChild(h("div", { class: "search" }, icon("search", 20), input, clearBtn));
    view.appendChild(meta);
    view.appendChild(listWrap);

    var cta = h("section", { class: "section" },
      h("div", { class: "card faq-cta" },
        h("div", { class: "empty-ic" }, icon("sparkles", 28)),
        h("h2", { class: "card-title", text: "Не нашли ответ?" }),
        h("p", { class: "card-sub", text: "Спросите ИИ-помощника в боте: он отвечает на вопросы о документах, ЕТК, ОРД, ФРДО и 152-ФЗ. Не юридическая консультация." }),
        h("div", { class: "bot-actions" }, botButtons())
      )
    );
    view.appendChild(cta);
    renderList();
  }

  /* ======================= ЭКРАН: ЕЩЁ ======================= */

  function botRow(bot) {
    return h("div", { class: "bot-row", dataset: { botId: bot.id } },
      h("span", { class: "bot-ic " + bot.id }, icon(bot.id === "tg" ? "send" : "chat", 22)),
      h("div", { class: "bot-body" },
        h("div", { class: "bot-name", text: bot.name }),
        h("div", { class: "bot-handle", text: bot.handle }),
        h("div", { class: "bot-desc", text: bot.desc })
      ),
      h("button", { class: "btn btn-soft btn-sm", attrs: { type: "button", "aria-label": "Открыть бота в " + bot.name }, text: "Открыть", on: { click: function () { openExternal(bot.url); } } })
    );
  }

  function viewMore(view) {
    var base = apiBase();
    var bots = D.BOTS || [];
    var info = D.APP_INFO || APP;
    var tariffs = D.TARIFFS || { skus: [], note: "" };

    /* Сервер */
    var checkBtn = h("button", { class: "btn btn-soft btn-sm btn-block", attrs: { type: "button", dataset: { action: "health-check" } }, on: { click: function () {
      pingHealth().then(function (ok) {
        showToast(ok ? "Сервер доступен" : "Сервер недоступен — доступен бот");
      });
    } } }, icon("refresh", 18), "Проверить снова");
    checkBtn.style.marginTop = "12px";
    view.appendChild(h("div", { class: "card", dataset: { serverCard: "1" } },
      h("div", { class: "kv-row" },
        h("span", { class: "kv-key", text: "Статус" }),
        healthChip()
      ),
      h("div", { class: "kv-row" },
        h("span", { class: "kv-key", text: "Адрес API" }),
        h("span", { class: "kv-val mono", attrs: { "data-api-base": "1" }, text: base || "не настроен" })
      ),
      checkBtn
    ));

    /* Боты */
    var botsCard = h("div", { class: "card mt-12", attrs: { id: "bots" }, dataset: { botsCard: "1" } },
      h("h2", { class: "card-title", text: "Боты MAX и Telegram" }),
      h("p", { class: "card-sub", text: "Тот же конструктор в мессенджере: комплект приходит файлом в чат, бот отвечает на вопросы." })
    );
    bots.forEach(function (bot) { botsCard.appendChild(botRow(bot)); });
    view.appendChild(botsCard);

    /* О программе */
    var about = h("div", { class: "card mt-12", dataset: { aboutCard: "1" } },
      h("div", { class: "file-row" },
        h("span", { class: "brand-logo", attrs: { "aria-hidden": "true" } }, icon("shield", 24)),
        h("div", { class: "file-body" },
          h("div", { class: "file-name", text: info.name + " — " + info.tagline }),
          h("div", { class: "file-path", text: "B2B · A2A · C2C · open source" })
        ),
        h("span", { class: "about-version", text: "v" + info.version })
      )
    );
    var aboutText = "B2B — комплект документов под инфраструктуру организации. A2A — HTTP API с Bearer-токеном для интеграций и агентов. C2C — перенос профиля между устройствами зашифрованным файлом с одноразовым кодом в ботах.";
    var aboutTextEl = h("p", { class: "card-sub", text: aboutText });
    aboutTextEl.style.marginTop = "12px";
    about.appendChild(aboutTextEl);

    var dev = deviceInfo();
    var kv = h("div", { attrs: { style: null } });
    kv.style.marginTop = "8px";
    kv.appendChild(h("div", { class: "kv-row" }, h("span", { class: "kv-key", text: "Версия" }), h("span", { class: "kv-val", text: info.version })));
    kv.appendChild(h("div", { class: "kv-row" }, h("span", { class: "kv-key", text: "Лицензия" }), h("span", { class: "kv-val", text: "MIT · открытый код" })));
    if (dev && (dev.sdk || dev.device)) {
      var devText = (dev.device ? String(dev.device) : "Android") + (dev.sdk ? (" · SDK " + String(dev.sdk)) : "");
      kv.appendChild(h("div", { class: "kv-row" }, h("span", { class: "kv-key", text: "Устройство" }), h("span", { class: "kv-val", text: devText })));
    }
    kv.appendChild(h("div", { class: "kv-row" }, h("span", { class: "kv-key", text: "Репозиторий" }), h("span", { class: "kv-val", text: "github.com/maerolove/garant-mvp" })));
    about.appendChild(kv);
    var repoBtn = h("button", { class: "btn btn-outline btn-sm btn-block", attrs: { type: "button" }, on: { click: function () { openExternal(info.repo); } } }, icon("external", 18), "Открыть на GitHub");
    repoBtn.style.marginTop = "12px";
    about.appendChild(repoBtn);
    view.appendChild(about);

    /* Тарифы */
    var tarCard = h("div", { class: "card mt-12", dataset: { tariffsCard: "1" } },
      h("h2", { class: "card-title", text: "Тарифы" }),
      h("p", { class: "card-sub", text: "Версия " + tariffs.version + " от " + tariffs.updatedAt + ". " + tariffs.note })
    );
    (tariffs.skus || []).forEach(function (sku) {
      tarCard.appendChild(h("div", { class: "tariff" },
        h("div", { class: "tariff-head" },
          h("span", { class: "tariff-name", text: sku.name }),
          h("span", { class: "tariff-price", text: sku.price })
        ),
        h("div", { class: "tariff-period", text: sku.period }),
        h("ul", {}, (sku.includes || []).map(function (it) { return h("li", { text: it }); }))
      ));
    });
    var billingEl = h("div", { class: "callout callout-info" }, icon("info", 18), h("span", { text: "Биллинг отключён: оплата в приложении не проводится." }));
    billingEl.style.marginTop = "12px";
    tarCard.appendChild(billingEl);
    view.appendChild(tarCard);

    /* Дисклеймер */
    view.appendChild(h("div", { class: "disclaimer", text: info.disclaimer }));

    /* Данные на устройстве */
    var dataCard = h("div", { class: "card mt-12 danger-zone", dataset: { dataCard: "1" } },
      h("h2", { class: "card-title", text: "Данные на устройстве" }),
      h("p", { class: "card-sub", text: "Анкета, прогресс обучения и настройки хранятся только на этом устройстве." }),
      h("button", { class: "btn btn-outline btn-block", attrs: { type: "button", dataset: { action: "reset-profile" } }, on: { click: function () {
        confirmDialog({
          title: "Сбросить анкету?",
          text: "Реквизиты, ответы и черновик анкеты будут удалены с этого устройства.",
          okLabel: "Сбросить",
          danger: true
        }).then(function (ok) {
          if (!ok) return;
          removeStore(KEYS.profile);
          state.profile = null;
          state.pendingSave = null;
          state.lastZip = null;
          state.buildError = null;
          showToast("Анкета сброшена");
          render();
        });
      } } }, icon("edit", 18), "Сбросить анкету"),
      h("button", { class: "btn btn-outline btn-block", attrs: { type: "button", dataset: { action: "reset-learn" } }, on: { click: function () {
        confirmDialog({
          title: "Сбросить прогресс обучения?",
          text: "Отметки о прочитанных уроках и результат мини-квиза будут удалены.",
          okLabel: "Сбросить",
          danger: true
        }).then(function (ok) {
          if (!ok) return;
          removeStore(KEYS.learn);
          state.learn = { read: [], quiz: null };
          showToast("Прогресс обучения сброшен");
          render();
        });
      } } }, icon("book", 18), "Сбросить прогресс обучения"),
      h("button", { class: "btn btn-danger-outline btn-block", attrs: { type: "button", dataset: { action: "delete-all" } }, on: { click: function () {
        confirmDialog({
          title: "Удалить все данные приложения?",
          text: "Будут удалены анкета, прогресс обучения, настройки и история сборки на этом устройстве. Действие нельзя отменить.",
          okLabel: "Удалить всё",
          danger: true
        }).then(function (ok) {
          if (!ok) return;
          deleteAllData();
        });
      } } }, icon("trash", 18), "Удалить все данные приложения")
    );
    view.appendChild(dataCard);
  }

  function deleteAllData() {
    removeStore(KEYS.onboarding);
    removeStore(KEYS.learn);
    removeStore(KEYS.profile);
    removeStore(KEYS.lastbuild);
    removeStore(KEYS.settings);
    state.onboarding = null;
    state.onboardIndex = 0;
    state.learn = null;
    state.profile = null;
    state.lastbuild = null;
    state.settings = {};
    state.buildError = null;
    state.pendingSave = null;
    state.lastZip = null;
    state.faqQuery = "";
    state.faqOpen = [];
    resetQuiz();
    showToast("Данные удалены");
    if (location.hash === "#/home" || !location.hash) onRoute();
    else location.hash = "#/home";
  }

  /* ======================= ВИЗАРД ======================= */

  function renderWizard(view) {
    var p = ensureProfile();
    var phase = resolveWizardPhase();
    if (phase === "consent") renderWizardConsent(view, p);
    else if (phase === "org") renderWizardOrg(view, p);
    else if (phase === "question") renderWizardQuestion(view, p);
    else renderWizardSummary(view, p);
  }

  function toggleAcc(acc, head, body) {
    var nowOpen = !body.hidden;
    body.hidden = nowOpen;
    acc.classList.toggle("is-open", !nowOpen);
    head.setAttribute("aria-expanded", !nowOpen ? "true" : "false");
  }

  function gotoWizardPhase(phase, qid) {
    var p = ensureProfile();
    if (phase === "question" && !qid) {
      var path = D.visibleQuestions(p.answers);
      qid = path.length ? path[0].id : null;
      if (!qid) phase = "summary";
    }
    p.wizard = { phase: phase, qid: qid || null };
    persistProfile();
    render();
    scrollTop();
  }

  function wizBack() {
    var p = ensureProfile();
    var phase = resolveWizardPhase();
    if (phase === "consent") { navigate("#/home"); return; }
    if (phase === "org") {
      p.wizard = { phase: "consent", qid: null };
      persistProfile();
      render();
      scrollTop();
      return;
    }
    if (phase === "question") { questionBack(); return; }
    var path = D.visibleQuestions(p.answers);
    if (path.length) p.wizard = { phase: "question", qid: path[path.length - 1].id };
    else p.wizard = { phase: "org", qid: null };
    persistProfile();
    render();
    scrollTop();
  }

  function gotoLastQuestion() {
    var p = ensureProfile();
    var path = D.visibleQuestions(p.answers);
    if (!path.length) { gotoWizardPhase("org", null); return; }
    gotoWizardPhase("question", path[path.length - 1].id);
  }

  /* --- Шаг «Согласие» --- */

  function renderWizardConsent(view, p) {
    var c = D.CONSENT || { version: "consent_v2", date: "", title: "Согласие на обработку данных", blocks: [] };
    var accepted = p.consent.accepted === true;
    var body = h("div", { class: "consent-body" });
    (c.blocks || []).forEach(function (b) {
      if (b.t === "p") {
        var cls = (b.strong ? "is-strong " : "") + (b.muted ? "is-muted" : "");
        body.appendChild(h("p", { class: cls.trim(), text: b.x }));
      } else if (b.t === "ul") {
        body.appendChild(h("ul", {}, (b.items || []).map(function (it) { return h("li", { text: it }); })));
      }
    });

    var card = h("section", { class: "card consent-card", dataset: { step: "consent" } },
      h("div", { class: "consent-version" },
        h("span", { class: "chip chip-blue", text: "Шаг 1 из 4" }),
        h("span", { class: "chip chip-muted", text: c.version + " · " + c.date }),
        accepted ? h("span", { class: "chip chip-ok" }, icon("check", 14), h("span", { text: "Согласие принято" })) : null
      ),
      h("h1", { class: "consent-title", text: c.title }),
      body
    );
    view.appendChild(card);

    if (!accepted) {
      view.appendChild(h("div", { class: "build-wrap" },
        h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "button", dataset: { action: "consent-accept" } }, on: { click: acceptConsent } },
          icon("check", 20), "Принимаю"
        ),
        h("p", { class: "ob-hint", text: "Без согласия вопросы анкеты недоступны" })
      ));
    } else {
      view.appendChild(h("div", { class: "build-wrap" },
        h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "button", dataset: { action: "consent-next" } }, on: { click: function () { gotoWizardPhase("org", null); } } },
          h("span", { text: "Далее к реквизитам" }), icon("arrowRight", 20)
        )
      ));
    }
  }

  function acceptConsent() {
    var p = ensureProfile();
    p.consent.accepted = true;
    p.consent.acceptedAt = nowIso();
    p.wizard = { phase: "org", qid: null };
    persistProfile();
    showToast("Согласие принято");
    render();
    scrollTop();
  }

  /* --- Шаг «Реквизиты организации» --- */

  function validateOrgField(name, raw) {
    var v = String(raw == null ? "" : raw).trim();
    if (name === "name_full") {
      if (!v) return { level: "error", msg: "Укажите полное наименование организации." };
      if (v.length < 2) return { level: "error", msg: "Слишком короткое название — минимум 2 символа." };
      return null;
    }
    if (name === "inn") {
      if (!v) return { level: "warn", msg: "ИНН не указан — в документах останется прочерк «—», его можно вписать вручную." };
      var d = D.normalizeDigits(v);
      if (!/^\d+$/.test(d)) return { level: "error", msg: "ИНН может содержать только цифры." };
      if (d.length !== 10 && d.length !== 12) return { level: "error", msg: "ИНН должен содержать 10 цифр (организация) или 12 цифр (ИП)." };
      if (!D.validateInn(d)) return { level: "error", msg: "Контрольное число ИНН не совпадает — проверьте цифры." };
      return null;
    }
    if (name === "ogrn") {
      if (!v) return null;
      var og = D.normalizeDigits(v);
      if (!/^\d+$/.test(og)) return { level: "error", msg: "ОГРН может содержать только цифры." };
      if (og.length !== 13 && og.length !== 15) return { level: "error", msg: "ОГРН содержит 13 цифр, ОГРНИП — 15 цифр." };
      if (!D.validateOgrn(og)) return { level: "error", msg: "Контрольное число ОГРН не совпадает — проверьте цифры." };
      return null;
    }
    if (name === "kpp") {
      if (!v) return null;
      var k = D.normalizeDigits(v);
      if (!/^\d+$/.test(k)) return { level: "error", msg: "КПП может содержать только цифры." };
      if (!D.validateKpp(k)) return { level: "error", msg: "КПП должен состоять из 9 цифр, например 770701001." };
      return null;
    }
    return null;
  }

  function setFieldMsg(input, msgEl, res, showWarn) {
    if (!msgEl) return;
    if (!res) {
      msgEl.textContent = "";
      msgEl.className = "field-msg";
      if (input) input.classList.remove("is-invalid");
      return;
    }
    if (res.level === "warn" && !showWarn) {
      msgEl.textContent = "";
      msgEl.className = "field-msg";
      if (input) input.classList.remove("is-invalid");
      return;
    }
    msgEl.textContent = res.msg;
    msgEl.className = "field-msg " + (res.level === "error" ? "is-error" : "is-warn");
    if (input) {
      if (res.level === "error") input.classList.add("is-invalid");
      else input.classList.remove("is-invalid");
    }
  }

  function renderWizardOrg(view, p) {
    var form = h("form", { class: "card", attrs: { novalidate: "novalidate", "aria-labelledby": "org-title" }, dataset: { step: "org" } });
    form.appendChild(h("div", { class: "progress-top" },
      h("span", { class: "wiz-step-label", text: "Шаг 2 из 4" }),
      h("span", { class: "wiz-step-count", text: "Реквизиты организации" })
    ));
    form.appendChild(h("h1", { class: "q-title", attrs: { id: "org-title" }, text: "Реквизиты организации" }));
    var lead = h("p", { class: "card-sub", text: "Полное наименование обязательно. Остальные поля можно пропустить — тогда в документах останется прочерк «—»." });
    lead.style.marginBottom = "16px";
    form.appendChild(lead);

    ORG_FIELDS.forEach(function (f) {
      var input = h("input", { class: "input", attrs: {
        type: "text", id: "org-" + f.name, name: f.name, placeholder: f.placeholder || "",
        maxlength: f.maxLen ? String(f.maxLen) : null,
        inputmode: f.inputmode || null,
        autocomplete: f.autocomplete || "off",
        autocapitalize: f.autocomplete === "organization" ? "words" : "off",
        spellcheck: "false"
      } });
      input.value = p.org[f.name] || "";
      var msgEl = h("div", { class: "field-msg", attrs: { id: "org-msg-" + f.name, "aria-live": "polite" } });
      var field = h("div", { class: "field" },
        h("label", { class: "label", attrs: { for: "org-" + f.name } }, f.label, f.required ? h("span", { class: "label-req", text: "*" }) : null),
        input,
        f.hint ? h("div", { class: "field-hint", text: f.hint }) : null,
        msgEl
      );
      form.appendChild(field);

      input.addEventListener("input", function () {
        var res = validateOrgField(f.name, input.value);
        if (res && res.level === "error") setFieldMsg(input, msgEl, res, false);
        else setFieldMsg(input, msgEl, null, false);
      });
      input.addEventListener("blur", function () {
        var res = validateOrgField(f.name, input.value);
        setFieldMsg(input, msgEl, res, true);
      });
    });

    form.appendChild(h("div", { class: "wiz-nav wiz-nav-single" },
      h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "submit", dataset: { action: "org-next" } } },
        h("span", { text: "Далее" }), icon("arrowRight", 20)
      )
    ));
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      submitOrg();
    });
    view.appendChild(form);
  }

  function submitOrg() {
    var p = ensureProfile();
    var form = document.querySelector('[data-step="org"]');
    if (!form) return;
    var firstError = null;
    var values = {};
    ORG_FIELDS.forEach(function (f) {
      var input = form.querySelector("#org-" + f.name);
      var msgEl = form.querySelector("#org-msg-" + f.name);
      if (!input) return;
      var res = validateOrgField(f.name, input.value);
      setFieldMsg(input, msgEl, res, true);
      if (res && res.level === "error" && !firstError) firstError = input;
      var v = String(input.value || "").trim();
      if (f.name === "inn" || f.name === "ogrn" || f.name === "kpp") v = D.normalizeDigits(v);
      if (v.length > (f.maxLen || 200)) v = v.slice(0, f.maxLen || 200);
      values[f.name] = v;
    });
    if (firstError) {
      try { firstError.focus(); } catch (e) {}
      showToast("Проверьте выделенные поля");
      return;
    }
    var org = emptyOrg();
    ORG_FIELDS.forEach(function (f) { org[f.name] = values[f.name] || ""; });
    p.org = org;
    var path = D.visibleQuestions(p.answers);
    if (path.length) p.wizard = { phase: "question", qid: path[0].id };
    else p.wizard = { phase: "summary", qid: null };
    persistProfile();
    render();
    scrollTop();
  }

  /* --- Шаги 1–11: вопросы --- */

  function setAnswer(qid, value) {
    var p = ensureProfile();
    var q = D.findQuestion ? D.findQuestion(qid) : null;
    if (!q) return;
    var v = String(value == null ? "" : value);
    if (q.type === "choice") {
      var ok = false;
      (q.options || []).forEach(function (o) { if (o.value === v) ok = true; });
      if (!ok) return;
      p.answers[qid] = v;
    } else {
      if (v === "") delete p.answers[qid];
      else p.answers[qid] = v.slice(0, q.maxLen || 200);
    }
    sanitizeBranches(p.answers);
  }

  function validateTextQuestion(q, raw) {
    var v = String(raw == null ? "" : raw).trim();
    if (!v) return null;
    if (q.type === "email" && !D.isValidEmail(v)) {
      return { level: "error", msg: "Проверьте адрес: нужен формат name@company.ru" };
    }
    if (q.maxLen && v.length > q.maxLen) {
      return { level: "error", msg: "Не более " + q.maxLen + " символов." };
    }
    return null;
  }

  function renderWizardQuestion(view, p) {
    var path = D.visibleQuestions(p.answers);
    if (!path.length) { p.wizard = { phase: "summary", qid: null }; persistProfile(); renderWizardSummary(view, p); return; }
    var qid = p.wizard.qid;
    var idx = questionIndex(path, qid);
    if (idx < 0) { idx = 0; qid = path[0].id; p.wizard.qid = qid; }
    var q = D.findQuestion ? D.findQuestion(qid) : null;
    if (!q) { p.wizard = { phase: "summary", qid: null }; persistProfile(); renderWizardSummary(view, p); return; }
    var meta = (D.QUESTION_META && D.QUESTION_META[qid]) || { why: "", effect: "", hints: {} };
    var n = path.length;
    var k = idx + 1;
    var isLast = idx === n - 1;
    var selected = (typeof p.answers[qid] === "string") ? p.answers[qid] : "";

    var countEl = h("span", { class: "wiz-step-count", text: "Вопрос " + k + " из " + n });
    var pctEl = h("span", { class: "wiz-step-count", text: Math.round(k / n * 100) + "%" });
    var fill = h("div", { class: "bar-fill" });
    fill.style.width = Math.round(k / n * 100) + "%";

    var card = h("section", { class: "card", dataset: { step: "question", questionId: qid } },
      h("div", { class: "wiz-progress" },
        h("div", { class: "progress-top" }, countEl, pctEl),
        h("div", { class: "bar bar-lg", attrs: { role: "progressbar", "aria-valuemin": "1", "aria-valuemax": String(n), "aria-valuenow": String(k), "aria-label": "Прогресс анкеты" } }, fill)
      ),
      h("p", { class: "eyebrow", text: q.summary }),
      h("h1", { class: "q-title", attrs: { id: "q-title" }, text: q.text })
    );

    function updateProgress() {
      var curPath = D.visibleQuestions(p.answers);
      var curIdx = questionIndex(curPath, qid);
      if (curIdx < 0) curIdx = idx;
      var kk = curIdx + 1;
      var nn = curPath.length;
      var pp = Math.round(kk / nn * 100);
      countEl.textContent = "Вопрос " + kk + " из " + nn;
      pctEl.textContent = pp + "%";
      fill.style.width = pp + "%";
    }

    var nextBtn = h("button", { class: "btn btn-primary btn-lg", attrs: { type: "button", id: "q-next", dataset: { action: "q-next" } }, on: { click: questionNext } },
      h("span", { text: isLast ? "К сводке" : "Далее" }), icon("arrowRight", 20)
    );

    var inputEl = null;
    var msgEl = null;

    if (q.type === "choice") {
      var opts = h("div", { class: "opts", attrs: { role: "radiogroup", "aria-labelledby": "q-title" } });
      (q.options || []).forEach(function (opt) {
        var hintText = (meta.hints && meta.hints[opt.value]) ? meta.hints[opt.value] : "";
        var input = h("input", { attrs: { type: "radio", name: "q_" + qid, value: opt.value }, checked: selected === opt.value });
        input.addEventListener("change", function () {
          if (!input.checked) return;
          setAnswer(qid, opt.value);
          persistProfile();
          updateProgress();
          nextBtn.disabled = false;
        });
        opts.appendChild(h("label", { class: "opt" },
          input,
          h("span", { class: "opt-card" },
            h("span", { class: "opt-dot", attrs: { "aria-hidden": "true" } }),
            h("span", { class: "opt-text" },
              h("span", { class: "opt-label", text: opt.label }),
              hintText ? h("span", { class: "opt-hint", text: hintText }) : null
            )
          )
        ));
      });
      card.appendChild(opts);
      nextBtn.disabled = !(typeof p.answers[qid] === "string" && p.answers[qid].length > 0);
    } else {
      inputEl = h("input", { class: "input", attrs: {
        type: q.type === "email" ? "email" : "text", id: "q-input", name: "q_" + qid,
        placeholder: q.placeholder || "",
        maxlength: q.maxLen ? String(q.maxLen) : "200",
        inputmode: q.type === "email" ? "email" : "text",
        autocomplete: q.type === "email" ? "email" : "off",
        autocapitalize: "off", spellcheck: "false", "aria-labelledby": "q-title"
      } });
      inputEl.value = selected;
      msgEl = h("div", { class: "field-msg", attrs: { id: "q-msg", "aria-live": "polite" } });
      inputEl.addEventListener("input", function () {
        setAnswer(qid, inputEl.value);
        var res = validateTextQuestion(q, inputEl.value);
        setFieldMsg(inputEl, msgEl, res && res.level === "error" ? res : null, false);
      });
      inputEl.addEventListener("blur", function () {
        persistProfile();
        var res = validateTextQuestion(q, inputEl.value);
        setFieldMsg(inputEl, msgEl, res, true);
      });
      card.appendChild(h("div", { class: "field" },
        inputEl,
        q.hint ? h("div", { class: "field-hint", text: q.hint }) : null,
        msgEl
      ));
    }

    /* Панель «Зачем это?» */
    if (meta.why || meta.effect) {
      var whyBody = h("div", { class: "acc-body", attrs: { id: "why-body" } });
      if (meta.why) whyBody.appendChild(h("span", { class: "why-line" }, h("strong", { text: "Зачем это" }), meta.why));
      if (meta.effect) whyBody.appendChild(h("span", { class: "why-line" }, h("strong", { text: "Что попадёт в документы" }), meta.effect));
      whyBody.hidden = true;
      var whyHead = h("button", { class: "acc-head", attrs: { type: "button", "aria-expanded": "false", "aria-controls": "why-body" }, on: { click: function () { toggleAcc(whyAcc, whyHead, whyBody); } } },
        icon("help", 19),
        h("span", { class: "acc-title", text: "Зачем это?" }),
        h("span", { class: "acc-chev" }, icon("chevronDown", 20))
      );
      var whyAcc = h("div", { class: "acc why" }, whyHead, whyBody);
      card.appendChild(whyAcc);
    }

    view.appendChild(card);

    var backBtn = h("button", { class: "btn btn-outline btn-lg", attrs: { type: "button", dataset: { action: "q-back" } }, on: { click: questionBack } },
      icon("arrowLeft", 20), h("span", { text: "Назад" })
    );
    view.appendChild(h("div", { class: "wiz-nav" }, backBtn, nextBtn));

    if (q.optional) {
      view.appendChild(h("button", { class: "btn-link wiz-skip", attrs: { type: "button", dataset: { action: "q-skip" } }, on: { click: questionSkip } }, "Пропустить — оставить «—»"));
    }
  }

  function questionNext() {
    var p = ensureProfile();
    var qid = p.wizard.qid;
    var q = D.findQuestion ? D.findQuestion(qid) : null;
    if (!q) return;
    var val = (typeof p.answers[qid] === "string") ? p.answers[qid] : "";
    if (q.type === "choice") {
      if (!val) { showToast("Выберите вариант ответа"); return; }
    } else {
      var trimmed = val.trim();
      if (trimmed.toLowerCase() === "пропустить" || trimmed === "-") {
        delete p.answers[qid];
      } else if (trimmed) {
        var res = validateTextQuestion(q, trimmed);
        if (res && res.level === "error") {
          var msgEl = document.getElementById("q-msg");
          var inp = document.getElementById("q-input");
          if (msgEl) { msgEl.textContent = res.msg; msgEl.className = "field-msg is-error"; }
          if (inp) { inp.classList.add("is-invalid"); try { inp.focus(); } catch (e) {} }
          return;
        }
        p.answers[qid] = trimmed.slice(0, q.maxLen || 200);
      } else {
        delete p.answers[qid];
      }
    }
    sanitizeBranches(p.answers);
    var path = D.visibleQuestions(p.answers);
    var idx = questionIndex(path, qid);
    if (idx < 0) idx = -1;
    var next = idx >= 0 ? path[idx + 1] : path[0];
    if (next) p.wizard = { phase: "question", qid: next.id };
    else p.wizard = { phase: "summary", qid: null };
    persistProfile();
    render();
    scrollTop();
  }

  function questionSkip() {
    var p = ensureProfile();
    var qid = p.wizard.qid;
    var q = D.findQuestion ? D.findQuestion(qid) : null;
    if (!q || !q.optional) return;
    delete p.answers[qid];
    sanitizeBranches(p.answers);
    var path = D.visibleQuestions(p.answers);
    var idx = questionIndex(path, qid);
    var next = idx >= 0 ? path[idx + 1] : null;
    if (next) p.wizard = { phase: "question", qid: next.id };
    else p.wizard = { phase: "summary", qid: null };
    persistProfile();
    render();
    scrollTop();
  }

  function questionBack() {
    var p = ensureProfile();
    var path = D.visibleQuestions(p.answers);
    var idx = questionIndex(path, p.wizard.qid);
    if (idx <= 0) p.wizard = { phase: "org", qid: null };
    else p.wizard = { phase: "question", qid: path[idx - 1].id };
    persistProfile();
    render();
    scrollTop();
  }

  /* --- Сводка --- */

  function docsetCountLabel(n) {
    return n + " " + plural(n, ["документ", "документа", "документов"]);
  }

  function renderWizardSummary(view, p) {
    var path = D.visibleQuestions(p.answers);
    var codes = D.computeDocset(p.answers);
    var warnings = D.docsetWarnings(p.answers, p.org);
    var org = p.org || emptyOrg();

    /* Реквизиты */
    var orgCard = h("div", { class: "card", dataset: { summaryBlock: "org" } });
    var orgHead = h("div", { class: "docset-head" },
      h("h2", { class: "card-title", text: "Реквизиты организации" }),
      h("button", { class: "sum-edit", attrs: { type: "button", dataset: { action: "edit-org" } }, on: { click: function () { gotoWizardPhase("org", null); } } }, icon("edit", 16), h("span", { text: "Изменить" }))
    );
    orgCard.appendChild(orgHead);
    var orgBox = h("div");
    orgBox.style.marginTop = "6px";
    function orgLine(label, value) {
      if (!value) return;
      orgBox.appendChild(h("div", { class: "sum-row" },
        h("div", { class: "sum-main" },
          h("div", { class: "sum-label", text: label }),
          h("div", { class: "sum-val", text: value })
        )
      ));
    }
    orgLine("Полное наименование", String(org.name_full || "").trim());
    if (String(org.name_short || "").trim()) orgLine("Краткое наименование", String(org.name_short).trim());
    orgLine("ИНН", String(org.inn || "").trim());
    orgLine("ОГРН", String(org.ogrn || "").trim());
    orgLine("КПП", String(org.kpp || "").trim());
    orgLine("Город", String(org.city || "").trim());
    orgLine("Адрес", String(org.address || "").trim());
    if (!String(org.inn || "").trim() && !String(org.ogrn || "").trim() && !String(org.kpp || "").trim() && !String(org.city || "").trim() && !String(org.address || "").trim()) {
      orgBox.appendChild(h("p", { class: "card-sub", text: "Остальные реквизиты не указаны — в документах будут прочерки «—»." }));
    }
    orgCard.appendChild(orgBox);
    view.appendChild(orgCard);

    /* Ответы */
    var ansCard = h("div", { class: "card mt-12", dataset: { summaryBlock: "answers" } },
      h("h2", { class: "card-title", text: "Ответы анкеты" }),
      h("p", { class: "card-sub", text: "Вопросов в вашем пути: " + path.length + " из " + MAX_QUESTIONS + ". Нажмите «Изменить», чтобы вернуться к нужному шагу." })
    );
    var ansBox = h("div");
    ansBox.style.marginTop = "6px";
    path.forEach(function (q) {
      var raw = p.answers[q.id];
      var display = "не указано";
      if (typeof raw === "string" && raw !== "") {
        display = q.type === "choice" ? D.optionLabel(q, raw) : raw;
      }
      ansBox.appendChild(h("div", { class: "sum-row", dataset: { summaryQuestion: q.id } },
        h("div", { class: "sum-main" },
          h("div", { class: "sum-label", text: q.summary }),
          h("div", { class: "sum-val" + (display === "не указано" ? " is-empty" : ""), text: display })
        ),
        h("button", { class: "sum-edit", attrs: { type: "button", "aria-label": "Изменить: " + q.summary }, on: { click: function () { gotoWizardPhase("question", q.id); } } }, icon("edit", 16))
      ));
    });
    ansCard.appendChild(ansBox);
    view.appendChild(ansCard);

    /* Состав комплекта */
    var docsetCard = h("div", { class: "card mt-12", dataset: { summaryBlock: "docset" } },
      h("div", { class: "docset-head" },
        h("h2", { class: "card-title", text: "Состав комплекта" }),
        h("span", { class: "docset-count", text: docsetCountLabel(codes.length) })
      )
    );
    var docBox = h("div");
    docBox.style.marginTop = "6px";
    codes.forEach(function (code) {
      var doc = D.findDoc ? D.findDoc(code) : null;
      docBox.appendChild(h("div", { class: "doc-row" },
        h("span", { class: "code-chip", text: code }),
        h("div", { class: "doc-row-body" },
          h("div", { class: "doc-row-title", text: doc ? doc.title : code }),
          h("div", { class: "doc-row-sub", text: doc ? doc.short : "" })
        )
      ));
    });
    docBox.appendChild(h("div", { class: "doc-row" },
      h("span", { class: "code-chip is-service", text: "+2" }),
      h("div", { class: "doc-row-body" },
        h("div", { class: "doc-row-title", text: "README.txt и schema.svg" }),
        h("div", { class: "doc-row-sub", text: "Инструкция с составом и списком прочерков, схема инфраструктуры" })
      )
    ));
    docsetCard.appendChild(docBox);

    var warnBox = h("div", { class: "warn-box" },
      h("div", { class: "warn-box-title" }, icon("alert", 17), h("span", { text: "Обратите внимание" })),
      h("ul", {}, warnings.map(function (w) { return h("li", { text: w }); }))
    );
    docsetCard.appendChild(warnBox);
    view.appendChild(docsetCard);

    /* Ошибка сборки / ожидающее сохранение */
    if (state.buildError) {
      view.appendChild(buildErrorCard(state.buildError));
    }
    if (state.pendingSave) {
      view.appendChild(h("div", { class: "pending-box", attrs: { "data-pending-save": "1" } },
        h("div", { text: "Файл готов, но не сохранён: разрешите приложению доступ к файлам и нажмите «Сохранить ZIP»." }),
        h("button", { class: "btn btn-primary btn-sm btn-block", attrs: { type: "button" }, on: { click: retryPendingSave } }, icon("download", 18), "Сохранить ZIP")
      ));
    }

    /* Кнопка сборки */
    var buildBtn = h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "button", id: "btn-build", dataset: { action: "build" } }, on: { click: submitBuild } },
      icon("download", 20), h("span", { text: "Сформировать комплект" })
    );
    view.appendChild(h("div", { class: "build-wrap" },
      buildBtn,
      h("p", { class: "ob-hint", text: "Архив сохранится в папку Download/GARANT · нужен интернет" })
    ));
  }

  /* ======================= API: СБОРКА КОМПЛЕКТА ======================= */

  /**
   * @contract Формирует тело запроса build-direct: org (7 полей ≤200 симв.) и answers (allowlist 11 ключей,
   *           пустые/«пропустить»/«-» исключаются, неактуальные ветки удаляются, name_short по умолчанию = name_full).
   * @param {Object} p Профиль анкеты.
   * @return {{org: Object, answers: Object}} Тело JSON для POST /documents/build-direct.
   * @belief [INVARIANT: payload_allowlist] В answers только ключи ANSWER_KEYS; в org только 7 разрешённых полей.
   */
  function buildPayload(p) {
    var org = p.org || {};
    var nameFull = String(org.name_full || "").trim();
    var nameShort = String(org.name_short || "").trim() || nameFull;
    var outOrg = {
      name_full: nameFull.slice(0, 200),
      name_short: nameShort.slice(0, 200),
      inn: D.normalizeDigits(org.inn || "").slice(0, 12),
      ogrn: D.normalizeDigits(org.ogrn || "").slice(0, 15),
      kpp: D.normalizeDigits(org.kpp || "").slice(0, 9),
      address: String(org.address || "").trim().slice(0, 200),
      city: String(org.city || "").trim().slice(0, 200)
    };
    var outAnswers = {};
    (D.ANSWER_KEYS || []).forEach(function (k) {
      var v = p.answers ? p.answers[k] : "";
      if (typeof v !== "string") return;
      v = v.trim();
      if (!v || v === "-" || v.toLowerCase() === "пропустить") return;
      outAnswers[k] = v.slice(0, 200);
    });
    if (outAnswers.szi !== "none") delete outAnswers.szi_replace;
    if (outAnswers.fstek_license !== "fstek" && outAnswers.fstek_license !== "fsb") delete outAnswers.fstek_number;
    return { org: outOrg, answers: outAnswers };
  }

  function parseFilename(cd) {
    if (!cd) return "";
    var m = /filename\s*=\s*"([^"]+)"/i.exec(cd);
    if (m && m[1]) return m[1].trim();
    m = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(cd);
    if (m && m[1]) { try { return decodeURIComponent(m[1].trim()); } catch (e) { return m[1].trim(); } }
    m = /filename\s*=\s*([^;]+)/i.exec(cd);
    if (m && m[1]) return m[1].trim();
    return "";
  }

  function sanitizeZipName(name) {
    var s = String(name == null ? "" : name).replace(/^.*[\\\/]/, "").replace(/[^A-Za-z0-9._-]/g, "");
    if (s.charAt(0) === ".") s = "";
    if (!s) s = "garant-docs-" + todayYmd() + ".zip";
    if (!/\.zip$/i.test(s)) s += ".zip";
    return s;
  }

  function readBuildMeta(resp) {
    function gh(name) { try { return resp.headers.get(name) || ""; } catch (e) { return ""; } }
    function splitCsv(s) {
      return String(s || "").split(",").map(function (x) { return x.trim(); }).filter(function (x) { return x.length > 0; });
    }
    var cnt = parseInt(gh("X-Garant-Documents"), 10);
    return {
      count: (isFinite(cnt) && cnt > 0) ? cnt : 0,
      codes: splitCsv(gh("X-Garant-Codes")),
      warnings: splitCsv(gh("X-Garant-Warnings")),
      hasSchema: gh("X-Garant-Has-Schema") === "1"
    };
  }

  function arrayBufferToBase64(buf) {
    var bytes = new Uint8Array(buf);
    var chunk = 0x8000;
    var parts = [];
    for (var i = 0; i < bytes.length; i += chunk) {
      var sub = bytes.subarray(i, i + chunk);
      parts.push(String.fromCharCode.apply(null, sub));
    }
    return window.btoa(parts.join(""));
  }

  function base64ToBytes(b64) {
    var bin = window.atob(String(b64 || ""));
    var len = bin.length;
    var bytes = new Uint8Array(len);
    for (var i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
    return bytes;
  }

  function downloadInBrowser(name, b64) {
    try {
      var bytes = base64ToBytes(b64);
      var blob = new Blob([bytes], { type: "application/zip" });
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.href = url;
      a.download = name;
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      setTimeout(function () {
        try { if (a.parentNode) a.parentNode.removeChild(a); URL.revokeObjectURL(url); } catch (e) {}
      }, 1200);
      return true;
    } catch (e) {
      return false;
    }
  }

  function setBuildBusy(busy) {
    var btn = document.getElementById("btn-build");
    if (!btn) return;
    btn.disabled = busy;
    clear(btn);
    if (busy) {
      btn.appendChild(h("span", { class: "spinner" }));
      btn.appendChild(h("span", { text: "Собираем комплект…" }));
    } else {
      btn.appendChild(icon("download", 20));
      btn.appendChild(h("span", { text: "Сформировать комплект" }));
    }
  }

  function showBuildFailure(kind, info) {
    state.buildError = { kind: kind, info: info };
    if (state.route.name === "wizard") {
      render();
      var el = document.querySelector("[data-build-error]");
      if (el && el.scrollIntoView) { try { el.scrollIntoView({ block: "center" }); } catch (e) {} }
    }
  }

  function buildErrorCard(err) {
    var kind = err.kind;
    var info = err.info;
    var title = "Не удалось сформировать комплект";
    var text = "";
    var list = [];
    var canRetry = true;
    var primaryAction = null;

    if (kind === "missing") {
      title = "Сервер не смог собрать комплект";
      text = "Не хватает данных или шаблонов:";
      list = (Array.isArray(info) ? info : []).map(function (m) { return D.describeWarning ? D.describeWarning(m) : String(m); });
      if (!list.length) list = ["неизвестный обязательный шаблон"];
      canRetry = false;
    } else if (kind === "auth") {
      title = "Токен не принят сервером";
      text = "Сервер отклонил запрос авторизации. Соберите комплект через бота — он пришлёт архив в чат.";
      canRetry = false;
    } else if (kind === "network") {
      title = "Сервер недоступен";
      text = (info === "timeout" ? "Сервер не ответил за 25 секунд. " : "") + "Проверьте подключение к интернету или откройте бота — комплект придёт файлом в чат.";
    } else if (kind === "unavailable") {
      title = "Сборщик временно недоступен";
      text = "Сервер перегружен или сборка сейчас недоступна. Попробуйте ещё раз через минуту или воспользуйтесь ботом.";
    } else if (kind === "save") {
      title = "Не удалось сохранить файл";
      text = "Код ошибки: " + String(info || "Unknown") + ". Попробуйте ещё раз или откройте бота.";
    } else if (kind === "too_big") {
      title = "Слишком большой запрос";
      text = "Сократите текстовые поля анкеты и попробуйте снова.";
      canRetry = false;
    } else if (kind === "bad_request") {
      title = "Сервер не принял данные анкеты";
      text = "Проверьте заполнение полей и попробуйте снова.";
    } else if (kind === "no_base") {
      title = "Адрес сервера не настроен";
      text = "В сборке приложения не указан API_BASE. Соберите комплект через бота — он пришлёт архив в чат.";
      canRetry = false;
    } else if (kind === "no_name") {
      title = "Не заполнено наименование";
      text = "Укажите полное наименование организации на шаге «Реквизиты».";
      canRetry = false;
      primaryAction = h("button", { class: "btn btn-primary btn-sm", attrs: { type: "button" }, text: "К реквизитам", on: { click: function () { gotoWizardPhase("org", null); } } });
    } else {
      title = "Ошибка сервера";
      text = "Сервер вернул ошибку" + (info ? " (код " + String(info) + ")" : "") + ". Попробуйте ещё раз позже или воспользуйтесь ботом.";
    }

    var box = h("div", { class: "error-card", attrs: { "data-build-error": "1", role: "alert" } },
      h("div", { class: "error-title" }, icon("alert", 20), h("span", { text: title })),
      h("p", { class: "error-text", text: text })
    );
    if (list.length) {
      box.appendChild(h("ul", { class: "error-list" }, list.map(function (t) { return h("li", { text: t }); })));
    }
    var act = h("div", { class: "error-actions" });
    if (primaryAction) act.appendChild(primaryAction);
    var row = h("div", { class: "btn-row" });
    if (canRetry) {
      row.appendChild(h("button", { class: "btn btn-outline btn-sm", attrs: { type: "button", dataset: { action: "build-retry" } }, text: "Повторить", on: { click: function () { state.buildError = null; submitBuild(); } } }));
    }
    if (kind !== "no_name") {
      row.appendChild(h("button", { class: "btn " + (kind === "missing" ? "btn-primary" : "btn-soft") + " btn-sm", attrs: { type: "button", dataset: { action: "build-to-anketa" } }, text: "Вернуться к анкете", on: { click: gotoLastQuestion } }));
    }
    act.appendChild(row);
    act.appendChild(botButtons());
    box.appendChild(act);
    return box;
  }

  function finishBuild(name, pathLabel, meta, source) {
    var p = ensureProfile();
    var codes = (meta && meta.codes && meta.codes.length) ? meta.codes : D.computeDocset(p.answers || {});
    var lb = {
      filename: name,
      path: pathLabel,
      source: source,
      codes: codes,
      count: (meta && meta.count) ? meta.count : codes.length,
      warnings: (meta && meta.warnings) ? meta.warnings : [],
      hasSchema: !!(meta && meta.hasSchema),
      savedAt: nowIso(),
      orgName: String((p.org && p.org.name_full) || "").trim()
    };
    state.lastbuild = lb;
    writeStore(KEYS.lastbuild, lb);
    state.buildError = null;
    state.pendingSave = null;
    var wasResult = state.route.name === "result";
    navigate("#/result");
    if (wasResult) showToast(source === "browser" ? "Архив скачан ещё раз" : ("Сохранено: " + pathLabel));
  }

  /**
   * @contract Доставляет ZIP: AndroidApp.saveZip → Download/GARANT; при needPermission — тост и pendingSave;
   *           без моста (браузер) — скачивание через <a download>; при успехе сохраняет lastbuild и открывает #/result.
   * @param {string} name Безопасное имя файла .zip.
   * @param {string} b64 Содержимое ZIP в base64.
   * @param {Object} meta Мета из заголовков X-Garant-*.
   */
  function deliverZip(name, b64, meta) {
    var b = getBridge();
    if (b && typeof b.saveZip === "function") {
      var parsed = null;
      try {
        var raw = b.saveZip(String(name), String(b64));
        parsed = (typeof raw === "string") ? JSON.parse(raw) : raw;
      } catch (e) {
        parsed = { ok: false, error: "BridgeError" };
      }
      if (parsed && parsed.ok) {
        finishBuild(name, String(parsed.path || ("Download/GARANT/" + name)), meta, "apk");
        return;
      }
      if (parsed && parsed.needPermission) {
        state.pendingSave = { name: name, b64: b64, meta: meta };
        showToast("Разрешите доступ к файлам и нажмите ещё раз");
        if (state.route.name === "wizard") render();
        return;
      }
      var code = (parsed && parsed.error) ? String(parsed.error) : "Unknown";
      if (state.route.name === "result") showToast("Не удалось сохранить файл: " + code);
      else showBuildFailure("save", code);
      return;
    }
    var ok = downloadInBrowser(name, b64);
    if (!ok) {
      if (state.route.name === "result") showToast("Не удалось скачать файл в браузере");
      else showBuildFailure("save", "BrowserDownload");
      return;
    }
    finishBuild(name, "скачан в браузере", meta, "browser");
  }

  function retryPendingSave() {
    var pend = state.pendingSave;
    if (!pend) return;
    deliverZip(pend.name, pend.b64, pend.meta);
  }

  function handleZipResult(res) {
    var name = sanitizeZipName(parseFilename(res.cd));
    var meta = res.meta || { count: 0, codes: [], warnings: [], hasSchema: false };
    var b64;
    try {
      b64 = arrayBufferToBase64(res.buf);
    } catch (e) {
      showBuildFailure("save", "EncodeFailed");
      return;
    }
    state.lastZip = { name: name, b64: b64, meta: meta };
    deliverZip(name, b64, meta);
  }

  function handleHttpError(status, data) {
    if (status === 422) {
      var missing = (data && Array.isArray(data.missing)) ? data.missing : [];
      showBuildFailure("missing", missing);
      return;
    }
    if (status === 401 || status === 403) { showBuildFailure("auth"); return; }
    if (status === 503) { showBuildFailure("unavailable", status); return; }
    if (status === 413) { showBuildFailure("too_big", status); return; }
    if (status === 400) { showBuildFailure("bad_request", status); return; }
    showBuildFailure("server", status);
  }

  /**
   * @contract POST {API_BASE}/documents/build-direct с Bearer-токеном и таймаутом 25 с:
   *           200 → ZIP из arrayBuffer + мета из X-Garant-*; 422 → список missing; 401/403 → «Токен не принят сервером»;
   *           сеть/таймаут → «Сервер недоступен» + кнопки ботов. Кнопка блокируется на время запроса.
   * @belief [INVARIANT: no_body_logs] Реквизиты и ответы никуда не логируются и не пишутся в localStorage, кроме профиля.
   */
  function submitBuild() {
    if (state.building) return;
    if (state.pendingSave) { retryPendingSave(); return; }
    var p = ensureProfile();
    var base = apiBase();
    if (!base) { showBuildFailure("no_base"); return; }
    var payload = buildPayload(p);
    if (!payload.org.name_full) { showBuildFailure("no_name"); return; }
    state.building = true;
    state.buildError = null;
    setBuildBusy(true);

    var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
    var timedOut = false;
    var timer = setTimeout(function () {
      timedOut = true;
      if (ctrl) { try { ctrl.abort(); } catch (e) {} }
    }, BUILD_TIMEOUT_MS);

    var headers = { "Content-Type": "application/json" };
    var token = apiToken();
    if (token) headers["Authorization"] = "Bearer " + token;
    var opts = { method: "POST", headers: headers, body: JSON.stringify(payload), cache: "no-store" };
    if (ctrl) opts.signal = ctrl.signal;

    fetch(base + "/documents/build-direct", opts).then(function (resp) {
      if (resp.status === 200) {
        var meta = readBuildMeta(resp);
        var cd = "";
        try { cd = resp.headers.get("Content-Disposition") || ""; } catch (e) { cd = ""; }
        return resp.arrayBuffer().then(function (buf) {
          return { kind: "zip", buf: buf, meta: meta, cd: cd };
        });
      }
      return resp.text().then(function (txt) {
        var data = null;
        try { data = JSON.parse(txt); } catch (e) { data = null; }
        return { kind: "http", status: resp.status, data: data };
      }, function () {
        return { kind: "http", status: resp.status, data: null };
      });
    }).then(function (res) {
      clearTimeout(timer);
      state.building = false;
      setBuildBusy(false);
      try {
        if (res.kind === "zip") handleZipResult(res);
        else handleHttpError(res.status, res.data);
      } catch (e) {
        showBuildFailure("save", "ClientError");
      }
    }, function () {
      clearTimeout(timer);
      state.building = false;
      setBuildBusy(false);
      showBuildFailure("network", timedOut ? "timeout" : "network");
    });
  }

  /* ======================= ЭКРАН: РЕЗУЛЬТАТ ======================= */

  function lastQuestionId(p) {
    var path = D.visibleQuestions(p.answers);
    return path.length ? path[path.length - 1].id : null;
  }

  function viewResult(view) {
    var lb = state.lastbuild || readStore(KEYS.lastbuild, null);
    if (!lb || typeof lb !== "object" || !lb.filename) {
      view.appendChild(h("div", { class: "card empty-card" },
        h("div", { class: "empty-ic" }, icon("download", 28)),
        h("div", { class: "empty-title", text: "Комплект ещё не собран" }),
        h("p", { class: "empty-text", text: "Пройдите анкету и нажмите «Сформировать комплект» — архив сохранится в Download/GARANT." }),
        h("a", { class: "btn btn-primary btn-lg", href: "#/wizard", text: "Подобрать документы" })
      ));
      return;
    }
    var codes = Array.isArray(lb.codes) ? lb.codes : [];
    var warnings = Array.isArray(lb.warnings) ? lb.warnings : [];
    var count = lb.count || codes.length;

    /* Баннер */
    view.appendChild(h("div", { class: "done-banner", dataset: { doneBanner: "1" } },
      h("span", { class: "done-ic" }, icon("check", 28)),
      h("div", {},
        h("div", { class: "done-title", text: "Комплект готов" }),
        h("div", { class: "done-sub", text: docsetCountLabel(count) + " · " + fmtDateTime(lb.savedAt) })
      )
    ));

    /* Файл */
    var pathText = lb.source === "browser" ? "скачан в браузере" : ("Сохранён: " + String(lb.path || ("Download/GARANT/" + lb.filename)));
    view.appendChild(h("div", { class: "card mt-12", dataset: { resultFile: "1" } },
      h("div", { class: "file-row" },
        h("span", { class: "file-ic" }, icon("docs", 22)),
        h("div", { class: "file-body" },
          h("div", { class: "file-name", text: lb.filename }),
          h("div", { class: "file-path", text: pathText })
        )
      ),
      h("div", { class: "article-meta" },
        h("span", { class: "chip chip-ok" }, icon("check", 14), h("span", { text: "ZIP-архив" })),
        lb.hasSchema ? h("span", { class: "chip chip-blue", text: "schema.svg" }) : null,
        h("span", { class: "chip chip-muted", text: "README.txt" })
      )
    ));

    /* Документы комплекта */
    var docsSec = h("section", { class: "section" },
      h("div", { class: "section-head" },
        h("h2", { class: "section-title", text: "Документы комплекта" }),
        h("span", { class: "eyebrow", text: docsetCountLabel(codes.length) })
      )
    );
    var docsCard = h("div", { class: "card" });
    codes.forEach(function (code) {
      var doc = D.findDoc ? D.findDoc(code) : null;
      docsCard.appendChild(h("div", { class: "doc-row" },
        h("span", { class: "code-chip", text: code }),
        h("div", { class: "doc-row-body" },
          h("div", { class: "doc-row-title", text: doc ? doc.title : code }),
          h("div", { class: "doc-row-sub", text: doc ? doc.short : "" })
        )
      ));
    });
    docsCard.appendChild(h("div", { class: "doc-row" },
      h("span", { class: "code-chip is-service", text: "TXT" }),
      h("div", { class: "doc-row-body" },
        h("div", { class: "doc-row-title", text: "README.txt" }),
        h("div", { class: "doc-row-sub", text: "Состав комплекта, инструкция и список полей, заменённых прочерком «—»" })
      )
    ));
    if (lb.hasSchema) {
      docsCard.appendChild(h("div", { class: "doc-row" },
        h("span", { class: "code-chip is-service", text: "SVG" }),
        h("div", { class: "doc-row-body" },
          h("div", { class: "doc-row-title", text: "schema.svg" }),
          h("div", { class: "doc-row-sub", text: "Схема инфраструктуры организации" })
        )
      ));
    }
    docsSec.appendChild(docsCard);
    view.appendChild(docsSec);

    /* Предупреждения */
    if (warnings.length) {
      var wlist = warnings.map(function (w) { return D.describeWarning ? D.describeWarning(w) : String(w); }).filter(function (s) { return !!s; });
      if (wlist.length) {
        view.appendChild(h("div", { class: "warn-box", attrs: { "data-result-warnings": "1" } },
          h("div", { class: "warn-box-title" }, icon("alert", 17), h("span", { text: "Предупреждения сборки" })),
          h("ul", {}, wlist.map(function (w) { return h("li", { text: w }); }))
        ));
      }
    }

    /* Действия */
    var actions = h("div", { class: "btn-row-stack build-wrap" });
    if (state.lastZip) {
      actions.appendChild(h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "button", dataset: { action: "resave" } }, on: { click: function () {
        if (!state.lastZip) { showToast("Архив больше не в памяти — соберите комплект заново"); return; }
        deliverZip(state.lastZip.name, state.lastZip.b64, state.lastZip.meta);
      } } }, icon("download", 20), "Скачать ещё раз"));
    }
    actions.appendChild(h("button", { class: "btn btn-outline btn-lg btn-block", attrs: { type: "button", dataset: { action: "new-build" } }, on: { click: newBuild } },
      icon("refresh", 20), "Новый комплект"
    ));
    actions.appendChild(h("div", { class: "card card-tight" },
      h("div", { class: "card-title", text: "Открыть бота" }),
      h("p", { class: "card-sub", text: "Если сервер недоступен или удобнее получить комплект в чате." }),
      h("div", { class: "bot-actions" }, botButtons())
    ));
    view.appendChild(actions);
    var botsActionCard = actions.querySelector(".card");
    if (botsActionCard) botsActionCard.style.marginTop = "4px";
    var botAct = actions.querySelector(".bot-actions");
    if (botAct) botAct.style.marginTop = "12px";

    view.appendChild(h("div", { class: "disclaimer", text: (D.APP_INFO || APP).disclaimer }));
  }

  function newBuild() {
    var p = ensureProfile();
    p.org = emptyOrg();
    p.answers = {};
    p.wizard = { phase: p.consent.accepted ? "org" : "consent", qid: null };
    state.lastZip = null;
    persistProfile();
    navigate("#/wizard");
    showToast("Заполните реквизиты для нового комплекта");
  }

  /* ======================= СТАРТ ======================= */

  function init() {
    state.onboarding = readStore(KEYS.onboarding, null);
    var settings = readStore(KEYS.settings, null);
    state.settings = (settings && typeof settings === "object") ? settings : {};
    var lb = readStore(KEYS.lastbuild, null);
    state.lastbuild = (lb && typeof lb === "object") ? lb : null;
    window.addEventListener("hashchange", onRoute);
    onRoute();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
