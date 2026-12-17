# MODULE: core.tariffs
# PURPOSE: Единственный источник цен (legal/tariffs.yaml): загрузка, поиск SKU, статус billing.
# CONTRACT: Тарифы не дублируются в коде; цены берутся только из YAML. price_for() возвращает
#           None, если цена SKU не задана (null) — подставлять выдуманную цифру запрещено.
# DEPENDENCIES: PyYAML, pathlib
# GRACE-MARKUP: v21.0
"""Чтение тарифной сетки. billing выключен; оплата — по счёту вне MVP."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

import yaml


class TariffError(RuntimeError):
    """
    @class TariffError
    @contract Ошибка загрузки тарифной сетки (нет файла, битый YAML, нет skus).
    @dependencies нет
    @grace-markup v21.0
    """


class TariffBook:
    """
    @class TariffBook
    @contract Неизменяемый снимок tariffs.yaml: skus по коду, draft-цены, флаг billing.
    @dependencies нет
    @grace-markup v21.0
    """

    def __init__(self, skus: dict[str, dict[str, Any]], *, billing: bool, version: str) -> None:
        self._skus = skus
        self._billing = billing
        self._version = version

    @property
    def version(self) -> str:
        """@contract Версия тарифной сетки из YAML."""
        return self._version

    @property
    def billing_enabled(self) -> bool:
        """@contract True, только если в YAML billing: on (в MVP — off)."""
        return self._billing

    def sku(self, code: str) -> dict[str, Any] | None:
        """@contract SKU по коду (free / package_once / support_cycle) или None."""
        return self._skus.get(code)

    def price_for(self, code: str) -> str | None:
        """
        @contract Числовая цена SKU строкой для подстановки в документы.
        @pre code — код SKU из tariffs.yaml.
        @post None, если SKU/цена не заданы (null): выдумывать цифру запрещено.
        @param code Код SKU.
        @return str | None (например, "30000")
        @belief [INVARIANT: price_source] любая цена в DOCX приходит только отсюда.
        """
        item = self._skus.get(code)
        if not item:
            return None
        raw = item.get("price")
        if raw is None or isinstance(raw, bool):
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if value <= 0:
            return None
        return str(int(value)) if value.is_integer() else f"{value:.2f}"

    @classmethod
    def load(cls, path: Path) -> "TariffBook":
        """
        @contract Загружает и валидирует tariffs.yaml.
        @pre path — YAML с секцией skus (список словарей с code/price).
        @post Словарь skus по коду; billing трактуется как on только при значении "on"/true.
        @param path Путь к tariffs.yaml.
        @return TariffBook
        @throws TariffError если файл отсутствует/битый или skus пуст.
        @belief [INVARIANT: fail_loud_tariffs] без тарифной сетки сервис не собирает КП/договор.
        """
        file_path = Path(path)
        if not file_path.is_file():
            raise TariffError(f"tariffs not found: {file_path.name}")
        try:
            raw = yaml.safe_load(file_path.read_text(encoding="utf-8-sig"))
        except (OSError, yaml.YAMLError) as exc:
            raise TariffError(f"tariffs unreadable: {type(exc).__name__}") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("skus"), list) or not raw["skus"]:
            raise TariffError("tariffs has no skus list")
        skus: dict[str, dict[str, Any]] = {}
        for item in raw["skus"]:
            if isinstance(item, dict) and str(item.get("code") or "").strip():
                skus[str(item["code"]).strip()] = dict(item)
        if not skus:
            raise TariffError("tariffs skus have no code")
        billing_raw = raw.get("billing", "off")
        billing = billing_raw is True or str(billing_raw).strip().lower() == "on"
        return cls(skus, billing=billing, version=str(raw.get("version", "1")))


__all__: Final[tuple[str, ...]] = ("TariffBook", "TariffError")
