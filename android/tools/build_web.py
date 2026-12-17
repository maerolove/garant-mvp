"""
MODULE: build_web
PURPOSE: Копирует web/ -> app/src/main/assets/www/ и генерирует js/config.js с API_BASE и API_TOKEN.
CONTRACT: Очищает целевой каталог assets/www перед копированием; при отсутствии web/index.html
          завершается с кодом 1. Токен читается из ENV GARANT_API_TOKEN или строки API_TOKEN=<hex>
          файла C:\\Agents\\garant-mvp\\var\\server_api_token.txt; значение токена НИКОГДА не печатается
          (только token=present/absent). --no-token пишет пустой токен.
DEPENDENCIES: стандартная библиотека (argparse, pathlib, shutil, os, re, sys).
GRACE-MARKUP: v21.0
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WEB = ROOT / "web"
DEFAULT_ASSETS = ROOT / "app" / "src" / "main" / "assets" / "www"
DEFAULT_TOKEN_FILE = Path(r"C:\Agents\garant-mvp\var\server_api_token.txt")
API_BASE = "https://gas.45.39.60.127.sslip.io/garant-api"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]{8,256}$")


def read_token_file(path: Path) -> str:
    """Извлекает значение API_TOKEN из файла вида 'API_TOKEN=<hex>' (первая подходящая строка)."""
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8-sig")
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("API_TOKEN="):
            return line.split("=", 1)[1].strip()
    return ""


def resolve_token(no_token: bool, token_file: Path) -> tuple[str, str]:
    """Возвращает (токен, источник); пустая строка, если токен отключён или не найден.

    Приоритет: --no-token -> ENV GARANT_API_TOKEN -> файл token_file.
    Невалидный формат токена (символы вне [A-Za-z0-9_-]) отвергается без вывода значения.
    """
    if no_token:
        return "", "disabled"
    env_token = (os.environ.get("GARANT_API_TOKEN") or "").strip()
    if env_token:
        if not TOKEN_RE.match(env_token):
            raise ValueError("GARANT_API_TOKEN has invalid format")
        return env_token, "env"
    file_token = read_token_file(token_file)
    if file_token:
        if not TOKEN_RE.match(file_token):
            raise ValueError(f"invalid token format in {token_file}")
        return file_token, "file"
    return "", "absent"


def write_config(assets: Path, token: str) -> Path:
    """Пишет assets/www/js/config.js с window.GARANT_CONFIG (создаёт каталог js при необходимости)."""
    js_dir = assets / "js"
    js_dir.mkdir(parents=True, exist_ok=True)
    config_path = js_dir / "config.js"
    content = (
        "// Сгенерировано tools/build_web.py — не редактировать вручную.\n"
        "window.GARANT_CONFIG = { API_BASE: \"%s\", API_TOKEN: \"%s\" };\n" % (API_BASE, token)
    )
    config_path.write_text(content, encoding="utf-8", newline="\n")
    return config_path


def copy_web(web: Path, assets: Path) -> tuple[int, int]:
    """Очищает assets и копирует туда web целиком; возвращает (число файлов, суммарный объём байт)."""
    if not (web / "index.html").exists():
        raise FileNotFoundError(f"web/index.html not found in {web}")
    if assets.exists():
        shutil.rmtree(assets)
    assets.mkdir(parents=True, exist_ok=True)
    count = 0
    total = 0
    for src in sorted(web.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(web)
        dst = assets / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        count += 1
        total += dst.stat().st_size
    return count, total


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Разбирает аргументы CLI (пути по умолчанию соответствуют проекту C:\\Agents\\garant-apk)."""
    parser = argparse.ArgumentParser(description="Copy web/ to Android assets and write js/config.js")
    parser.add_argument("--web", type=Path, default=DEFAULT_WEB, help="source web directory")
    parser.add_argument("--assets", type=Path, default=DEFAULT_ASSETS, help="target assets/www directory")
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE, help="file with API_TOKEN=<hex>")
    parser.add_argument("--no-token", action="store_true", help="write empty API_TOKEN")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Точка входа: копирование web -> assets/www, генерация config.js, отчёт без токена."""
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        token, source = resolve_token(args.no_token, args.token_file)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    try:
        count, total = copy_web(args.web, args.assets)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}")
        return 1
    config_path = write_config(args.assets, token)
    config_size = config_path.stat().st_size
    print(f"copied: {count} files, {total} bytes -> {args.assets}")
    print(f"config: {config_path} ({config_size} bytes) api_base={API_BASE}")
    print(f"token={('present' if token else 'absent')} source={source}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
