/*
 * MODULE: GarantApp
 * PURPOSE: Клиентское приложение «ГАРАНТ»: hash-роутер, интерактивная карта требований (SVG-граф с узлами,
 *          pan/zoom, шторка узла, статусы), документы (визард, каталог, АРМ), отчётность (календарь 2027,
 *          чек-листы), методист (уроки, квиз, реестр НПА, гайды), «Ещё» (менеджер, боты, АРМ, модули сервера,
 *          о программе), онбординг, сборка комплекта и сохранение ZIP через AndroidApp.
 * CONTRACT: Без внешних CDN и сборщиков; весь пользовательский ввод выводится через textContent;
 *           localStorage — только через try/catch-обёртки; AndroidApp вызывается только через bridge-обёртку;
 *           ES2019 без optional chaining/nullish coalescing; модули сервера (GET /modules) только скрывают
 *           разделы, офлайн — все включены; менеджер (POST /leads) ничего не сохраняет на устройстве.
 * DEPENDENCIES: window.GARANT_CONFIG (js/config.js), window.GARANT_DATA (js/data.js),
 *               window.GARANT_MAP (js/map-data.js), DOM index.html.
 * GRACE-MARKUP: v21.0
 */
(function () {
  "use strict";

  var D = window.GARANT_DATA || {};
  var MAP = window.GARANT_MAP || {};
  var CONFIG = window.GARANT_CONFIG || {};
  var APP = D.APP_INFO || {
    name: "ГАРАНТ", version: "1.1", tagline: "Карта требований и конструктор документов",
    repo: "https://github.com/maerolove/garant-mvp",
    disclaimer: "Шаблоны и проекты документов подлежат адаптации; это не юридическая консультация, не аттестация и не аудит."
  };

  var KEYS = {
    onboarding: "garant.onboarding.v1",
    learn: "garant.learn.v1",
    profile: "garant.profile.v1",
    lastbuild: "garant.lastbuild.v1",
    settings: "garant.settings.v1",
    map: "garant.map.v1",
    calendar: "garant.calendar.v1",
    checklists: "garant.checklists.v1",
    arm: "garant.arm.v1"
  };
  var BUILD_TIMEOUT_MS = 25000;
  var HEALTH_TIMEOUT_MS = 5000;
  var MODULES_TIMEOUT_MS = 4000;
  var LEAD_TIMEOUT_MS = 20000;
  var MAX_QUESTIONS = 11;

  /* Реестр включаемых модулей сервера (GET /modules; офлайн — все включены). */
  var MODULES_META = [
    { id: "map", title: "Карта требований", description: "Интерактивная карта 152-ФЗ, КИИ-2027, гос отчётности, консалтинга и аудита: 30 узлов, статусы, прогресс." },
    { id: "laws", title: "Реестр НПА", description: "20 законов и подзаконных актов с датами, статусами и ссылками на первоисточник." },
    { id: "docs", title: "Документы", description: "Конструктор комплекта, каталог D01–D11, сборка ZIP-архива на сервере." },
    { id: "reporting", title: "Отчётность и бухгалтерия", description: "Календарь гос отчётности 2027 года и чек-листы по доменам." },
    { id: "kii", title: "Домен «КИИ»", description: "Новые требования с 1 января 2027 года: ПП 1522, приказы ФСТЭК № 235 и № 239." },
    { id: "audit", title: "Домен «Консалтинг и аудит»", description: "Обязательный аудит за 2026 год, стандарты, что можно и нельзя обещать клиенту." },
    { id: "methodist", title: "Методист", description: "Уроки, мини-квиз, законы и гайды." },
    { id: "manager", title: "Менеджер", description: "Заявка менеджеру из приложения: ответ приходит в MAX или Telegram." },
    { id: "bots", title: "Чат-боты MAX и Telegram", description: "Сборка комплекта и ИИ-помощник в мессенджерах." },
    { id: "ai", title: "ИИ-помощник", description: "Ответы на вопросы о документах в ботах." },
    { id: "arm", title: "Документы на АРМ", description: "Чек-лист «что должно быть на каждом АРМ» и локальный список рабочих мест." },
    { id: "profile", title: "Профиль", description: "Сохранение, экспорт и перенос анкеты между устройствами." }
  ];
  /* Домен карты → модуль сервера, который его включает. */
  var DOMAIN_MODULE = { "152fz": "map", kii: "kii", reporting: "reporting", audit: "audit" };
  var DOMAIN_LABEL = { "152fz": "152-ФЗ", kii: "КИИ", reporting: "Отчётность", audit: "Аудит" };
  var BOT_DEFAULT_LINKS = {
    max: "https://max.ru/se15235291_bot?start=apk",
    tg: "https://t.me/Frdogarantbot?start=apk"
  };
  var LEAD_TOPICS = ["152-ФЗ", "КИИ", "Отчётность", "Аудит и консалтинг", "Документы", "Другое"];

  /* Памятка «что должно быть на каждом АРМ» (локальный чек-лист, garant.arm.v1). */
  var ARM_CHECKLIST = [
    { id: "d01", text: "Приказ о проведении ЕТК и обеспечении безопасности ПДн", docs: ["D01"] },
    { id: "d02", text: "Приказ о ежегодном техническом контроле (ФИС ФРДО)", docs: ["D02"] },
    { id: "d03", text: "Протокол ЕТК по АРМ: для Windows — D03, для Linux / Astra Linux / РЕД ОС — D11", docs: ["D03", "D11"] },
    { id: "d04", text: "Перечень разрешённого ПО и комплект ОРД (приказы, положения, журналы)", docs: ["D04"] },
    { id: "d07", text: "Памятка: перечень НПА и организационно-технических мероприятий", docs: ["D04", "D07"] },
    { id: "policy", text: "Политика обработки ПДн и согласия на обработку ПДн", docs: [] },
    { id: "journals", text: "Журналы учёта: носителей, доступа, инцидентов и ознакомления с документами", docs: [] },
    { id: "szi", text: "Наклейки и маркировка СЗИ (Secret Net, ViPNet, КриптоПро) на корпусе и носителях", docs: [] },
    { id: "categorize", text: "Акт категорирования / перечень ИСПДн и модель угроз", docs: [] },
    { id: "memo", text: "Инструкции пользователю и памятка при инциденте (кому сообщить в первые 24 часа)", docs: [] }
  ];
  var ARM_OS = { win: "Windows", linux: "Linux", astra: "Astra Linux", other: "Другое" };
  var ARM_SZI = { secretnet: "Secret Net", vipnet: "ViPNet", cryptopro: "КриптоПро", none: "Нет СЗИ" };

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
    building: '<path d="M4 21V5a1 1 0 0 1 1-1h9a1 1 0 0 1 1 1v16"/><path d="M15 9h4a1 1 0 0 1 1 1v11"/><path d="M3 21h18"/><path d="M8 8h3M8 12h3M8 16h3"/>',
    nodes: '<circle cx="12" cy="5" r="2.2"/><circle cx="5" cy="19" r="2.2"/><circle cx="19" cy="19" r="2.2"/><path d="M12 7.2 5.8 16.9M12 7.2l6.2 9.7M7.2 19h9.6"/>',
    cpu: '<rect x="7" y="7" width="10" height="10" rx="2"/><rect x="10.2" y="10.2" width="3.6" height="3.6"/><path d="M9 3v4M15 3v4M9 17v4M15 17v4M3 9h4M3 15h4M17 9h4M17 15h4"/>',
    scale: '<path d="M12 3v18"/><path d="M5 7h14"/><path d="m7 7-3 6a3 3 0 0 0 6 0z"/><path d="m17 7-3 6a3 3 0 0 0 6 0z"/><path d="M8 21h8"/>',
    calculator: '<rect x="5" y="3" width="14" height="18" rx="2.6"/><path d="M8.5 7.5h7"/><path d="M8.6 11.5h.01M12 11.5h.01M15.4 11.5h.01M8.6 15h.01M12 15h.01M15.4 15h.01M8.6 18.2h6.8"/>',
    users: '<circle cx="9" cy="8" r="3.2"/><path d="M3 20c0-3.2 2.7-5.5 6-5.5s6 2.3 6 5.5"/><path d="M16 4.9a3.2 3.2 0 0 1 0 6.2"/><path d="M17.5 14.9c2 .7 3.5 2.6 3.5 5.1"/>',
    desktop: '<rect x="3" y="4" width="18" height="12" rx="2.2"/><path d="M8 20h8M12 16v4"/>',
    calendar: '<rect x="3.5" y="5" width="17" height="15.5" rx="2.6"/><path d="M3.5 9.5h17M8 3v4M16 3v4"/>',
    map: '<path d="M9 4 3 6.5v13L9 17l6 3 6-2.5v-13L15 7z"/><path d="M9 4v13M15 7v13"/>',
    flag: '<path d="M5 21V4"/><path d="M5 4.5h12l-2.5 4 2.5 4H5"/>'
  };

  /* ======================= ОНБОРДИНГ ======================= */

  var ONBOARD_SLIDES = [
    {
      title: "Хочешь сделать хорошо — сделай сам!",
      text: "Интерактивная карта требований: 152-ФЗ, КИИ с 1 января 2027 года, гос отчётность и бухгалтерия, консалтинг и аудит. 30 узлов, 20 НПА, календарь 2027 года и 7 чек-листов — всё работает без интернета.",
      pills: [{ ic: "map", text: "Карта · 30 узлов" }, { ic: "scale", text: "20 НПА" }, { ic: "calendar", text: "Календарь 2027" }],
      illo: "ob1"
    },
    {
      title: "Четыре домена — одна картина",
      text: "152-ФЗ, КИИ-2027, гос отчётность, консалтинг и аудит. Нажмите на узел — откроются «Что это», «Кого касается», «Когда», «Что сделать», «Риски», документы D01–D11 и источники НПА. Статусы «В работу» и «Сделано» показывают прогресс.",
      pills: [{ ic: "shield", text: "152-ФЗ" }, { ic: "cpu", text: "КИИ · 2027" }, { ic: "calculator", text: "Отчётность" }, { ic: "flag", text: "Аудит" }],
      illo: "ob4"
    },
    {
      title: "Комплект документов под вашу инфраструктуру",
      text: "Ответьте на 9–11 вопросов — получите ZIP: DOCX-документы для ЕТК, ОРД и ФРДО, схему инфраструктуры schema.svg и README. В разделе «Документы» — каталог D01–D11 и памятка для каждого АРМ.",
      pills: [{ ic: "docs", text: "DOCX-документы" }, { ic: "grid", text: "schema.svg" }, { ic: "desktop", text: "Документы на АРМ" }],
      illo: "ob2"
    },
    {
      title: "Приватность по умолчанию",
      text: "Сервис не просит паспорт, СНИЛС и сканы документов. Обрабатываются только публичные реквизиты организации и ответы анкеты. Прогресс карты, чек-листы и список АРМ остаются на этом устройстве; в списке АРМ — только технические данные.",
      pills: [{ ic: "lock", text: "ПДн не нужны" }, { ic: "shield", text: "Данные — локально" }, { ic: "trash", text: "Удаление в один тап" }],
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
      '</g></svg>',
    ob4: '<svg viewBox="0 0 320 180" class="ob-svg" aria-hidden="true" preserveAspectRatio="xMidYMid slice">' +
      '<defs><linearGradient id="ob4bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#0B1B33"/><stop offset=".55" stop-color="#17357A"/><stop offset="1" stop-color="#1D4ED8"/></linearGradient></defs>' +
      '<rect width="320" height="180" fill="url(#ob4bg)"/><circle cx="292" cy="26" r="50" fill="#ffffff" opacity=".07"/><circle cx="24" cy="160" r="58" fill="#ffffff" opacity=".06"/>' +
      '<g font-family="Arial, sans-serif" font-size="11" font-weight="700">' +
      '<g><rect x="26" y="24" width="128" height="38" rx="11" fill="#2f6fed"/><circle cx="44" cy="43" r="9" fill="#ffffff" opacity=".22"/><path d="M44 37.5l5 3v4c0 2.6-2 4.7-5 5.7-3-1-5-3.1-5-5.7v-4z" fill="none" stroke="#fff" stroke-width="1.5"/><text x="60" y="47" fill="#fff" font-size="12">152-ФЗ</text></g>' +
      '<g><rect x="166" y="24" width="128" height="38" rx="11" fill="#d9480f"/><circle cx="184" cy="43" r="9" fill="#ffffff" opacity=".22"/><rect x="179" y="38" width="10" height="10" rx="2" fill="none" stroke="#fff" stroke-width="1.5"/><text x="200" y="47" fill="#fff" font-size="12">КИИ · 2027</text></g>' +
      '<g><rect x="26" y="70" width="128" height="38" rx="11" fill="#2b8a3e"/><circle cx="44" cy="89" r="9" fill="#ffffff" opacity=".22"/><rect x="39" y="84" width="10" height="11" rx="2" fill="none" stroke="#fff" stroke-width="1.5"/><text x="60" y="93" fill="#fff" font-size="12">Отчётность</text></g>' +
      '<g><rect x="166" y="70" width="128" height="38" rx="11" fill="#7048e8"/><circle cx="184" cy="89" r="9" fill="#ffffff" opacity=".22"/><path d="M184 83v12M179 86h10" stroke="#fff" stroke-width="1.5" stroke-linecap="round"/><text x="200" y="93" fill="#fff" font-size="12">Аудит</text></g>' +
      '<path d="M90 62v8M92 70h78M230 62v8M154 70v10M230 78v10" stroke="#93C5FD" stroke-width="1.6" fill="none" opacity=".7" stroke-linecap="round"/>' +
      '<g transform="translate(26 130)"><rect width="268" height="30" rx="15" fill="#ffffff" opacity=".14"/><text x="134" y="19" text-anchor="middle" fill="#DBEAFE" font-size="11.5">30 узлов · статусы · документы D01–D11 · НПА</text></g>' +
      '</g></svg>'
  };

  /* ======================= СОСТОЯНИЕ ======================= */

  var state = {
    route: { name: "map", param: null },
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
    faqOpen: [],
    /* Модули сервера: modulesMap = {id: enabled} | null (офлайн = все включены). */
    modulesMap: null,
    modulesList: null,
    modulesMeta: null,
    modulesOffline: false,
    modulesLoading: false,
    modulesLoaded: false,
    modulesPromise: null,
    modulesDisabledSig: "",
    /* Карта требований. */
    mapDomain: "all",
    mapQuery: "",
    mapImportant: false,
    mapStore: null,
    mapSuppressClick: 0,
    sheetKeyHandler: null,
    /* Отчётность, чек-листы, АРМ, законы, менеджер. */
    calFilter: "all",
    calStore: null,
    clStore: null,
    armStore: null,
    lawsQuery: "",
    managerSending: false,
    managerDirty: false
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

  /**
   * @contract Форматирует ISO-дату (YYYY-MM-DD) в русский вид ДД.ММ.ГГГГ для карты, календаря и НПА.
   * @param {string} iso Строка вида "2027-02-01" (допускается пустая).
   * @return {string} "01.02.2027" или пустая строка, если формат не распознан.
   */
  function fmtRuDate(iso) {
    var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ""));
    if (!m) return "";
    return m[3] + "." + m[2] + "." + m[1];
  }

  /** Короткая стабильная подпись строки (djb2 → base36) для ключей localStorage. */
  function hashStr(s) {
    var str = String(s == null ? "" : s);
    var h = 5381;
    for (var i = 0; i < str.length; i++) h = ((h << 5) + h + str.charCodeAt(i)) | 0;
    return (h >>> 0).toString(36);
  }

  /** Нормализация текста для поиска: нижний регистр, ё → е. */
  function normText(s) {
    return String(s == null ? "" : s).toLowerCase().replace(/ё/g, "е");
  }

  /** #rrggbb → {r,g,b}; при ошибке возвращает синий акцент. */
  function hexToRgb(hex) {
    var m = /^#?([0-9a-f]{6})$/i.exec(String(hex || ""));
    if (!m) return { r: 37, g: 99, b: 235 };
    var n = parseInt(m[1], 16);
    return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255 };
  }

  /** Полупрозрачный цвет из #rrggbb для мягких подложек доменов. */
  function rgbaOf(hex, alpha) {
    var c = hexToRgb(hex);
    return "rgba(" + c.r + "," + c.g + "," + c.b + "," + (alpha == null ? 1 : alpha) + ")";
  }

  /** Затемняет (factor < 0) или осветляет (factor > 0) hex-цвет. */
  function shadeHex(hex, factor) {
    var c = hexToRgb(hex);
    var f = function (v) {
      var x = factor < 0 ? v * (1 + factor) : v + (255 - v) * factor;
      var n = Math.round(x);
      return Math.max(0, Math.min(255, n));
    };
    var to2 = function (v) { var s = v.toString(16); return s.length < 2 ? "0" + s : s; };
    return "#" + to2(f(c.r)) + to2(f(c.g)) + to2(f(c.b));
  }

  function clampNum(v, lo, hi) {
    if (!isFinite(v)) return lo;
    if (v < lo) return lo;
    if (v > hi) return hi;
    return v;
  }

  /* ======================= API / HEALTH / BRIDGE ======================= */

  function apiBase() { return String(CONFIG.API_BASE || "").replace(/\/+$/, ""); }
  function apiToken() { return String(CONFIG.API_TOKEN || ""); }

  /* ======================= МОДУЛИ СЕРВЕРА ======================= */

  function moduleMetaFor(id) {
    for (var i = 0; i < MODULES_META.length; i++) {
      if (MODULES_META[i].id === id) return MODULES_META[i];
    }
    return null;
  }

  /**
   * @contract Применяет ответ GET /modules: строит карту {id: enabled} и список для экрана «Модули сервера».
   *           Пустой/битый ответ означает «сервер недоступен» → все модули включены (modulesMap = null).
   *           При появлении выключенных модулей перерисовывает текущий экран (кроме формы менеджера и квиза).
   * @param {Object|null} data JSON ответа {modules:[{id,title,description,enabled}], slogan, as_of} или null.
   */
  function applyModulesData(data) {
    var map = null;
    var list = null;
    var meta = null;
    if (data && data.modules && data.modules.length) {
      map = {};
      list = [];
      for (var i = 0; i < data.modules.length; i++) {
        var m = data.modules[i];
        if (!m || typeof m !== "object" || typeof m.id !== "string" || !m.id) continue;
        if (Object.prototype.hasOwnProperty.call(map, m.id)) continue;
        var local = moduleMetaFor(m.id);
        var enabled = m.enabled !== false;
        map[m.id] = enabled;
        list.push({
          id: m.id,
          title: (typeof m.title === "string" && m.title) ? m.title : (local ? local.title : m.id),
          description: (typeof m.description === "string" && m.description) ? m.description : (local ? local.description : ""),
          enabled: enabled
        });
      }
      if (!list.length) { map = null; list = null; }
      else {
        meta = {
          slogan: (typeof data.slogan === "string" && data.slogan) ? data.slogan : String(MAP.slogan || ""),
          as_of: (typeof data.as_of === "string" && data.as_of) ? data.as_of : String((MAP.meta && MAP.meta.as_of) || "")
        };
      }
    }
    state.modulesLoading = false;
    state.modulesLoaded = true;
    if (list) {
      state.modulesMap = map;
      state.modulesList = list;
      state.modulesMeta = meta;
      state.modulesOffline = false;
    } else {
      state.modulesMap = null;
      state.modulesList = null;
      state.modulesMeta = null;
      state.modulesOffline = true;
    }
    var disabled = [];
    if (map) {
      Object.keys(map).forEach(function (id) { if (map[id] === false) disabled.push(id); });
    }
    disabled.sort();
    var sig = disabled.join(",");
    var changed = sig !== state.modulesDisabledSig;
    state.modulesDisabledSig = sig;
    if (state.route.name === "modules") { render(); return; }
    if (changed && !state.managerDirty && state.route.name !== "quiz") render();
  }

  /**
   * @contract Запрашивает GET {API_BASE}/modules с таймаутом 4 с (без Bearer). Офлайн/ошибка/404 → все модули включены.
   * @param {boolean} force true — принудительно обновить (экран «Модули сервера» и кнопка «Обновить»).
   * @return {Promise<boolean>} true, если сервер вернул список модулей.
   */
  function refreshModules(force) {
    if (!force && (state.modulesLoaded || state.modulesLoading)) return state.modulesPromise || Promise.resolve(false);
    var base = apiBase();
    if (!base) {
      state.modulesOffline = true;
      applyModulesData(null);
      return Promise.resolve(false);
    }
    state.modulesLoading = true;
    var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
    var timer = setTimeout(function () {
      if (ctrl) { try { ctrl.abort(); } catch (e) {} }
    }, MODULES_TIMEOUT_MS);
    var opts = { method: "GET", cache: "no-store" };
    if (ctrl) opts.signal = ctrl.signal;
    state.modulesPromise = fetch(base + "/modules", opts).then(function (resp) {
      clearTimeout(timer);
      if (!resp || !resp.ok) return null;
      return resp.json().then(function (d) { return d; }, function () { return null; });
    }, function () {
      clearTimeout(timer);
      return null;
    }).then(function (data) {
      state.modulesPromise = null;
      applyModulesData(data);
      return !!(data && data.modules && data.modules.length);
    });
    return state.modulesPromise;
  }

  /** true, если модуль включён (офлайн/неизвестный id → включён). */
  function moduleEnabled(id) {
    if (!state.modulesMap) return true;
    if (!Object.prototype.hasOwnProperty.call(state.modulesMap, id)) return true;
    return state.modulesMap[id] !== false;
  }

  /** Домен карты доступен, если включён его модуль (152fz → map, kii → kii, reporting → reporting, audit → audit). */
  function domainEnabled(domainId) {
    var mod = DOMAIN_MODULE[domainId];
    return moduleEnabled(mod || domainId);
  }

  function domainLabel(id, fallback) {
    return DOMAIN_LABEL[id] || fallback || id;
  }

  function enabledDomains() {
    var out = [];
    var domains = MAP.domains || [];
    for (var i = 0; i < domains.length; i++) {
      if (domainEnabled(domains[i].id)) out.push(domains[i]);
    }
    return out;
  }

  function findDomain(id) {
    var domains = MAP.domains || [];
    for (var i = 0; i < domains.length; i++) {
      if (domains[i].id === id) return domains[i];
    }
    return null;
  }

  /**
   * @contract Находит узел карты по id в любом домене.
   * @param {string} id Идентификатор узла (например, "kii-plan").
   * @return {Object|null} {node, domain} или null.
   */
  function findNode(id) {
    var domains = MAP.domains || [];
    for (var i = 0; i < domains.length; i++) {
      var nodes = domains[i].nodes || [];
      for (var j = 0; j < nodes.length; j++) {
        if (nodes[j].id === id) return { node: nodes[j], domain: domains[i] };
      }
    }
    return null;
  }

  function findLaw(id) {
    var laws = MAP.laws || [];
    for (var i = 0; i < laws.length; i++) {
      if (laws[i].id === id) return laws[i];
    }
    return null;
  }

  function findChecklist(id) {
    var cls = MAP.checklists || [];
    for (var i = 0; i < cls.length; i++) {
      if (cls[i].id === id) return cls[i];
    }
    return null;
  }

  function allMapNodes() {
    var out = [];
    var domains = MAP.domains || [];
    for (var i = 0; i < domains.length; i++) {
      var nodes = domains[i].nodes || [];
      for (var j = 0; j < nodes.length; j++) out.push({ node: nodes[j], domain: domains[i] });
    }
    return out;
  }

  /* ======================= ХРАНИЛИЩЕ КАРТЫ / КАЛЕНДАРЯ / ЧЕК-ЛИСТОВ / АРМ ======================= */

  /**
   * @contract Читает и нормализует гарант-хранилище карты (garant.map.v1): только валидные id узлов и статусы work|done.
   * @return {Object} {statuses:{nodeId:"work"|"done"}, updatedAt:string|null}
   */
  function getMapStore() {
    if (!state.mapStore) {
      var out = { statuses: {}, updatedAt: null };
      var raw = readStore(KEYS.map, null);
      if (raw && typeof raw === "object" && raw.statuses && typeof raw.statuses === "object") {
        Object.keys(raw.statuses).forEach(function (id) {
          var s = raw.statuses[id];
          if ((s === "work" || s === "done") && findNode(id)) out.statuses[id] = s;
        });
        if (typeof raw.updatedAt === "string") out.updatedAt = raw.updatedAt;
      }
      state.mapStore = out;
    }
    return state.mapStore;
  }

  /** Статус узла: "" | "work" | "done". */
  function statusOf(nodeId) {
    var s = getMapStore().statuses[nodeId];
    return (s === "work" || s === "done") ? s : "";
  }

  /**
   * @contract Меняет статус узла карты и сохраняет garant.map.v1 = {statuses, updatedAt}.
   * @param {string} nodeId id узла; @param {string|null} status "work" | "done" | null (сброс).
   */
  function setNodeStatus(nodeId, status) {
    var st = getMapStore();
    if (status === "work" || status === "done") st.statuses[nodeId] = status;
    else delete st.statuses[nodeId];
    st.updatedAt = nowIso();
    writeStore(KEYS.map, st);
  }

  /** Прогресс по узлам доступных (включённых модулями) доменов. */
  function mapProgress() {
    var store = getMapStore();
    var done = 0;
    var work = 0;
    var total = 0;
    enabledDomains().forEach(function (d) {
      (d.nodes || []).forEach(function (n) {
        total += 1;
        var s = store.statuses[n.id];
        if (s === "done") done += 1;
        else if (s === "work") work += 1;
      });
    });
    return { done: done, work: work, total: total };
  }

  /** Обновляет классы узла(ов) карты в DOM по статусу из хранилища. */
  function refreshMapNodeUI(nodeId) {
    var st = statusOf(nodeId) || "new";
    var els = document.querySelectorAll("[data-node-id]");
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (el.getAttribute("data-node-id") !== nodeId) continue;
      el.classList.remove("st-new", "st-work", "st-done");
      el.classList.add("st-" + st);
      el.setAttribute("data-status", st);
    }
  }

  /** Обновляет прогресс на герое и карточках доменов (после смены статуса узла). */
  function refreshMapProgressUI() {
    var prog = mapProgress();
    var pct = prog.total ? Math.round(prog.done / prog.total * 100) : 0;
    var labels = document.querySelectorAll("[data-map-progress-label]");
    for (var i = 0; i < labels.length; i++) labels[i].textContent = "Пройдено " + prog.done + " из " + prog.total + " узлов";
    var pcts = document.querySelectorAll("[data-map-progress-pct]");
    for (var j = 0; j < pcts.length; j++) pcts[j].textContent = pct + "%";
    var bars = document.querySelectorAll("[data-map-bar]");
    for (var k = 0; k < bars.length; k++) bars[k].style.width = pct + "%";
    var cards = document.querySelectorAll("[data-domain-card]");
    for (var c = 0; c < cards.length; c++) {
      var card = cards[c];
      var dom = findDomain(card.getAttribute("data-domain"));
      if (!dom) continue;
      var nodes = dom.nodes || [];
      var done = 0;
      for (var n = 0; n < nodes.length; n++) {
        if (statusOf(nodes[n].id) === "done") done += 1;
      }
      var dpct = nodes.length ? Math.round(done / nodes.length * 100) : 0;
      var dl = card.querySelector("[data-dp-label]");
      if (dl) dl.textContent = "Сделано " + done + " из " + nodes.length;
      var dp = card.querySelector("[data-dp-pct]");
      if (dp) dp.textContent = dpct + "%";
      var db = card.querySelector("[data-dp-bar]");
      if (db) db.style.width = dpct + "%";
    }
  }

  /** Ключ даты календаря: "YYYY-MM-DD|hash(title)" — стабилен при обновлении данных. */
  function calKey(item) {
    return String(item.date || "") + "|" + hashStr(item.title || "");
  }

  function getCalStore() {
    if (!state.calStore) {
      var out = { done: {}, updatedAt: null };
      var raw = readStore(KEYS.calendar, null);
      if (raw && typeof raw === "object" && raw.done && typeof raw.done === "object") {
        Object.keys(raw.done).forEach(function (k) {
          if (raw.done[k] === true) out.done[k] = true;
        });
        if (typeof raw.updatedAt === "string") out.updatedAt = raw.updatedAt;
      }
      state.calStore = out;
    }
    return state.calStore;
  }

  function setCalDone(key, on) {
    var st = getCalStore();
    if (on) st.done[key] = true;
    else delete st.done[key];
    st.updatedAt = nowIso();
    writeStore(KEYS.calendar, st);
  }

  /** Чек-листы: garant.checklists.v1 = {<id>: {checked: [индексы]}}. */
  function getClStore() {
    if (!state.clStore) {
      var out = {};
      var raw = readStore(KEYS.checklists, null);
      if (raw && typeof raw === "object") {
        var cls = MAP.checklists || [];
        for (var i = 0; i < cls.length; i++) {
          var cl = cls[i];
          var rec = raw[cl.id];
          var arr = [];
          if (rec && Array.isArray(rec.checked)) {
            for (var j = 0; j < rec.checked.length; j++) {
              var idx = parseInt(rec.checked[j], 10);
              if (isFinite(idx) && idx >= 0 && idx < (cl.items || []).length && arr.indexOf(idx) < 0) arr.push(idx);
            }
          }
          arr.sort(function (a, b) { return a - b; });
          out[cl.id] = { checked: arr };
        }
      }
      state.clStore = out;
    }
    return state.clStore;
  }

  function clChecked(clId) {
    var st = getClStore();
    return (st[clId] && Array.isArray(st[clId].checked)) ? st[clId].checked : [];
  }

  function setClChecked(clId, idx, on) {
    var st = getClStore();
    var arr = clChecked(clId).slice();
    var pos = arr.indexOf(idx);
    if (on && pos < 0) arr.push(idx);
    if (!on && pos >= 0) arr.splice(pos, 1);
    arr.sort(function (a, b) { return a - b; });
    st[clId] = { checked: arr };
    writeStore(KEYS.checklists, st);
  }

  function resetCl(clId) {
    var st = getClStore();
    delete st[clId];
    writeStore(KEYS.checklists, st);
  }

  /** АРМ: garant.arm.v1 = {checklist:{itemId:true}, workstations:[{id,name,os,szi,inv,note,addedAt}]}. */
  function getArmStore() {
    if (!state.armStore) {
      var out = { checklist: {}, workstations: [] };
      var raw = readStore(KEYS.arm, null);
      if (raw && typeof raw === "object") {
        if (raw.checklist && typeof raw.checklist === "object") {
          for (var i = 0; i < ARM_CHECKLIST.length; i++) {
            if (raw.checklist[ARM_CHECKLIST[i].id] === true) out.checklist[ARM_CHECKLIST[i].id] = true;
          }
        }
        if (Array.isArray(raw.workstations)) {
          for (var j = 0; j < raw.workstations.length && out.workstations.length < 50; j++) {
            var w = raw.workstations[j];
            if (!w || typeof w !== "object") continue;
            var name = String(w.name == null ? "" : w.name).trim().slice(0, 100);
            if (!name) continue;
            var szi = [];
            if (Array.isArray(w.szi)) {
              for (var k = 0; k < w.szi.length; k++) {
                if (ARM_SZI[w.szi[k]] && szi.indexOf(w.szi[k]) < 0) szi.push(w.szi[k]);
              }
            }
            if (szi.indexOf("none") >= 0) szi = ["none"];
            out.workstations.push({
              id: (typeof w.id === "string" && w.id) ? w.id.slice(0, 48) : ("ws-" + Date.now() + "-" + out.workstations.length),
              name: name,
              os: ARM_OS[w.os] ? w.os : "other",
              szi: szi,
              inv: String(w.inv == null ? "" : w.inv).trim().slice(0, 60),
              note: String(w.note == null ? "" : w.note).trim().slice(0, 200),
              addedAt: (typeof w.addedAt === "string") ? w.addedAt : ""
            });
          }
        }
      }
      state.armStore = out;
    }
    return state.armStore;
  }

  function saveArmStore() {
    if (state.armStore) writeStore(KEYS.arm, state.armStore);
  }

  /** Ссылка бота: из ответа /leads (bot_links), затем из data.js (BOTS), затем дефолтная. */
  function botUrl(id, links) {
    if (links && typeof links === "object") {
      var cand = links[id];
      if (!cand && id === "tg") cand = links.telegram;
      if (!cand && id === "max") cand = links.max;
      if (typeof cand === "string" && /^https?:\/\//i.test(cand)) return cand;
    }
    var bot = findBot(id);
    if (bot && typeof bot.url === "string" && /^https?:\/\//i.test(bot.url)) return bot.url;
    return BOT_DEFAULT_LINKS[id] || "";
  }

  /**
   * @contract Межтемные связи узла: другие домены с общими law_ids или docs (вес = число общих ссылок).
   * @param {string} nodeId id узла; @return {Array<{node:Object, domain:Object, weight:number}>}
   */
  function relatedNodes(nodeId) {
    var src = findNode(nodeId);
    if (!src) return [];
    var out = [];
    var laws = src.node.law_ids || [];
    var docs = src.node.docs || [];
    allMapNodes().forEach(function (it) {
      if (it.node.id === nodeId || it.domain.id === src.domain.id) return;
      if (!domainEnabled(it.domain.id)) return;
      var w = 0;
      (it.node.law_ids || []).forEach(function (x) { if (laws.indexOf(x) >= 0) w += 1; });
      (it.node.docs || []).forEach(function (x) { if (docs.indexOf(x) >= 0) w += 1; });
      if (w > 0) out.push({ node: it.node, domain: it.domain, weight: w });
    });
    out.sort(function (a, b) {
      if (b.weight !== a.weight) return b.weight - a.weight;
      return String(a.node.id).localeCompare(String(b.node.id));
    });
    return out;
  }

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

  /* ======================= ШТОРКА УЗЛА КАРТЫ И ЗАГЛУШКА МОДУЛЯ ======================= */

  /** Заглушка выключенного модуля: «Модуль отключён» + пояснение и ссылка на список модулей. */
  function moduleStub(view, text) {
    view.appendChild(h("div", { class: "card empty-card stub-card", dataset: { moduleStub: "1" } },
      h("div", { class: "empty-ic stub-ic" }, icon("lock", 28)),
      h("div", { class: "empty-title", text: "Модуль отключён" }),
      h("p", { class: "empty-text", text: text || "Этот раздел выключен на сервере." }),
      h("p", { class: "empty-text", text: "Офлайн-режим открывает все разделы. Включить модуль можно переменной GARANT_MODULES на сервере." }),
      h("a", { class: "btn btn-soft btn-sm", attrs: { href: "#/modules" }, text: "Модули сервера" })
    ));
  }

  /** true, если экран заблокирован выключенным модулем (и рисует заглушку). */
  function gateModule(view, modId, text) {
    if (moduleEnabled(modId)) return false;
    moduleStub(view, text);
    return true;
  }

  /** Бейдж статуса НПА: active → «действует», amending → «изменяется», draft → «проект». */
  function lawStatusInfo(status) {
    if (status === "active") return { cls: "chip-ok", text: "действует" };
    if (status === "amending") return { cls: "chip-warn", text: "изменяется" };
    if (status === "draft") return { cls: "chip-muted", text: "проект" };
    return { cls: "chip-muted", text: String(status || "—") };
  }

  /** Закрывает шторку узла (#sheet), не трогая confirmDialog (у него нет data-kind="node"). */
  function closeSheet() {
    var layer = document.getElementById("sheet");
    if (!layer) return;
    layer.hidden = true;
    clear(layer);
    layer.onclick = null;
    layer.dataset.kind = "";
    if (state.sheetKeyHandler) {
      document.removeEventListener("keydown", state.sheetKeyHandler);
      state.sheetKeyHandler = null;
    }
  }

  /**
   * @contract Открывает шторку узла карты: заголовок, чипы, статус-кнопки и разделы
   *           «Что это / Кого касается / Когда / Что сделать / Риски / Документы / НПА / Связанные темы».
   * @param {string} nodeId id узла карты (из window.GARANT_MAP).
   * @pre Узел существует и его домен включён модулем сервера.
   * @post #sheet не пуст, data-kind="node"; клик по фону и Escape закрывают шторку.
   */
  function openNodeSheet(nodeId) {
    var found = findNode(nodeId);
    if (!found) return;
    if (!domainEnabled(found.domain.id)) return;
    var layer = document.getElementById("sheet");
    if (!layer) return;
    clear(layer);
    layer.hidden = false;
    layer.dataset.kind = "node";
    var sheet = h("div", { class: "sheet sheet-node", attrs: { role: "dialog", "aria-modal": "true", "aria-labelledby": "sheet-title" } });
    fillNodeSheet(sheet, found.node, found.domain);
    layer.appendChild(sheet);
    layer.onclick = function (e) { if (e.target === layer) closeSheet(); };
    if (state.sheetKeyHandler) document.removeEventListener("keydown", state.sheetKeyHandler);
    state.sheetKeyHandler = function (e) { if (e.key === "Escape" || e.keyCode === 27) closeSheet(); };
    document.addEventListener("keydown", state.sheetKeyHandler);
    try { sheet.scrollTop = 0; } catch (e) {}
  }

  function fillNodeSheet(sheet, node, domain) {
    var prevScroll = sheet.scrollTop || 0;
    clear(sheet);
    var color = domain.color || "#2563EB";
    var cur = statusOf(node.id);
    sheet.appendChild(h("div", { class: "sheet-grab", attrs: { "aria-hidden": "true" } }));
    sheet.appendChild(h("div", { class: "sheet-head" },
      h("h2", { class: "sheet-title", attrs: { id: "sheet-title" }, text: node.title || node.id }),
      h("button", { class: "sheet-close", attrs: { type: "button", "aria-label": "Закрыть" }, on: { click: closeSheet } }, icon("close", 20))
    ));

    var chips = h("div", { class: "sheet-chips", dataset: { nodeChips: "1" } });
    chips.appendChild(h("span", { class: "chip", attrs: { style: "background:" + rgbaOf(color, 0.12) + ";color:" + shadeHex(color, -0.18) }, text: domainLabel(domain.id, domain.title) }));
    var stText = cur === "done" ? "Сделано" : cur === "work" ? "В работе" : "Не начат";
    chips.appendChild(h("span", { class: "chip " + (cur === "done" ? "chip-ok" : cur === "work" ? "chip-warn" : "chip-muted"), dataset: { nodeStatusChip: "1" } },
      cur === "done" ? icon("check", 13) : null,
      h("span", { text: stText })
    ));
    var imp = node.importance;
    if (imp === "high") chips.appendChild(h("span", { class: "chip chip-blue", text: "Важно" }));
    else if (imp === "mid") chips.appendChild(h("span", { class: "chip chip-muted", text: "Средняя важность" }));
    else if (imp === "low") chips.appendChild(h("span", { class: "chip chip-muted", text: "Низкая важность" }));
    var effRu = fmtRuDate(node.effective);
    if (effRu) chips.appendChild(h("span", { class: "chip chip-muted" }, icon("clock", 13), h("span", { text: "с " + effRu })));
    if (typeof node.effective === "string" && node.effective.indexOf("2027") === 0) {
      chips.appendChild(h("span", { class: "chip chip-warn", text: "2027" }));
    }
    sheet.appendChild(chips);
    if (node.short) sheet.appendChild(h("p", { class: "node-lead", text: node.short }));

    function statusBtn(st, label, ic) {
      var active = (st === "" && cur === "") || (st !== "" && cur === st);
      return h("button", { class: "status-btn" + (active ? " is-active" : ""), attrs: { type: "button", "aria-pressed": active ? "true" : "false" }, dataset: { statusBtn: st || "none" }, on: { click: function () {
        setNodeStatus(node.id, st || null);
        refreshMapNodeUI(node.id);
        refreshMapProgressUI();
        fillNodeSheet(sheet, node, domain);
        try { sheet.scrollTop = prevScroll; } catch (e) {}
        showToast(st === "work" ? "Узел взят в работу" : st === "done" ? "Узел отмечен как сделанный" : "Статус сброшен");
      } } }, icon(ic, 16), h("span", { text: label }));
    }
    sheet.appendChild(h("div", { class: "node-status-row", attrs: { role: "group", "aria-label": "Статус узла" } },
      statusBtn("work", "В работу", "edit"),
      statusBtn("done", "Сделано", "check"),
      statusBtn("", "Сбросить", "close")
    ));

    function sec(title, iconName, content, extraClass) {
      if (!content) return;
      sheet.appendChild(h("div", { class: "node-sec" + (extraClass ? " " + extraClass : "") },
        h("div", { class: "node-sec-title" }, icon(iconName || "info", 15), h("span", { text: title })),
        content
      ));
    }
    if (node.what) sec("Что это", "info", h("p", { class: "node-text", text: node.what }));
    if (node.who) sec("Кого касается", "users", h("p", { class: "node-text", text: node.who }));
    if (node.when || node.status_hint) {
      var whenBox = h("div", {});
      if (node.when) whenBox.appendChild(h("p", { class: "node-text", text: node.when }));
      if (node.status_hint) whenBox.appendChild(h("p", { class: "node-text node-muted", text: "Статус: " + node.status_hint }));
      sec("Когда", "clock", whenBox);
    }
    if (node.actions && node.actions.length) {
      var ol = h("ol", { class: "node-list" });
      node.actions.forEach(function (a) { ol.appendChild(h("li", { text: a })); });
      sec("Что сделать", "checkCircle", ol);
    }
    if (node.risks && node.risks.length) {
      var ul = h("ul", { class: "node-list risks" });
      node.risks.forEach(function (r) { ul.appendChild(h("li", { text: r })); });
      sec("Риски", "alert", ul);
    }
    if (node.docs && node.docs.length) {
      var docsBox = h("div", { class: "node-docs" });
      node.docs.forEach(function (code) {
        var doc = D.findDoc ? D.findDoc(code) : null;
        docsBox.appendChild(h("a", { class: "node-doc", attrs: { href: "#/catalog/" + code }, dataset: { sheetDoc: code } },
          h("span", { class: "code-chip", text: code }),
          h("span", { class: "node-doc-body" },
            h("span", { class: "node-doc-title", text: doc ? doc.title : ("Документ " + code) }),
            doc ? h("span", { class: "node-doc-sub", text: doc.short || "" }) : null
          ),
          h("span", { class: "node-doc-go" }, icon("chevronRight", 18))
        ));
      });
      if (docsBox.childNodes.length) sec("Документы", "docs", docsBox);
    }
    if (node.law_ids && node.law_ids.length) {
      var lawsBox = h("div", { class: "node-laws" });
      node.law_ids.forEach(function (lid) {
        var law = findLaw(lid);
        if (!law) return;
        var ls = lawStatusInfo(law.status);
        lawsBox.appendChild(h("div", { class: "node-law", dataset: { lawId: law.id } },
          h("span", { class: "code-chip", text: law.number || law.id }),
          h("span", { class: "node-law-body" },
            h("span", { class: "node-law-title", text: law.title }),
            h("span", { class: "node-law-meta" },
              h("span", { class: "chip " + ls.cls + " chip-xs", text: ls.text }),
              law.date ? h("span", { class: "law-date", text: fmtRuDate(law.date) }) : null
            )
          ),
          h("button", { class: "node-law-src", attrs: { type: "button", "aria-label": "Источник: " + (law.number || law.title) }, on: { click: function () { openExternal(law.url); } } },
            icon("external", 14), h("span", { text: "Источник" })
          )
        ));
      });
      if (lawsBox.childNodes.length) sec("НПА", "scale", lawsBox);
    }
    var rel = relatedNodes(node.id);
    if (rel.length) {
      var relBox = h("div", { class: "node-related" });
      rel.slice(0, 6).forEach(function (r) {
        relBox.appendChild(h("button", { class: "rel-chip", attrs: { type: "button" }, dataset: { relatedNode: r.node.id }, on: { click: function () { openNodeSheet(r.node.id); } } },
          h("span", { class: "rel-dot", attrs: { style: "background:" + (r.domain.color || "#2563EB") } }),
          h("span", { text: r.node.title })
        ));
      });
      sec("Связанные темы", "nodes", relBox);
    }
    sheet.appendChild(h("p", { class: "sheet-note", text: "Отметки «В работу» и «Сделано» хранятся только на этом устройстве. Материал справочный и не является юридической консультацией." }));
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

  /**
   * @contract Разбирает hash в {name, param}: #/home — алиас #/map; #/reporting/checklist/<id> → param "checklist/<id>";
   *           неизвестный маршрут ведёт на карту (#/map).
   * @return {{name:string, param:string|null}}
   */
  function parseRoute() {
    var raw = String(location.hash || "").replace(/^#\/?/, "");
    var parts = raw.split("/").filter(function (s) { return s.length > 0; });
    var name = (parts[0] || "map").toLowerCase();
    if (name === "home") name = "map";
    var param = null;
    if (parts.length > 1) {
      var joined = parts.slice(1).join("/");
      try { param = decodeURIComponent(joined); } catch (e) { param = joined; }
    }
    var known = {
      map: 1, documents: 1, reporting: 1, methodist: 1, laws: 1, more: 1,
      manager: 1, bots: 1, arm: 1, modules: 1, learn: 1, quiz: 1, wizard: 1,
      catalog: 1, faq: 1, result: 1
    };
    if (!known[name]) { name = "map"; param = null; }
    return { name: name, param: param };
  }

  function navigate(hash) {
    if (location.hash === hash) { onRoute(); return; }
    location.hash = hash;
  }

  /** Активный таб для маршрута: map / documents / reporting / methodist / more. */
  function tabFor(route) {
    var n = route.name;
    if (n === "map") return "map";
    if (n === "documents" || n === "wizard" || n === "catalog" || n === "result" || n === "arm") return "documents";
    if (n === "reporting") return "reporting";
    if (n === "methodist" || n === "learn" || n === "quiz" || n === "laws" || n === "faq") return "methodist";
    if (n === "more" || n === "manager" || n === "bots" || n === "modules") return "more";
    return null;
  }

  /** Сегмент экрана «Методист»: lessons | laws | guides. */
  function methodistSegment(route) {
    if (route.name === "laws") return "laws";
    if (route.name === "learn") return "lessons";
    if (route.name === "methodist") {
      if (route.param === "laws") return "laws";
      if (route.param === "guides") return "guides";
    }
    return "lessons";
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
        h("span", { class: "brand-sub", text: "Карта требований · документы" })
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
    var n = route.name;
    var isTop = n === "map" || n === "documents" || n === "reporting" || n === "methodist" || n === "more" ||
      (n === "learn" && !route.param);
    if (isTop) {
      inner.appendChild(brandMarkup());
    } else if (n === "learn") {
      inner.appendChild(backButton(function () { navigate("#/learn"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Урок" }));
    } else if (n === "quiz") {
      inner.appendChild(backButton(function () { navigate("#/learn"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Мини-квиз" }));
    } else if (n === "catalog") {
      if (route.param) {
        var doc = D.findDoc ? D.findDoc(route.param) : null;
        inner.appendChild(backButton(function () { navigate("#/catalog"); }));
        var ct = "Документ";
        if (doc) ct = doc.kind === "client" ? ("Документ " + doc.code) : "Сервисный документ";
        inner.appendChild(h("span", { class: "appbar-title", text: ct }));
      } else {
        inner.appendChild(backButton(function () { navigate("#/documents"); }));
        inner.appendChild(h("span", { class: "appbar-title", text: "Каталог документов" }));
      }
    } else if (n === "laws") {
      inner.appendChild(backButton(function () { navigate("#/methodist/laws"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Реестр НПА" }));
    } else if (n === "faq") {
      inner.appendChild(backButton(function () { navigate("#/methodist/guides"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Помощник" }));
    } else if (n === "wizard") {
      inner.appendChild(backButton(wizBack));
      inner.appendChild(h("span", { class: "appbar-title", text: wizardTitle() }));
    } else if (n === "result") {
      inner.appendChild(backButton(function () { navigate("#/documents"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Результат" }));
    } else if (n === "reporting" && route.param) {
      inner.appendChild(backButton(function () { navigate("#/reporting"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Чек-лист" }));
    } else if (n === "manager") {
      inner.appendChild(backButton(function () { navigate("#/more"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Менеджер" }));
    } else if (n === "bots") {
      inner.appendChild(backButton(function () { navigate("#/more"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Чат-боты" }));
    } else if (n === "arm") {
      inner.appendChild(backButton(function () { navigate("#/documents"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Документы на АРМ" }));
    } else if (n === "modules") {
      inner.appendChild(backButton(function () { navigate("#/more"); }));
      inner.appendChild(h("span", { class: "appbar-title", text: "Модули сервера" }));
    } else {
      inner.appendChild(brandMarkup());
    }
    bar.appendChild(inner);
  }

  /**
   * @contract Полная перерисовка текущего экрана: онбординг, шапка, активный таб, контент.
   *           Учитывает выключенные модули сервера (заглушка «Модуль отключён»).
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
      if (route.name === "map") viewMap(view);
      else if (route.name === "documents") viewDocuments(view);
      else if (route.name === "reporting") {
        var rp = route.param || "";
        if (rp.indexOf("checklist/") === 0) viewChecklist(view, rp.slice(10));
        else viewReporting(view);
      }
      else if (route.name === "methodist") viewMethodist(view, methodistSegment(route));
      else if (route.name === "laws") viewMethodist(view, "laws");
      else if (route.name === "learn") {
        if (route.param) {
          if (!gateModule(view, "methodist", "Обучение выключено на сервере.")) viewLesson(view, route.param);
        } else {
          viewMethodist(view, "lessons");
        }
      }
      else if (route.name === "quiz") { if (!gateModule(view, "methodist", "Обучение и мини-квиз выключены на сервере.")) viewQuiz(view); }
      else if (route.name === "catalog") {
        if (!gateModule(view, "docs", "Документы и каталог выключены на сервере.")) {
          if (route.param) viewCatalogDoc(view, route.param);
          else viewCatalog(view);
        }
      }
      else if (route.name === "faq") viewFaq(view);
      else if (route.name === "more") viewMore(view);
      else if (route.name === "manager") viewManager(view);
      else if (route.name === "bots") viewBots(view);
      else if (route.name === "arm") viewArm(view);
      else if (route.name === "modules") viewModules(view);
      else if (route.name === "wizard") {
        if (!gateModule(view, "docs", "Конструктор документов и сборка комплекта выключены на сервере.")) renderWizard(view);
      }
      else if (route.name === "result") viewResult(view);
      else viewMap(view);
    } catch (err) {
      clear(view);
      view.appendChild(h("div", { class: "card", attrs: { "data-render-error": "1" } },
        h("h2", { class: "card-title", text: "Не удалось открыть экран" }),
        h("p", { class: "card-sub", text: "Обновите экран или вернитесь на карту." }),
        h("div", { class: "build-wrap" },
          h("button", { class: "btn btn-primary btn-block", attrs: { type: "button" }, text: "На карту", on: { click: function () { navigate("#/map"); } } })
        )
      ));
      if (window.console && console.error) console.error("garant: render error", err);
    }
    updateHealthUI();
  }

  /**
   * @contract Обработчик hashchange: разбирает маршрут, закрывает шторку узла, сбрасывает квиз при входе,
   *           запрашивает модули для #/modules, рендерит экран, прокручивает страницу вверх и обновляет
   *           индикатор сервера на карте и в «Ещё».
   * @belief [INVARIANT: back_button] Каждый переход по hash создаёт запись истории → Android back вызывает history.back().
   */
  function onRoute() {
    var r = parseRoute();
    var key = r.name + "/" + (r.param || "");
    var prevKey = state.routeKey;
    state.route = r;
    state.routeKey = key;
    var layer = document.getElementById("sheet");
    if (layer && layer.dataset && layer.dataset.kind === "node") closeSheet();
    if (r.name === "quiz" && prevKey !== "quiz/") resetQuiz();
    if (r.name === "wizard") ensureProfile();
    if (r.name === "modules") refreshModules(true);
    render();
    scrollTop();
    if (r.name === "map" || r.name === "more") ensureHealth(15000);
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

  /* ======================= ОБЩИЕ ЭЛЕМЕНТЫ НОВЫХ ЭКРАНОВ ======================= */

  /** Заголовок экрана: h1 + подзаголовок. */
  function pageHead(title, sub) {
    return h("div", { class: "page-head" },
      h("h1", { class: "page-title", text: title }),
      sub ? h("p", { class: "page-sub", text: sub }) : null
    );
  }

  /** Дисклеймер карты (meta.disclaimer) + общий дисклеймер приложения. */
  function mapDisclaimer() {
    var meta = MAP.meta || {};
    var parts = [];
    if (meta.disclaimer) parts.push(meta.disclaimer);
    var info = D.APP_INFO || APP;
    if (info.disclaimer && parts.indexOf(info.disclaimer) < 0) parts.push(info.disclaimer);
    return h("div", { class: "disclaimer", dataset: { mapDisclaimer: "1" }, text: parts.join(" ") });
  }

  /** Цветной чип домена (календарь, чек-листы, шторка, гайды). */
  function domainChip(domainId, small) {
    var dom = findDomain(domainId);
    var color = (dom && dom.color) || "#2563EB";
    var label = domainLabel(domainId, dom ? dom.title : domainId);
    return h("span", { class: "chip" + (small ? " chip-xs" : ""), attrs: { style: "background:" + rgbaOf(color, 0.12) + ";color:" + shadeHex(color, -0.2) } },
      h("span", { class: "chip-dot", attrs: { style: "background:" + color } }),
      h("span", { text: label })
    );
  }

  /** Плавный скролл к интерактивной карте (#map-section). */
  function scrollToMap() {
    var el = document.getElementById("map-section");
    if (!el) return;
    try { el.scrollIntoView({ behavior: "smooth", block: "start" }); }
    catch (e) { try { el.scrollIntoView(true); } catch (e2) {} }
  }

  /* ======================= ЭКРАН: КАРТА ТРЕБОВАНИЙ ======================= */

  /* Геометрия мира карты (px до масштабирования): 2×2 кластера-домена, узлы 194×58. */
  var MAP_W = 440;
  var MAP_H = 1250;
  var MAP_MIN_SCALE = 0.38;
  var MAP_MAX_SCALE = 1.9;
  var MAP_COL_X = [8, 222];
  var MAP_ROW_Y = [8, 634];
  var MAP_HEAD_H = 40;
  var MAP_NODE_W = 194;
  var MAP_NODE_H = 62;
  var MAP_NODE_STEP = 70;
  var MAP_NODE_START = 48;
  var MAP_CLUSTER_SLOT = { "152fz": 0, kii: 1, reporting: 2, audit: 3 };

  /** Герой-карточка карты: слоган, подзаголовок, дата актуальности, прогресс, CTA. */
  function mapHero() {
    var prog = mapProgress();
    var pct = prog.total ? Math.round(prog.done / prog.total * 100) : 0;
    var fill = h("div", { class: "bar-fill", attrs: { "data-map-bar": "1" } });
    fill.style.width = pct + "%";
    return h("section", { class: "hero hero-map", dataset: { hero: "1" } },
      h("span", { class: "hero-badge" }, h("span", { class: "dot" }), "Карта требований · B2B · A2A · C2C"),
      h("h1", { class: "hero-title", text: MAP.slogan || "Хочешь сделать хорошо — сделай сам!" }),
      h("p", { class: "hero-sub", text: "152-ФЗ · КИИ-2027 · гос отчётность · консалтинг и аудит" }),
      h("div", { class: "hero-date" }, icon("clock", 14), h("span", { text: "Актуально на " + fmtRuDate((MAP.meta && MAP.meta.as_of) || "") })),
      h("div", { class: "hero-cta-row" },
        h("button", { class: "hero-cta", attrs: { type: "button", "data-cta": "map" }, on: { click: scrollToMap } },
          h("span", { text: "Открыть карту" }),
          h("span", { class: "hero-cta-ico" }, icon("arrowRight", 20))
        ),
        h("a", { class: "hero-cta2", attrs: { href: "#/wizard" }, dataset: { cta: "wizard" }, text: "Подобрать документы" })
      ),
      h("div", { class: "hero-progress", attrs: { "aria-label": "Прогресс по карте" } },
        h("div", { class: "hero-progress-top" },
          h("span", { class: "hero-progress-label" }, icon("nodes", 17), h("span", { attrs: { "data-map-progress-label": "1" }, text: "Пройдено " + prog.done + " из " + prog.total + " узлов" })),
          h("span", { class: "hero-progress-right", attrs: { "data-map-progress-pct": "1" }, text: pct + "%" })
        ),
        h("div", { class: "bar" }, fill)
      )
    );
  }

  function mapNodeEl(node, domain, x, y) {
    var st = statusOf(node.id) || "new";
    var isHigh = node.importance === "high";
    var is2027 = typeof node.effective === "string" && node.effective.indexOf("2027") === 0;
    var cls = "map-node st-" + st + (isHigh ? " is-high" : "") + (is2027 ? " has-badge" : "");
    var btn = h("button", { class: cls, attrs: { type: "button", "aria-label": node.title + (isHigh ? " · важно" : "") }, dataset: { nodeId: node.id, domain: domain.id, status: st, high: isHigh ? "1" : "0" }, on: { click: function () {
      if (Date.now() - (state.mapSuppressClick || 0) < 260) return;
      openNodeSheet(node.id);
    } } },
      h("span", { class: "map-node-title", text: node.title })
    );
    if (is2027) btn.appendChild(h("span", { class: "map-node-badge", text: "2027" }));
    btn.style.left = x + "px";
    btn.style.top = y + "px";
    btn.style.width = MAP_NODE_W + "px";
    btn.style.height = MAP_NODE_H + "px";
    return btn;
  }

  function mapClusterEl(domain) {
    var color = domain.color || "#2563EB";
    var el = h("div", { class: "map-cluster", dataset: { clusterId: domain.id } },
      h("span", { class: "map-cluster-ic" }, icon(domain.icon || "nodes", 17)),
      h("span", { class: "map-cluster-title", text: domainLabel(domain.id, domain.title) }),
      h("span", { class: "map-cluster-count", text: String((domain.nodes || []).length) })
    );
    el.style.background = "linear-gradient(135deg," + color + "," + shadeHex(color, -0.28) + ")";
    return el;
  }

  function mapGeoForDomain(domain, index) {
    var has = Object.prototype.hasOwnProperty.call(MAP_CLUSTER_SLOT, domain.id);
    var slot = has ? MAP_CLUSTER_SLOT[domain.id] : index;
    var col = slot % 2;
    var row = Math.floor(slot / 2);
    return { rx: MAP_COL_X[col] || 8, ry: MAP_ROW_Y[row] || 8 };
  }

  function mapLegend() {
    var items = [
      { cls: "lg-new", text: "Не начат" },
      { cls: "lg-work", text: "В работе" },
      { cls: "lg-done", text: "Сделано" },
      { cls: "lg-high", text: "Важно" },
      { cls: "lg-2027", text: "2027" }
    ];
    var box = h("div", { class: "map-legend", attrs: { "aria-label": "Обозначения на карте" } });
    items.forEach(function (it) {
      box.appendChild(h("span", { class: "lg-item" }, h("span", { class: "lg-dot " + it.cls }), h("span", { text: it.text })));
    });
    return box;
  }

  /**
   * @contract Строит интерактивную карту: SVG-связи (домен→узлы и межтемные по общим law_ids/docs)
   *           под HTML-узлами внутри трансформируемого мира; pan (указатель), pinch, колесо, кнопки +/−/сброс.
   * @param {Array} domains Включённые модулями домены карты.
   * @param {Function} onResetFilters Сброс фильтров из пустого состояния.
   * @return {{shell:HTMLElement, applyState:Function, resetView:Function}}
   */
  function buildMapShell(domains, onResetFilters) {
    var shell = h("div", { class: "map-shell", attrs: { "data-map-shell": "1" } });
    var viewport = h("div", { class: "map-viewport", attrs: { "aria-label": "Интерактивная карта требований" } });
    var world = h("div", { class: "map-world" });
    world.style.width = MAP_W + "px";
    world.style.height = MAP_H + "px";
    var svgNS = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("class", "map-edges");
    svg.setAttribute("width", String(MAP_W));
    svg.setAttribute("height", String(MAP_H));
    svg.setAttribute("viewBox", "0 0 " + MAP_W + " " + MAP_H);
    svg.setAttribute("aria-hidden", "true");
    world.appendChild(svg);

    var nodeEls = {};
    var clusterEls = {};
    var edges = [];
    var items = [];
    var geo = {};

    function addPath(d, attrsObj) {
      var p = document.createElementNS(svgNS, "path");
      p.setAttribute("d", d);
      Object.keys(attrsObj).forEach(function (k) { p.setAttribute(k, attrsObj[k]); });
      svg.appendChild(p);
      return p;
    }

    domains.forEach(function (d, di) {
      var g = mapGeoForDomain(d, di);
      var nodes = d.nodes || [];
      var color = d.color || "#2563EB";
      var head = mapClusterEl(d);
      head.style.left = (g.rx + 8) + "px";
      head.style.top = g.ry + "px";
      head.style.width = MAP_NODE_W + "px";
      head.style.height = MAP_HEAD_H + "px";
      clusterEls[d.id] = head;
      world.appendChild(head);
      var spineX = g.rx + 3;
      var hubCx = g.rx + 8 + MAP_NODE_W / 2;
      var hubBottom = g.ry + MAP_HEAD_H;
      var lastCy = g.ry + MAP_NODE_START + Math.max(0, nodes.length - 1) * MAP_NODE_STEP + MAP_NODE_H / 2;
      var trunkD = "M " + hubCx + " " + hubBottom + " C " + hubCx + " " + (hubBottom + 6) + " " + spineX + " " + (hubBottom + 2) + " " + spineX + " " + (hubBottom + 14) + " L " + spineX + " " + lastCy;
      edges.push({ el: addPath(trunkD, { "stroke": color, "stroke-width": "1.6", "fill": "none", "opacity": "0.5", "stroke-linecap": "round" }), kind: "trunk", a: d.id, b: null });
      nodes.forEach(function (n, ni) {
        var nx = g.rx + 8;
        var ny = g.ry + MAP_NODE_START + ni * MAP_NODE_STEP;
        var cy = ny + MAP_NODE_H / 2;
        geo[n.id] = { cx: nx + MAP_NODE_W / 2, cy: cy };
        edges.push({ el: addPath("M " + spineX + " " + cy + " H " + nx, { "stroke": color, "stroke-width": "1.6", "fill": "none", "opacity": "0.5", "stroke-linecap": "round" }), kind: "spoke", a: d.id, b: n.id });
        nodeEls[n.id] = mapNodeEl(n, d, nx, ny);
        world.appendChild(nodeEls[n.id]);
        items.push({ node: n, domain: d });
      });
    });

    /* Межтемные связи по общим law_ids / docs (не более 14 самых сильных). */
    var links = [];
    for (var i = 0; i < items.length; i++) {
      for (var j = i + 1; j < items.length; j++) {
        var ia = items[i], ib = items[j];
        if (ia.domain.id === ib.domain.id) continue;
        var shared = 0;
        (ia.node.law_ids || []).forEach(function (x) { if ((ib.node.law_ids || []).indexOf(x) >= 0) shared += 1; });
        (ia.node.docs || []).forEach(function (x) { if ((ib.node.docs || []).indexOf(x) >= 0) shared += 1; });
        if (shared > 0) links.push({ a: ia.node.id, b: ib.node.id, w: shared });
      }
    }
    links.sort(function (x, y) { if (y.w !== x.w) return y.w - x.w; return String(x.a + x.b).localeCompare(String(y.a + y.b)); });
    links.slice(0, 14).forEach(function (lk) {
      var p1 = geo[lk.a], p2 = geo[lk.b];
      if (!p1 || !p2) return;
      var mx = (p1.cx + p2.cx) / 2;
      var dstr = "M " + p1.cx + " " + p1.cy + " C " + mx + " " + p1.cy + " " + mx + " " + p2.cy + " " + p2.cx + " " + p2.cy;
      edges.push({ el: addPath(dstr, { "stroke": "#64748B", "stroke-width": "1.3", "fill": "none", "stroke-dasharray": "4 5", "opacity": "0.32" }), kind: "link", a: lk.a, b: lk.b });
    });

    viewport.appendChild(world);
    shell.appendChild(viewport);

    var btnPlus = h("button", { class: "map-btn", attrs: { type: "button", "aria-label": "Увеличить масштаб", "data-map-zoom": "in" }, text: "+" });
    var btnMinus = h("button", { class: "map-btn", attrs: { type: "button", "aria-label": "Уменьшить масштаб", "data-map-zoom": "out" }, text: "−" });
    var btnReset = h("button", { class: "map-btn map-btn-ic", attrs: { type: "button", "aria-label": "Сбросить масштаб", "data-map-zoom": "reset" } }, icon("refresh", 18));
    shell.appendChild(h("div", { class: "map-controls" }, btnPlus, btnMinus, btnReset));

    var emptyEl = h("div", { class: "map-empty", hidden: true },
      h("div", { class: "map-empty-inner" },
        h("div", { class: "empty-ic" }, icon("search", 26)),
        h("div", { class: "empty-title", text: "Ничего не найдено" }),
        h("p", { class: "empty-text", text: "Попробуйте изменить запрос или сбросить фильтры." }),
        h("button", { class: "btn btn-soft btn-sm", attrs: { type: "button" }, dataset: { mapReset: "1" }, text: "Сбросить фильтры", on: { click: onResetFilters } })
      )
    );
    shell.appendChild(emptyEl);

    /* Pan / zoom: указатель, два пальца (pinch), колесо, кнопки. */
    var view = { s: 1, tx: 0, ty: 0 };
    function applyTransform() {
      world.style.transform = "translate(" + view.tx.toFixed(2) + "px," + view.ty.toFixed(2) + "px) scale(" + view.s.toFixed(4) + ")";
    }
    function clampPan() {
      var vw = viewport.clientWidth || 326;
      var vh = viewport.clientHeight || 480;
      var sw = MAP_W * view.s;
      var sh = MAP_H * view.s;
      if (sw <= vw) view.tx = (vw - sw) / 2;
      else view.tx = Math.min(0, Math.max(vw - sw, view.tx));
      if (sh <= vh) view.ty = (vh - sh) / 2;
      else view.ty = Math.min(0, Math.max(vh - sh, view.ty));
    }
    function resetView() {
      var vw = viewport.clientWidth || 326;
      view.s = clampNum((vw - 2) / MAP_W, 0.74, 1.15);
      view.tx = 0;
      view.ty = 0;
      clampPan();
      applyTransform();
    }
    function zoomAt(px, py, factor) {
      var old = view.s;
      var next = clampNum(old * factor, MAP_MIN_SCALE, MAP_MAX_SCALE);
      if (next === old) return;
      var wx = (px - view.tx) / old;
      var wy = (py - view.ty) / old;
      view.s = next;
      view.tx = px - wx * next;
      view.ty = py - wy * next;
      clampPan();
      applyTransform();
    }
    function centerZoom(factor) {
      zoomAt((viewport.clientWidth || 300) / 2, (viewport.clientHeight || 460) / 2, factor);
    }
    btnPlus.addEventListener("click", function () { centerZoom(1.28); });
    btnMinus.addEventListener("click", function () { centerZoom(0.78); });
    btnReset.addEventListener("click", resetView);
    viewport.addEventListener("wheel", function (e) {
      e.preventDefault();
      var rect = viewport.getBoundingClientRect();
      zoomAt(e.clientX - rect.left, e.clientY - rect.top, e.deltaY < 0 ? 1.12 : 0.89);
    }, { passive: false });

    var pointers = {};
    var drag = null;
    function onMove(e) {
      if (!pointers[e.pointerId]) return;
      pointers[e.pointerId] = { x: e.clientX, y: e.clientY };
      var ids = Object.keys(pointers);
      if (!drag) return;
      if (ids.length === 1 && drag.mode === "pan") {
        var p = pointers[ids[0]];
        var dx = p.x - drag.lastX;
        var dy = p.y - drag.lastY;
        drag.lastX = p.x;
        drag.lastY = p.y;
        drag.dist += Math.abs(dx) + Math.abs(dy);
        view.tx += dx;
        view.ty += dy;
        clampPan();
        applyTransform();
      } else if (ids.length >= 2 && drag.mode === "pinch" && drag.startDist > 0) {
        var a = pointers[ids[0]], b = pointers[ids[1]];
        var dist = Math.sqrt((a.x - b.x) * (a.x - b.x) + (a.y - b.y) * (a.y - b.y));
        var rect = viewport.getBoundingClientRect();
        var midX = (a.x + b.x) / 2 - rect.left;
        var midY = (a.y + b.y) / 2 - rect.top;
        var nextS = clampNum(drag.startScale * (dist / drag.startDist), MAP_MIN_SCALE, MAP_MAX_SCALE);
        var wx = (drag.startMidX - drag.startTx) / drag.startScale;
        var wy = (drag.startMidY - drag.startTy) / drag.startScale;
        view.s = nextS;
        view.tx = midX - wx * nextS;
        view.ty = midY - wy * nextS;
        clampPan();
        applyTransform();
        drag.dist += 10;
      }
    }
    function onUp(e) {
      if (!pointers[e.pointerId]) return;
      delete pointers[e.pointerId];
      var ids = Object.keys(pointers);
      if (!ids.length) {
        if (drag && drag.dist > 6) state.mapSuppressClick = Date.now();
        drag = null;
        document.removeEventListener("pointermove", onMove);
        document.removeEventListener("pointerup", onUp);
        document.removeEventListener("pointercancel", onUp);
      } else if (drag && drag.mode === "pinch" && ids.length === 1) {
        var p0 = pointers[ids[0]];
        drag = { mode: "pan", lastX: p0.x, lastY: p0.y, dist: 10 };
      }
    }
    viewport.addEventListener("pointerdown", function (e) {
      if (e.pointerType === "mouse" && e.button !== 0) return;
      pointers[e.pointerId] = { x: e.clientX, y: e.clientY };
      var ids = Object.keys(pointers);
      if (ids.length === 1) {
        drag = { mode: "pan", lastX: e.clientX, lastY: e.clientY, dist: 0 };
      } else if (ids.length === 2) {
        var a = pointers[ids[0]], b = pointers[ids[1]];
        var rect = viewport.getBoundingClientRect();
        var dist = Math.sqrt((a.x - b.x) * (a.x - b.x) + (a.y - b.y) * (a.y - b.y));
        drag = {
          mode: "pinch",
          startDist: dist,
          startScale: view.s,
          startTx: view.tx,
          startTy: view.ty,
          startMidX: (a.x + b.x) / 2 - rect.left,
          startMidY: (a.y + b.y) / 2 - rect.top,
          dist: 0
        };
      }
      document.addEventListener("pointermove", onMove);
      document.addEventListener("pointerup", onUp);
      document.addEventListener("pointercancel", onUp);
    });

    function applyState(visibleIds, domainHasVisible, visibleCount) {
      items.forEach(function (it) {
        var el = nodeEls[it.node.id];
        if (el) el.classList.toggle("is-hidden", !visibleIds[it.node.id]);
      });
      domains.forEach(function (d) {
        var el = clusterEls[d.id];
        if (el) el.classList.toggle("is-hidden", !domainHasVisible[d.id]);
      });
      edges.forEach(function (e) {
        var vis;
        if (e.kind === "link") vis = !!visibleIds[e.a] && !!visibleIds[e.b];
        else if (e.kind === "spoke") vis = !!domainHasVisible[e.a] && !!visibleIds[e.b];
        else vis = !!domainHasVisible[e.a];
        e.el.style.display = vis ? "" : "none";
      });
      emptyEl.hidden = visibleCount > 0;
    }

    return { shell: shell, applyState: applyState, resetView: resetView };
  }

  /** Карточка домена под картой: полоса цвета, summary, прогресс, ближайшие узлы, «Открыть». */
  function mapDomainCard(domain, onOpen) {
    var nodes = domain.nodes || [];
    var total = nodes.length;
    var done = 0;
    nodes.forEach(function (n) { if (statusOf(n.id) === "done") done += 1; });
    var pct = total ? Math.round(done / total * 100) : 0;
    var color = domain.color || "#2563EB";
    var card = h("div", { class: "card domain-card", dataset: { domainCard: domain.id, domain: domain.id } });
    card.style.setProperty("--dc", color);
    var fill = h("div", { class: "bar-fill", attrs: { "data-dp-bar": "1" } });
    fill.style.width = pct + "%";
    fill.style.background = "linear-gradient(90deg," + color + "," + shadeHex(color, 0.25) + ")";
    card.appendChild(h("div", { class: "domain-card-head" },
      h("span", { class: "domain-card-ic", attrs: { style: "background:" + rgbaOf(color, 0.12) + ";color:" + color } }, icon(domain.icon || "nodes", 20)),
      h("span", { class: "domain-card-title", text: domain.title }),
      h("span", { class: "domain-card-count", text: total + " " + plural(total, ["узел", "узла", "узлов"]) })
    ));
    card.appendChild(h("p", { class: "domain-card-sum", text: domain.summary || "" }));
    card.appendChild(h("div", { class: "domain-prog" },
      h("div", { class: "progress-top" },
        h("span", { class: "domain-prog-label", attrs: { "data-dp-label": "1" }, text: "Сделано " + done + " из " + total }),
        h("span", { class: "progress-num", attrs: { "data-dp-pct": "1" }, text: pct + "%" })
      ),
      h("div", { class: "bar" }, fill)
    ));
    var dated = [];
    var undated = [];
    nodes.forEach(function (n) {
      if (typeof n.effective === "string" && /^\d{4}-\d{2}-\d{2}/.test(n.effective)) dated.push(n);
      else if (n.importance === "high") undated.push(n);
    });
    dated.sort(function (a, b) { return String(a.effective).localeCompare(String(b.effective)); });
    var nearest = dated.concat(undated).slice(0, 3);
    if (nearest.length) {
      var nextBox = h("div", { class: "domain-next" });
      nextBox.appendChild(h("div", { class: "domain-next-title", text: "Ближайшие узлы" }));
      nearest.forEach(function (n) {
        var right = n.effective ? fmtRuDate(n.effective) : (n.importance === "high" ? "важно" : "действует");
        nextBox.appendChild(h("button", { class: "domain-next-item", attrs: { type: "button" }, dataset: { openNode: n.id }, on: { click: function () { openNodeSheet(n.id); } } },
          h("span", { class: "domain-next-name", text: n.title }),
          h("span", { class: "domain-next-date", text: right })
        ));
      });
      card.appendChild(nextBox);
    }
    card.appendChild(h("div", { class: "domain-card-actions" },
      h("button", { class: "btn btn-soft btn-sm", attrs: { type: "button" }, dataset: { domainOpen: domain.id }, on: { click: function () { onOpen(domain.id); } } },
        icon("map", 17), h("span", { text: "Открыть" })
      )
    ));
    return card;
  }

  /**
   * @contract Экран «Карта» (#/map): герой со слоганом и прогрессом, чипы доменов, поиск, фильтр «только важные»,
   *           интерактивная карта (pan/zoom, 30 узлов, шторка по клику), карточки доменов и дисклеймер.
   *           При выключенном модуле map — заглушка «Модуль отключён».
   */
  function viewMap(view) {
    if (gateModule(view, "map", "Карта требований выключена на сервере.")) return;
    var domains = enabledDomains();
    view.appendChild(mapHero());
    view.appendChild(h("div", { class: "status-row", dataset: { serverRow: "1" } },
      h("span", { class: "status-ic" }, icon("server", 20)),
      h("span", { class: "status-text" },
        h("span", { class: "status-label", text: "Сервер сборки и модулей" }),
        h("span", { class: "status-sub", text: "Карта — офлайн · сборка ZIP и заявка — по интернету" })
      ),
      healthChip()
    ));

    var sec = h("section", { class: "section", attrs: { id: "map-section" } });
    var countEl = h("span", { class: "eyebrow", attrs: { "data-map-count": "1" } });
    sec.appendChild(h("div", { class: "section-head" },
      h("h2", { class: "section-title", text: "Карта требований" }),
      countEl
    ));

    var chipsWrap = h("div", { class: "cal-filter map-chips", attrs: { role: "tablist", "aria-label": "Домены карты" } });
    function addChip(id, label, color) {
      var chip = h("button", { class: "fchip", attrs: { type: "button", role: "tab", "aria-selected": "false" }, dataset: { mapChip: id }, on: { click: function () {
        state.mapDomain = id;
        syncChips();
        applyMapFilter();
      } } }, color ? h("span", { class: "fchip-dot", attrs: { style: "background:" + color } }) : null, h("span", { text: label }));
      if (color) chip.style.setProperty("--dc", color);
      chipsWrap.appendChild(chip);
    }
    function syncChips() {
      var els = chipsWrap.querySelectorAll(".fchip");
      for (var i = 0; i < els.length; i++) {
        var on = els[i].getAttribute("data-map-chip") === state.mapDomain;
        els[i].classList.toggle("is-active", on);
        els[i].setAttribute("aria-selected", on ? "true" : "false");
      }
    }
    addChip("all", "Все", null);
    domains.forEach(function (d) { addChip(d.id, domainLabel(d.id, d.title), d.color || "#2563EB"); });
    sec.appendChild(chipsWrap);

    var searchInput = h("input", { class: "input", attrs: { type: "search", id: "map-search", placeholder: "Поиск: 152-ФЗ, КИИ, отчётность, аудит", "aria-label": "Поиск по узлам карты", autocomplete: "off", enterkeyhint: "search", spellcheck: "false" } });
    searchInput.value = state.mapQuery || "";
    var clearBtn = h("button", { class: "search-clear", attrs: { type: "button", "aria-label": "Очистить поиск", "data-map-clear": "1" }, on: { click: function () {
      state.mapQuery = "";
      searchInput.value = "";
      clearBtn.hidden = true;
      applyMapFilter();
      try { searchInput.focus(); } catch (e) {}
    } } }, icon("close", 18));
    clearBtn.hidden = !state.mapQuery;
    searchInput.addEventListener("input", function () {
      state.mapQuery = searchInput.value || "";
      clearBtn.hidden = !state.mapQuery;
      applyMapFilter();
    });
    sec.appendChild(h("div", { class: "search map-search" }, icon("search", 20), searchInput, clearBtn));

    var highCb = h("input", { attrs: { type: "checkbox", id: "map-only-high" }, checked: !!state.mapImportant });
    highCb.addEventListener("change", function () { state.mapImportant = !!highCb.checked; applyMapFilter(); });
    sec.appendChild(h("label", { class: "map-toggle", attrs: { for: "map-only-high" } }, highCb, h("span", { text: "Только важные (high)" })));

    function resetFilters() {
      state.mapDomain = "all";
      state.mapQuery = "";
      state.mapImportant = false;
      searchInput.value = "";
      clearBtn.hidden = true;
      highCb.checked = false;
      syncChips();
      applyMapFilter();
    }

    var mapApi = buildMapShell(domains, resetFilters);
    sec.appendChild(mapApi.shell);
    sec.appendChild(mapLegend());
    sec.appendChild(h("p", { class: "map-hint", text: "Тяните карту, чтобы двигать · щипок или колесо — масштаб · нажмите узел для подробностей" }));
    view.appendChild(sec);

    var allItems = [];
    domains.forEach(function (d) { (d.nodes || []).forEach(function (n) { allItems.push({ node: n, domain: d }); }); });
    function applyMapFilter() {
      var q = normText(state.mapQuery);
      var df = state.mapDomain;
      var onlyHigh = !!state.mapImportant;
      var visible = {};
      var has = {};
      var count = 0;
      allItems.forEach(function (it) {
        var ok = true;
        if (df !== "all" && it.domain.id !== df) ok = false;
        if (ok && onlyHigh && it.node.importance !== "high") ok = false;
        if (ok && q) {
          if (normText((it.node.title || "") + " " + (it.node.short || "")).indexOf(q) < 0) ok = false;
        }
        if (ok) { visible[it.node.id] = true; has[it.domain.id] = true; count += 1; }
      });
      mapApi.applyState(visible, has, count);
      countEl.textContent = count === allItems.length ? ("Узлов: " + allItems.length) : ("Найдено: " + count + " из " + allItems.length);
    }

    function setDomainFilter(id) {
      state.mapDomain = id;
      syncChips();
      applyMapFilter();
      scrollToMap();
    }

    var cardsWrap = h("div", { class: "domain-cards", dataset: { domainCards: "1" } });
    domains.forEach(function (d) { cardsWrap.appendChild(mapDomainCard(d, setDomainFilter)); });
    view.appendChild(h("section", { class: "section" },
      h("div", { class: "section-head" },
        h("h2", { class: "section-title", text: "Домены" }),
        h("span", { class: "eyebrow", text: domains.length + " из 4" })
      ),
      cardsWrap
    ));
    view.appendChild(mapDisclaimer());
    mapApi.resetView();
    applyMapFilter();
  }

  /* ======================= ЭКРАН: ДОКУМЕНТЫ (ХАБ) ======================= */

  function hubCard(iconName, icClass, title, sub, metaText, hash, dataset) {
    return h("a", { class: "hub-card", attrs: { href: hash }, dataset: dataset || {} },
      h("span", { class: "hub-ic " + icClass }, icon(iconName, 24)),
      h("span", { class: "hub-body" },
        h("span", { class: "hub-title", text: title }),
        h("span", { class: "hub-sub", text: sub }),
        metaText ? h("span", { class: "hub-meta" }, h("span", { text: metaText }), icon("arrowRight", 14)) : null
      ),
      h("span", { class: "hub-go" }, icon("chevronRight", 20))
    );
  }

  /**
   * @contract Экран «Документы» (#/documents): хаб «Конструктор комплекта» → #/wizard, «Каталог D01–D11» → #/catalog,
   *           «Документы на АРМ» → #/arm (если модуль arm включён). При выключенном модуле docs — заглушка.
   */
  function viewDocuments(view) {
    if (gateModule(view, "docs", "Документы и сборка комплекта выключены на сервере.")) return;
    view.appendChild(pageHead("Документы", "Комплект под вашу инфраструктуру: конструктор, каталог D01–D11 и памятка для каждого АРМ."));
    var list = h("div", { class: "hub-list" });
    list.appendChild(hubCard("docs", "ic-blue", "Конструктор комплекта", "Ответьте на 9–11 вопросов об организации и инфраструктуре — получите ZIP: DOCX-документы, schema.svg и README.", "Шаг 1 · визард и сборка ZIP", "#/wizard", { hub: "wizard" }));
    list.appendChild(hubCard("book", "ic-green", "Каталог документов D01–D11", "Что внутри каждого шаблона: описание, поля, условия включения, кому он положен.", "11 документов · D01–D11", "#/catalog", { hub: "catalog" }));
    if (moduleEnabled("arm")) {
      list.appendChild(hubCard("desktop", "ic-violet", "Документы на АРМ", "Чек-лист «что должно быть на каждом рабочем месте» и локальный список ваших АРМ.", "Памятка · список АРМ", "#/arm", { hub: "arm" }));
    }
    view.appendChild(list);
    view.appendChild(h("div", { class: "callout callout-tip" }, icon("info", 18),
      h("span", { text: "Протокол ЕТК зависит от ОС: D03 — Windows, D11 — Linux / Astra Linux / РЕД ОС, при смешанном парке — оба. Комплект ОРД (D04) универсален." })
    ));
    var quick = h("div", { class: "card mt-12" },
      h("h2", { class: "card-title", text: "Что дальше" }),
      h("p", { class: "card-sub", text: "Состав комплекта выводится из ваших ответов: тип организации, ОС на АРМ, СЗИ и СКЗИ. Черновик анкеты хранится только на этом устройстве." })
    );
    var qrow = h("div", { class: "btn-row qrow" });
    if (moduleEnabled("methodist")) qrow.appendChild(h("a", { class: "btn btn-soft btn-sm", attrs: { href: "#/methodist" }, text: "Методист: уроки и законы" }));
    if (moduleEnabled("reporting")) qrow.appendChild(h("a", { class: "btn btn-outline btn-sm", attrs: { href: "#/reporting" }, text: "Отчётность 2027" }));
    if (qrow.childNodes.length) {
      qrow.style.marginTop = "12px";
      quick.appendChild(qrow);
    }
    view.appendChild(quick);
    view.appendChild(mapDisclaimer());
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
        h("span", { class: "eyebrow", text: "19 минут" })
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

  /* ======================= ЭКРАН: ОТЧЁТНОСТЬ (КАЛЕНДАРЬ 2027 + ЧЕК-ЛИСТЫ) ======================= */

  var MONTH_RU = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];

  /** Даты календаря 2027 из включённых модулями доменов, отсортированные по дате. */
  function calendarItems() {
    var out = [];
    var cal = MAP.calendar_2027 || [];
    for (var i = 0; i < cal.length; i++) {
      if (domainEnabled(cal[i].domain)) out.push(cal[i]);
    }
    out.sort(function (a, b) {
      if (a.date !== b.date) return String(a.date).localeCompare(String(b.date));
      return String(a.title).localeCompare(String(b.title));
    });
    return out;
  }

  function calDoneCount(items) {
    var store = getCalStore();
    var n = 0;
    items.forEach(function (it) { if (store.done[calKey(it)] === true) n += 1; });
    return n;
  }

  function calMonthTitle(ym) {
    var m = /^(\d{4})-(\d{2})/.exec(String(ym || ""));
    if (!m) return "Прочее";
    var idx = parseInt(m[2], 10) - 1;
    return (MONTH_RU[idx] || m[2]) + " " + m[1];
  }

  function calDayMonth(date) {
    var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(date || ""));
    return m ? (m[3] + "." + m[2]) : String(date || "");
  }

  /** Обновляет карточку прогресса «Учтено X из N» на экране отчётности. */
  function refreshCalProgressUI() {
    var all = calendarItems();
    var total = all.length;
    var done = calDoneCount(all);
    var pct = total ? Math.round(done / total * 100) : 0;
    var labels = document.querySelectorAll("[data-cal-label]");
    for (var i = 0; i < labels.length; i++) labels[i].textContent = "Учтено " + done + " из " + total;
    var pcts = document.querySelectorAll("[data-cal-pct]");
    for (var j = 0; j < pcts.length; j++) pcts[j].textContent = pct + "%";
    var bars = document.querySelectorAll("[data-cal-bar]");
    for (var k = 0; k < bars.length; k++) bars[k].style.width = pct + "%";
  }

  function calItemEl(item) {
    var key = calKey(item);
    var done = getCalStore().done[key] === true;
    var dom = findDomain(item.domain);
    var color = (dom && dom.color) || "#2563EB";
    var cb = h("input", { attrs: { type: "checkbox", "data-cal-check": key, "aria-label": "Учтено: " + item.title }, checked: done });
    var el = h("div", { class: "cal-item" + (done ? " is-done" : ""), dataset: { calId: key } });
    cb.addEventListener("change", function () {
      setCalDone(key, !!cb.checked);
      el.classList.toggle("is-done", !!cb.checked);
      refreshCalProgressUI();
    });
    el.appendChild(h("div", { class: "cal-date", attrs: { style: "background:" + color }, text: calDayMonth(item.date) }));
    el.appendChild(h("div", { class: "cal-body" },
      h("div", { class: "cal-top" },
        domainChip(item.domain, true),
        h("label", { class: "cal-check" }, cb, h("span", { text: "учтено" }))
      ),
      h("div", { class: "cal-title", text: item.title }),
      item.who ? h("div", { class: "cal-who", text: "Кого касается: " + item.who }) : null,
      item.source ? h("div", { class: "cal-src", text: "Источник: " + item.source }) : null
    ));
    return el;
  }

  /** Карточка чек-листа (список + прогресс) для отчётности и гайдов методиста. */
  function checklistCard(cl) {
    var dom = findDomain(cl.domain) || { color: "#2563EB" };
    var color = dom.color || "#2563EB";
    var items = cl.items || [];
    var checked = clChecked(cl.id).length;
    var pct = items.length ? Math.round(checked / items.length * 100) : 0;
    var fill = h("div", { class: "bar-fill" });
    fill.style.width = pct + "%";
    fill.style.background = "linear-gradient(90deg," + color + "," + shadeHex(color, 0.25) + ")";
    var card = h("a", { class: "cl-card", attrs: { href: "#/reporting/checklist/" + cl.id }, dataset: { checklistId: cl.id } },
      h("div", { class: "cl-card-top" },
        domainChip(cl.domain, true),
        h("span", { class: "cl-count", text: checked + " из " + items.length })
      ),
      h("div", { class: "cl-card-title", text: cl.title }),
      h("div", { class: "cl-prog" }, h("div", { class: "bar" }, fill)),
      h("div", { class: "cl-prog-meta" },
        h("span", { text: "Отмечено " + checked + " из " + items.length }),
        h("span", { class: "cl-open" }, h("span", { text: "Открыть" }), icon("chevronRight", 15))
      )
    );
    card.style.setProperty("--dc", color);
    return card;
  }

  /**
   * @contract Экран «Отчётность» (#/reporting): заголовок «Гос отчётность и бухгалтерия · 2027», фильтр-чипы доменов,
   *           прогресс «учтено X из N», календарь по месяцам с чекбоксами (garant.calendar.v1),
   *           карточки чек-листов → #/reporting/checklist/<id>. При выключенном модуле reporting — заглушка.
   */
  function viewReporting(view) {
    if (gateModule(view, "reporting", "Раздел отчётности выключен на сервере.")) return;
    var all = calendarItems();
    view.appendChild(pageHead("Гос отчётность и бухгалтерия · 2027", "Календарь сроков 2027 года и чек-листы: что сдать, кому и когда. Отметки «учтено» хранятся только на этом устройстве."));

    var calDomains = [];
    all.forEach(function (it) { if (calDomains.indexOf(it.domain) < 0) calDomains.push(it.domain); });
    if (state.calFilter !== "all" && calDomains.indexOf(state.calFilter) < 0) state.calFilter = "all";

    var chipsWrap = h("div", { class: "cal-filter", attrs: { role: "tablist", "aria-label": "Домены календаря" } });
    function addChip(id, label, color) {
      var chip = h("button", { class: "fchip", attrs: { type: "button", role: "tab", "aria-selected": "false" }, dataset: { calChip: id }, on: { click: function () {
        state.calFilter = id;
        syncChips();
        renderCalList();
      } } }, color ? h("span", { class: "fchip-dot", attrs: { style: "background:" + color } }) : null, h("span", { text: label }));
      if (color) chip.style.setProperty("--dc", color);
      chipsWrap.appendChild(chip);
    }
    function syncChips() {
      var els = chipsWrap.querySelectorAll(".fchip");
      for (var i = 0; i < els.length; i++) {
        var on = els[i].getAttribute("data-cal-chip") === state.calFilter;
        els[i].classList.toggle("is-active", on);
        els[i].setAttribute("aria-selected", on ? "true" : "false");
      }
    }
    addChip("all", "Все", null);
    calDomains.forEach(function (id) {
      var dom = findDomain(id);
      addChip(id, domainLabel(id, dom ? dom.title : id), (dom && dom.color) || "#2563EB");
    });
    view.appendChild(chipsWrap);

    var total = all.length;
    var done = calDoneCount(all);
    var pct = total ? Math.round(done / total * 100) : 0;
    var fill = h("div", { class: "bar-fill", attrs: { "data-cal-bar": "1" } });
    fill.style.width = pct + "%";
    var chipCal = h("span", { class: "chip chip-blue" }, icon("calendar", 14), h("span", { text: "2027" }));
    view.appendChild(h("div", { class: "card card-tight cal-progress", dataset: { calProgress: "1" } },
      h("div", { class: "progress-top" },
        h("span", { class: "wiz-step-label" }, h("span", { text: "Календарь · ", attrs: { "data-cal-label": "1" }, text: "Учтено " + done + " из " + total })),
        h("span", { class: "wiz-step-count", attrs: { "data-cal-pct": "1" }, text: pct + "%" })
      ),
      h("div", { class: "bar bar-lg" }, fill),
      h("div", { class: "cal-progress-foot" }, chipCal, h("span", { class: "cal-progress-note", text: "Отмечайте сроки, которые уже взяты в работу или сданы." }))
    ));

    var listWrap = h("div", { class: "cal-months", dataset: { calList: "1" } });
    function renderCalList() {
      clear(listWrap);
      var items = all.filter(function (it) { return state.calFilter === "all" || it.domain === state.calFilter; });
      if (!items.length) {
        listWrap.appendChild(h("div", { class: "card empty-card" },
          h("div", { class: "empty-ic" }, icon("calendar", 26)),
          h("div", { class: "empty-title", text: "В этом домене нет дат" }),
          h("p", { class: "empty-text", text: "Выберите другой домен или «Все»." })
        ));
        return;
      }
      var counts = {};
      items.forEach(function (it) {
        var ym = String(it.date || "").slice(0, 7);
        counts[ym] = (counts[ym] || 0) + 1;
      });
      var curYm = null;
      var listEl = null;
      items.forEach(function (it) {
        var ym = String(it.date || "").slice(0, 7);
        if (ym !== curYm) {
          curYm = ym;
          listEl = h("div", { class: "cal-list" });
          var n = counts[ym] || 0;
          listWrap.appendChild(h("div", { class: "cal-month" },
            h("div", { class: "cal-month-head" },
              h("h2", { class: "cal-month-title", text: calMonthTitle(ym) }),
              h("span", { class: "cal-month-count", text: n + " " + plural(n, ["дата", "даты", "дат"]) })
            ),
            listEl
          ));
        }
        if (listEl) listEl.appendChild(calItemEl(it));
      });
    }
    view.appendChild(listWrap);

    var cls = (MAP.checklists || []).filter(function (c) { return domainEnabled(c.domain); });
    var clSec = h("section", { class: "section", attrs: { id: "checklists" } },
      h("div", { class: "section-head" },
        h("h2", { class: "section-title", text: "Чек-листы" }),
        h("span", { class: "eyebrow", text: cls.length + " " + plural(cls.length, ["список", "списка", "списков"]) })
      )
    );
    var clList = h("div", { class: "cl-list" });
    cls.forEach(function (c) { clList.appendChild(checklistCard(c)); });
    clSec.appendChild(clList);
    view.appendChild(clSec);
    view.appendChild(mapDisclaimer());

    syncChips();
    renderCalList();
  }

  /**
   * @contract Экран чек-листа (#/reporting/checklist/<id>): пункты с чекбоксами (garant.checklists.v1),
   *           прогресс-бар, кнопка «Сбросить чек-лист». Неизвестный id — «Чек-лист не найден».
   */
  function viewChecklist(view, id) {
    if (gateModule(view, "reporting", "Раздел отчётности выключен на сервере.")) return;
    var cl = findChecklist(id);
    if (!cl || !domainEnabled(cl.domain)) {
      renderNotFound(view, "Чек-лист не найден", "Проверьте ссылку или вернитесь к отчётности.", "К отчётности", "#/reporting");
      return;
    }
    var items = cl.items || [];
    var checked = clChecked(cl.id).length;
    var pct = items.length ? Math.round(checked / items.length * 100) : 0;

    view.appendChild(h("div", { class: "cl-head" }, domainChip(cl.domain)));
    view.appendChild(h("div", { class: "page-head cl-page-head" },
      h("h1", { class: "page-title", text: cl.title }),
      h("p", { class: "page-sub", text: "Отметьте выполненные пункты — прогресс сохраняется только на этом устройстве." })
    ));

    var ring = h("div", { class: "ring" }, h("span", { text: pct + "%" }));
    ring.style.setProperty("--p", String(pct));
    var fill = h("div", { class: "bar-fill" });
    fill.style.width = pct + "%";
    var labelEl = h("span", { class: "progress-name", text: "Отмечено " + checked + " из " + items.length });
    var pctEl = h("span", { class: "progress-num", attrs: { "data-cl-pct": "1" }, text: pct + "%" });
    view.appendChild(h("div", { class: "card progress-card", dataset: { clProgress: "1" } },
      ring,
      h("div", { class: "progress-body" },
        h("div", { class: "progress-top" }, labelEl, pctEl),
        h("div", { class: "bar" }, fill)
      )
    ));

    function updateProgress() {
      var c = clChecked(cl.id).length;
      var p = items.length ? Math.round(c / items.length * 100) : 0;
      labelEl.textContent = "Отмечено " + c + " из " + items.length;
      ring.style.setProperty("--p", String(p));
      if (ring.firstChild) ring.firstChild.textContent = p + "%";
      fill.style.width = p + "%";
      pctEl.textContent = p + "%";
    }

    var listBox = h("div", { class: "cl-items", attrs: { "data-cl-items": cl.id } });
    items.forEach(function (text, idx) {
      var isOn = clChecked(cl.id).indexOf(idx) >= 0;
      var cb = h("input", { attrs: { type: "checkbox", "data-cl-item": String(idx), "aria-label": text }, checked: isOn });
      var row = h("label", { class: "cl-item" + (isOn ? " is-done" : "") }, cb, h("span", { class: "cl-text", text: text }));
      cb.addEventListener("change", function () {
        setClChecked(cl.id, idx, !!cb.checked);
        row.classList.toggle("is-done", !!cb.checked);
        updateProgress();
      });
      listBox.appendChild(row);
    });
    view.appendChild(listBox);

    var resetBtn = h("button", { class: "btn btn-outline btn-block", attrs: { type: "button", dataset: { action: "cl-reset" } }, on: { click: function () {
      confirmDialog({
        title: "Сбросить чек-лист?",
        text: "Отметки этого чек-листа будут удалены с этого устройства.",
        okLabel: "Сбросить",
        danger: true
      }).then(function (ok) {
        if (!ok) return;
        resetCl(cl.id);
        render();
        showToast("Чек-лист сброшен");
      });
    } } }, icon("refresh", 18), "Сбросить чек-лист");
    view.appendChild(h("div", { class: "btn-row-stack build-wrap" },
      resetBtn,
      h("a", { class: "btn btn-soft btn-block", attrs: { href: "#/reporting" }, text: "← К отчётности и календарю" })
    ));
  }

  /* ======================= ЭКРАН: МЕТОДИСТ (УРОКИ · ЗАКОНЫ · ГАЙДЫ) ======================= */

  function segControl(active) {
    var seg = h("div", { class: "seg", attrs: { role: "tablist", "aria-label": "Разделы методиста" } });
    function item(id, label, ic, href) {
      var isActive = active === id;
      return h("a", { class: "seg-btn" + (isActive ? " is-active" : ""), attrs: { href: href, role: "tab", "aria-selected": isActive ? "true" : "false" }, dataset: { seg: id } },
        icon(ic, 17), h("span", { text: label }));
    }
    seg.appendChild(item("lessons", "Уроки", "book", "#/methodist"));
    if (moduleEnabled("laws")) seg.appendChild(item("laws", "Законы", "scale", "#/methodist/laws"));
    seg.appendChild(item("guides", "Гайды", "checkCircle", "#/methodist/guides"));
    return seg;
  }

  /**
   * @contract Экран «Методист» (#/methodist, #/learn, #/laws): сегменты «Уроки» (уроки + квиз),
   *           «Законы» (реестр НПА; скрыт при выключенном модуле laws), «Гайды» (чек-листы, FAQ, визард).
   *           При выключенном модуле methodist — заглушка.
   */
  function viewMethodist(view, segment) {
    if (gateModule(view, "methodist", "Раздел методиста выключен на сервере.")) return;
    if (segment === "laws") {
      if (gateModule(view, "laws", "Реестр НПА выключен на сервере.")) return;
      view.appendChild(segControl("laws"));
      renderLaws(view);
      return;
    }
    if (segment === "guides") {
      view.appendChild(segControl("guides"));
      renderGuides(view);
      return;
    }
    view.appendChild(segControl("lessons"));
    viewLearn(view);
  }

  /** Сегмент «Законы»: реестр НПА с поиском, статусами и ссылкой «Источник» (openExternal). */
  function renderLaws(view) {
    var laws = MAP.laws || [];
    var meta = MAP.meta || {};
    view.appendChild(h("div", { class: "section-head laws-head" },
      h("h2", { class: "section-title", text: "Реестр НПА · на " + fmtRuDate(meta.as_of) }),
      h("span", { class: "eyebrow", text: laws.length + " " + plural(laws.length, ["акт", "акта", "актов"]) })
    ));
    if (meta.disclaimer) view.appendChild(h("div", { class: "disclaimer laws-disclaimer", text: meta.disclaimer }));

    var listWrap = h("div", { class: "law-list", attrs: { "data-law-list": "1" } });
    var metaEl = h("div", { class: "search-meta" });
    var input = h("input", { class: "input", attrs: { type: "search", id: "laws-search", placeholder: "Поиск по названию или номеру", "aria-label": "Поиск по реестру НПА", autocomplete: "off", enterkeyhint: "search", spellcheck: "false" } });
    input.value = state.lawsQuery || "";
    var clearBtn = h("button", { class: "search-clear", attrs: { type: "button", "aria-label": "Очистить поиск" }, on: { click: function () {
      state.lawsQuery = "";
      input.value = "";
      clearBtn.hidden = true;
      renderLawList();
      try { input.focus(); } catch (e) {}
    } } }, icon("close", 18));
    clearBtn.hidden = !state.lawsQuery;
    input.addEventListener("input", function () {
      state.lawsQuery = input.value || "";
      clearBtn.hidden = !state.lawsQuery;
      renderLawList();
    });
    view.appendChild(h("div", { class: "search laws-search" }, icon("search", 20), input, clearBtn));
    view.appendChild(metaEl);
    view.appendChild(listWrap);

    function renderLawList() {
      var q = normText(state.lawsQuery);
      var matched = laws.filter(function (l) {
        if (!q) return true;
        return normText((l.title || "") + " " + (l.number || "") + " " + (l.note || "") + " " + (l.id || "")).indexOf(q) >= 0;
      });
      clear(listWrap);
      metaEl.textContent = q ? ("Найдено: " + matched.length + " из " + laws.length) : ("НПА: " + laws.length);
      if (!matched.length) {
        listWrap.appendChild(h("div", { class: "card empty-card" },
          h("div", { class: "empty-ic" }, icon("search", 26)),
          h("div", { class: "empty-title", text: "Ничего не найдено" }),
          h("p", { class: "empty-text", text: "Попробуйте изменить запрос — например, «152» или «аудит»." }),
          h("button", { class: "btn btn-soft btn-sm", attrs: { type: "button" }, text: "Сбросить поиск", on: { click: function () {
            state.lawsQuery = "";
            input.value = "";
            clearBtn.hidden = true;
            renderLawList();
          } } })
        ));
        return;
      }
      matched.forEach(function (law) {
        var st = lawStatusInfo(law.status);
        listWrap.appendChild(h("div", { class: "law-card", dataset: { lawId: law.id } },
          h("div", { class: "law-top" },
            h("span", { class: "code-chip", text: law.number || law.id }),
            h("span", { class: "chip " + st.cls + " chip-xs", text: st.text }),
            law.date ? h("span", { class: "law-date" }, icon("calendar", 13), h("span", { text: fmtRuDate(law.date) })) : null
          ),
          h("div", { class: "law-title", text: law.title }),
          law.note ? h("p", { class: "law-note", text: law.note }) : null,
          h("div", { class: "law-foot" },
            h("button", { class: "btn btn-soft btn-sm law-src-btn", attrs: { type: "button", "aria-label": "Источник: " + (law.number || law.title) }, on: { click: function () { openExternal(law.url); } } },
              icon("external", 16), h("span", { text: "Источник" })
            )
          )
        ));
      });
    }
    renderLawList();
  }

  /** Сегмент «Гайды»: чек-листы → #/reporting/checklist/<id>, FAQ (#/faq), визард, менеджер. */
  function renderGuides(view) {
    if (moduleEnabled("reporting")) {
      var cls = (MAP.checklists || []).filter(function (c) { return domainEnabled(c.domain); });
      if (cls.length) {
        view.appendChild(h("div", { class: "section-head" },
          h("h2", { class: "section-title", text: "Чек-листы" }),
          h("span", { class: "eyebrow", text: cls.length + " " + plural(cls.length, ["список", "списка", "списков"]) })
        ));
        var list = h("div", { class: "cl-list" });
        cls.forEach(function (c) { list.appendChild(checklistCard(c)); });
        view.appendChild(list);
      }
    }
    view.appendChild(h("div", { class: "section-head guides-head" },
      h("h2", { class: "section-title", text: "Помощник и документы" })
    ));
    var hubs = h("div", { class: "hub-list" });
    hubs.appendChild(hubCard("help", "ic-violet", "Частые вопросы", "Ответы о документах, ЕТК, ОРД, ФРДО, 152-ФЗ, карте требований и менеджере.", "FAQ", "#/faq", { hub: "faq" }));
    if (moduleEnabled("docs")) hubs.appendChild(hubCard("docs", "ic-blue", "Подобрать комплект документов", "Конструктор комплекта: 9–11 вопросов и ZIP с DOCX, schema.svg и README.", "Визард", "#/wizard", { hub: "guide-wizard" }));
    if (moduleEnabled("docs")) hubs.appendChild(hubCard("book", "ic-green", "Каталог документов D01–D11", "Описание, поля и условия включения каждого шаблона.", "D01–D11", "#/catalog", { hub: "guide-catalog" }));
    if (moduleEnabled("manager")) hubs.appendChild(hubCard("users", "ic-amber", "Задать вопрос менеджеру", "Опишите ситуацию и оставьте контакт — ответ придёт в MAX или Telegram.", "Менеджер", "#/manager", { hub: "guide-manager" }));
    view.appendChild(hubs);
    view.appendChild(mapDisclaimer());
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

  /** Пара кнопок «Открыть MAX» / «Открыть Telegram» (ссылки из /leads.bot_links или дефолтные). */
  function botLinkButtons(links, maxClass) {
    return h("div", { class: "btn-row" },
      h("button", { class: "btn " + (maxClass || "btn-dark") + " btn-sm", attrs: { type: "button" }, dataset: { openBot: "max" }, on: { click: function () { openExternal(botUrl("max", links)); } } },
        icon("chat", 17), h("span", { text: "Открыть MAX" })
      ),
      h("button", { class: "btn btn-outline btn-sm", attrs: { type: "button" }, dataset: { openBot: "tg" }, on: { click: function () { openExternal(botUrl("tg", links)); } } },
        icon("send", 17), h("span", { text: "Открыть Telegram" })
      )
    );
  }

  /**
   * @contract Экран «Ещё» (#/more): меню (Менеджер, Чат-боты, Документы на АРМ, Модули сервера — по включённым модулям),
   *           сервер, боты, о программе (v1.1, слоган, B2B·A2A·C2C), тарифы, дисклеймер и сбросы данных на устройстве.
   */
  function viewMore(view) {
    var base = apiBase();
    var bots = D.BOTS || [];
    var info = D.APP_INFO || APP;
    var tariffs = D.TARIFFS || { skus: [], note: "" };
    var meta = MAP.meta || {};

    /* Меню разделов */
    var menu = h("div", { class: "menu-list", dataset: { moreMenu: "1" } });
    function menuRow(ic, icClass, title, sub, hash, key) {
      return h("a", { class: "menu-row", attrs: { href: hash }, dataset: key ? { menu: key } : {} },
        h("span", { class: "menu-ic " + icClass }, icon(ic, 20)),
        h("span", { class: "menu-body" },
          h("span", { class: "menu-title", text: title }),
          h("span", { class: "menu-sub", text: sub })
        ),
        h("span", { class: "menu-go" }, icon("chevronRight", 20))
      );
    }
    if (moduleEnabled("manager")) menu.appendChild(menuRow("users", "ic-amber", "Менеджер", "Задайте вопрос — ответ придёт в MAX или Telegram", "#/manager", "manager"));
    if (moduleEnabled("bots")) menu.appendChild(menuRow("chat", "ic-blue", "Чат-боты", "MAX и Telegram: сборка комплекта, ИИ-помощник, профиль", "#/bots", "bots"));
    if (moduleEnabled("arm")) menu.appendChild(menuRow("desktop", "ic-violet", "Документы на АРМ", "Чек-лист рабочего места и список ваших АРМ", "#/arm", "arm"));
    menu.appendChild(menuRow("server", "ic-green", "Модули сервера", "Что включено на сервере: 12 включаемых модулей", "#/modules", "modules"));
    view.appendChild(menu);

    /* Сервер */
    var checkBtn = h("button", { class: "btn btn-soft btn-sm btn-block", attrs: { type: "button", dataset: { action: "health-check" } }, on: { click: function () {
      pingHealth().then(function (ok) {
        showToast(ok ? "Сервер доступен" : "Сервер недоступен — доступен бот");
      });
    } } }, icon("refresh", 18), "Проверить снова");
    checkBtn.style.marginTop = "12px";
    view.appendChild(h("div", { class: "card mt-12", dataset: { serverCard: "1" } },
      h("h2", { class: "card-title", text: "Сервер" }),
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

    /* Боты (кратко) */
    if (moduleEnabled("bots")) {
      var botsCard = h("div", { class: "card mt-12", attrs: { id: "bots" }, dataset: { botsCard: "1" } },
        h("h2", { class: "card-title", text: "Боты MAX и Telegram" }),
        h("p", { class: "card-sub", text: "Тот же конструктор в мессенджере: комплект приходит файлом в чат, ИИ-помощник отвечает на вопросы, профиль переносится между устройствами." })
      );
      bots.forEach(function (bot) { botsCard.appendChild(botRow(bot)); });
      var moreBots = h("a", { class: "btn btn-outline btn-sm btn-block", attrs: { href: "#/bots" }, text: "Подробнее о ботах" });
      moreBots.style.marginTop = "12px";
      botsCard.appendChild(moreBots);
      view.appendChild(botsCard);
    }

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
    var aboutText = "«" + (MAP.slogan || "Хочешь сделать хорошо — сделай сам!") + "» — B2B: карта требований (152-ФЗ, КИИ-2027, гос отчётность и бухгалтерия, консалтинг и аудит) и комплект документов под инфраструктуру организации. A2A — HTTP API с Bearer-токеном для интеграций и агентов. C2C — перенос профиля между устройствами зашифрованным файлом с одноразовым кодом в ботах.";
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
    var discParts = [];
    if (info.disclaimer) discParts.push(info.disclaimer);
    if (meta.disclaimer && discParts.indexOf(meta.disclaimer) < 0) discParts.push(meta.disclaimer);
    view.appendChild(h("div", { class: "disclaimer", text: discParts.join(" ") }));

    /* Данные на устройстве */
    var dataCard = h("div", { class: "card mt-12 danger-zone", dataset: { dataCard: "1" } },
      h("h2", { class: "card-title", text: "Данные на устройстве" }),
      h("p", { class: "card-sub", text: "Анкета, прогресс обучения, статусы карты, календарь, чек-листы, список АРМ и настройки хранятся только на этом устройстве." }),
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
      h("button", { class: "btn btn-outline btn-block", attrs: { type: "button", dataset: { action: "reset-map" } }, on: { click: function () {
        confirmDialog({
          title: "Сбросить карту и чек-листы?",
          text: "Статусы узлов карты, отметки календаря, чек-листы и список АРМ будут удалены с этого устройства.",
          okLabel: "Сбросить",
          danger: true
        }).then(function (ok) {
          if (!ok) return;
          removeStore(KEYS.map);
          removeStore(KEYS.calendar);
          removeStore(KEYS.checklists);
          removeStore(KEYS.arm);
          state.mapStore = null;
          state.calStore = null;
          state.clStore = null;
          state.armStore = null;
          state.mapDomain = "all";
          state.mapQuery = "";
          state.mapImportant = false;
          state.calFilter = "all";
          showToast("Данные карты и чек-листов сброшены");
          render();
        });
      } } }, icon("map", 18), "Сбросить карту, чек-листы и АРМ"),
      h("button", { class: "btn btn-danger-outline btn-block", attrs: { type: "button", dataset: { action: "delete-all" } }, on: { click: function () {
        confirmDialog({
          title: "Удалить все данные приложения?",
          text: "Будут удалены анкета, прогресс обучения, статусы карты, календарь, чек-листы, список АРМ, настройки и история сборки на этом устройстве. Действие нельзя отменить.",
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
    removeStore(KEYS.map);
    removeStore(KEYS.calendar);
    removeStore(KEYS.checklists);
    removeStore(KEYS.arm);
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
    state.mapStore = null;
    state.calStore = null;
    state.clStore = null;
    state.armStore = null;
    state.mapDomain = "all";
    state.mapQuery = "";
    state.mapImportant = false;
    state.calFilter = "all";
    state.lawsQuery = "";
    state.managerDirty = false;
    resetQuiz();
    showToast("Данные удалены");
    if (location.hash === "#/map" || !location.hash) onRoute();
    else location.hash = "#/map";
  }

  /* ======================= ЭКРАН: МЕНЕДЖЕР ======================= */

  /**
   * @contract Экран «Менеджер» (#/manager): форма (тема, сообщение ≤1000, контакт ≤200, имя, организация) →
   *           POST {API_BASE}/leads (без Bearer, таймаут 20 с, без сохранения в localStorage);
   *           delivered:true → «Заявка передана менеджеру»; delivered:false/ошибка/сеть → карточка «Напишите нам в боте»
   *           с кнопками MAX/TG (ссылки bot_links или дефолтные). Пустые сообщение/контакт не отправляются.
   */
  function viewManager(view) {
    if (gateModule(view, "manager", "Менеджер выключен на сервере.")) return;
    state.managerDirty = false;
    view.appendChild(pageHead("Менеджер", "Задайте вопрос менеджеру — ответ придёт в MAX или Telegram."));
    var resultWrap = h("div", { attrs: { id: "mgr-result" }, dataset: { leadResult: "1" } });

    var topicSel = h("select", { class: "input select", attrs: { id: "mgr-topic", name: "topic" } },
      LEAD_TOPICS.map(function (t) { return h("option", { attrs: { value: t }, text: t }); })
    );
    var messageInput = h("textarea", { class: "input textarea", attrs: { id: "mgr-message", name: "message", maxlength: "1000", rows: "5", placeholder: "Коротко опишите ситуацию или вопрос", "aria-describedby": "mgr-msg-message mgr-count" } });
    var messageMsg = h("div", { class: "field-msg", attrs: { id: "mgr-msg-message", "aria-live": "polite" } });
    var countEl = h("div", { class: "field-hint", attrs: { id: "mgr-count" }, text: "0 / 1000" });
    messageInput.addEventListener("input", function () {
      state.managerDirty = true;
      countEl.textContent = String(messageInput.value.length) + " / 1000";
      if (String(messageInput.value || "").trim()) setFieldMsg(messageInput, messageMsg, null, false);
    });
    var contactInput = h("input", { class: "input", attrs: { id: "mgr-contact", name: "contact", type: "text", maxlength: "200", placeholder: "телефон, e-mail или @ник", autocomplete: "off", spellcheck: "false", "aria-describedby": "mgr-msg-contact" } });
    var contactMsg = h("div", { class: "field-msg", attrs: { id: "mgr-msg-contact", "aria-live": "polite" } });
    contactInput.addEventListener("input", function () {
      state.managerDirty = true;
      if (String(contactInput.value || "").trim()) setFieldMsg(contactInput, contactMsg, null, false);
    });
    var nameInput = h("input", { class: "input", attrs: { id: "mgr-name", name: "name", type: "text", maxlength: "100", placeholder: "Необязательно", autocomplete: "name", spellcheck: "false" } });
    var orgInput = h("input", { class: "input", attrs: { id: "mgr-org", name: "org", type: "text", maxlength: "200", placeholder: "Необязательно", autocomplete: "organization", spellcheck: "false" } });
    nameInput.addEventListener("input", function () { state.managerDirty = true; });
    orgInput.addEventListener("input", function () { state.managerDirty = true; });

    var submitBtn = h("button", { class: "btn btn-primary btn-lg btn-block", attrs: { type: "submit", id: "mgr-submit", dataset: { action: "lead-send" } } },
      icon("send", 19), h("span", { text: "Отправить" })
    );

    var form = h("form", { class: "card", attrs: { id: "mgr-form", novalidate: "novalidate", "aria-labelledby": "mgr-form-title" }, dataset: { leadForm: "1" } },
      h("h2", { class: "card-title", attrs: { id: "mgr-form-title" }, text: "Заявка менеджеру" }),
      h("p", { class: "card-sub", text: "Задайте вопрос менеджеру — ответ придёт в MAX или Telegram (или на указанный контакт)." }),
      h("div", { class: "field" },
        h("label", { class: "label", attrs: { for: "mgr-topic" }, text: "Тема" }),
        topicSel
      ),
      h("div", { class: "field" },
        h("label", { class: "label", attrs: { for: "mgr-message" } }, "Сообщение", h("span", { class: "label-req", text: "*" })),
        messageInput,
        h("div", { class: "field-foot" }, countEl, messageMsg)
      ),
      h("div", { class: "field" },
        h("label", { class: "label", attrs: { for: "mgr-contact" } }, "Контакт для ответа", h("span", { class: "label-req", text: "*" })),
        contactInput,
        contactMsg
      ),
      h("div", { class: "field" },
        h("label", { class: "label", attrs: { for: "mgr-name" }, text: "Имя" }),
        nameInput
      ),
      h("div", { class: "field" },
        h("label", { class: "label", attrs: { for: "mgr-org" }, text: "Организация" }),
        orgInput
      ),
      h("p", { class: "form-note", text: "Контакт передаётся менеджеру только для ответа и не сохраняется в базе. Не указывайте паспорт, СНИЛС и другие персональные данные — достаточно контакта для ответа." }),
      h("div", { class: "build-wrap" }, submitBtn)
    );

    function setBusy(busy) {
      state.managerSending = busy;
      submitBtn.disabled = busy;
      clear(submitBtn);
      if (busy) {
        submitBtn.appendChild(h("span", { class: "spinner" }));
        submitBtn.appendChild(h("span", { text: "Отправляем…" }));
      } else {
        submitBtn.appendChild(icon("send", 19));
        submitBtn.appendChild(h("span", { text: "Отправить" }));
      }
    }

    function showOutcome(kind, data, note) {
      clear(resultWrap);
      var links = (data && data.bot_links) ? data.bot_links : null;
      var againBtn = h("button", { class: "btn btn-outline btn-sm btn-block", attrs: { type: "button", dataset: { leadAgain: "1" } }, on: { click: function () {
        clear(resultWrap);
        form.hidden = false;
        state.managerDirty = false;
        try { messageInput.focus(); } catch (e) {}
      } } }, icon("edit", 17), h("span", { text: kind === "delivered" ? "Отправить ещё одну заявку" : "Заполнить форму снова" }));
      if (kind === "delivered") {
        resultWrap.appendChild(h("div", { class: "card lead-result is-ok", attrs: { role: "status" }, dataset: { leadOutcome: "delivered" } },
          h("div", { class: "lead-result-ic" }, icon("checkCircle", 28)),
          h("h2", { class: "card-title", text: "Заявка передана менеджеру" }),
          h("p", { class: "card-sub", text: "Менеджер свяжется с вами по указанному контакту. Если удобнее — напишите нам в боте: там доступен ИИ-помощник." }),
          h("div", { class: "lead-result-actions" }, botLinkButtons(links), againBtn)
        ));
        form.hidden = true;
      } else {
        resultWrap.appendChild(h("div", { class: "card lead-result is-warn", attrs: { role: "status" }, dataset: { leadOutcome: "bot" } },
          h("div", { class: "lead-result-ic is-warn" }, icon("chat", 28)),
          h("h2", { class: "card-title", text: "Напишите нам в боте" }),
          h("p", { class: "card-sub", text: note || "Заявка не ушла на сервер — напишите нам в боте MAX или Telegram: там же доступен ИИ-помощник и сборка комплекта." }),
          h("div", { class: "lead-result-actions" }, botLinkButtons(links), againBtn)
        ));
      }
      try { resultWrap.scrollIntoView({ behavior: "smooth", block: "center" }); } catch (e) {}
    }

    function submitLead() {
      if (state.managerSending) return;
      if (!moduleEnabled("manager")) { showOutcome("bot", null, "Менеджер выключен на сервере — напишите нам в боте MAX или Telegram."); return; }
      state.managerDirty = true;
      var message = String(messageInput.value || "").trim();
      var contact = String(contactInput.value || "").trim();
      var ok = true;
      var firstBad = null;
      if (!message) {
        setFieldMsg(messageInput, messageMsg, { level: "error", msg: "Опишите вопрос — хотя бы пару слов." }, true);
        ok = false;
        firstBad = firstBad || messageInput;
      } else if (message.length > 1000) {
        setFieldMsg(messageInput, messageMsg, { level: "error", msg: "Не более 1000 символов." }, true);
        ok = false;
        firstBad = firstBad || messageInput;
      } else {
        setFieldMsg(messageInput, messageMsg, null, false);
      }
      if (!contact) {
        setFieldMsg(contactInput, contactMsg, { level: "error", msg: "Укажите контакт — телефон, e-mail или @ник, куда ответить." }, true);
        ok = false;
        firstBad = firstBad || contactInput;
      } else if (contact.length > 200) {
        setFieldMsg(contactInput, contactMsg, { level: "error", msg: "Не более 200 символов." }, true);
        ok = false;
        firstBad = firstBad || contactInput;
      } else {
        setFieldMsg(contactInput, contactMsg, null, false);
      }
      if (!ok) {
        if (firstBad) { try { firstBad.focus(); } catch (e) {} }
        showToast("Проверьте выделенные поля");
        return;
      }
      var base = apiBase();
      if (!base) {
        showOutcome("bot", null, "Адрес сервера не настроен — напишите нам в боте MAX или Telegram.");
        return;
      }
      var payload = { topic: topicSel.value || LEAD_TOPICS[0], message: message.slice(0, 1000), contact: contact.slice(0, 200) };
      var name = String(nameInput.value || "").trim();
      var org = String(orgInput.value || "").trim();
      if (name) payload.name = name.slice(0, 100);
      if (org) payload.org = org.slice(0, 200);
      setBusy(true);
      var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
      var timedOut = false;
      var timer = setTimeout(function () {
        timedOut = true;
        if (ctrl) { try { ctrl.abort(); } catch (e) {} }
      }, LEAD_TIMEOUT_MS);
      var opts = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload), cache: "no-store" };
      if (ctrl) opts.signal = ctrl.signal;
      fetch(base + "/leads", opts).then(function (resp) {
        return resp.text().then(function (txt) {
          var data = null;
          try { data = txt ? JSON.parse(txt) : null; } catch (e) { data = null; }
          return { status: resp.status, ok: !!resp.ok, data: data, net: false };
        }, function () {
          return { status: resp.status, ok: !!resp.ok, data: null, net: false };
        });
      }, function () {
        return { status: 0, ok: false, data: null, net: true };
      }).then(function (res) {
        clearTimeout(timer);
        setBusy(false);
        if (res.status === 200 || res.status === 201) {
          if (res.data && res.data.ok === true && res.data.delivered === true) { showOutcome("delivered", res.data); return; }
          if (res.data && res.data.ok === true && res.data.delivered === false) { showOutcome("bot", res.data); return; }
        }
        if (res.status === 413) {
          setFieldMsg(messageInput, messageMsg, { level: "error", msg: "Сообщение слишком длинное — сократите до 1000 символов." }, true);
          try { messageInput.focus(); } catch (e) {}
          return;
        }
        if (res.status === 400) {
          setFieldMsg(messageInput, messageMsg, { level: "error", msg: "Сервер не принял заявку — проверьте тему и текст сообщения." }, true);
          try { messageInput.focus(); } catch (e) {}
          return;
        }
        if (res.status === 429) { showOutcome("bot", res.data, "Слишком много заявок подряд. Попробуйте позже или напишите нам в боте MAX или Telegram."); return; }
        if (res.status === 503) { showOutcome("bot", res.data, "Менеджер временно недоступен — напишите нам в боте MAX или Telegram."); return; }
        if (res.net) {
          showOutcome("bot", null, timedOut ? "Сервер не ответил вовремя — напишите нам в боте MAX или Telegram." : "Нет связи с сервером — напишите нам в боте MAX или Telegram.");
          return;
        }
        showOutcome("bot", res.data);
      });
    }

    form.addEventListener("submit", function (e) { e.preventDefault(); submitLead(); });
    view.appendChild(resultWrap);
    view.appendChild(form);
    view.appendChild(h("div", { class: "callout callout-info" }, icon("lock", 18),
      h("span", { text: "Контакт передаётся менеджеру только для ответа и не сохраняется в базе. Текст заявки не сохраняется на устройстве." })
    ));
  }

  /* ======================= ЭКРАН: ЧАТ-БОТЫ ======================= */

  /**
   * @contract Экран «Чат-боты» (#/bots): карточки MAX @se15235291_bot и Telegram @Frdogarantbot
   *           (сборка комплекта, ИИ-помощник, профиль) с кнопками «Открыть в MAX» / «Открыть в Telegram».
   */
  function viewBots(view) {
    if (gateModule(view, "bots", "Чат-боты выключены на сервере.")) return;
    view.appendChild(pageHead("Чат-боты", "Тот же конструктор и помощник в мессенджерах MAX и Telegram."));
    var defs = [
      { id: "max", name: "MAX", handle: "@se15235291_bot", ic: "chat", icClass: "max", btnClass: "btn-dark", btnText: "Открыть в MAX" },
      { id: "tg", name: "Telegram", handle: "@Frdogarantbot", ic: "send", icClass: "tg", btnClass: "btn-primary", btnText: "Открыть в Telegram" }
    ];
    defs.forEach(function (def) {
      var bot = findBot(def.id);
      var url = botUrl(def.id);
      var bullets = ["Сборка комплекта: ответьте на вопросы — бот пришлёт ZIP-архив файлом в чат"];
      if (moduleEnabled("ai")) bullets.push("ИИ-помощник: ответы о документах, ЕТК, ОРД, ФРДО, 152-ФЗ и КИИ");
      if (moduleEnabled("profile")) bullets.push("Профиль: сохранить, экспортировать и перенести анкету на другое устройство");
      bullets.push("Связь с менеджером: вопрос или заявка — ответ придёт в чат");
      view.appendChild(h("div", { class: "bot-card", dataset: { botCard: def.id } },
        h("div", { class: "bot-card-head" },
          h("span", { class: "bot-card-ic " + def.icClass }, icon(def.ic, 24)),
          h("span", { class: "bot-card-id" },
            h("span", { class: "bot-card-name", text: def.name }),
            h("span", { class: "bot-card-handle", text: bot && bot.handle ? bot.handle : def.handle })
          )
        ),
        h("ul", { class: "bot-card-list" }, bullets.map(function (b) { return h("li", { text: b }); })),
        h("button", { class: "btn " + def.btnClass + " btn-block bot-card-btn", attrs: { type: "button" }, dataset: { openBot: def.id }, on: { click: function () { openExternal(url); } } },
          icon(def.ic, 18), h("span", { text: def.btnText })
        )
      ));
    });
    view.appendChild(h("div", { class: "callout callout-tip" }, icon("lock", 18),
      h("span", { text: "Боты не просят паспорт, СНИЛС и сканы документов: в чат приходит только архив и текст. Контакт для ответа менеджеру не сохраняется в базе." })
    ));
  }

  /* ======================= ЭКРАН: ДОКУМЕНТЫ НА АРМ ======================= */

  /**
   * @contract Экран «Документы на АРМ» (#/arm): (a) чек-лист из 10 пунктов «что должно быть на каждом АРМ»
   *           с переходами к каталогу D01/D02/D03/D04/D07/D11; (b) «Мои АРМ» — локальный список рабочих мест
   *           (имя ПК, ОС, СЗИ, инв. номер, заметка) в garant.arm.v1 (только технические данные, без ПДн).
   */
  function viewArm(view) {
    if (gateModule(view, "arm", "Раздел «Документы на АРМ» выключен на сервере.")) return;
    var store = getArmStore();
    view.appendChild(pageHead("Документы на АРМ", "Что должно быть на каждом рабочем месте, и список ваших АРМ. Всё хранится только на этом устройстве."));

    /* (a) Чек-лист рабочего места */
    var total = ARM_CHECKLIST.length;
    var doneCount = 0;
    ARM_CHECKLIST.forEach(function (it) { if (store.checklist[it.id] === true) doneCount += 1; });
    var pct = total ? Math.round(doneCount / total * 100) : 0;
    var barFill = h("div", { class: "bar-fill" });
    barFill.style.width = pct + "%";
    var progLabel = h("span", { class: "progress-num", attrs: { "data-arm-label": "1" }, text: "Готово " + doneCount + " из " + total });
    var checkCard = h("div", { class: "card", dataset: { armChecklist: "1" } },
      h("div", { class: "progress-top" },
        h("h2", { class: "card-title", text: "Что должно быть на каждом АРМ" }),
        progLabel
      ),
      h("div", { class: "bar bar-lg arm-bar" }, barFill),
      h("p", { class: "card-sub", text: "Отмечайте пункты, которые уже есть в папке с приказом на рабочем месте." })
    );
    var checkList = h("div", { class: "cl-items arm-checks" });
    ARM_CHECKLIST.forEach(function (it) {
      var on = store.checklist[it.id] === true;
      var cb = h("input", { attrs: { type: "checkbox", "data-arm-check": it.id, "aria-label": it.text }, checked: on });
      var docsBox = null;
      if (it.docs && it.docs.length) {
        docsBox = h("span", { class: "arm-docs" });
        it.docs.forEach(function (code) {
          var doc = D.findDoc ? D.findDoc(code) : null;
          docsBox.appendChild(h("a", { class: "doc-link", attrs: { href: moduleEnabled("docs") ? ("#/catalog/" + code) : "#/documents", title: doc ? doc.title : code }, text: code }));
        });
      }
      var row = h("label", { class: "cl-item arm-item" + (on ? " is-done" : ""), dataset: { armItem: it.id } },
        cb,
        h("span", { class: "arm-item-body" },
          h("span", { class: "cl-text", text: it.text }),
          docsBox
        )
      );
      cb.addEventListener("change", function () {
        var s = getArmStore();
        if (cb.checked) s.checklist[it.id] = true;
        else delete s.checklist[it.id];
        saveArmStore();
        row.classList.toggle("is-done", !!cb.checked);
        var c = 0;
        ARM_CHECKLIST.forEach(function (x) { if (getArmStore().checklist[x.id] === true) c += 1; });
        progLabel.textContent = "Готово " + c + " из " + total;
        barFill.style.width = (total ? Math.round(c / total * 100) : 0) + "%";
      });
      checkList.appendChild(row);
    });
    checkCard.appendChild(checkList);
    view.appendChild(checkCard);

    /* (b) Мои АРМ */
    var wsCard = h("div", { class: "card mt-12", dataset: { armWorkstations: "1" } },
      h("h2", { class: "card-title", text: "Мои АРМ" }),
      h("p", { class: "card-sub", text: "Локальный список рабочих мест: имя ПК, ОС, СЗИ, инвентарный номер и заметка. Помогает подобрать протокол ЕТК: D03 — Windows, D11 — Linux / Astra Linux." })
    );
    wsCard.appendChild(h("div", { class: "callout callout-info" }, icon("lock", 18),
      h("span", { text: "Только технические данные. Не указывайте ФИО, паспорта, СНИЛС и другую персональную информацию — список остаётся на этом устройстве." })
    ));

    var wsName = h("input", { class: "input", attrs: { id: "ws-name", type: "text", maxlength: "100", placeholder: "Например: PC-01 · бухгалтерия", autocomplete: "off", spellcheck: "false" } });
    var wsNameMsg = h("div", { class: "field-msg", attrs: { id: "ws-msg-name", "aria-live": "polite" } });
    wsName.addEventListener("input", function () {
      if (String(wsName.value || "").trim()) setFieldMsg(wsName, wsNameMsg, null, false);
    });
    var wsOs = h("select", { class: "input select", attrs: { id: "ws-os" } },
      Object.keys(ARM_OS).map(function (k) { return h("option", { attrs: { value: k }, text: ARM_OS[k] }); })
    );
    var wsInv = h("input", { class: "input", attrs: { id: "ws-inv", type: "text", maxlength: "60", placeholder: "Например: 001-АРМ-07", autocomplete: "off", spellcheck: "false" } });
    var wsNote = h("input", { class: "input", attrs: { id: "ws-note", type: "text", maxlength: "200", placeholder: "Например: 1С, принтер, интернет", autocomplete: "off", spellcheck: "false" } });

    var sziBoxes = [];
    var sziRow = h("div", { class: "checks-row" });
    ["secretnet", "vipnet", "cryptopro", "none"].forEach(function (k) {
      var cb = h("input", { attrs: { type: "checkbox", "data-ws-szi": k, value: k } });
      sziBoxes.push(cb);
      sziRow.appendChild(h("label", { class: "chk-inline" }, cb, h("span", { text: ARM_SZI[k] })));
    });
    function onSziChange(which) {
      var noneCb = null;
      for (var i = 0; i < sziBoxes.length; i++) if (sziBoxes[i].value === "none") noneCb = sziBoxes[i];
      if (which.value === "none" && which.checked) {
        for (var j = 0; j < sziBoxes.length; j++) if (sziBoxes[j] !== noneCb) sziBoxes[j].checked = false;
      } else if (which.value !== "none" && which.checked && noneCb) {
        noneCb.checked = false;
      }
    }
    sziBoxes.forEach(function (cb) { cb.addEventListener("change", function () { onSziChange(cb); }); });

    var wsAddBtn = h("button", { class: "btn btn-primary btn-block", attrs: { type: "button", id: "ws-add", dataset: { action: "arm-add" } }, on: { click: function () { addWs(); } } },
      icon("check", 18), h("span", { text: "Добавить АРМ" })
    );

    wsCard.appendChild(h("div", { class: "field" },
      h("label", { class: "label", attrs: { for: "ws-name" } }, "Имя ПК", h("span", { class: "label-req", text: "*" })),
      wsName, wsNameMsg
    ));
    wsCard.appendChild(h("div", { class: "field" },
      h("label", { class: "label", attrs: { for: "ws-os" }, text: "Операционная система" }),
      wsOs
    ));
    wsCard.appendChild(h("div", { class: "field" },
      h("label", { class: "label", text: "Средства защиты информации (СЗИ)" }),
      sziRow
    ));
    wsCard.appendChild(h("div", { class: "field" },
      h("label", { class: "label", attrs: { for: "ws-inv" }, text: "Инвентарный номер" }),
      wsInv
    ));
    wsCard.appendChild(h("div", { class: "field" },
      h("label", { class: "label", attrs: { for: "ws-note" }, text: "Заметка" }),
      wsNote
    ));
    wsCard.appendChild(h("div", { class: "build-wrap" }, wsAddBtn));

    var wsCount = h("div", { class: "search-meta", attrs: { "data-ws-count": "1" } });
    var wsList = h("div", { class: "ws-list", attrs: { "data-ws-list": "1" } });
    wsCard.appendChild(wsCount);
    wsCard.appendChild(wsList);

    function renderWsList() {
      var s = getArmStore();
      clear(wsList);
      wsCount.textContent = "АРМ в списке: " + s.workstations.length;
      if (!s.workstations.length) {
        wsList.appendChild(h("p", { class: "card-sub", text: "Список пока пуст. Добавьте первое рабочее место — например, «PC-01 · бухгалтерия»." }));
        return;
      }
      s.workstations.forEach(function (w) {
        var chips = h("div", { class: "ws-chips" }, h("span", { class: "chip chip-blue chip-xs", text: ARM_OS[w.os] || "Другое" }));
        if (w.szi && w.szi.length) {
          w.szi.forEach(function (k) { chips.appendChild(h("span", { class: "chip chip-muted chip-xs", text: ARM_SZI[k] || k })); });
        } else {
          chips.appendChild(h("span", { class: "chip chip-muted chip-xs", text: "СЗИ не указаны" }));
        }
        if (w.inv) chips.appendChild(h("span", { class: "chip chip-muted chip-xs", text: "Инв. № " + w.inv }));
        wsList.appendChild(h("div", { class: "ws-card", dataset: { wsId: w.id } },
          h("div", { class: "ws-head" },
            h("span", { class: "ws-name", text: w.name }),
            h("button", { class: "ws-del", attrs: { type: "button", "aria-label": "Удалить АРМ: " + w.name }, on: { click: function () {
              confirmDialog({
                title: "Удалить АРМ?",
                text: "«" + w.name + "» будет удалён из списка на этом устройстве.",
                okLabel: "Удалить",
                danger: true
              }).then(function (ok) {
                if (!ok) return;
                var st = getArmStore();
                for (var i = 0; i < st.workstations.length; i++) {
                  if (st.workstations[i].id === w.id) { st.workstations.splice(i, 1); break; }
                }
                saveArmStore();
                renderWsList();
                showToast("АРМ удалён");
              });
            } } }, icon("trash", 18))
          ),
          chips,
          w.note ? h("p", { class: "ws-note", text: w.note }) : null
        ));
      });
    }

    function addWs() {
      var name = String(wsName.value || "").trim();
      if (!name) {
        setFieldMsg(wsName, wsNameMsg, { level: "error", msg: "Укажите имя ПК, например «PC-01 · бухгалтерия»." }, true);
        try { wsName.focus(); } catch (e) {}
        return;
      }
      setFieldMsg(wsName, wsNameMsg, null, false);
      var s = getArmStore();
      if (s.workstations.length >= 50) { showToast("Список АРМ переполнен (максимум 50)"); return; }
      var sziList = [];
      for (var i = 0; i < sziBoxes.length; i++) if (sziBoxes[i].checked) sziList.push(sziBoxes[i].value);
      if (sziList.indexOf("none") >= 0) sziList = ["none"];
      s.workstations.push({
        id: "ws-" + Date.now() + "-" + s.workstations.length,
        name: name.slice(0, 100),
        os: ARM_OS[wsOs.value] ? wsOs.value : "other",
        szi: sziList,
        inv: String(wsInv.value || "").trim().slice(0, 60),
        note: String(wsNote.value || "").trim().slice(0, 200),
        addedAt: nowIso()
      });
      saveArmStore();
      wsName.value = "";
      wsInv.value = "";
      wsNote.value = "";
      wsOs.value = "win";
      for (var j = 0; j < sziBoxes.length; j++) sziBoxes[j].checked = false;
      renderWsList();
      showToast("АРМ добавлен");
    }

    renderWsList();
    view.appendChild(wsCard);
    view.appendChild(mapDisclaimer());
  }

  /* ======================= ЭКРАН: МОДУЛИ СЕРВЕРА ======================= */

  function modulesFallbackList() {
    return MODULES_META.map(function (m) { return { id: m.id, title: m.title, description: m.description, enabled: true }; });
  }

  /**
   * @contract Экран «Модули сервера» (#/modules): список модулей из GET /modules (id, название, описание, чип вкл/выкл),
   *           слоган и дата; офлайн — «Сервер недоступен, показаны все модули.» и все 12 модулей включены.
   */
  function viewModules(view) {
    view.appendChild(pageHead("Модули сервера", "Включаются на сервере переменной GARANT_MODULES. Выключенный модуль скрывает раздел в приложении; офлайн доступны все разделы."));
    var refreshBtn = h("button", { class: "btn btn-soft btn-sm", attrs: { type: "button", dataset: { action: "modules-refresh" } }, on: { click: function () {
      refreshModules(true);
      render();
    } } }, icon("refresh", 17), h("span", { text: "Обновить" }));
    if (state.modulesLoading) {
      view.appendChild(h("div", { class: "card modules-loading", dataset: { modulesLoading: "1" } },
        h("span", { class: "spinner spinner-dark" }),
        h("span", { text: "Запрашиваем модули сервера…" })
      ));
      return;
    }
    var list = (state.modulesList && state.modulesList.length) ? state.modulesList : null;
    var offline = !list;
    var meta = state.modulesMeta || { slogan: String(MAP.slogan || ""), as_of: String((MAP.meta && MAP.meta.as_of) || "") };
    var items = list || modulesFallbackList();
    var enabledCount = 0;
    items.forEach(function (m) { if (m.enabled !== false) enabledCount += 1; });
    if (offline) {
      view.appendChild(h("div", { class: "callout callout-warn", attrs: { "data-modules-offline": "1" } }, icon("alert", 18),
        h("span", { text: "Сервер недоступен, показаны все модули." })
      ));
    } else {
      view.appendChild(h("div", { class: "card card-tight mod-summary", dataset: { modulesSummary: "1" } },
        h("div", { class: "progress-top" },
          h("span", { class: "card-title", text: "Включено " + enabledCount + " из " + items.length }),
          h("span", { class: "chip chip-ok" }, h("span", { class: "chip-dot" }), h("span", { text: "сервер на связи" }))
        ),
        meta.slogan ? h("p", { class: "card-sub", text: meta.slogan }) : null,
        h("p", { class: "card-sub", text: "Данные сервера на " + fmtRuDate(meta.as_of) + " · API: " + (apiBase() || "не настроен") })
      ));
    }
    var listBox = h("div", { class: "mod-list" });
    items.forEach(function (m) {
      var on = m.enabled !== false;
      listBox.appendChild(h("div", { class: "mod-card" + (on ? "" : " is-off"), dataset: { moduleId: m.id, moduleEnabled: on ? "1" : "0" } },
        h("span", { class: "mod-ic " + (on ? "is-on" : "is-off") }, icon(on ? "checkCircle" : "lock", 19)),
        h("div", { class: "mod-body" },
          h("div", { class: "mod-title" }, h("span", { text: m.title || m.id }), h("span", { class: "mod-id", text: m.id })),
          m.description ? h("div", { class: "mod-desc", text: m.description }) : null
        ),
        h("span", { class: "chip " + (on ? "chip-ok" : "chip-muted") + " chip-xs", text: on ? "включён" : "выключен" })
      ));
    });
    view.appendChild(listBox);
    var foot = h("div", { class: "modules-foot" }, refreshBtn);
    foot.style.marginTop = "12px";
    view.appendChild(foot);
    view.appendChild(h("div", { class: "callout callout-tip" }, icon("info", 18),
      h("span", { text: "Выключенные модули скрывают разделы: map — карта и домен 152-ФЗ, kii / audit / reporting — свои домены и экраны, docs — визард и каталог, methodist — уроки и законы, manager — менеджер, bots — чат-боты, arm — документы на АРМ." })
    ));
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
    if (phase === "consent") { navigate("#/documents"); return; }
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
    refreshModules(false);
    onRoute();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
