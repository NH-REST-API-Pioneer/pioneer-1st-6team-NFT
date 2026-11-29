"""옵션 보유 기록 맞추기와, 그것을 붙인 계좌 조회(`docs/options.md` "만기 처리").

계좌를 받을 때마다(조회 도구 `get_account`와 주문 점검 `OrderService._check`) 옵션 잔고를 사용자별
기록에 맞춘다. 다 읽지 못한 계좌로는 아무것도 바꾸지 않는다(`option_holdings.reconcile`).
"""

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import timedelta

from nh_mcp.domain import (
    OPTION_KINDS,
    AccountState,
    Contract,
    ContractKind,
    Market,
    Position,
    UserId,
)
from nh_mcp.markets.base import Markets
from nh_mcp.markets.domestic_master import MasterUnavailable
from nh_mcp.nh.client import NHError
from nh_mcp.nh.clients import KeyNotRegistered
from nh_mcp.nh.limits import UnknownApi
from nh_mcp.services.queries import call_nh, market_for
from nh_mcp.store import option_holdings
from nh_mcp.store.option_holdings import Holding

EXPIRED_WINDOW = timedelta(days=7)


@dataclass(frozen=True)
class AccountView:
    """get_account가 보여 줄 것. kinds는 보유 종목 → 종류(마스터에 없는 종목은 빠진다),
    expired는 최근 7일 안에 행사 또는 소멸로 닫힌 옵션이다. 보유의 이름이 비었으면(해외 잔고에는
    종목명 칸이 없다) 종목 정보의 이름을 넣었다."""

    account: AccountState
    kinds: Mapping[str, ContractKind]
    expired: list[Holding]


def _named(position: Position, contracts: Mapping[str, Contract]) -> Position:
    found = contracts.get(position.symbol)
    if position.name or found is None:
        return position
    return replace(position, name=found.name)


class HoldingService:
    def __init__(self, conn: sqlite3.Connection, markets: Markets) -> None:
        self._conn = conn
        self._markets = markets

    async def account(self, user_id: UserId, market: Market) -> AccountView:
        account = await call_nh(market_for(self._markets, market).account(user_id))
        contracts = await self.record(user_id, account)
        since = account.as_of - EXPIRED_WINDOW
        expired = option_holdings.expired_since(self._conn, user_id, account.market, since)
        named = replace(account, positions=[_named(p, contracts) for p in account.positions])
        return AccountView(named, {s: c.kind for s, c in contracts.items()}, expired)

    async def record(self, user_id: UserId, account: AccountState) -> dict[str, Contract]:
        """기록을 맞추고, 보유 종목 중 마스터에 있는 것을 돌려준다.

        마스터를 받지 못하면 빈 표다. 그래도 잔고에서 사라진 행은 닫는다(만기일은 기록에 있다).
        해외 종목 정보는 NH에 물어 받으므로 NH 실패도 받지 못한 것으로 본다.
        """
        market = market_for(self._markets, account.market)
        contracts: dict[str, Contract] = {}
        try:
            for symbol in {p.symbol for p in account.positions}:
                found = await market.contract(user_id, symbol)
                if found is not None:
                    contracts[symbol] = found
        except (MasterUnavailable, NHError, KeyNotRegistered, UnknownApi):
            contracts = {}
        expiries = {s: c.expiry for s, c in contracts.items() if c.kind in OPTION_KINDS}
        option_holdings.reconcile(self._conn, user_id, account, expiries)
        return contracts
