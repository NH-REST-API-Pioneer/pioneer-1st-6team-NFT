"""조회 유스케이스: 시세, 차트, 계좌, 주문 내역.

NH 쪽 예외를 서비스 예외로 바꾼다. 도구는 nh와 markets를 직접 부르지 않는다.
종목코드는 종목 마스터에 있는 것만 받는다. AI가 지어낸 코드로 NH를 부르지 않는다.
"""

from collections.abc import Awaitable
from datetime import date

from nh_mcp.domain import (
    AccountState,
    Candle,
    Contract,
    Market,
    Order,
    OrderError,
    Quote,
    UserId,
)
from nh_mcp.markets.base import MarketModule, Markets
from nh_mcp.markets.domestic import CandleSeries, Interval, NoSuchSymbol
from nh_mcp.markets.domestic_master import MasterUnavailable
from nh_mcp.nh.client import NoResponse, Rejected
from nh_mcp.nh.clients import KeyNotRegistered
from nh_mcp.nh.limits import UnknownApi


class KeyMissing(Exception):
    def __init__(self, market: Market) -> None:
        super().__init__(market)
        self.market: Market = market


class Unavailable(Exception):
    """NH가 답하지 않았다. 잠시 뒤 다시 시도할 수 있다."""


class BrokerRejected(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code} {message}".strip())
        self.code = code
        self.message = message


class UnknownSymbol(Exception):
    """종목 마스터에 없거나 NH가 모르는 종목코드다."""


class MarketUnsupported(Exception):
    """연결하지 않은 시장이다. 서버는 국내·해외를 모두 연결한다. 시장 하나만 넣은 테스트 조립에서만
    온다."""

    def __init__(self, market: Market) -> None:
        super().__init__(market)
        self.market: Market = market


def market_for(markets: Markets, market: Market) -> MarketModule:
    """요청 시장의 모듈. 연결하지 않은 시장이면 MarketUnsupported."""
    module = markets.get(market)
    if module is None:
        raise MarketUnsupported(market)
    return module


async def call_nh[T](work: Awaitable[T]) -> T:
    """NH 조회 예외를 서비스 예외로 바꾼다. 주문 서비스도 조회에는 이것을 쓴다."""
    try:
        return await work
    except KeyNotRegistered as exc:
        raise KeyMissing(exc.market) from None
    except NoResponse:
        raise Unavailable() from None
    except Rejected as exc:
        raise BrokerRejected(exc.code, exc.message) from None
    except UnknownApi:
        raise Unavailable() from None
    except NoSuchSymbol as exc:
        raise UnknownSymbol(exc.symbol) from None


class QueryService:
    """요청의 시장으로 시장 모듈을 고른다. 시세와 봉은 종목 마스터에서 찾은 종목(`contract`)으로만
    부르고, 그 종목의 시장 모듈로 간다."""

    def __init__(self, markets: Markets) -> None:
        self._markets = markets

    def currency(self, market: Market) -> str:
        """그 시장의 가격·계좌 통화(시장 모듈의 `currency`, 국내 KRW·해외 USD)."""
        return market_for(self._markets, market).currency

    async def contract(self, user_id: UserId, market: Market, symbol: str) -> Contract:
        """종목 마스터의 종목. 없으면 UnknownSymbol, 마스터를 못 받으면 Unavailable.

        해외는 그 사용자의 해외 키로 NH에 물으므로 NH 예외도 서비스 예외로 바꾼다(`call_nh`).
        """
        module = market_for(self._markets, market)
        try:
            contract = await call_nh(module.contract(user_id, symbol))
        except MasterUnavailable:
            raise Unavailable() from None
        if contract is None:
            raise UnknownSymbol(symbol)
        return contract

    async def quote(self, user_id: UserId, contract: Contract) -> Quote:
        module = market_for(self._markets, contract.market)
        return await call_nh(module.quote(user_id, contract.symbol))

    async def candles(
        self,
        user_id: UserId,
        contract: Contract,
        interval: Interval,
        period: tuple[date, date],
        limit: int,
    ) -> list[Candle]:
        return (await self.candle_series(user_id, contract, interval, period, limit)).candles

    async def candle_series(
        self,
        user_id: UserId,
        contract: Contract,
        interval: Interval,
        period: tuple[date, date],
        limit: int,
    ) -> CandleSeries:
        """봉과, 기간 앞쪽까지 다 받았는지. 백테스트는 다 받지 못한 흐름을 알린다."""
        module = market_for(self._markets, contract.market)
        return await call_nh(module.candles(user_id, contract.symbol, interval, period, limit))

    async def account(self, user_id: UserId, market: Market) -> AccountState:
        return await call_nh(market_for(self._markets, market).account(user_id))

    async def orders(
        self, user_id: UserId, market: Market, day: date
    ) -> tuple[list[Order], list[OrderError]]:
        return await call_nh(market_for(self._markets, market).orders(user_id, day))
