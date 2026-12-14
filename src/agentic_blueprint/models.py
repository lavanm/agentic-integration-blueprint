"""Domain model for the order-to-cash flow."""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, computed_field


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OrderLine(_Model):
    sku: str = Field(pattern=r"^[A-Z0-9-]{2,32}$")
    quantity: int = Field(gt=0, le=10_000)
    unit_price: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class Order(_Model):
    order_id: str = Field(pattern=r"^[A-Za-z0-9-]{3,64}$")
    customer_id: str = Field(pattern=r"^[A-Za-z0-9-]{2,32}$")
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    lines: list[OrderLine] = Field(min_length=1, max_length=100)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def total(self) -> Decimal:
        return sum((line.unit_price * line.quantity for line in self.lines), Decimal("0"))
