# Деплой GARANT MVP на сервер `194.113.35.203`

Прод-режим: **polling** (`app.run_bots`: MAX + Telegram) + локальный HTTP-API на `127.0.0.1:8106`
(uvicorn: `/healthz`, `/readyz`, `/d/{token}`, `/documents/*`, `/profile/*`). Наружу порт не публикуется:
`mvp.garant-plus.pro` указывает на чужой IP, ingress 194 закрыт; ссылки в чате строятся от `PUBLIC_BASE_URL`.

## Состав `deploy/`

| Файл | Назначение |
|---|---|
| `garant-mvp.service` | systemd-юнит ботов: `python -m app.run_bots` (`User=user`, `Restart=always`, `MemoryMax=600M`, `PrivateTmp`, `NoNewPrivileges`) |
| `garant-mvp-web.service` | systemd-юнит API: `uvicorn app.main:app --host 127.0.0.1 --port 8106` (`MemoryMax=300M`) |
| `requirements.txt` | прод-зависимости с зафиксированными версиями (cryptography, fastapi, httpx, pydantic, pydantic-settings, python-docx, python-multipart, PyYAML, uvicorn) |
| `requirements-dev.txt` | `-r requirements.txt` + pytest / flake8 / radon (на сервер не ставится) |
| `deploy.py` | сборка `deploy/dist/garant-mvp-<ts>.tar.gz` + выкладка через paramiko (sftp + ssh + `sudo -n`) |
| `ENV.prod.example` | шаблон `/opt/garant_mvp/.env` (только имена и пояснения, без значений секретов) |

Архив **не содержит** `.env`, `var/`, `tests/`, `templates_docx/`, `__pycache__/`, `.git/`, `deploy/dist/`
(проверяется дважды: фильтром `collect_files()` и `verify_archive()`).

## Предусловия (перед прод-запуском)

1. **Остановить всех других поллеров тех же токенов** — иначе Telegram отдаёт `409 Conflict`, а MAX получает
   дубли апдейтов:
   - локальный раннер на рабочей машине: `Ctrl+C` в окне `python -m app.run_bots` (или закрыть процесс);
   - на сервере: `sudo systemctl stop max-bot garant-bot` (на 15.12 они уже остановлены — проверить
     `systemctl is-active max-bot garant-bot`);
   - вебхук MAX/Telegram не должен быть установлен (`getWebhookInfo.url == ""`).
2. Сервер: Ubuntu 24.04, Python 3.12.3, `user` с `sudo -n`, свободный порт `8106`, место под `/opt/garant_mvp`.
3. Ключ: `C:\Users\alex\.ssh\cloudru_rsa` (ssh-клиент `ssh.exe` на Windows зависает — используется paramiko).

## Порядок выкладки

### Шаг 1. Подготовить `.env` на сервере (секреты не передаются деплой-скриптом)

На сервере создать каталог (нужен до первого деплоя, чтобы положить `.env`):

```bash
ssh -i ~/.ssh/cloudru_rsa user@194.113.35.203
sudo -n mkdir -p /opt/garant_mvp && sudo -n chown user:user /opt/garant_mvp
```

Сгенерировать секреты **на сервере** (значения не печатать в чат и не коммитить):

```bash
openssl rand -hex 24   # HASH_SALT (>=32 символа)
openssl rand -hex 24   # PROFILE_MASTER_KEY (>=32 символа, отдельный)
openssl rand -hex 24   # MAX_WEBHOOK_SECRET (непустой даже в polling: прод-гейт + fail-closed webhook)
openssl rand -hex 24   # API_TOKEN (>=16 символов; Bearer для /profile/* и /documents/*)
```

Заполнить локально файл `.env.prod` по `deploy/ENV.prod.example` (он в `.gitignore`),
затем залить его на сервер (пример на Python + paramiko, ключ не печатается):

```powershell
python -c "import paramiko; c=paramiko.SSHClient(); c.set_missing_host_key_policy(paramiko.AutoAddPolicy()); k=paramiko.PKey.from_path(r'C:\Users\alex\.ssh\cloudru_rsa'); c.connect('194.113.35.203', username='user', pkey=k, timeout=15); s=c.open_sftp(); s.put(r'.env.prod', '/opt/garant_mvp/.env'); s.chmod('/opt/garant_mvp/.env', 0o600); s.close(); c.close()"
```

Проверить: `stat -c '%a %U' /opt/garant_mvp/.env` → `600 user`, и что заполнены `HASH_SALT`, `PROFILE_MASTER_KEY`,
`API_TOKEN`, `MAX_BOT_TOKEN`, `TELEGRAM_BOT_TOKEN`, `MAX_WEBHOOK_SECRET`; `MAX_CA_BUNDLE=certs/russian_trusted_bundle.pem`,
`MAX_TLS_INSECURE=0`, `APP_ENV=prod`, `PUBLIC_BASE_URL=http://127.0.0.1:8106`, `WORKER_COUNT=4`,
`SVG_LLM_ENABLED=0`, `API_FNS_KEY=` (пусто = ручной ввод названия).

**Авторизация и вебхук (безопасность):**
- `API_TOKEN` обязателен в prod (`ensure_prod_ready`): все `/profile/*` и `/documents/*` требуют
  `Authorization: Bearer <API_TOKEN>` (иначе 401); `/healthz`, `/readyz`, `/webhook/*` и одноразовая
  `/d/{token}` — без токена. В prod `/docs` и `/openapi.json` отключены.
  Пример: `curl -H "Authorization: Bearer $API_TOKEN" http://127.0.0.1:8106/profile/<client_id>`.
- Вебхук MAX: секрет передаётся заголовком `X-Max-Secret: <MAX_WEBHOOK_SECRET>` на `POST /webhook/max`
  (легаси-путь `/webhook/max/{secret}` поддержан, но секрет в path попадает в access-log).
  Юнит `garant-mvp-web.service` уже запускает uvicorn с `--no-access-log`; если поднимаете вручную —
  добавляйте `--no-access-log`; в nginx — `access_log off;` для location вебхука.

### Шаг 2. Локальная проверка (dry-run)

```powershell
cd C:\Agents\garant-mvp
python deploy\deploy.py --dry-run
```

Собирает `deploy/dist/garant-mvp-<ts>.tar.gz`, печатает размер/состав, проверяет отсутствие
`.env/var/tests/templates_docx/__pycache__/.git`, валидирует юниты и показывает план шагов. Ничего не отправляет.

### Шаг 3. Выкладка

```powershell
python deploy\deploy.py              # загрузка, установка, enable --now, healthz
python deploy\deploy.py --no-start   # только установка (юниты enable без запуска)
```

Что делает скрипт на сервере: sftp-загрузка tar в `/tmp` → бэкап `/opt/garant_mvp` в `/opt/garant_mvp.bak-<ts>`
→ распаковка (существующий `.env` не перезаписывается) → `python3 -m venv .venv` +
`.venv/bin/python -m pip install -q -r deploy/requirements.txt` → `sudo -n cp deploy/*.service /etc/systemd/system/`
→ `sudo -n systemctl daemon-reload` → `enable --now` (или `enable` при `--no-start`) →
`curl 127.0.0.1:8106/healthz` (до 20 с) и `/readyz` → `systemctl is-active` → удаление tar из `/tmp`.

Флаги: `--host`, `--user`, `--key`, `--port`, `--no-start`, `--dry-run`.

## Проверка после старта

```bash
systemctl is-active garant-mvp garant-mvp-web
curl -fsS http://127.0.0.1:8106/healthz
curl -fsS http://127.0.0.1:8106/readyz        # max_token:true, dry_run:false, db:ok
journalctl -u garant-mvp -n 50 --no-pager
journalctl -u garant-mvp-web -n 50 --no-pager
ss -ltn | grep 127.0.0.1:8106
```

Смоук в чате: `/start` → «принимаю» → организация → ответы анкеты → «подтвердить» →
в ответе «Готово: N документов, ссылка: … (действует 15 мин)». Ссылка ведёт на `PUBLIC_BASE_URL`
(`http://127.0.0.1:8106/d/{token}`) — пока это loopback: извне недоступна, для клиента позже нужен
nginx/домен или туннель; сам ZIP лежит в `/opt/garant_mvp/var/builds/<sha256(token)>.zip` и живёт 15 минут.

## Откат

```bash
sudo systemctl disable --now garant-mvp garant-mvp-web
ls -d /opt/garant_mvp.bak-*                     # выбрать бэкап
mv /opt/garant_mvp /opt/garant_mvp.failed-$(date +%Y%m%d-%H%M%S)
sudo cp -a /opt/garant_mvp.bak-<ts> /opt/garant_mvp && sudo chown -R user:user /opt/garant_mvp
sudo systemctl daemon-reload
sudo systemctl enable --now garant-mvp garant-mvp-web
systemctl is-active garant-mvp garant-mvp-web
```

Если нужно только остановить: `sudo systemctl disable --now garant-mvp garant-mvp-web`.
Вернуть локальный раннер: `python -m app.run_bots` (убедиться, что серверные юниты остановлены).

## Замечания

- Оба юнита используют один `.env`, одну SQLite (`var/garant_mvp.db`, WAL) и один каталог сборок
  (`var/builds`); `PrivateTmp=true` изолирует только `/tmp` и на них не влияет.
- `MAX_WEBHOOK_SECRET` обязателен и в polling: `ensure_prod_ready()` не даст стартовать с пустым секретом,
  а `/webhook/max` без секрета в prod отвечает `503`.
- `SVG_LLM_ENABLED=0` по умолчанию: схема детерминированная; для LLM задать `OPENROUTER_API_KEY` и
  `SVG_LLM_MODEL` (бесплатная модель) и `SVG_LLM_ENABLED=1` — при ошибке/таймауте фолбэк детерминированный.
- Логи только в journald (`journalctl -u garant-mvp`, `-u garant-mvp-web`); токены и тексты сообщений не пишутся.
