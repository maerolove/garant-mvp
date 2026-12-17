# MODULE: core.enrich.models
# PURPOSE: Публичные модели обогащения по ИНН: только открытые данные организации, без ПДн.
# CONTRACT: OrgPublic содержит ровно публичные поля ЕГРЮЛ; руководители, телефоны, e-mail,
#           сотрудники и любые ПДн в модель не попадают и в БД не сохраняются.
# DEPENDENCIES: dataclasses
# GRACE-MARKUP: v21.0
"""Модели результата обогащения по ИНН (публичные данные организации)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Final

# Статусы результата обогащения (строки для логов и текстов, без значений ИНН).
STATUS_OK: Final[str] = "ok"
STATUS_NOT_FOUND: Final[str] = "not_found"
STATUS_UNAVAILABLE: Final[str] = "unavailable"
STATUS_DISABLED: Final[str] = "disabled"

# Белый список полей: всё, что не входит сюда, при разборе ответа отбрасывается.
PUBLIC_FIELDS: Final[tuple[str, ...]] = (
    "name_full",
    "name_short",
    "ogrn",
    "kpp",
    "inn",
    "status",
    "region",
    "city",
    "address",
    "okved",
)


@dataclass(frozen=True, slots=True)
class OrgPublic:
    """
    @class OrgPublic
    @contract Неизменяемый набор публичных реквизитов организации из ЕГРЮЛ/ЕГРИП.
    @dependencies нет
    @grace-markup v21.0
    """

    name_full: str = ""
    name_short: str = ""
    ogrn: str = ""
    kpp: str = ""
    inn: str = ""
    status: str = ""
    region: str = ""
    city: str = ""
    address: str = ""
    okved: str = ""
    source: str = ""  # api_fns | cache | manual — происхождение записи

    def to_dict(self) -> dict[str, str]:
        """
        @contract Сериализует модель в dict только из PUBLIC_FIELDS + source.
        @pre нет
        @post Лишние/запрещённые поля в результат не попадают по построению.
        @return dict[str, str]
        @belief [INVARIANT] в JSON для БД не может оказаться поле вне белого списка.
        """
        data: dict[str, Any] = asdict(self)
        allowed = set(PUBLIC_FIELDS) | {"source"}
        return {key: str(value) for key, value in data.items() if key in allowed}

    @property
    def display_name(self) -> str:
        """@contract Человекочитаемое имя: краткое, иначе полное, иначе прочерк."""
        return self.name_short or self.name_full or "________"


@dataclass(frozen=True, slots=True)
class EnrichResult:
    """
    @class EnrichResult
    @contract Результат шага обогащения: статус, публичные данные (если есть) и хеш ИНН для логов.
    @dependencies OrgPublic
    @grace-markup v21.0
    """

    status: str
    org: OrgPublic | None = None
    inn_hash: str = ""
    reason: str = ""  # короткая причина для пользователя, без echo введённого значения

    @property
    def ok(self) -> bool:
        """@contract True, если организация найдена (кэш или api-fns)."""
        return self.status == STATUS_OK and self.org is not None
