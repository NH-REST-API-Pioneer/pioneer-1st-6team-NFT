"""해외 종목 정보: 거래 시간 겹치기, 허용 목록, 틱·승수, 만기. 녹화한 모의 응답으로 확인한다."""

import asyncio
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
from overseas_world import OverseasWorld, body, every_row, recorded, rows_of, with_rows

from nh_mcp.domain import KST, Contract, InstrumentRules, Session, TickBand
from nh_mcp.markets.domestic import JsonObject
from nh_mcp.markets.domestic_master import MasterUnavailable
from nh_mcp.markets.overseas_master import CME_FUTURES_URL
from nh_mcp.markets.overseas_products import (
    CME_PRODUCTS,
    MARKET_OPERATIONS,
    MAX_PAGES,
    PRODUCT_DETAIL,
    PRODUCT_EXPIRY,
    parse_products,
    session,
)
from nh_mcp.nh.client import Credentials, NoResponse
from nh_mcp.nh.clients import KeyNotRegistered
from nh_mcp.nh.recording import Fixture
from nh_mcp.store import users

# CME 겨울 `08:00 ~ 07:00` ∩ 해외 모의 07:00~24:00.
CME = Session(time(8, 0), time.max, time.max)
ESZ26 = Contract(
    "overseas",
    "ESZ26",
    "미니 S&P 500 (202612)",
    "ES",
    "future",
    date(2026, 12, 18),
    Decimal(50),
    None,
)


@pytest.mark.parametrize(
    ("hours", "expected"),
    [
        ("08:00 ~ 07:00", CME),  # CME 겨울(측정)
        ("07:00 ~ 06:00", Session(time(7, 0), time.max, time.max)),  # 서머타임에 바뀐다면
        ("00:00 ~ 00:00", None),  # 거래 시간 없음
        ("09:10 ~ 06:00", Session(time(9, 10), time.max, time.max)),  # EUREX 모양
        ("08:00 ~ 23:30", Session(time(8, 0), time(23, 30), time(23, 30))),
        ("06:00 ~ 08:00", Session(time(7, 0), time(8, 0), time(8, 0))),
        ("08:00~07:00", CME),
        ("08:00 ~ 07:30", None),  # 07:00~07:30과 08:00~24:00 두 구간
        ("01:00 ~ 06:00", None),  # 모의 시간과 겹치지 않음
        ("24:00 ~ 07:00", None),
        ("08:60 ~ 07:00", None),
        ("08:00 ~ 07:00 ~ 01:00", None),
        ("8:00 ~ 7:00", None),
        ("", None),
        ("모름", None),
    ],
)
def test_session_is_exchange_hours_within_the_mock_window(
    hours: str, expected: Session | None
) -> None:
    assert session(hours) == expected


def test_recorded_tables_give_the_eight_products_with_decimal_ticks() -> None:
    products = parse_products(every_row("product-detail"), every_row("market-operations"))

    assert set(products) == set(CME_PRODUCTS)
    assert {code: str(p.tick) for code, p in products.items()} == {
        "ES": "0.25",
        "MES": "0.25",
        "NQ": "0.25",
        "MNQ": "0.25",
        "CL": "0.01",
        "MCL": "0.01",
        "GC": "0.1",
        "MGC": "0.1",
    }
    assert {code: str(p.multiplier) for code, p in products.items()} == {
        "ES": "50",
        "MES": "5",
        "NQ": "20",
        "MNQ": "2",
        "CL": "1000",
        "MCL": "100",
        "GC": "100",
        "MGC": "10",
    }
    assert {p.session for p in products.values()} == {CME}


def replace_row(rows: list[JsonObject], code: str, **fields: str) -> list[JsonObject]:
    return [r | fields if r.get("occurs1_prd_cd") == code else r for r in rows]


@pytest.mark.parametrize(
    "fields",
    [
        {"occurs1_cur_cd": "JPY"},
        {"occurs1_exch_cd": "EUREX"},
        {"occurs1_fut_opt_div_cd": "O"},
        {"occurs1_tick_unt": "abc"},
        {"occurs1_tick_unt": "0"},
        {"occurs1_tick_unt": "NaN"},
        {"occurs1_ctr_unt": ""},
        {"occurs1_tick_val": "25.0"},  # 틱 곱하기 승수(12.5)와 다르면 승수로 읽지 않는다
    ],
)
def test_a_detail_row_that_breaks_a_rule_leaves_that_product_out(fields: dict[str, str]) -> None:
    details = replace_row(every_row("product-detail"), "ES", **fields)

    products = parse_products(details, every_row("market-operations"))

    assert set(products) == set(CME_PRODUCTS) - {"ES"}


@pytest.mark.parametrize("hours", ["00:00 ~ 00:00", "08:00 ~ 07:30", ""])
def test_unreadable_hours_leave_that_product_out(hours: str) -> None:
    operations = replace_row(every_row("market-operations"), "ES", occurs1_trd_tm_inf=hours)

    products = parse_products(every_row("product-detail"), operations)

    assert set(products) == set(CME_PRODUCTS) - {"ES"}


def test_a_product_missing_from_market_operations_is_left_out() -> None:
    operations = [r for r in every_row("market-operations") if r.get("occurs1_prd_cd") != "MGC"]

    assert "MGC" not in parse_products(every_row("product-detail"), operations)


class Setup(OverseasWorld):
    def contract(self, symbol: str) -> Contract | None:
        return asyncio.run(self.products.contract(self.user, symbol))

    def rules(self, contract: Contract) -> InstrumentRules | None:
        return asyncio.run(self.products.rules_for(self.user, contract))

    def detail_pages(self, first: list[JsonObject], second: list[JsonObject]) -> None:
        page1, page2 = body("product-detail-1"), body("product-detail-2")
        self.pages(PRODUCT_DETAIL, with_rows(page1, first), with_rows(page2, second))


def test_a_listed_month_has_a_contract_and_rules() -> None:
    setup = Setup()

    contract = setup.contract("ESZ26")

    assert contract == ESZ26
    assert setup.rules(ESZ26) == InstrumentRules(
        ESZ26, (TickBand(Decimal(0), Decimal("0.25")),), CME
    )


def test_ticks_are_decimals_from_product_detail() -> None:
    setup = Setup()
    setup.clock.now = datetime(2026, 11, 30, 9, 0, tzinfo=KST)

    ticks: dict[str, tuple[TickBand, ...]] = {}
    for symbol in ("ESZ26", "CLZ29", "MGCZ26"):
        found = setup.contract(symbol)
        assert found is not None
        rules = setup.rules(found)
        assert rules is not None
        ticks[symbol] = rules.ticks

    assert ticks == {
        "ESZ26": (TickBand(Decimal(0), Decimal("0.25")),),
        "CLZ29": (TickBand(Decimal(0), Decimal("0.01")),),
        "MGCZ26": (TickBand(Decimal(0), Decimal("0.1")),),
    }
    assert all(isinstance(t[0].tick, Decimal) for t in ticks.values())


def test_requests_are_the_recorded_ones() -> None:
    setup = Setup()

    setup.contract("ESZ26")

    def key(path: str, payload: object) -> str:
        return path + json.dumps(payload, sort_keys=True)

    names = ["product-detail-1", "product-detail-2", "market-operations-1", "market-operations-2"]
    expected: list[Fixture] = [*map(recorded, names), recorded("product-expiry-ESZ26")]
    assert sorted(key(p, q) for p, q in setup.nh.requests) == sorted(
        key(f.path, f.request) for f in expected
    )


@pytest.mark.parametrize("symbol", ["NIYZ26", "FDXZ26", "6EZ26", "XXXZ26", "S_6EH27-Z26", ""])
def test_symbols_outside_the_list_have_no_contract_and_no_expiry_call(symbol: str) -> None:
    setup = Setup()

    assert setup.contract(symbol) is None
    assert setup.calls(PRODUCT_EXPIRY) == 0


def test_a_product_not_in_dollars_has_no_contract() -> None:
    setup = Setup()
    rows1, rows2 = rows_of(body("product-detail-1")), rows_of(body("product-detail-2"))
    setup.detail_pages(replace_row(rows1, "ES", occurs1_cur_cd="JPY"), rows2)

    assert setup.contract("ESZ26") is None
    assert setup.contract("CLZ29") is not None


def test_unreadable_hours_give_no_contract() -> None:
    setup = Setup()
    page1 = body("market-operations-1")
    rows = replace_row(rows_of(page1), "ES", occurs1_trd_tm_inf="00:00 ~ 00:00")
    setup.pages(MARKET_OPERATIONS, with_rows(page1, rows), body("market-operations-2"))

    assert setup.contract("ESZ26") is None


def test_an_unknown_expiry_gives_no_contract() -> None:
    setup = Setup()

    assert setup.contract("ESH27") is None  # 만기 응답에 행이 없다
    assert setup.calls(PRODUCT_EXPIRY) == 1


def test_an_expired_month_is_dropped_from_the_next_day() -> None:
    setup = Setup()
    setup.clock.now = datetime(2026, 11, 30, 23, 0, tzinfo=KST)

    found = setup.contract("MGCZ26")
    assert found is not None
    assert found.expiry == date(2026, 11, 30)

    setup.clock.now = datetime(2026, 12, 1, 0, 1, tzinfo=KST)
    assert setup.contract("MGCZ26") is None
    assert setup.contract("ESZ26") == ESZ26


def test_a_product_on_the_second_page_is_found() -> None:
    setup = Setup()
    rows1, rows2 = rows_of(body("product-detail-1")), rows_of(body("product-detail-2"))
    es = [r for r in rows1 if r.get("occurs1_prd_cd") == "ES"]
    setup.detail_pages([r for r in rows1 if r not in es], [*rows2, *es])

    assert setup.contract("ESZ26") == ESZ26
    keys = [payload["nxt_key"] for path, payload in setup.nh.requests if path == PRODUCT_DETAIL]
    assert keys == ["", "O_SI"]


def test_pages_that_never_end_are_unavailable_and_not_kept() -> None:
    setup = Setup()
    page2 = body("product-detail-2")
    setup.pages(PRODUCT_DETAIL, body("product-detail-1"), page2 | {"nxt_key": "O_SI"})

    for _ in range(2):
        with pytest.raises(MasterUnavailable):
            setup.contract("ESZ26")

    assert setup.calls(PRODUCT_DETAIL) == 2 * MAX_PAGES


def test_empty_tables_are_unavailable_and_not_kept() -> None:
    setup = Setup()
    setup.detail_pages([], [])

    with pytest.raises(MasterUnavailable):
        setup.contract("ESZ26")
    setup.detail_pages(rows_of(body("product-detail-1")), rows_of(body("product-detail-2")))
    assert setup.contract("ESZ26") == ESZ26


def test_tables_are_fetched_once_per_kst_day_and_each_expiry_once() -> None:
    setup = Setup()

    for symbol in ("ESZ26", "ESZ26", "CLZ29"):
        setup.contract(symbol)
    setup.rules(ESZ26)

    assert setup.master.requested == [CME_FUTURES_URL]
    assert (setup.calls(PRODUCT_DETAIL), setup.calls(MARKET_OPERATIONS)) == (2, 2)
    assert setup.calls(PRODUCT_EXPIRY) == 2

    setup.clock.now += timedelta(days=1)
    setup.contract("ESZ26")

    assert len(setup.master.requested) == 2
    assert (setup.calls(PRODUCT_DETAIL), setup.calls(PRODUCT_EXPIRY)) == (4, 3)


def test_another_user_shares_the_same_tables() -> None:
    setup = Setup()
    other = users.get_or_create(setup.world.conn, "g-other", "o@example.com", setup.clock())
    asyncio.run(setup.world.store.register(other, "overseas", Credentials("os-3", "os-4")))

    setup.contract("ESZ26")
    assert asyncio.run(setup.products.contract(other, "ESZ26")) == ESZ26
    assert setup.calls(PRODUCT_DETAIL) == 2
    assert setup.calls(PRODUCT_EXPIRY) == 1


def test_a_user_without_an_overseas_key_cannot_load_anything() -> None:
    setup = Setup()
    other = users.get_or_create(setup.world.conn, "g-other", "o@example.com", setup.clock())

    with pytest.raises(KeyNotRegistered) as caught:
        asyncio.run(setup.products.contract(other, "ESZ26"))

    assert caught.value.market == "overseas"
    assert setup.nh.requests == []
    assert setup.master.requested == []


def test_no_response_is_raised_and_not_kept() -> None:
    setup = Setup()
    setup.nh.down = True

    with pytest.raises(NoResponse):
        setup.contract("ESZ26")
    assert setup.rules(ESZ26) is None

    setup.nh.down = False
    assert setup.contract("ESZ26") == ESZ26


def test_an_expiry_without_a_response_is_asked_again() -> None:
    setup = Setup()
    setup.contract("CLZ29")
    setup.nh.down_paths.add(PRODUCT_EXPIRY)

    with pytest.raises(NoResponse):
        setup.contract("ESZ26")

    setup.nh.down_paths.clear()
    assert setup.contract("ESZ26") == ESZ26


def test_no_master_is_unavailable() -> None:
    setup = Setup()
    setup.master.down = True

    with pytest.raises(MasterUnavailable):
        setup.contract("ESZ26")
    assert setup.rules(ESZ26) is None
