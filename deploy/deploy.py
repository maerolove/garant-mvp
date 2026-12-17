# MODULE: deploy.deploy
# PURPOSE: Сборка tar.gz проекта garant-mvp и выкладка на сервер 194.113.35.203 (paramiko, ключ cloudru_rsa).
# CONTRACT: Архив НЕ содержит .env, var/, tests/, templates_docx/, __pycache__/, .git/.
#           --dry-run только собирает архив в deploy/dist и печатает план (paramiko не импортируется).
#           Реальная выкладка: sftp tar-файлом (не стрим), backup /opt/garant_mvp.bak-<ts>,
#           venv + pip install -r deploy/requirements.txt, юниты в /etc/systemd/system через sudo -n,
#           daemon-reload, enable --now + restart обоих юнитов (если не --no-start; уже запущенные
#           сервисы перезапускаются и подхватывают новый код), healthz-проверка, статусы.
#           Секреты не печатаются; содержимое .env никогда не читается и не передаётся в логах.
# DEPENDENCIES: stdlib (tarfile, argparse, pathlib), paramiko (только для реальной выкладки)
# GRACE-MARKUP: v21.0
"""Деплой garant-mvp: `python deploy/deploy.py --dry-run` | `python deploy/deploy.py [--no-start]`."""

from __future__ import annotations

import argparse
import sys
import tarfile
import time
from pathlib import Path
from typing import Any, Final

ROOT: Final[Path] = Path(__file__).resolve().parents[1]
DEPLOY_DIR: Final[Path] = Path(__file__).resolve().parent
DIST_DIR: Final[Path] = DEPLOY_DIR / "dist"
DEFAULT_HOST: Final[str] = "194.113.35.203"
DEFAULT_USER: Final[str] = "user"
DEFAULT_KEY: Final[str] = str(Path.home() / ".ssh" / "cloudru_rsa")
DEFAULT_PORT: Final[int] = 22
REMOTE_DIR: Final[str] = "/opt/garant_mvp"
UNITS: Final[tuple[str, ...]] = ("garant-mvp.service", "garant-mvp-web.service")

# Каталоги, которые НИКОГДА не попадают в архив (первый уровень или любой вложенный).
EXCLUDED_DIR_NAMES: Final[frozenset[str]] = frozenset(
    {".git", "var", "tests", "templates_docx", "__pycache__", ".pytest_cache", ".venv", "venv", ".mypy_cache"}
)
EXCLUDED_SUFFIXES: Final[tuple[str, ...]] = (".pyc", ".pyo", ".log", ".tar.gz")
REQUIRED_UNIT_KEYS: Final[tuple[str, ...]] = (
    "Type",
    "User",
    "WorkingDirectory",
    "EnvironmentFile",
    "ExecStart",
    "Restart",
    "RestartSec",
    "MemoryMax",
    "NoNewPrivileges",
    "PrivateTmp",
)


def build_archive(root: Path = ROOT, out_dir: Path = DIST_DIR) -> Path:
    """
    @contract Собирает tar.gz с кодом/шаблонами/юнитами проекта (без секретов и тестов).
    @pre root — корень проекта; out_dir доступен на запись.
    @post Архив <out_dir>/garant-mvp-<ts>.tar.gz создан; имена внутри относительные (app/..., deploy/...).
    @param root Корень проекта.
    @param out_dir Каталог для архива.
    @return Path к созданному архиву
    @throws RuntimeError если архив не прошёл проверку исключений.
    @belief [INVARIANT: no_secrets_in_archive] .env/var/tests/templates_docx/__pycache__/.git в архив не попадают.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    archive_path = out_dir / f"garant-mvp-{stamp}.tar.gz"
    files = collect_files(root)
    with tarfile.open(archive_path, "w:gz") as archive:
        for path in files:
            arcname = path.relative_to(root).as_posix()
            archive.add(str(path), arcname=arcname, recursive=False)
    bad = verify_archive(archive_path)
    if bad:
        archive_path.unlink(missing_ok=True)
        raise RuntimeError(f"archive contains excluded entries: {bad[:5]}")
    return archive_path


def collect_files(root: Path = ROOT) -> list[Path]:
    """
    @contract Отбирает файлы проекта для деплоя, исключая секреты, данные, тесты и кэши.
    @pre root — существующий каталог проекта.
    @post Список отсортирован; пути только файлы; исключены .env, var/, tests/, templates_docx/,
          __pycache__, .git, deploy/dist, *.pyc/*.log/*.tar.gz.
    @param root Корень проекта.
    @return list[Path]
    @belief [INVARIANT] `.env` не попадает в список ни при каких условиях (проверка по имени файла).
    """
    selected: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        parts = rel.parts
        if any(part in EXCLUDED_DIR_NAMES for part in parts[:-1]):
            continue
        if len(parts) >= 2 and parts[0] == "deploy" and parts[1] == "dist":
            continue
        is_env_file = path.name in {".env", ".env.prod"} or (
            path.name.startswith(".env.") and path.name != ".env.example"
        )
        if is_env_file:
            continue
        if path.name.endswith(EXCLUDED_SUFFIXES):
            continue
        selected.append(path)
    return selected


def verify_archive(archive_path: Path) -> list[str]:
    """
    @contract Проверяет содержимое tar.gz на запрещённые пути.
    @pre archive_path — существующий tar.gz.
    @post Возвращает список имён, нарушающих политику исключений (пусто = всё чисто).
    @param archive_path Путь к архиву.
    @return list[str]
    @belief [INVARIANT: no_secrets_in_archive] проверка дублирует фильтр collect_files на уровне имён.
    """
    bad: list[str] = []
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive.getmembers():
            name = member.name
            parts = name.split("/")
            if any(part in EXCLUDED_DIR_NAMES for part in parts):
                bad.append(name)
            elif name == ".env" or name.endswith("/.env") or name.endswith(".pyc") or name.endswith(".log"):
                bad.append(name)
    return bad


def validate_units(deploy_dir: Path = DEPLOY_DIR) -> dict[str, list[str]]:
    """
    @contract Локальная проверка синтаксиса systemd-юнитов (секции и обязательные ключи [Service]).
    @pre deploy_dir содержит UNITS (*.service).
    @post Для каждого юнита возвращает список проблем (пусто = валиден); секции [Unit]/[Service]/[Install]
          присутствуют, ключи [Service] из REQUIRED_UNIT_KEYS заданы.
    @param deploy_dir Каталог deploy/.
    @return dict[str, list[str]] — юнит -> проблемы
    @belief [INVARIANT] проверка заменяет `systemd-analyze verify` на Windows-машине разработчика.
    """
    problems: dict[str, list[str]] = {}
    for unit in UNITS:
        path = deploy_dir / unit
        issues: list[str] = []
        if not path.is_file():
            problems[unit] = ["file_not_found"]
            continue
        sections: dict[str, dict[str, str]] = {}
        current = ""
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            if line.startswith("[") and line.endswith("]"):
                current = line[1:-1]
                sections.setdefault(current, {})
                continue
            if "=" not in line:
                issues.append(f"malformed_line:{line[:40]}")
                continue
            key, value = line.split("=", 1)
            if not current:
                issues.append(f"key_outside_section:{key}")
                continue
            sections[current][key.strip()] = value.strip()
        for section in ("Unit", "Service", "Install"):
            if section not in sections:
                issues.append(f"missing_section:{section}")
        service = sections.get("Service", {})
        for key in REQUIRED_UNIT_KEYS:
            if not service.get(key):
                issues.append(f"missing_key:Service.{key}")
        if not sections.get("Install", {}).get("WantedBy"):
            issues.append("missing_key:Install.WantedBy")
        problems[unit] = issues
    return problems


def describe_plan(archive_path: Path, host: str, user: str, no_start: bool) -> list[str]:
    """
    @contract Формирует текстовый план выкладки для --dry-run (без обращения к серверу).
    @pre archive_path — собранный архив.
    @post Возвращает список шагов (строки для печати).
    @param archive_path Путь к архиву.
    @param host Хост сервера.
    @param user SSH-пользователь.
    @param no_start True, если запуск сервисов отключён флагом --no-start.
    @return list[str]
    @belief [AUDIT] план не содержит секретов и значений .env.
    """
    units = " ".join(UNITS)
    start_tail = (
        f"enable {units} (без запуска/перезапуска)"
        if no_start
        else f"enable --now {units} && sudo -n systemctl restart {units}"
    )
    return [
        f"1) sftp upload {archive_path.name} -> {host}:/tmp/",
        f"2) backup: cp -a {REMOTE_DIR} {REMOTE_DIR}.bak-<ts> (если каталог уже есть)",
        f"3) tar -xzf /tmp/{archive_path.name} -C {REMOTE_DIR} (существующий .env не перезаписывается)",
        f"4) cd {REMOTE_DIR} && python3 -m venv .venv && .venv/bin/python -m pip install -r deploy/requirements.txt",
        f"5) sudo -n cp deploy/{{{','.join(UNITS)}}} /etc/systemd/system/ && sudo -n systemctl daemon-reload",
        f"6) sudo -n systemctl {start_tail}",
        "7) проверка: curl -fsS http://127.0.0.1:8106/healthz; systemctl is-active garant-mvp garant-mvp-web",
        f"8) пользователь на сервере: {user}; .env должен лежать в {REMOTE_DIR}/.env (600) до запуска",
    ]


def _connect(host: str, user: str, key_path: str, port: int) -> Any:
    """
    @contract Открывает SSH-соединение через paramiko с ключом (без пароля и агента).
    @pre key_path — существующий приватный ключ; host/port доступны.
    @post Возвращает подключённый SSHClient (AutoAddPolicy — первый коннект к серверу).
    @param host Хост сервера.
    @param user SSH-пользователь.
    @param key_path Путь к приватному ключу.
    @param port Порт SSH.
    @return paramiko.SSHClient
    @throws RuntimeError если ключ не найден/не читается или соединение не установлено.
    @belief [AUDIT] содержимое ключа не логируется.
    """
    try:
        import paramiko  # импорт ленивый: --dry-run не требует paramiko
    except ImportError as exc:
        raise RuntimeError("paramiko is required for real deploy: pip install paramiko") from exc
    key_file = Path(key_path).expanduser()
    if not key_file.is_file():
        raise RuntimeError(f"ssh key not found: {key_file}")
    try:
        pkey = paramiko.PKey.from_path(str(key_file))
    except Exception:  # noqa: BLE001 — фолбэк на RSA-загрузчик для старых форматов
        pkey = paramiko.RSAKey.from_private_key_file(str(key_file))
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        host,
        port=port,
        username=user,
        pkey=pkey,
        timeout=15,
        banner_timeout=15,
        auth_timeout=15,
        look_for_keys=False,
        allow_agent=False,
    )
    return client


def run_remote(client: Any, command: str, *, check: bool = True) -> tuple[int, str, str]:
    """
    @contract Выполняет команду на сервере и печатает её вывод (без секретов).
    @pre client подключён; command — shell-строка.
    @post Возвращает (код, stdout, stderr); при check=True и коде != 0 поднимает RuntimeError.
    @param client paramiko.SSHClient.
    @param command Команда.
    @param check Проверять ли код возврата.
    @return tuple[int, str, str]
    @throws RuntimeError при ненулевом коде и check=True.
    """
    _stdin, stdout, stderr = client.exec_command(command, timeout=600)
    code = stdout.channel.recv_exit_status()
    out = stdout.read().decode("utf-8", errors="replace").strip()
    err = stderr.read().decode("utf-8", errors="replace").strip()
    if out:
        print(f"    {out}")
    if err and code != 0:
        print(f"    !! {err}")
    if check and code != 0:
        raise RuntimeError(f"remote command failed ({code}): {command[:80]}")
    return code, out, err


def deploy(archive_path: Path, *, host: str, user: str, key_path: str, port: int, no_start: bool) -> int:
    """
    @contract Выполняет выкладку архива на сервер и запуск юнитов.
    @pre Сервер доступен, ключ валиден; при запуске (не --no-start) на сервере существует
         {REMOTE_DIR}/.env (иначе fail-loud с инструкцией).
    @post Архив распакован, venv/зависимости установлены, юниты установлены и (если не --no-start)
          включены (enable --now) и перезапущены (restart — активные сервисы подхватывают новый код);
          выполнен healthz-чек; архив в /tmp удалён.
    @param archive_path Путь к tar.gz.
    @param host Хост сервера.
    @param user SSH-пользователь.
    @param key_path Путь к приватному ключу.
    @param port Порт SSH.
    @param no_start True — не запускать сервисы (только установить).
    @return int — код возврата (0 при успехе).
    @throws RuntimeError при ошибке любого шага.
    @belief [INVARIANT] существующий .env на сервере никогда не перезаписывается и не читается в лог.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    remote_tar = f"/tmp/{archive_path.name}"
    client = _connect(host, user, key_path, port)
    try:
        if not no_start:
            code, _out, _err = run_remote(client, f"test -f {REMOTE_DIR}/.env", check=False)
            if code != 0:
                raise RuntimeError(
                    f"{REMOTE_DIR}/.env отсутствует: создайте каталог и перенесите .env (см. deploy/README.md), "
                    "затем повторите деплой (или --no-start для установки без запуска)"
                )
        print("[deploy] upload archive via sftp")
        sftp = client.open_sftp()
        try:
            sftp.put(str(archive_path), remote_tar)
        finally:
            sftp.close()
        print("[deploy] prepare /opt and backup")
        run_remote(
            client,
            f"sudo -n mkdir -p {REMOTE_DIR} && sudo -n chown {user}:{user} {REMOTE_DIR}"
            f" && if [ -n \"$(ls -A {REMOTE_DIR} 2>/dev/null)\" ]; then "
            f"sudo -n rm -rf {REMOTE_DIR}.bak-new && sudo -n cp -a {REMOTE_DIR} {REMOTE_DIR}.bak-new"
            f" && sudo -n mv {REMOTE_DIR}.bak-new {REMOTE_DIR}.bak-{stamp}; fi",  # noqa: E501
        )
        print("[deploy] extract archive (existing .env preserved)")
        run_remote(client, f"tar -xzf {remote_tar} -C {REMOTE_DIR}")
        print("[deploy] venv + dependencies")
        run_remote(
            client,
            f"cd {REMOTE_DIR} && ([ -x .venv/bin/python ] || python3 -m venv .venv)"
            " && .venv/bin/python -m pip install --disable-pip-version-check -q -r deploy/requirements.txt",
        )
        print("[deploy] install systemd units")
        unit_files = " ".join(f"{REMOTE_DIR}/deploy/{unit}" for unit in UNITS)
        run_remote(client, f"sudo -n cp {unit_files} /etc/systemd/system/ && sudo -n systemctl daemon-reload")
        if no_start:
            print("[deploy] enable units (no start)")
            run_remote(client, f"sudo -n systemctl enable {' '.join(UNITS)}")
        else:
            print("[deploy] enable --now units")
            run_remote(client, f"sudo -n systemctl enable --now {' '.join(UNITS)}")
            # enable --now не перезапускает уже активные юниты: без restart новый код не подхватится.
            print("[deploy] restart units (pick up new code)")
            run_remote(client, f"sudo -n systemctl restart {' '.join(UNITS)}")
            print("[deploy] health check")
            healthy = False
            health_cmd = "curl -fsS --max-time 3 http://127.0.0.1:8106/healthz"
            for _ in range(10):
                code, out, _err = run_remote(client, health_cmd, check=False)
                if code == 0 and out:
                    print(f"[deploy] /healthz: {out}")
                    healthy = True
                    break
                time.sleep(2)
            if not healthy:
                raise RuntimeError("web service did not answer /healthz within 20s (see journalctl -u garant-mvp-web)")
            run_remote(client, "curl -fsS --max-time 3 http://127.0.0.1:8106/readyz", check=False)
        print("[deploy] service status")
        run_remote(client, f"systemctl is-active {' '.join(UNITS)}", check=False)
        run_remote(client, "rm -f " + remote_tar, check=False)
    finally:
        client.close()
    print("[deploy] done")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """
    @contract Разбор CLI-флагов деплоя.
    @pre argv — список аргументов (None -> sys.argv[1:]).
    @post Namespace с host/user/key/port/dry-run/no-start.
    @param argv Аргументы командной строки.
    @return argparse.Namespace
    """
    parser = argparse.ArgumentParser(description="Deploy garant-mvp (tar.gz + paramiko sftp + systemd)")
    parser.add_argument("--dry-run", action="store_true", help="собрать архив и показать план, ничего не отправлять")
    parser.add_argument("--no-start", action="store_true", help="установить юниты, но не запускать сервисы")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"SSH host (default {DEFAULT_HOST})")
    parser.add_argument("--user", default=DEFAULT_USER, help=f"SSH user (default {DEFAULT_USER})")
    parser.add_argument("--key", default=DEFAULT_KEY, help="путь к приватному SSH-ключу (cloudru_rsa)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="SSH port (default 22)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """
    @contract Точка входа `python deploy/deploy.py`.
    @pre Аргументы разобраны; проект в ROOT.
    @post --dry-run: архив собран, проверен, напечатаны размер/состав/юниты/план; иначе выкладка.
    @param argv Аргументы CLI.
    @return int — код возврата.
    @throws RuntimeError при ошибке сборки/проверки/выкладки (перехватывается и печатается кодом 1).
    """
    args = parse_args(argv)
    archive_path = build_archive()
    size_mb = archive_path.stat().st_size / (1024 * 1024)
    with tarfile.open(archive_path, "r:gz") as archive:
        names = archive.getnames()
    top: dict[str, int] = {}
    for name in names:
        head = name.split("/", 1)[0]
        top[head] = top.get(head, 0) + 1
    unit_problems = validate_units()
    print(f"archive: {archive_path}")
    print(f"size: {size_mb:.2f} MB ({archive_path.stat().st_size} bytes), files: {len(names)}")
    print("top-level: " + ", ".join(f"{key}={value}" for key, value in sorted(top.items())))
    for needle in (".env", "var/", "tests/", "templates_docx/", "__pycache__", ".git/"):
        if needle == ".env":
            present = any(name == ".env" or name.endswith("/.env") for name in names)
        else:
            present = any(name.startswith(needle) or f"/{needle}" in name for name in names)
        print(f"excluded check {needle!r}: {'FAIL: present' if present else 'ok: absent'}")
    for unit, issues in unit_problems.items():
        print(f"unit {unit}: {'ok' if not issues else 'PROBLEMS: ' + ', '.join(issues)}")
    if any(unit_problems.values()):
        print("units validation failed", file=sys.stderr)
        return 2
    if args.dry_run:
        print("plan (dry-run, nothing sent):")
        for step in describe_plan(archive_path, args.host, args.user, args.no_start):
            print("  " + step)
        return 0
    return deploy(
        archive_path,
        host=args.host,
        user=args.user,
        key_path=args.key,
        port=args.port,
        no_start=args.no_start,
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
