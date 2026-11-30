"""종목 찾기는 요청의 시장으로 국내 마스터나 해외 종목 정보를 고른다."""

import asyncio
from datetime import date

import httpx2
import pytest
from fakes import MASTER_SAMPLES, FakeMaster
from overseas_world import EXPIRY_RECORDED, OverseasWorld

from nh_mcp.domain import Market
from nh_mcp.markets.domestic_master import DomesticMaster, SearchResult
from nh_mcp.markets.overseas_master import parse
from nh_mcp.markets.overseas_products import CME_PRODUCTS, PRODUCT_EXPIRY
from nh_mcp.services.queries import KeyMissing, MarketUnsupported, Unavailable
from nh_mcp.services.symbols import SymbolService
from nh_mcp.store import users


class Setup(OverseasWorld):
    """마스터의 모든 허용 월물에 만기를 준다: 녹화한 셋은 그대로, 나머지는 그달 15일로 지어낸다."""

    def __init__(self) -> None:
        super().__init__()
        self.domestic_master = FakeMaster()
        domestic = DomesticMaster(self.clock, transport=httpx2.MockTransport(self.domestic_master))
        self.symbols = SymbolService(domestic, self.products)
        text = (MASTER_SAMPLES / "cme_fut.mst").read_text(encoding="utf-8")
        for row in parse(text, CME_PRODUCTS):
            if row.symbol not in EXPIRY_RECORDED:
                self.expiry(row.symbol, date(int(row.month[:4]), int(row.month[4:]), 15))

    def search(self, market: Market, query: str, limit: int = 20) -> SearchResult:
        return asyncio.run(self.symbols.search(self.user, market, query, limit))


def test_overseas_search_finds_months_in_order_with_contract_fields() -> None:
    setup = Setup()

    result = setup.search("overseas", "미니 S&P")

    assert [c.symbol for c in result.contracts] == [
        "ESZ26",
        "ESH27",
        "ESM27",
        "ESU27",
        "ESZ27",
        "ESH28",
        "ESM28",
        "ESU28",
        "ESZ28",
        "ESH29",
        "ESM29",
        "ESU29",
    ]
    first = result.contracts[0]
    assert (first.market, first.underlying, first.expiry) == ("overseas", "ES", date(2026, 12, 18))
    assert not result.truncated
    assert result.master_date == date(2026, 12, 1)


@pytest.mark.parametrize(
    ("query", "products"),
    [
        ("Crude Oil", {"CL", "MCL"}),  # 영문 종목명
        ("마이크로 금", {"MGC"}),
        ("nq", {"NQ", "MNQ"}),  # 품목코드
        ("clz29", {"CL"}),  # 종목코드
    ],
)
def test_overseas_search_matches_names_products_and_codes(query: str, products: set[str]) -> None:
    result = Setup().search("overseas", query, limit=100)

    assert {c.underlying for c in result.contracts} == products


def test_overseas_search_leaves_out_expired_months() -> None:
    setup = Setup()  # 2026-12-01. MGCZ26은 2026-11-30 만기(녹화).

    symbols = [c.symbol for c in setup.search("overseas", "마이크로 금").contracts]

    assert "MGCZ26" not in symbols
    assert symbols[0] == "MGCG27"


def test_overseas_search_marks_truncated_results_and_stops_asking() -> None:
    setup = Setup()

    result = setup.search("overseas", "WTI", limit=3)

    assert [c.symbol for c in result.contracts] == ["CLF27", "CLG27", "CLH27"]
    assert result.truncated
    assert setup.calls(PRODUCT_EXPIRY) == 4


def test_domestic_search_is_the_domestic_master() -> None:
    setup = Setup()

    by_market = setup.search("domestic", "코스피 200")
    master = asyncio.run(setup.symbols.domestic.search("코스피 200", "future", 20))

    assert by_market == master
    assert by_market.contracts[0].symbol == "A016C000"
    assert setup.nh.requests == []


def test_overseas_without_a_module_is_unsupported() -> None:
    setup = Setup()
    symbols = SymbolService(setup.symbols.domestic)

    with pytest.raises(MarketUnsupported):
        asyncio.run(symbols.search(setup.user, "overseas", "ES", 20))


def test_overseas_without_a_key_names_the_overseas_key() -> None:
    setup = Setup()
    other = users.get_or_create(setup.world.conn, "g-other", "o@example.com", setup.clock())

    with pytest.raises(KeyMissing) as caught:
        asyncio.run(setup.symbols.search(other, "overseas", "ES", 20))

    assert caught.value.market == "overseas"


def test_overseas_failures_are_unavailable() -> None:
    setup = Setup()
    setup.master.down = True
    with pytest.raises(Unavailable):
        setup.search("overseas", "ES")

    setup.master.down = False
    setup.nh.down = True
    with pytest.raises(Unavailable):
        setup.search("overseas", "ES")
