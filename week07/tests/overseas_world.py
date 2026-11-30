"""해외 종목 시험용: 녹화한 해외 응답(2026-11-28·29, 모의)과 그것을 돌려주는 가짜 NH.

녹화 파일은 `fixtures/nh/overseas/`, CME 마스터 견본은 `fixtures/master/cme_fut.mst`(실제 파일에서
허용 8품목 행 100개와 걸러져야 할 NIY·6E·스프레드 행만 남김)다.
"""

import asyncio
from datetime import date
from pathlib import Path

import httpx2
from fakes import FakeMaster, FakeNH, World

from nh_mcp.domain import JsonValue, UserId
from nh_mcp.markets.domestic import JsonObject
from nh_mcp.markets.overseas_products import (
    MARKET_OPERATIONS,
    PRODUCT_DETAIL,
    PRODUCT_EXPIRY,
    OverseasProducts,
)
from nh_mcp.nh.client import Credentials
from nh_mcp.nh.recording import Fixture
from nh_mcp.store import users

RECORDED = Path(__file__).resolve().parent / "fixtures" / "nh" / "overseas"
# 녹화한 만기 응답이 있는 종목. ESZ26 2026-12-18, CLZ29 2029-11-19, MGCZ26 2026-11-30.
EXPIRY_RECORDED = ("ESZ26", "CLZ29", "MGCZ26")


def recorded(name: str) -> Fixture:
    return Fixture.load(RECORDED / f"{name}.json")


def body(name: str) -> JsonObject:
    found = recorded(name).body
    assert isinstance(found, dict)
    return found


def rows_of(page: JsonObject) -> list[JsonObject]:
    rows: JsonValue = page.get("Occurs1")
    assert isinstance(rows, list)
    return [row for row in rows if isinstance(row, dict)]


def every_row(name: str) -> list[JsonObject]:
    """녹화한 두 쪽(-1, -2)의 행 전부."""
    return [*rows_of(body(f"{name}-1")), *rows_of(body(f"{name}-2"))]


def with_rows(page: JsonObject, rows: list[JsonObject]) -> JsonObject:
    """녹화한 쪽에서 행만 바꾼 것."""
    changed = dict(page)
    changed["Occurs1"] = list[JsonValue](rows)
    return changed


def pages(nh: FakeNH, path: str, first: JsonObject, second: JsonObject) -> None:
    """첫 쪽(nxt_key 공백)과, 첫 쪽이 준 nxt_key로 물었을 때의 둘째 쪽."""
    nh.reply_where(path, "nxt_key", "", first)
    nh.reply_where(path, "nxt_key", str(first["nxt_key"]), second)


def stock(nh: FakeNH) -> None:
    """녹화한 품목 표·거래 시간(두 쪽씩)과 만기를 가짜 NH에 넣는다. 녹화에 없는 종목의 만기는 행
    없는 응답이다(만기 모름)."""
    pages(nh, PRODUCT_DETAIL, body("product-detail-1"), body("product-detail-2"))
    pages(nh, MARKET_OPERATIONS, body("market-operations-1"), body("market-operations-2"))
    nh.reply(PRODUCT_EXPIRY, body("product-expiry-no-rows"))
    for symbol in EXPIRY_RECORDED:
        nh.reply_for(PRODUCT_EXPIRY, symbol, body(f"product-expiry-{symbol}"))


def expiry_body(symbol: str, expiry: date) -> JsonObject:
    """녹화한 ESZ26 만기 응답과 같은 모양에 종목과 만기일만 바꾼 것."""
    page = body("product-expiry-ESZ26")
    row = rows_of(page)[0] | {"occurs1_sym": symbol, "occurs1_exp_dt": expiry.strftime("%Y%m%d")}
    return with_rows(page, [row])


class OverseasWorld:
    """해외 키를 등록한 사용자 하나와, 녹화한 품목 표·만기를 돌려주는 가짜 NH·개발자센터.

    녹화에 없는 종목의 만기는 행 없는 응답이다(만기 모름).
    """

    def __init__(self) -> None:
        self.nh = FakeNH()
        self.world = World(nh=httpx2.MockTransport(self.nh))
        self.clock = self.world.clock
        self.master = FakeMaster()
        self.user: UserId = users.get_or_create(
            self.world.conn, "g-admin", "admin@example.com", self.clock()
        )
        asyncio.run(
            self.world.store.register(self.user, "overseas", Credentials("fake-os-1", "fake-os-2"))
        )
        self.products = OverseasProducts(
            self.world.pool, self.clock, httpx2.MockTransport(self.master)
        )
        stock(self.nh)

    def pages(self, path: str, first: JsonObject, second: JsonObject) -> None:
        pages(self.nh, path, first, second)

    def expiry(self, symbol: str, expiry: date) -> None:
        self.nh.reply_for(PRODUCT_EXPIRY, symbol, expiry_body(symbol, expiry))

    def calls(self, path: str) -> int:
        return self.nh.paths().count(path)
