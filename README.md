# garant-mvp — конструктор документов (MAX + Telegram)

Сервис GARANT MVP: MAX-бот и Telegram-бот (long polling) + локальный HTTP-API на `127.0.0.1:8106`.
Реализовано (B1–B8): `/start` → согласие → ИНН (api-fns / ручной ввод) → анкета 152-ФЗ →
профиль клиента (экспорт/импорт с кодом, TTL) → сборка комплекта DOCX из `templates_clean`
(8 шаблонов D01–D08 + `schema.svg` + `README.txt`) → одноразовая ссылка `/d/{token}` на ZIP (TTL 15 мин)
→ SVG-схема инфраструктуры (детерминированная + опц. LLM-улучшайзер компоновки).
Вне ядра: PDF, CRM/парсер переписок, биллинг/эквайринг, ЕСИА/ЭЦП, облачный OCR.

## Запуск локально

```powershell
python -m venv venv; .\venv\Scripts\Activate.ps1; pip install -r deploy\requirements-dev.txt
Copy-Item .env.example .env    # заполнить токены (в git не входит)
python -m app.run_bots         # боты MAX+Telegram (polling)
python -m uvicorn app.main:app --host 127.0.0.1 --port 8106 --no-access-log   # API
```

Проверки:

```powershell
python -m compileall -q app
python -m flake8 --max-line-length=120 app
python -m pytest -q
curl.exe -s http://127.0.0.1:8106/healthz
curl.exe -s http://127.0.0.1:8106/readyz
```

## HTTP-API (`127.0.0.1:8106`)

| Метод | Путь | Назначение | Авторизация |
|---|---|---|---|
| GET | `/healthz`, `/readyz` | liveness / готовность (без БД и секретов) | нет |
| POST | `/webhook/max` | вебхук MAX; секрет — заголовок `X-Max-Secret` (легаси `/webhook/max/{secret}` поддержан) | секрет вебхука |
| GET | `/d/{token}` | одноразовая отдача ZIP комплекта (TTL 15 мин, атомарный claim) | нет (capability URL) |
| GET | `/e/{token}` | одноразовая отдача зашифрованного файла профиля `garant-profile/2` (ссылка из чата, TTL `EXPORT_TTL_S`=900 с, атомарный claim, `no-store`) | нет (capability URL) |
| GET | `/legal/notice`, `/legal/policy` (`/policy`), `/legal/consent` | уведомление о нехранении ПДн, краткая политика, текст согласия `consent_v2` (из `legal/`) | нет |
| GET | `/profile/{client_id}` | карточка профиля без ПДн | Bearer `API_TOKEN` |
| GET | `/profile/{client_id}/export` | зашифрованный файл профиля `garant-profile/2` | Bearer `API_TOKEN` |
| POST | `/profile/import` | приём файла (≤64 КБ, иначе 413) → тикет импорта | Bearer `API_TOKEN` |
| POST | `/profile/{client_id}/apply-import` | проверка кода и применение (chat_ref только серверный) | Bearer `API_TOKEN` |
| POST | `/profile/{client_id}/delete` | удаление профиля (`confirm: true`) | Bearer `API_TOKEN` |
| POST | `/documents/build` | сборка комплекта по `client_id`/`session_id` | Bearer `API_TOKEN` |
| POST | `/documents/build-direct` | сборка ZIP по произвольным JSON `org`/`answers` (для APK), без записи в БД | Bearer `API_TOKEN` |
| GET | `/documents/schema.svg` | SVG-схема инфраструктуры (`session_id`/`client_id`) | Bearer `API_TOKEN` |

`API_TOKEN` (ENV): если задан — все `/profile/*` и `/documents/*` требуют `Authorization: Bearer <token>`
(`hmac.compare_digest`), иначе 401. Пусто в dev — эндпоинты открыты (WARNING в лог). В prod `API_TOKEN`
обязателен (≥16 символов), `/docs` и `/openapi.json` отключены. Ссылки `/d/{token}` и `/e/{token}` —
capability URL без Bearer (одноразовые, с TTL), поэтому их можно открывать в браузере из чата.

## Сборка комплекта из приложения (build-direct)

Android-приложение (WebView, `https://appassets.androidplatform.net`) вызывает API через nginx
(`/garant-api/` → `127.0.0.1:8106/`). Эндпоинт `POST /documents/build-direct` собирает комплект
**по переданным JSON-данным**, без профиля/сессии в БД: `docset.codes_for(org_type, os)` → рендер
DOCX → детерминированная `schema.svg` → ZIP (DOCX + `README.txt` + `schema.svg`) в памяти.
**В БД ничего не пишется** (ни `builds`, ни `audit`), файлы на диск не кладутся, одноразовая
ссылка `/d/{token}` не создаётся — ZIP отдаётся телом ответа. В логи попадают только счётчики,
коды документов и `subject="direct"` (без реквизитов, названия организации и e-mail).

Тело запроса (≤16 КБ, JSON): `{"org": {...}, "answers": {...}}`. Поля проходят allowlist:

- `org`: `name_full`, `name_short`, `inn`, `ogrn`, `kpp`, `address`, `city`, `region`;
- `answers`: `org_type`, `arm_count`, `arm_purpose`, `os`, `szi`, `szi_replace`,
  `fstek_license`, `fstek_number`, `uz_level`, `frdo`, `email_kp`.

Значения — только строки/числа (≤200 символов); пустые строки и маркеры `-`, `__ephemeral__`,
`пропустить` считаются отсутствием; неизвестные ключи молча отбрасываются.

```bash
curl -sS -X POST "https://gas.45.39.60.127.sslip.io/garant-api/documents/build-direct" \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"org":{"name_full":"ООО Ромашка","name_short":"ООО Ромашка","inn":"7700000000"},
       "answers":{"org_type":"school","arm_count":"6_20","arm_purpose":"education","os":"win10"}}' \
  -D headers.txt -o garant-docs.zip
```

Успех (200): `Content-Type: application/zip`, `Content-Disposition: attachment; filename="garant-docs-<slug>-<YYYYMMDD>.zip"`,
`Cache-Control: no-store` и заголовки `X-Garant-Documents: <n>`, `X-Garant-Codes: D01,D02,...`,
`X-Garant-Warnings: <коды через запятую; может быть пустым>`, `X-Garant-Has-Schema: 1|0`
(только ASCII). Ошибки: 400 `{"ok":false,"reason":"invalid_json"|"invalid_body"}`,
413 `{"ok":false,"reason":"too_big"}`, 422 `{"ok":false,"reason":"build_failed","missing":[...]}`
(как `/documents/build`), 401 без/неверный Bearer, 503 `{"ok":false,"reason":"busy"|"docgen_unavailable"}`.
Одновременно выполняются не более 3 сборок (семафор), ожидание до 15 с → при перегрузке 503 `busy`.

CORS (`app/main.py`, `CORSMiddleware`): `allow_origins=["*"]`, `allow_methods=["GET","POST","OPTIONS"]`,
`allow_headers=["Authorization","Content-Type"]`, `allow_credentials=False`, `max_age=600` — нужен для
запросов из WebView (`Origin: https://appassets.androidplatform.net`) и локальной отладки в браузере.
Bearer-токен — `API_TOKEN` из `.env`/`ENV`, в APK вшивается в `js/config.js` при сборке (`tools/build_web.py`).

## Команды в чате (MAX и Telegram — один код `channels/channel_flow.py`)

`/start`, `/reset`, `/profile`, `/profile_export`, `/profile_import`, `/delete_profile`.
При первом входе `/start` показывает приветствие с уведомлением о нехранении ПДн (3 строки, `legal/notice.md`)
и текст согласия `consent_v2` (882 знака, `legal/consent_v2.md`; версия фиксируется в `consents.version`).
Экспорт выдаёт одноразовый код в чате и одноразовую ссылку `/e/{token}` (15 минут, без Bearer);
импорт принимает JSON-текстом, показывает diff и требует подтверждения; при конфликте чужого профиля —
явное «привязать?» (старый профиль чата отвязывается и остаётся историей).

### Кнопки и ИИ-помощник (MAX и Telegram)

- Меню (после согласия/`/start`): `📝 Подготовить комплект` (`m:fill`), `👤 Мой профиль` (`m:profile`),
  `❓ Спросить ИИ` (`m:ai`), `📦 Что входит в комплект` (`m:what`), `📞 Связаться` (`m:contact`);
  у вернувшегося клиента — `Продолжить/Обновить/Заново`. Вопросы `choice` рендерятся кнопками
  (`a:<qid>:<value>`, по 2 в ряд), опциональные — `⏭ Пропустить` (`nav:skip`), `⬅ Назад` (`nav:back`);
  сводка — `✅ Подтвердить` (`c:ok`), `✏️ Изменить` (`c:edit`); после сборки — link-кнопка `📥 Скачать ZIP`
  на `/d/{token}`, `👤 Профиль`, `🏠 В меню`. Текстовый ввод (номер/подпись/значение) продолжает работать.
- MAX: `send_message(..., buttons=...)` → `attachments: inline_keyboard`; callback-апдейты `message_callback`
  отвечаются через `POST /answers?callback_id=…` (текст/уведомление, ошибки не роняют шаг).
- Telegram: `reply_markup` inline-клавиатура (payload ≤64 байт), `callback_query` → `answerCallbackQuery`.
- ИИ-помощник (`app/core/ai/assistant.py`): PII-фильтр (`pii_guard`, при ПДн — отказ без LLM) →
  детерминированные ответы FAQ (что входит, ЕТК, ОРД, ФРДО, 152-ФЗ, сроки, как получить, обновление) →
  иначе OpenRouter (`OPENROUTER_API_KEY`, `OPENROUTER_MODEL` по умолчанию
  `nvidia/nemotron-3.5-lightning:free`, таймаут 15 с, 1 ретрай), лимит `AI_DAILY_LIMIT=20` на чат в сутки;
  при отсутствии ключа/ошибке — фолбэк с меню; ответ с дисклеймером «Не юридическая консультация.»
  и кнопками «Подготовить комплект» / «В меню».

## Доставка файлов в чат (без публичного домена)

Основной способ получить результат — **файл приходит документом прямо в чат**, ссылки `/d/{token}` и `/e/{token}`
опциональны (нужен публичный `PUBLIC_BASE_URL`; при loopback `http://127.0.0.1:8106` они извне недоступны).

- **ZIP комплекта после подтверждения анкеты:** бот присылает текст «Готово: N документов…» и следом файл
  `garant-docs-<org-short>-<YYYYMMDD>.zip` с подписью (число документов, состав кодов, ОС, ссылка при наличии).
  ZIP-байты берутся из результата сборки — одноразовая ссылка `/d/{token}` не гасится.
- **MAX:** `POST /uploads?type=file` → `{"url": …}` → multipart `POST <upload_url>` (поле `data`, файл; ответ
  JSON `{"fileId", "token"}` или XML/текст — поддерживаются оба варианта, токен берётся также из `/uploads`) →
  `POST /messages` с `attachments: [{"type":"file","payload":{"token": …}}]` (+ `inline_keyboard` при кнопках).
  Лимит файла до 4 ГБ, имя ≤200 символов.
- **Telegram:** `sendDocument` multipart (`chat_id`, `document`, `caption`, опционально `reply_markup`).
- **Профиль:** `/profile_export` присылает одноразовый код, ссылку `/e/{token}` и **зашифрованный файл**
  `garant-profile-<ИНН|org>-<YYYYMMDD>.json` (~2 КБ, scrypt+AES-GCM) — его можно сохранить без ссылки.
- **Фолбэк:** если upload/отправка файла не удалась (ошибка API/сети/таймаут), сборка/экспорт не падают —
  остаётся прежний текст со ссылкой. В логах только хеш чата, размер и число кнопок (без имён/текстов/токенов).
- `MAX_DRY_RUN=1` — отправка файлов только логируется (`send_file ... bytes=…`, без сети).

## Прод-гейты (`APP_ENV=prod`, `ensure_prod_ready`)

Сервис не стартует, если: `HASH_SALT` < 32 символов, пустой `MAX_WEBHOOK_SECRET`, `MAX_TLS_INSECURE=1`,
нет файла `MAX_CA_BUNDLE`, пустой `MAX_BOT_TOKEN`, `PROFILE_MASTER_KEY` < 32, `API_TOKEN` < 16,
`PUBLIC_BASE_URL` пуст/дефолтный `https://mvp.garant-plus.pro`/не `https://` и не `http://127.0.0.1`,
`MAX_DRY_RUN=1`, а также пустой `TELEGRAM_BOT_TOKEN` при `RUN_TG!=0` (канал Telegram включён по умолчанию).
В dev те же замечания выводятся WARNING и не блокируют работу.

## Безопасность и приватность

- ПДн не запрашиваются и не хранятся: в БД только публичные реквизиты, allowlist-ответы, HMAC-идентификаторы.
- Псевдонимизация `chat_id`: HMAC-SHA256 с `HASH_SALT`; в логах только короткие хеш-префиксы (токены/коды не логируются).
- KDF профиля: scrypt с константами `KDF_N/R/P` (параметры из файла не принимаются — `bad_kdf`), тяжёлые
  вызовы вынесены в threadpool; тело `/profile/import` ограничено 64 КБ (413), очереди тикетов/экспортов — cap 1000.
- SVG: детерминированный шаблон, санитайз (whitelist тегов, без script/on*/внешних ссылок); LLM-ответ
  валидируется целиком (опасные схемы/обработчики → фолбэк + `llm_fallback`), в prod разрешён только
  `https://openrouter.ai` / `https://api.arena.ai`.
- Периодическая фоновая очистка (`PURGE_INTERVAL_S`, по умолчанию 60 с): истёкшие сборки и неактивные профили.

## Структура

```
app/main.py                 FastAPI-фабрика, lifespan, фоновая очистка
app/run_bots.py             запуск ботов (polling), graceful shutdown по SIGTERM/SIGINT/SIGBREAK
app/config.py               Settings (ENV/.env, utf-8-sig), ensure_prod_ready()
app/api/{system,webhooks,profile,documents,auth}.py   HTTP-эндпоинты и Bearer-авторизация
app/channels/              max_client, tg_client, max_polling, max_router, tg_router, channel_flow, worker, build_flow
app/core/dialog/engine.py   FSM: start→consent→inn→questions→build
app/core/enrich/            ИНН: валидация, api-fns, кэш 30 дней, деградация в ручной ввод
app/core/profile/           профиль: crypto (scrypt+AES-GCM), service (версии, экспорт/импорт, TTL)
app/core/docgen/            registry → render (python-docx) → zip_builder (TTL, one-time /d/{token}, schema.svg)
app/core/svg/               детерминированная SVG-схема, санитайз, опциональный OpenRouter-улучшайзер
app/scenarios/152_ord.json  анкета 152-ФЗ (вопросы, тексты, consent_v2 — только JSON); docset_map.json — коды D01–D09
                            и OS-правила (os_rules/os_sets): win7/win10/win11 -> D03+D04, linux/astra -> D11+D04,
                            mixed -> D03+D11+D04, os отсутствует/неизвестен -> windows (D03+D04); D04 входит везде,
                            D09 — только для school/college/university/dpo
tools/build_d09_template.py сборка D09_prikaz_frdo.docx из markdown-черновика (санитайзер D09 не перезаписывает)
app/db/                     schema.sql, repositories.py (SQLite WAL)
templates_clean/            10 клиентских шаблонов D01–D09 + D11 (Linux-протокол ЕТК, из протокола 265);
                            D03/D04 OS-нейтральны ({{OS_LIST}}, {{ARM_LIST}}); D09_prikaz_frdo.docx — приказ ФРДО
                            + регламент, черновик на утверждение, НПА помечены «(проверить)») + REGISTRY.yaml
                            (D10 — status: service, в клиентский ZIP не входит)
legal/tariffs.yaml          единственный источник цен (PRICE в КП/договоре; null -> «—»)
legal/consent_v2.md         текст согласия consent_v2 (882 знака, дата, sha256), /legal/consent
legal/privacy_policy.md     краткая политика (policy_v1), /legal/policy и /policy
legal/notice.md             уведомление о нехранении ПДн (3 строки, 273 знака), /legal/notice
deploy/                     systemd-юниты, requirements, deploy.py (tar+paramiko), ENV.prod.example, README.md
certs/                      PEM-бандл доверенных CA Минцифры
tests/                      pytest (B1–B9)
```

---

## Позиционирование: B2B · A2A · C2C с обучением ИИ

**B2B** — конструктор комплекта документов по охране труда/ПДн для организаций любого уровня: `ИНН → открытые данные → анкета (11 вопросов, ветвление) → DOCX-комплект (D01–D09, D11) + SVG-схема инфраструктуры → одноразовая ссылка на ZIP`. Каналы: MAX-бот, Telegram-бот, HTTP-API. Ядро не хранит ПДн и сканы; профиль клиента — обезличенный, экспортируется зашифрованным файлом с одноразовым кодом.

**A2A** — агент-агентный контур: диалог ведёт детерминированный FSM + ИИ-помощник (FAQ без токенов → OpenRouter free с фильтром ПДн, лимитом и фолбэком); LLM-подсказки для SVG валидируются как недоверенный ввод; все действия пишутся в append-only аудит. Любой агент/сервис может вызывать HTTP-API (`/documents/build`, `/documents/schema.svg`, `/profile/*`) с Bearer-токеном.

**C2C** — клиентские каналы и передача профиля между людьми/устройствами: портируемый шифрованный профиль (`garant-profile/2`, код `XXXX-XXXX-XXXX`), «Продолжить / Обновить / Заново», «обновить только изменившееся», одноразовые ссылки `/d/{token}` (ZIP) и `/e/{token}` (профиль), TTL и фоновый purge.

**Обучение ИИ (roadmap):** сбор обезличенных пар «вопрос → ответ» (без ПДн) для дообучения FAQ-модели; разметка качества документов; A/B промптов помощника; RAG по `legal/` и `templates_clean/REGISTRY.yaml`. Сейчас ИИ работает в режиме inference (детерминированный FAQ + бесплатная LLM с жёсткими ограничениями).

## Лицензия и модель распространения

- Код: **MIT** (см. `LICENSE`) — открытое ядро (open-core).
- Услуги/эксплуатация: бесплатный вход (согласие → анкета → комплект) и платное сопровождение/обновление шаблонов по подписке (биллинг в MVP отключён; тарифы — только `legal/tariffs.yaml`, `billing: off`).
- Документы-шаблоны в `templates_clean/` — обезличенные бланки (0 остатков реальных реквизитов, проверяется `tools/check_templates_clean.py`); юридические тексты в `legal/` помечены «(проверить)» и требуют утверждения юристом.
- Не является юридической консультацией/аудитом/аттестацией.

## Дорожная карта: сервер, ЕСИА, backoffice, computer-use

| Блок | Статус | Что нужно |
|---|---|---|
| Серверная инфраструктура | артефакты готовы: `deploy/{garant-mvp.service,garant-mvp-web.service,deploy.py,requirements.txt,ENV.prod.example,README.md}` | публичный HTTPS-URL/домен → `PUBLIC_BASE_URL`; выкладка `python deploy/deploy.py`; для TG — `ALL_PROXY=socks5h://127.0.0.1:1080` + `socksio` (wheel в `deploy/wheels`), для MAX — `MAX_CA_BUNDLE=certs/russian_trusted_bundle.pem` |
| Backoffice с ЕСИА/ЭЦП (Rutoken) | не реализовано (вне MVP) | отдельный трек: интеграция ЕСИА (OIDC), проверка ЭП, кабинет; требует аккредитации/договора с оператором ЕСИА |
| Computer-use на сервере | не реализовано; в коде только `tools/omni`-подобных агентов нет | отдельный трек: headless-браузер + агент действий, ресурсные лимиты для малых серверов (1 vCPU/1 ГБ) |
| Все устройства | MAX/TG работают на любом устройстве; API/веб — по HTTP | публичный домен + TLS; при желании PWA-кабинет |
| Обучение ИИ | inference готов | сбор обезличенных логов Q&A, дообучение FAQ-модели |

## Android-приложение (APK)

Исходники: папка `android/` (pure-Java WebView, `ru.garantplus.mvp`, minSdk 24 / targetSdk 34).
Скачать готовую сборку: <https://gas.45.39.60.127.sslip.io/garant-app/GarantMVP.apk>

Что умеет приложение (интерфейс полностью локальный, сборка комплекта — на сервере):
- **Обучение** — 9 коротких уроков о продукте (ЕТК, ОРД, ФРДО, 152-ФЗ, приватность, B2B·A2A·C2C) + мини-квиз 5 вопросов;
- **Конструктор** — согласие `consent_v2` → реквизиты организации (проверка контрольных чисел ИНН/ОГРН/КПП) →
  11 вопросов с пояснением «Зачем это?» → сводка с ожидаемым составом комплекта;
- **Результат** — `POST {API_BASE}/documents/build-direct` (Bearer) → ZIP сохраняется в `Download/GARANT/<имя>.zip`;
- **Каталог** документов D01–D11 с описаниями, **Помощник** (поиск по FAQ), кнопки ботов MAX/Telegram
  (фолбэк, если сервер недоступен).

Сборка (Windows, JDK17 + Gradle 8.7 + Android SDK):
```powershell
$env:JAVA_HOME='C:\Tools\jdk17\jdk-17.0.21.1+2'
python android\tools\build_web.py       # web/ -> assets/www + js/config.js (API_BASE + API_TOKEN)
cd android; gradle assembleDebug --no-daemon
# APK: android/app/build/outputs/apk/debug/app-debug.apk
```

Структура `android/`: `web/` — UI (HTML/CSS/JS без сборщика и CDN), `app/` — оболочка WebView и JS-мост
`AndroidApp.saveZip/openExternal/toast/info`, `tools/` — `build_web.py` (копирование UI + генерация `config.js`)
и `make_icons.py` (иконки). В репозитории нет токена: `web/js/config.js` содержит пустой `API_TOKEN`,
рабочий токен подставляет `build_web.py` из ENV `GARANT_API_TOKEN` или `var/server_api_token.txt`;
сгенерированный `assets/www/` в git не попадает.

Точка входа API для приложения за nginx: `/garant-api/` → `http://127.0.0.1:8106/`, статика APK:
`/garant-app/` → `/var/www/html/garant-app/`.
