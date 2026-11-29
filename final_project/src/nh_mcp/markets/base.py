"""시장 인터페이스. 서비스는 요청의 시장(`Market`)으로 이 모양의 모듈을 고른다.

`DomesticMarket`의 공개 메서드 그대로다. 결과 타입(봉 흐름, 주문 행, 체결, 접수)은 국내 모듈의
것을 같이 쓴다.
"""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Protocol

from nh_mcp.domain import (
    AccountState,
    Contract,
    InstrumentRules,
    Market,
    Order,
    OrderError,
    OrderRequest,
    Quote,
    UserId,
)
from nh_mcp.markets.domestic import Ack, CandleSeries, Fill, Interval, OrderRow


class MarketModule(Protocol):
    name: Market
    currency: str

    async def contract(self, user_id: UserId, symbol: str) -> Contract | None:
        """그 시장의 종목. 해외는 그 사용자의 해외 키로 NH에 물어 만기를 채운다."""
        ...

    async def quote(self, user_id: UserId, symbol: str) -> Quote: ...

    async def candles(
        self,
        user_id: UserId,
        symbol: str,
        interval: Interval,
        period: tuple[date, date],
        limit: int,
    ) -> CandleSeries: ...

    async def account(self, user_id: UserId) -> AccountState: ...

    async def orders(self, user_id: UserId, day: date) -> tuple[list[Order], list[OrderError]]: ...

    async def todays_orders(self, user_id: UserId) -> list[OrderRow]: ...

    async def todays_fills(self, user_id: UserId) -> list[Fill] | None: ...

    async def orderable_qty(
        self, user_id: UserId, order: OrderRequest, upper_limit: Decimal | None
    ) -> int | None: ...

    async def send_order(self, user_id: UserId, order: OrderRequest) -> Ack: ...

    async def send_cancel(self, user_id: UserId, order: Order) -> Ack: ...


# 연결한 시장만 들어 있다. 없는 시장의 요청은 서비스가 막는다.
type Markets = Mapping[Market, MarketModule]


class ProductRules(Protocol):
    """종목의 주문 규칙(틱, 거래 시간). 국내 `DomesticProducts`, 해외 `OverseasProducts`."""

    async def rules_for(self, user_id: UserId, contract: Contract) -> InstrumentRules | None: ...
