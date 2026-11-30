"""조회 서비스는 요청의 시장으로 시장 모듈을 고른다. 연결하지 않은 시장은 마스터·NH 전에 막는다.

해외 종목은 그 사용자의 해외 키로 NH에 물어 찾으므로 NH 예외도 서비스 예외가 된다.
"""

import asyncio

import httpx2
import pytest
from fakes import FakeNH, World
from overseas_world import OverseasWorld, recorded

from nh_mcp.domain import UserId
from nh_mcp.markets.domestic import DomesticMarket
from nh_mcp.markets.domestic_master import DomesticMaster
from nh_mcp.markets.overseas import PRICE, OverseasMarket
from nh_mcp.services.queries import (
    KeyMissing,
    MarketUnsupported,
    QueryService,
    Unavailable,
    UnknownSymbol,
)
from nh_mcp.store import users


def test_a_market_with_no_module_is_unsupported_before_the_master_or_nh() -> None:
    nh = FakeNH()
    world = World(nh=httpx2.MockTransport(nh))
    master = DomesticMaster(world.clock, transport=httpx2.MockTransport(world.master))
    queries = QueryService({"domestic": DomesticMarket(world.pool, master, world.clock)})

    with pytest.raises(MarketUnsupported) as caught:
        asyncio.run(queries.contract(UserId(1), "overseas", "ESZ26"))
    with pytest.raises(MarketUnsupported):
        asyncio.run(queries.account(UserId(1), "overseas"))

    assert caught.value.market == "overseas"
    assert world.master.requested == []
    assert nh.paths() == []


class Overseas(OverseasWorld):
    def __init__(self) -> None:
        super().__init__()
        market = OverseasMarket(self.world.pool, self.products, self.clock)
        self.queries = QueryService({"overseas": market})


def test_overseas_contract_is_looked_up_with_that_users_key() -> None:
    setup = Overseas()

    contract = asyncio.run(setup.queries.contract(setup.user, "overseas", "ESZ26"))

    assert (contract.market, contract.symbol, contract.multiplier) == ("overseas", "ESZ26", 50)


def test_overseas_contract_failures_become_service_errors() -> None:
    setup = Overseas()
    other = users.get_or_create(setup.world.conn, "g-other", "o@example.com", setup.clock())

    with pytest.raises(KeyMissing) as caught:
        asyncio.run(setup.queries.contract(other, "overseas", "ESZ26"))
    assert caught.value.market == "overseas"

    setup.nh.down = True
    with pytest.raises(Unavailable):
        asyncio.run(setup.queries.contract(setup.user, "overseas", "ESZ26"))


@pytest.mark.parametrize("name", ["price-unknown", "price-wrong-exchange"])
def test_an_unknown_or_blank_overseas_quote_is_an_unknown_symbol(name: str) -> None:
    """모르면 막는다(불변식 4): ETR029도, 거래소가 틀려 빈 칸인 시세도 시세로 내보내지 않는다."""
    setup = Overseas()
    contract = asyncio.run(setup.queries.contract(setup.user, "overseas", "ESZ26"))
    fixture = recorded(name)
    assert isinstance(fixture.body, dict)
    setup.nh.reply(PRICE, fixture.body, fixture.status)

    with pytest.raises(UnknownSymbol):
        asyncio.run(setup.queries.quote(setup.user, contract))
