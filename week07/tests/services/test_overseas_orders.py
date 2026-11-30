"""해외(CME 달러 선물) 주문·취소가 국내와 같은 주문 서비스 한 길로 나가는지.

국내·해외 모듈을 둘 다 연결한 주문 서비스, 가짜 NH, 메모리 DB로 돈다. 해외 조회는 녹화
(`fixtures/nh/overseas/`, 2026-11-28·29 모의)를 쓴다. 주문·취소 응답은 녹화가 없어(주문 TR은
녹화하지 않는다) 명세 필드(overseas_order.md OUTPUT)와 사용자의 week04 모의 시장가 주문 응답
모양(`err_cd "00000"`, `ord_no "0000000477"`)으로 만든 가짜다. 거부 코드 `"10001"`은 지어낸 값이다.

시계는 2026-12-01(화) 10:00 KST. ESZ26은 틱 0.25, 만기 2026-12-18, 주문 시간은 CME `08:00 ~ 07:00`과
해외 모의 07:00~24:00의 겹침인 평일 08:00~24:00이다.
"""

import asyncio
import json
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fakes import T0
from overseas_world import RECORDED, OverseasWorld, body, with_rows

from nh_mcp.domain import KST, Market, OrderRequest, RiskLimits
from nh_mcp.markets import domestic as home
from nh_mcp.markets import overseas as abroad
from nh_mcp.markets.domestic import DomesticMarket, JsonObject
from nh_mcp.markets.domestic_master import DomesticMaster
from nh_mcp.markets.domestic_products import PRODUCT_DETAIL, DomesticProducts
from nh_mcp.markets.overseas import OverseasMarket
from nh_mcp.nh.client import Credentials
from nh_mcp.nh.recording import Fixture
from nh_mcp.services.orders import (
    LimitsNotSet,
    MarketClosed,
    OrderService,
    Preview,
    RiskBlocked,
    UnknownState,
)
from nh_mcp.services.queries import BrokerRejected
from nh_mcp.store import limits, orders
from nh_mcp.store.orders import Origin, Outcome, StoredOrder

DOMESTIC_RECORDED = RECORDED.parent / "domestic"
LIMITS = RiskLimits(Decimal(1000), 2, 2)  # 하루 손실 1,000달러, 종목별 2계약, 1회 2계약
BUY = OrderRequest("overseas", "ESZ26", "buy", "limit", 1, Decimal("6800.25"))
MARKET_SELL = OrderRequest("overseas", "ESZ26", "sell", "market", 1, None)
HOME_BUY = OrderRequest("domestic", "A016C000", "buy", "limit", 1, Decimal("784.55"))
# week04 모의 시장가 주문 응답(2026-11-11)의 모양.
ACCEPTED = {
    "ord_no": "0000000477",
    "trd_div_cd": "1",
    "ord_qty": "00000000000001.000000000",
    "org_ord_no": "0000000000",
    "sym": "ESZ26",
    "ord_pric": "00000000006800.250000000",
    "err_msg": "주문이 정상처리 되었습니다.",
    "biz_dt": "20261201",
    "mo_ord_no": "***",
    "qt_div_cd": "1",
    "err_cd": "00000",
}


def home_recorded(name: str) -> dict[str, Any]:
    found = Fixture.load(DOMESTIC_RECORDED / f"{name}.json").body
    assert isinstance(found, dict)
    return found


def history_row(**fields: str) -> JsonObject:
    """해외 주문 내역 한 행: ESZ26 지정가 6800.25 매수 1계약, 오늘 10:00:01 접수, 미체결."""
    row: JsonObject = {
        "occurs1_ord_no": "0000000481",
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
    return row | fields


class Setup(OverseasWorld):
    """국내·해외 키를 둘 다 등록한 사용자. limited는 한도를 둔 시장이다."""

    def __init__(self, *limited: Market) -> None:
        super().__init__()
        self.conn = self.world.conn
        asyncio.run(
            self.world.store.register(self.user, "domestic", Credentials("fake-key-1", "x-sec"))
        )
        for market in limited or ("overseas",):
            limits.put(self.conn, self.user, market, LIMITS, T0)
        self.answer(abroad.DEPOSIT, body("deposit"))
        self.answer(abroad.CUMULATIVE_PL, body("cumulative-pl-today"))
        self.answer(abroad.OPEN_INTEREST, body("open-interest"))
        self.answer(abroad.ORDER_HISTORY, body("order-history"))
        self.answer(abroad.ORDERABLE_QTY, body("orderable-quantity-limit"))
        self.answer(abroad.PRICE, body("price-ESZ26"))
        self.answer(abroad.ORDER, ACCEPTED)
        self.answer(PRODUCT_DETAIL, home_recorded("product-detail"))
        for path, name in (
            (home.DEPOSIT, "deposit"),
            (home.OPEN_INTEREST, "open-interest"),
            (home.ORDER_HISTORY, "order-history"),
            (home.ORDERABLE_QTY, "orderable-quantity"),
        ):
            self.answer(path, home_recorded(name))
        master = DomesticMaster(self.clock, httpx2.MockTransport(self.world.master))
        domestic = DomesticMarket(self.world.pool, master, self.clock)
        overseas = OverseasMarket(self.world.pool, self.products, self.clock)
        self.service = OrderService(
            self.conn,
            self.clock,
            {"domestic": domestic, "overseas": overseas},
            {"domestic": DomesticProducts(self.world.pool, self.clock), "overseas": self.products},
            True,
        )

    def answer(self, path: str, reply: dict[str, Any], status: int = 200) -> None:
        self.nh.replies[path] = [(status, reply)]

    def history(self, *rows: JsonObject) -> None:
        """오늘 주문 내역 전체(`inq_div` 0)에 줄 행. 대조와 취소가 읽는다."""
        reply = with_rows(body("order-history"), list(rows)) | {"nrec": f"{len(rows):04d}"}
        self.nh.reply_where(abroad.ORDER_HISTORY, "inq_div", "0", reply)

    def preview(self, order: OrderRequest = BUY) -> Preview:
        return asyncio.run(self.service.preview(self.user, order))

    def place(self, order: OrderRequest = BUY) -> StoredOrder:
        token = self.preview(order).confirm_token
        return asyncio.run(self.service.place(self.user, token, "approved"))

    def sent(self, path: str = abroad.ORDER) -> list[dict[str, object]]:
        return [payload for where, payload in self.nh.requests if where == path]

    def only_row(self) -> StoredOrder:
        (row,) = orders.list_for(self.conn, self.user)
        return row


def audit(setup: Setup, action: str) -> list[dict[str, Any]]:
    rows = setup.conn.execute(
        "SELECT detail FROM audit_log WHERE action = ? ORDER BY id", (action,)
    ).fetchall()
    return [json.loads(r[0]) for r in rows]


# ---- 보내기 -----------------------------------------------------------------


def test_a_limit_order_goes_to_the_overseas_order_tr_once_and_is_accepted() -> None:
    s = Setup()

    stored = s.place()

    assert s.sent() == [
        {
            "qt_div_cd": "1",
            "sym": "ESZ26",
            "trd_div_cd": "1",
            "glb_ord_tp_cd": "2",
            "ord_qty": "1",
            "ord_pric": "6800.25",
            "stop_pric": "",
            "org_ord_no": "0",
        }
    ]
    assert s.sent(home.ORDER) == []
    assert (stored.market, stored.status, stored.nh_order_no) == (
        "overseas",
        "ACCEPTED",
        "0000000477",
    )
    assert (stored.msg_cd, stored.msg_cntn) == ("00000", "주문이 정상처리 되었습니다.")


def test_a_market_order_is_type_1_at_price_0() -> None:
    s = Setup()

    s.place(MARKET_SELL)

    (sent,) = s.sent()
    assert (sent["trd_div_cd"], sent["glb_ord_tp_cd"], sent["ord_pric"]) == ("2", "1", "0")


def test_order_type_numbers_are_the_reverse_of_domestic() -> None:
    """해외 glb_ord_tp_cd는 1 시장가·2 지정가, 국내 ord_tp_cd는 1 지정가·2 시장가다."""
    s = Setup()
    home_market = replace(HOME_BUY, type="market", price=None)

    s.place(BUY)
    s.place(MARKET_SELL)

    assert [p["glb_ord_tp_cd"] for p in s.sent()] == ["2", "1"]
    assert [home.to_nh_order(o)["ord_tp_cd"] for o in (HOME_BUY, home_market)] == ["1", "2"]


def test_a_price_is_written_without_an_exponent() -> None:
    s = Setup()

    s.place(OrderRequest("overseas", "ESZ26", "buy", "limit", 1, Decimal("6.8E+3")))

    assert [p["ord_pric"] for p in s.sent()] == ["6800"]


# ---- 응답 판정 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "code", "message"),
    [
        (
            {"ord_no": "", "err_cd": "10001", "err_msg": "주문가능수량 부족"},
            "10001",
            "주문가능수량 부족",
        ),
        # 클라이언트의 errorCode 판정이 먼저다(본문의 err_cd가 정상 값이어도).
        (ACCEPTED | {"errorCode": "ETR001", "errorMessage": "입력 오류"}, "ETR001", "입력 오류"),
    ],
)
def test_another_error_code_is_rejected_with_the_nh_message(
    reply: dict[str, str], code: str, message: str
) -> None:
    s = Setup()
    token = s.preview().confirm_token
    s.answer(abroad.ORDER, reply)

    with pytest.raises(BrokerRejected) as caught:
        asyncio.run(s.service.place(s.user, token, "approved"))

    assert (caught.value.code, caught.value.message) == (code, message)
    row = s.only_row()
    assert (row.status, row.msg_cd, row.msg_cntn) == ("REJECTED", code, message)
    assert len(s.sent()) == 1


@pytest.mark.parametrize(
    "reply",
    [
        {k: v for k, v in ACCEPTED.items() if k not in ("err_cd", "err_msg")},
        ACCEPTED | {"ord_no": ""},
        ACCEPTED | {"ord_no": "0000000000"},
        {},
    ],
)
def test_an_answer_without_an_error_code_or_number_is_unknown_and_never_resent(
    reply: dict[str, str],
) -> None:
    s = Setup()
    token = s.preview().confirm_token
    s.answer(abroad.ORDER, reply)

    with pytest.raises(UnknownState):
        asyncio.run(s.service.place(s.user, token, "approved"))

    assert len(s.sent()) == 1
    row = s.only_row()
    assert (row.status, row.nh_order_no) == ("UNKNOWN", None)
    # 그 종목의 늘리는 주문은 막히고 다시 나가지 않는다.
    with pytest.raises(UnknownState):
        s.preview()
    assert len(s.sent()) == 1


def test_an_unknown_overseas_order_is_reconciled_from_the_overseas_history() -> None:
    s = Setup()
    token = s.preview().confirm_token
    s.answer(abroad.ORDER, {"ord_no": "0000000481"})
    with pytest.raises(UnknownState):
        asyncio.run(s.service.place(s.user, token, "approved"))
    s.history(history_row())

    asyncio.run(s.service.reconcile(s.user))

    row = s.only_row()
    assert (row.status, row.nh_order_no) == ("ACCEPTED", "0000000481")
    assert len(s.sent()) == 1
    assert s.sent(home.ORDER_HISTORY) == []
    (detail,) = audit(s, "order.reconcile")
    assert detail["outcome"] == "matched"


def test_reconcile_reads_each_rows_own_market() -> None:
    s = Setup()
    for order in (BUY, HOME_BUY):
        row = orders.insert_submitted(s.conn, s.user, order, T0)
        orders.update(s.conn, s.user, row, Outcome("UNKNOWN"), T0)
    s.history(history_row())

    asyncio.run(s.service.reconcile(s.user))

    found = {row.market: (row.status, row.nh_order_no) for row in orders.list_for(s.conn, s.user)}
    # 해외 행은 해외 내역의 행과 맞고, 국내 행은 국내 내역(녹화, 맞는 행 없음)을 읽고 그대로 남는다.
    assert found == {"overseas": ("ACCEPTED", "0000000481"), "domestic": ("UNKNOWN", None)}
    assert s.sent(home.ORDER_HISTORY) and s.sent(abroad.ORDER_HISTORY)


def test_a_domestic_number_does_not_hide_the_same_overseas_number() -> None:
    """국내와 해외는 주문번호를 따로 매긴다. 국내 행에 묶인 번호로 해외 후보를 빼지 않는다."""
    s = Setup()
    earlier = orders.insert_submitted(s.conn, s.user, HOME_BUY, T0)
    orders.update(s.conn, s.user, earlier, Outcome("ACCEPTED", nh_order_no="0000000481"), T0)
    stuck = orders.insert_submitted(s.conn, s.user, BUY, T0)
    orders.update(s.conn, s.user, stuck, Outcome("UNKNOWN"), T0)
    s.history(history_row())

    asyncio.run(s.service.reconcile(s.user))

    row = orders.get(s.conn, s.user, stuck)
    assert row is not None and row.nh_order_no == "0000000481"


# ---- 취소 ---------------------------------------------------------------------


def test_cancel_fills_the_payload_from_the_original_order_row() -> None:
    s = Setup()
    # 3계약 중 1계약 체결, 남은 2계약.
    s.history(
        history_row(
            occurs1_ord_qty="0000003", occurs1_exec_qty="0000001", occurs1_ord_rem_qty="0000002"
        )
    )
    s.answer(abroad.ORDER, ACCEPTED | {"ord_no": "0000000482", "qt_div_cd": "3"})

    ack = asyncio.run(s.service.cancel(s.user, "481", "overseas"))

    assert ack.order_no == "0000000482"
    assert s.sent() == [
        {
            "qt_div_cd": "3",
            "sym": "ESZ26",
            "trd_div_cd": "1",
            "glb_ord_tp_cd": "2",
            "ord_qty": "2",
            "ord_pric": "6800.25",
            "stop_pric": "",
            "org_ord_no": "0000000481",
        }
    ]
    assert s.sent(home.CANCEL) == []
    (detail,) = audit(s, "order.cancel")
    assert (detail["outcome"], detail["market"]) == ("accepted", "overseas")


def test_a_cancel_without_an_error_code_is_unknown_and_never_resent() -> None:
    s = Setup()
    s.history(history_row())
    s.answer(abroad.ORDER, {"ord_no": "0000000482"})

    with pytest.raises(UnknownState):
        asyncio.run(s.service.cancel(s.user, "481", "overseas"))

    assert len(s.sent()) == 1


def test_a_rejected_cancel_is_broker_rejected() -> None:
    s = Setup()
    s.history(history_row())
    s.answer(abroad.ORDER, {"ord_no": "", "err_cd": "10002", "err_msg": "취소 불가"})

    with pytest.raises(BrokerRejected) as caught:
        asyncio.run(s.service.cancel(s.user, "481", "overseas"))

    assert caught.value.code == "10002"


def test_a_run_cancels_its_overseas_order_in_the_rows_market() -> None:
    s = Setup()
    row = orders.insert_submitted(s.conn, s.user, BUY, T0, Origin(run_id="run-1"))
    orders.update(s.conn, s.user, row, Outcome("ACCEPTED", nh_order_no="0000000481"), T0)
    s.history(history_row())

    asyncio.run(s.service.cancel_run_order(s.user, "run-1", row))

    assert [p["qt_div_cd"] for p in s.sent()] == ["3"]
    assert s.sent(home.ORDER_HISTORY) == []


# ---- 한도 ---------------------------------------------------------------------


def test_overseas_without_overseas_limits_is_limits_not_set() -> None:
    s = Setup("domestic")

    with pytest.raises(LimitsNotSet):
        s.preview()

    assert s.sent() == []


def test_overseas_limits_do_not_open_domestic_orders() -> None:
    s = Setup("overseas")

    with pytest.raises(LimitsNotSet):
        s.preview(HOME_BUY)

    assert s.sent(home.ORDER) == []


def test_each_market_passes_with_its_own_limits() -> None:
    s = Setup("overseas", "domestic")

    assert s.preview().order == BUY
    assert s.preview(HOME_BUY).order == HOME_BUY


def test_the_daily_loss_limit_counts_todays_realized_dollars() -> None:
    """오늘 실현손익 -300달러(녹화 행 모양). 한도 1,000달러면 되고 200달러면 늘리는 주문이
    막힌다."""
    s = Setup()
    s.answer(abroad.CUMULATIVE_PL, body("cumulative-pl-20261113"))
    assert s.preview().order == BUY

    limits.put(s.conn, s.user, "overseas", RiskLimits(Decimal(200), 2, 2), T0)
    with pytest.raises(RiskBlocked) as caught:
        s.preview()

    assert caught.value.rule == "daily_loss"


def test_unknown_realized_pnl_blocks_increasing_orders() -> None:
    s = Setup()
    s.nh.down_paths.add(abroad.CUMULATIVE_PL)

    with pytest.raises(RiskBlocked) as caught:
        s.preview()

    assert caught.value.rule == "daily_loss"
    assert s.sent() == []


# ---- 거래 시간 ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "open_"),
    [
        (datetime(2026, 12, 1, 7, 30, tzinfo=KST), False),  # 모의는 받지만 CME가 08:00에 연다
        (datetime(2026, 12, 1, 8, 0, tzinfo=KST), True),
        (datetime(2026, 12, 1, 23, 59, tzinfo=KST), True),
        (datetime(2026, 12, 2, 0, 30, tzinfo=KST), False),  # CME는 열려 있지만 모의가 받지 않는다
        (datetime(2026, 12, 5, 6, 0, tzinfo=KST), False),  # 토요일
    ],
)
def test_overseas_trading_hours(now: datetime, open_: bool) -> None:
    s = Setup()
    s.clock.now = now

    if open_:
        assert s.preview().order == BUY
    else:
        with pytest.raises(MarketClosed):
            s.preview()
