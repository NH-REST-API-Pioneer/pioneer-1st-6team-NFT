"""해외(CME 달러 선물)를 국내와 같은 도구로: 종목 찾기, 시세, 봉, 계좌, 주문 내역, 미리보기 → 주문 →
취소, 한도. M8 완료 기준(설계 8절)을 MCP 클라이언트로 실제 HTTP 서버를 불러 확인한다.

해외 조회는 녹화(`fixtures/nh/overseas/`, 2026-11-28·29 모의)로 답한다. 주문·취소 응답은 녹화하지
않아(주문 TR은 부르지 않는다) 명세 필드와 사용자의 week04 모의 시장가 주문 응답 모양으로 만든
가짜다. 시계는 2026-12-01(화) 10:00 KST. ESZ26은 틱 0.25, 승수 50, 만기 2026-12-18이고, 주문 시간은
CME `08:00 ~ 07:00`과 해외 모의 07:00~24:00이 겹치는 평일 08:00~24:00이다.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from conftest import Serve
from fakes import ADMIN, T0, FakeNH, World
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from overseas_world import RECORDED, body, stock, with_rows

from nh_mcp.domain import KST, Market, OrderRequest, RiskLimits, UserId
from nh_mcp.markets import domestic as home
from nh_mcp.markets import overseas as abroad
from nh_mcp.markets.domestic import JsonObject
from nh_mcp.markets.domestic_products import PRODUCT_DETAIL
from nh_mcp.markets.overseas_products import PRODUCT_EXPIRY
from nh_mcp.nh.client import Credentials
from nh_mcp.nh.recording import Fixture
from nh_mcp.store import limits, orders, users
from nh_mcp.store.orders import Origin, Outcome

LIMITS = RiskLimits(Decimal(1000), 2, 2)  # 해외는 하루 손실 1,000달러, 국내는 1,000원
BUY: dict[str, Any] = {
    "symbol": "ESZ26",
    "side": "buy",
    "type": "limit",
    "quantity": 1,
    "price": "6800.25",
}
HOME_BUY: dict[str, Any] = {
    "symbol": "A016C000",
    "side": "buy",
    "type": "limit",
    "quantity": 1,
    "price": "784.55",
}
NAME = "미니 S&P 500 (202612)"  # cme_fut 마스터의 ESZ26 한글 종목명
# week04 모의 시장가 주문 응답(2026-11-11)의 모양.
ACCEPTED: JsonObject = {
    "ord_no": "0000000477",
    "org_ord_no": "0000000000",
    "sym": "ESZ26",
    "err_msg": "주문이 정상처리 되었습니다.",
    "qt_div_cd": "1",
    "err_cd": "00000",
}
CANCELLED: JsonObject = ACCEPTED | {"ord_no": "0000000478", "org_ord_no": "0000000477"}
DAILY_KEYS = ("99999999", "20241007000000" + "9" * 18)


def home_recorded(name: str) -> JsonObject:
    found = Fixture.load(RECORDED.parent / "domestic" / f"{name}.json").body
    assert isinstance(found, dict)
    return found


def resting(order_no: str = "0000000477") -> JsonObject:
    """오늘 10:00:01에 접수된 ESZ26 지정가 6800.25 매수 1계약, 미체결."""
    return {
        "occurs1_ord_no": order_no,
        "occurs1_org_ord_no": "0000000000",
        "occurs1_sym": "ESZ26",
        "occurs1_ord_sts": "1",
        "occurs1_trd_tp": "1",
        "occurs1_qt_tp": "1",
        "occurs1_ord_tp": "2",
        "occurs1_ord_qty": "0000001",
        "occurs1_exec_qty": "0000000",
        "occurs1_ord_rem_qty": "0000001",
        "occurs1_ord_pric": "000000006800.25",
        "occurs1_ord_avg_pric": "000000000000.00",
        "occurs1_ord_rcv_tm": "20261201100001",
        "occurs1_rejt_rsn": "",
    }


def page(name: str, *rows: JsonObject) -> JsonObject:
    return with_rows(body(name), list(rows)) | {"nrec": f"{len(rows):04d}"}


@dataclass
class Window:
    """승인 창에서 사용자가 승인한 것처럼 답하고 창에 뜬 문구를 기록한다."""

    messages: list[str] = field(default_factory=list[str])

    async def __call__(self, message: str, *_: object) -> ElicitResult:
        self.messages.append(message)
        return ElicitResult(action="accept", content={"value": True})


class Abroad:
    """주문 스위치를 켠 서버(국내·해외 모듈), 국내·해외 키를 모두 등록한 사용자(admin), 가짜 NH.

    limited는 한도를 둔 시장이다(빼면 해외만).
    """

    def __init__(self, *limited: Market) -> None:
        self.nh = FakeNH()
        stock(self.nh)
        for path, name in (
            (abroad.DEPOSIT, "deposit"),
            (abroad.CUMULATIVE_PL, "cumulative-pl-today"),
            (abroad.OPEN_INTEREST, "open-interest"),
            (abroad.ORDER_HISTORY, "order-history"),
            (abroad.ORDER_ERROR, "order-error"),
            (abroad.ORDERABLE_QTY, "orderable-quantity-limit"),
            (abroad.PRICE, "price-ESZ26"),
        ):
            self.answer(path, body(name))
        self.nh.reply(abroad.ORDER, ACCEPTED)
        self.nh.reply(abroad.ORDER, CANCELLED)
        self.answer(PRODUCT_DETAIL, home_recorded("product-detail"))
        for path, name in (
            (home.DEPOSIT, "deposit"),
            (home.OPEN_INTEREST, "open-interest"),
            (home.ORDER_HISTORY, "order-history"),
            (home.ORDERABLE_QTY, "orderable-quantity"),
        ):
            self.answer(path, home_recorded(name))
        self.world = World(nh=httpx2.MockTransport(self.nh), orders_enabled=True)
        self.user: UserId = users.get_or_create(self.world.conn, "g-admin", ADMIN, T0)
        keys: dict[Market, str] = {"domestic": "fake-home-1", "overseas": "fake-os-1"}
        for market, key in keys.items():
            credentials = Credentials(key, "fake-secret-0000")
            asyncio.run(self.world.store.register(self.user, market, credentials))
        for market in limited or ("overseas",):
            limits.put(self.world.conn, self.user, market, LIMITS, T0)

    def answer(self, path: str, reply: JsonObject) -> None:
        self.nh.replies[path] = [(200, reply)]

    def at(self, when: datetime) -> None:
        self.world.clock.now = when

    def sent(self, path: str) -> list[dict[str, object]]:
        return [payload for where, payload in self.nh.requests if where == path]


type Step = tuple[str, dict[str, Any]]


async def _session(
    serve: Serve, setup: Abroad, steps: list[Step], window: Window | None
) -> list[dict[str, Any]]:
    """한 연결에서 도구를 차례로 부른다. 인자의 "$token"은 바로 앞 미리보기의 토큰으로 바꾼다."""
    results: list[dict[str, Any]] = []
    token = ""
    async with (
        serve(setup.world.mcp) as url,
        Client(url, auth="admin-token", elicitation_handler=window) as client,
    ):
        for tool, args in steps:
            filled = {k: token if v == "$token" else v for k, v in args.items()}
            content = (await client.call_tool(tool, filled)).structured_content
            assert content is not None
            results.append(content)
            if tool == "preview_order" and content["ok"]:
                token = content["data"]["confirm_token"]
    return results


def run(
    serve: Serve, setup: Abroad, steps: list[Step], window: Window | None = None
) -> list[dict[str, Any]]:
    return asyncio.run(_session(serve, setup, steps, window))


def call(serve: Serve, setup: Abroad, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    (result,) = run(serve, setup, [(tool, args)])
    return result


def preview(serve: Serve, setup: Abroad, order: dict[str, Any] = BUY) -> dict[str, Any]:
    return call(serve, setup, "preview_order", {"order": order, "market": "overseas"})


# ---- 조회 -------------------------------------------------------------------


def test_search_finds_cme_months_with_market_and_dollars(serve: Serve) -> None:
    result = call(serve, Abroad(), "search_symbol", {"query": "ES", "market": "overseas"})

    assert result["ok"] is True, result
    # 녹화에 만기가 있는 ES 월물은 ESZ26 하나다. 나머지는 만기를 몰라 나오지 않는다.
    assert result["data"]["symbols"] == [
        {
            "market": "overseas",
            "currency": "USD",
            "symbol": "ESZ26",
            "name": NAME,
            "underlying": "ES",
            "kind": "future",
            "expiry": "2026-12-18",
            "multiplier": "50",
        }
    ]


def test_quote_and_daily_candles_of_an_overseas_month(serve: Serve) -> None:
    setup = Abroad()
    for key, name in zip(DAILY_KEYS, ("chart-daily-1", "chart-daily-2"), strict=True):
        setup.nh.reply_where(abroad.CHART_DAILY, "nxt_key", key, body(name))
    period = {"start": "2026-11-01", "end": "2026-11-28"}
    steps: list[Step] = [
        ("get_quote", {"symbol": "ESZ26", "market": "overseas"}),
        ("get_candles", {"symbol": "ESZ26", "period": period, "market": "overseas"}),
    ]

    quote, candles = run(serve, setup, steps)

    assert quote["ok"] is True, quote
    assert (quote["data"]["symbol"], quote["data"]["last"]) == ("ESZ26", "7310.5")
    assert (quote["data"]["upper_limit"], quote["data"]["lower_limit"]) == (None, None)
    assert len(quote["data"]["book"]) == 1
    assert candles["ok"] is True, candles
    assert [c["at"] for c in candles["data"]["candles"]] == [
        "2026-11-26T00:00:00+09:00",
        "2026-11-27T00:00:00+09:00",
    ]
    assert candles["data"]["candles"][-1]["close"] == "7310.5"
    assert setup.sent(home.PRICE) == []


def test_account_is_in_dollars_and_positions_get_the_contract_name(serve: Serve) -> None:
    setup = Abroad()
    held: JsonObject = {
        "occurs1_sym": "ESZ26",
        "occurs1_trd_tp": "1",
        "occurs1_opint_qty": "1",
        "occurs1_cls_psb_qty": "1",
        "occurs1_avg_pric": "000000006800.25",
        "occurs1_last_pric": "6810.00",
        "occurs1_pl_amt": "00000000000487.500",
        "occurs1_cur_cd": "USD",
    }
    setup.answer(abroad.OPEN_INTEREST, page("open-interest", held))

    result = call(serve, setup, "get_account", {"market": "overseas"})

    assert result["ok"] is True, result
    data = result["data"]
    assert (data["market"], data["currency"], data["complete"]) == ("overseas", "USD", True)
    assert (data["deposit"], data["realized_pnl"], data["unrealized_pnl"]) == ("99572", "0", "0")
    (position,) = data["positions"]
    # 해외 잔고에는 종목명 칸이 없어 종목 정보의 이름을 넣는다.
    assert (position["symbol"], position["name"], position["kind"]) == ("ESZ26", NAME, "future")
    assert position["unrealized_pnl"] == "487.5"


def test_orders_are_the_overseas_history_and_skip_domestic_combo_numbers(serve: Serve) -> None:
    setup = Abroad()
    setup.answer(abroad.ORDER_HISTORY, page("order-history", resting("0000000481")))
    # 같은 번호의 국내 묶음 다리 주문. 국내와 해외는 번호를 따로 매기므로 해외 주문에 붙지 않는다.
    leg = OrderRequest("domestic", "B0166C35", "buy", "limit", 1, Decimal("2.00"))
    row = orders.insert_submitted(setup.world.conn, setup.user, leg, T0, Origin(combo_id="c-1"))
    outcome = Outcome("ACCEPTED", nh_order_no="0000000481")
    assert orders.update(setup.world.conn, setup.user, row, outcome, T0)

    result = call(serve, setup, "get_orders", {"market": "overseas"})

    assert result["ok"] is True, result
    (order,) = result["data"]["orders"]
    assert (order["order_no"], order["symbol"], order["price"]) == (
        "0000000481",
        "ESZ26",
        "6800.25",
    )
    assert (order["remaining_quantity"], order["combo_id"]) == (1, None)
    assert result["data"]["order_errors"] == []
    assert setup.sent(home.ORDER_HISTORY) == []


# ---- 완료 기준 1: 미리보기 → 주문 → 취소 -------------------------------------------------


def test_overseas_preview_place_and_cancel_go_to_the_overseas_order_tr(serve: Serve) -> None:
    setup = Abroad()
    setup.nh.reply_where(abroad.ORDER_HISTORY, "inq_div", "0", page("order-history", resting()))
    window = Window()
    steps: list[Step] = [
        ("preview_order", {"order": BUY, "market": "overseas"}),
        ("place_order", {"confirm_token": "$token"}),
        ("cancel_order", {"order_no": "0000000477", "market": "overseas"}),
    ]

    previewed, placed, cancelled = run(serve, setup, steps, window)

    assert previewed["ok"] is True, previewed
    assert previewed["data"]["order"] == {
        "market": "overseas",
        "symbol": "ESZ26",
        "side": "buy",
        "type": "limit",
        "quantity": 1,
        "price": "6800.25",
    }
    assert previewed["data"]["name"] == NAME
    assert placed["ok"] is True, placed
    assert (placed["data"]["status"], placed["data"]["order_no"]) == ("ACCEPTED", "0000000477")
    (message,) = window.messages
    assert message.startswith(f"해외 모의 계좌에 주문을 냅니다. {NAME}(ESZ26) 매수 지정가 1계약")
    assert cancelled["ok"] is True, cancelled
    assert cancelled["data"] == {"order_no": "0000000477", "cancel_order_no": "0000000478"}
    new, cancel = setup.sent(abroad.ORDER)
    assert (new["qt_div_cd"], new["glb_ord_tp_cd"], new["ord_pric"]) == ("1", "2", "6800.25")
    assert cancel == {
        "qt_div_cd": "3",
        "sym": "ESZ26",
        "trd_div_cd": "1",
        "ord_qty": "1",
        "org_ord_no": "0000000477",
        "glb_ord_tp_cd": "2",
        "ord_pric": "6800.25",
        "stop_pric": "",
    }
    assert (setup.sent(home.ORDER), setup.sent(home.CANCEL)) == ([], [])


def test_cancel_of_an_order_not_in_the_overseas_history_is_invalid(serve: Serve) -> None:
    setup = Abroad()

    result = call(serve, setup, "cancel_order", {"order_no": "0000000477", "market": "overseas"})

    assert result["error"]["code"] == "INVALID_INPUT"
    assert setup.sent(abroad.ORDER) == []


# ---- 완료 기준 2: 국내·해외 한도는 따로 -------------------------------------------------


def test_domestic_limits_do_not_let_an_overseas_order_through(serve: Serve) -> None:
    setup = Abroad("domestic")

    result = preview(serve, setup)

    assert result["error"]["code"] == "LIMITS_NOT_SET"


def test_overseas_limits_do_not_let_a_domestic_order_through(serve: Serve) -> None:
    setup = Abroad("overseas")

    domestic = call(serve, setup, "preview_order", {"order": HOME_BUY})
    overseas = preview(serve, setup)

    assert domestic["error"]["code"] == "LIMITS_NOT_SET"
    assert overseas["ok"] is True, overseas


# ---- 완료 기준 3: 해외 주문 시간 ------------------------------------------------------


@pytest.mark.parametrize(
    ("when", "opens"),
    [
        (datetime(2026, 12, 1, 7, 30, tzinfo=KST), False),  # 모의는 받지만 CME가 08:00에 연다
        (datetime(2026, 12, 1, 8, 0, tzinfo=KST), True),
        (datetime(2026, 12, 1, 23, 59, tzinfo=KST), True),
        (datetime(2026, 12, 2, 0, 30, tzinfo=KST), False),  # 해외 모의는 00:00~07:00에 받지 않는다
        (datetime(2026, 12, 5, 6, 0, tzinfo=KST), False),  # 토요일
    ],
)
def test_overseas_orders_pass_only_in_the_overseas_hours(
    serve: Serve, when: datetime, opens: bool
) -> None:
    setup = Abroad()
    setup.at(when)

    result = preview(serve, setup)

    if opens:
        assert result["ok"] is True, result
    else:
        assert result["error"]["code"] == "MARKET_CLOSED"
        assert "08:00~23:59" in result["error"]["message"]


# ---- 완료 기준 4: 허용 목록 ----------------------------------------------------------


@pytest.mark.parametrize("symbol", ["NIYZ26", "FDXZ26"])
def test_products_outside_the_list_are_not_found(serve: Serve, symbol: str) -> None:
    setup = Abroad()
    steps: list[Step] = [
        ("search_symbol", {"query": symbol, "market": "overseas"}),
        ("get_quote", {"symbol": symbol, "market": "overseas"}),
        ("preview_order", {"order": BUY | {"symbol": symbol}, "market": "overseas"}),
    ]

    found, quote, previewed = run(serve, setup, steps)

    assert found["data"]["symbols"] == []
    assert quote["error"]["code"] == "INVALID_INPUT"
    assert previewed["error"]["code"] == "INVALID_INPUT"
    assert setup.sent(PRODUCT_EXPIRY) == []
    assert (setup.sent(abroad.PRICE), setup.sent(abroad.ORDER)) == ([], [])


# ---- 완료 기준 5: 하루 손실은 달러 -----------------------------------------------------


def test_a_daily_loss_block_says_dollars(serve: Serve) -> None:
    setup = Abroad()
    # 달러 평가손익 -1,500. 해외 하루 손실 한도는 1,000달러다.
    setup.answer(abroad.DEPOSIT, body("deposit") | {"pl_amt": "-0000000000000001500.000"})

    result = preview(serve, setup)

    assert result["error"]["code"] == "RISK_BLOCKED"
    assert result["error"]["rule"] == "daily_loss"
    assert result["error"]["message"] == "일일 손실 한도 1000달러에 닿았습니다."
