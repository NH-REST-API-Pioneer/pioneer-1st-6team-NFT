"""금액 문구는 계좌 통화의 단위를 붙이고 지수 표기를 쓰지 않는다."""

from decimal import Decimal

import pytest

from nh_mcp.domain import money


@pytest.mark.parametrize(
    ("amount", "currency", "text"),
    [
        (Decimal(1000000), "KRW", "1000000원"),
        (Decimal(1000), "USD", "1000달러"),
        (Decimal("487.50"), "USD", "487.50달러"),
        (Decimal("1E+3"), "USD", "1000달러"),
        (Decimal(500), "EUR", "500 EUR"),
    ],
)
def test_money_writes_the_amount_with_the_currency_unit(
    amount: Decimal, currency: str, text: str
) -> None:
    assert money(amount, currency) == text
