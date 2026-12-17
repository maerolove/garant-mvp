# MODULE: core.profile.crypto
# PURPOSE: Крипто для профиля клиента: одноразовый код из чата (scrypt + AES-256-GCM) и at-rest ключ.
# CONTRACT: код и мастер-ключ не логируются, не пишутся в БД и не возвращаются в API/текстах;
#           формат файла — garant-profile/2 (kdf/nonce/ciphertext/tag), без открытых реквизитов.
# DEPENDENCIES: stdlib hashlib/hmac/secrets/base64, cryptography (AESGCM)
# GRACE-MARKUP: v21.0
"""Симметричное шифрование профиля: код из чата для файла, мастер-ключ для хранения."""

from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

CODE_ALPHABET: Final[str] = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"  # base32 без похожих 0/O/1/I
CODE_LENGTH: Final[int] = 12
CODE_GROUPS: Final[int] = 4
SALT_BYTES: Final[int] = 16
NONCE_BYTES: Final[int] = 12
TAG_BYTES: Final[int] = 16
KDF_N: Final[int] = 2 ** 15
KDF_R: Final[int] = 8
KDF_P: Final[int] = 1
KDF_DKLEN: Final[int] = 32
SCHEMA_V2: Final[str] = "garant-profile/2"


def new_code() -> str:
    """
    @contract Генерирует одноразовый код из CSPRNG: 12 символов base32, группы по 4.
    @pre нет
    @post Код имеет вид `XXXX-XXXX-XXXX` и не повторяется (secrets).
    @return str
    @belief [INVARIANT] код существует только в памяти процесса экспорта и в ответе пользователю.
    """
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    groups = [raw[index:index + CODE_GROUPS] for index in range(0, CODE_LENGTH, CODE_GROUPS)]
    return "-".join(groups)


def normalize_code(code: str) -> str:
    """
    @contract Приводит код к каноническому виду для KDF.
    @pre code — пользовательский ввод (могут быть пробелы/дефисы/нижний регистр).
    @post Возвращает только base32-символы в верхнем регистре.
    @param code Введённый код.
    @return str
    @belief [INVARIANT] нормализация не логируется и не сохраняется.
    """
    return "".join(char for char in str(code or "").upper() if char in CODE_ALPHABET)


def derive_key(code: str, salt: bytes, *, n: int = KDF_N, r: int = KDF_R, p: int = KDF_P) -> bytes:
    """
    @contract Выводит 32-байтовый ключ из кода и соли (scrypt).
    @pre code нормализуем; salt >= 16 байт; параметры в допустимых пределах.
    @post Возвращает ключ AES-256; неверный код даёт другой ключ (проверка — по тегу GCM).
    @param code Код из чата.
    @param salt Соль из файла.
    @param n Стоимость (2^15 по умолчанию).
    @param r Размер блока.
    @param p Параллелизм.
    @return bytes
    @throws ValueError если параметры KDF вне допустимых границ.
    @belief [INVARIANT] 12 символов base32 дают ~2^60 вариантов: офлайн-перебор нецелесообразен.
    """
    if n < 2 ** 12 or n > 2 ** 18 or r < 1 or p < 1:
        raise ValueError("kdf parameters out of range")
    return hashlib.scrypt(
        normalize_code(code).encode("utf-8"),
        salt=salt,
        n=int(n),
        r=int(r),
        p=int(p),
        dklen=KDF_DKLEN,
        maxmem=128 * int(n) * int(r) * 2,
    )


def seal(key: bytes, plaintext: bytes) -> dict[str, str]:
    """
    @contract Шифрует данные AES-256-GCM со случайным nonce.
    @pre len(key) == 32; plaintext — байты.
    @post Возвращает base64-представления nonce/ciphertext/tag (тег отделён от шифртекста).
    @param key Ключ AES-256.
    @param plaintext Открытые данные.
    @return {"nonce": b64, "ciphertext": b64, "tag": b64}
    @throws ValueError если длина ключа неверна.
    @belief [INVARIANT] каждый вызов использует новый nonce (12 байт из CSPRNG).
    """
    if len(key) != 32:
        raise ValueError("key must be 32 bytes")
    nonce = secrets.token_bytes(NONCE_BYTES)
    sealed = AESGCM(key).encrypt(nonce, plaintext, None)
    ciphertext, tag = sealed[:-TAG_BYTES], sealed[-TAG_BYTES:]
    return {
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
    }


def unseal(key: bytes, nonce_b64: str, ciphertext_b64: str, tag_b64: str) -> bytes | None:
    """
    @contract Расшифровывает данные AES-256-GCM и проверяет тег.
    @pre len(key) == 32; строки — валидный base64.
    @post Возвращает открытые байты либо None при неверном ключе/повреждённых данных.
    @param key Ключ AES-256.
    @param nonce_b64 Nonce (base64).
    @param ciphertext_b64 Шифртекст (base64).
    @param tag_b64 Тег (base64).
    @return bytes | None
    @belief [INVARIANT] ошибка аутентификации не поднимается наружу: это штатный «неверный код».
    """
    try:
        nonce = base64.b64decode(nonce_b64, validate=True)
        ciphertext = base64.b64decode(ciphertext_b64, validate=True)
        tag = base64.b64decode(tag_b64, validate=True)
        return AESGCM(key).decrypt(nonce, ciphertext + tag, None)
    except (InvalidTag, ValueError):
        return None


class MasterCipher:
    """
    @class MasterCipher
    @contract Шифрование профиля at-rest мастер-ключом из ENV (AES-256-GCM).
              Без ключа (dev) считается выключенным: снимки хранятся как есть, пишется WARNING.
    @dependencies AESGCM
    @grace-markup v21.0
    """

    def __init__(self, master_key: str) -> None:
        raw = str(master_key or "").strip()
        self._key = hashlib.sha256(raw.encode("utf-8")).digest() if raw else b""

    @property
    def enabled(self) -> bool:
        """@contract True, если мастер-ключ задан и шифрование at-rest активно."""
        return len(self._key) == 32

    def seal_text(self, plaintext: str) -> str:
        """
        @contract Шифрует текст в компактную base64-строку `nonce.ct.tag`.
        @pre plaintext — произвольный текст; при выключенном шифровании возвращается как есть.
        @post Результат пригоден для хранения в TEXT-колонке.
        @param plaintext Открытый текст.
        @return str
        @belief [INVARIANT] без мастер-ключа данные не шифруются (только dev; в prod гейт).
        """
        if not self.enabled:
            return plaintext
        parts = seal(self._key, plaintext.encode("utf-8"))
        return ".".join((parts["nonce"], parts["ciphertext"], parts["tag"]))

    def open_text(self, blob: str) -> str | None:
        """
        @contract Расшифровывает строку, созданную seal_text.
        @pre blob — результат seal_text (или открытый JSON в dev-режиме).
        @post Возвращает текст либо None при повреждении/неверном ключе.
        @param blob Хранимая строка.
        @return str | None
        @belief [INVARIANT] при выключенном шифровании возвращает вход как есть.
        """
        if not self.enabled:
            return blob
        parts = str(blob or "").split(".")
        if len(parts) != 3:
            return None
        opened = unseal(self._key, parts[0], parts[1], parts[2])
        return opened.decode("utf-8") if opened is not None else None
