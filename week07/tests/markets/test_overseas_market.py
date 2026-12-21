"""해외 시장 모듈의 조회: 시세, 1분봉·일봉, 계좌, 주문 내역, 주문 가능 수량.

녹화(2026-11-29 일요일, 모의, 조회만): `fixtures/nh/overseas/`의 price-*, chart-*, deposit,
open-interest, order-history, order-error, orderable-quantity-*. 차트는 실제로 1분봉 세 쪽
(495·495·151행), 일봉 두 쪽(554·198행)을 받았고 쪽마다 가장 최근 2행과 가장 이른 2행만 남겨
줄였다. nxt_key와 순서는 그대로다.

이 모의 계좌에는 보유와 오늘 주문이 없어 잔고·주문 내역·주문 오류는 빈 응답이었다. 행이 있는 경우는
녹화한 빈 응답에 명세(overseas_open-interest.md, overseas_order-history.md, overseas_order-error.md)
칸 이름으로 행을 넣어 만든다. 값의 모양(앞자리 0, 소수 자리)은 사용자의 week04 모의 기록
(2026-11-11 MGCZ26 시장가 매도 3계약, 주문번호 0000000477)을 따랐다.
"""

import asyncio
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
from overseas_world import OverseasWorld, body, recorded, rows_of, with_rows

from nh_mcp.domain import (
    KST,
    AccountState,
    BookLevel,
    Candle,
    JsonValue,
    Order,
    OrderError,
    OrderRequest,
    Position,
    Quote,
)
from nh_mcp.markets.domestic import CandleSeries, Fill, Interval, JsonObject, NoSuchSymbol, OrderRow
from nh_mcp.markets.overseas import (
    CHART_DAILY,
    CHART_MINUTE,
    CHART_PAGE_ROWS,
    CUMULATIVE_PL,
    DEPOSIT,
    OPEN_INTEREST,
    ORDER_ERROR,
    ORDER_HISTORY,
    ORDERABLE_QTY,
    PRICE,
    OverseasMarket,
)
from nh_mcp.nh import limits
from nh_mcp.nh.client import Rejected
from nh_mcp.services.backtest import MAX_BARS

TODAY = date(2026, 12, 1)  # fakes.T0(KST 10:00)
MINUTE_KEYS = ("99999999", "20261127154500" + "9" * 18, "20261127023000" + "9" * 18)
DAILY_KEYS = ("99999999", "20241007000000" + "9" * 18)


def history_row(**fields: str) -> JsonObject:
    """주문 내역 한 행: week04의 MGCZ26 시장가 매도(오늘 09:30:15 접수, 3계약 전량 체결)."""
    row: JsonObject = {
        "occurs1_ord_dt": "20261201",
        "occurs1_ord_no": "0000000477",
        "occurs1_org_ord_no": "0000000000",
        "occurs1_sym": "MGCZ26",
        "occurs1_ord_sts": "6",
        "occurs1_trd_tp": "2",
        "occurs1_qt_tp": "1",
        "occurs1_ord_tp": "1",
        "occurs1_ord_qty": "0000003",
        "occurs1_exec_qty": "0000003",
        "occurs1_ord_rem_qty": "0000000",
        "occurs1_ord_pric": "000000000000.00",
        "occurs1_exec_pric": "000000004047.90",
        "occurs1_ord_avg_pric": "000000004047.90",
        "occurs1_ord_rcv_tm": "20261201093015",
        "occurs1_exec_tm": "20261201093016",
        "occurs1_cur_cd": "USD",
        "occurs1_err_cd": "0",
        "occurs1_err_msg": "",
        "occurs1_rejt_rsn": "",
        "occurs1_ac_no": "<redacted>",
        "occurs1_user_id": "<redacted>",
        "occurs1_ip_addr": "<redacted>",
    }
    return row | fields


# 지정가 6800에 1계약 매수, 아직 체결 없음.
RESTING = {
    "occurs1_ord_no": "0000000481",
    "occurs1_sym": "ESZ26",
    "occurs1_ord_sts": "1",
    "occurs1_trd_tp": "1",
    "occurs1_ord_tp": "2",
    "occurs1_ord_qty": "0000001",
    "occurs1_exec_qty": "0000000",
    "occurs1_ord_rem_qty": "0000001",
    "occurs1_ord_pric": "000000006800.00",
    "occurs1_exec_pric": "000000000000.00",
    "occurs1_ord_avg_pric": "000000000000.00",
}


def position_row(**fields: str) -> JsonObject:
    """잔고 한 행: MGCZ26 매도 3계약(week04 잔고 행의 모양)."""
    row: JsonObject = {
        "occurs1_ac_no": "<redacted>",
        "occurs1_fut_opt_tp": "1",
        "occurs1_sym": "MGCZ26",
        "occurs1_trd_tp": "2",
        "occurs1_opint_qty": "3",
        "occurs1_cls_psb_qty": "3",
        "occurs1_avg_pric": "000000004047.90",
        "occurs1_last_pric": "4047.00",
        "occurs1_pl_amt": "00000000000027.000",
        "occurs1_cur_cd": "USD",
    }
    return row | fields


def page(name: str, *rows: JsonObject) -> JsonObject:
    return with_rows(body(name), list(rows))


class Setup(OverseasWorld):
    def __init__(self) -> None:
        super().__init__()
        self.market = OverseasMarket(self.world.pool, self.products, self.clock)
        for path, name in (
            (DEPOSIT, "deposit"),
            (CUMULATIVE_PL, "cumulative-pl-today"),
            (OPEN_INTEREST, "open-interest"),
            (ORDER_HISTORY, "order-history"),
            (ORDER_ERROR, "order-error"),
            (ORDERABLE_QTY, "orderable-quantity-limit"),
        ):
            self.answer(path, body(name))

    def answer(self, path: str, reply: JsonObject, status: int = 200) -> None:
        self.nh.replies[path] = [(status, reply)]

    def recorded_answer(self, path: str, name: str) -> None:
        fixture = recorded(name)
        assert isinstance(fixture.body, dict)
        self.answer(path, fixture.body, fixture.status)

    def walk(self, path: str, keys: tuple[str, ...], pages: list[JsonObject]) -> None:
        for key, reply in zip(keys, pages, strict=True):
            self.nh.reply_where(path, "nxt_key", key, reply)

    def sent(self, path: str) -> list[dict[str, object]]:
        return [payload for where, payload in self.nh.requests if where == path]

    def quote(self, symbol: str = "ESZ26") -> Quote:
        return asyncio.run(self.market.quote(self.user, symbol))

    def candles(
        self, interval: Interval, period: tuple[date, date], limit: int = 2000
    ) -> CandleSeries:
        return asyncio.run(self.market.candles(self.user, "ESZ26", interval, period, limit))

    def account(self) -> AccountState:
        return asyncio.run(self.market.account(self.user))


def minute_walk(setup: Setup) -> None:
    setup.walk(CHART_MINUTE, MINUTE_KEYS, [body(f"chart-minute-{n}") for n in (1, 2, 3)])


def at(day: date, hhmm: str) -> datetime:
    return datetime(day.year, day.month, day.day, int(hhmm[:2]), int(hhmm[2:]), tzinfo=KST)


# ---- 시세 -----------------------------------------------------------------


def test_quote_reads_one_symbol_at_fcme_with_trimmed_prices() -> None:
    setup = Setup()
    setup.recorded_answer(PRICE, "price-ESZ26")

    quote = setup.quote()

    assert quote == Quote(
        symbol="ESZ26",
        name="E-mini S&P 500",
        last=Decimal("7310.5"),
        change=Decimal("114.75"),
        change_rate=Decimal("1.59"),
        open=Decimal(7240),
        high=Decimal(7343),
        low=Decimal("7222.75"),
        volume=1165689,
        upper_limit=None,
        lower_limit=None,
        book=[BookLevel(Decimal("7309.5"), 2, Decimal("7309.75"), 1)],
        iv=None,
        delta=None,
        theoretical=None,
    )
    assert str(quote.last) == "7310.5"
    assert setup.sent(PRICE) == [{"Iccurs1": {"iccurs1_exch_cd": "FCME", "iccurs1_sym": "ESZ26"}}]


@pytest.mark.parametrize(
    "name",
    [
        "price-unknown",  # HTTP 400 ETR029
        "price-wrong-exchange",  # HTTP 200, 모든 칸이 빈 값
    ],
)
def test_an_unknown_or_blank_quote_is_no_such_symbol(name: str) -> None:
    setup = Setup()
    setup.recorded_answer(PRICE, name)

    with pytest.raises(NoSuchSymbol) as caught:
        setup.quote("ESZ26")

    assert caught.value.symbol == "ESZ26"


def test_a_quote_for_another_symbol_is_no_such_symbol() -> None:
    setup = Setup()
    setup.recorded_answer(PRICE, "price-ESZ26")

    with pytest.raises(NoSuchSymbol):
        setup.quote("MESZ26")


def test_other_broker_errors_stay_rejections() -> None:
    setup = Setup()
    setup.answer(PRICE, body("price-unknown") | {"errorCode": "ETR018"}, status=400)

    with pytest.raises(Rejected) as caught:
        setup.quote()

    assert caught.value.code == "ETR018"


# ---- 봉 -------------------------------------------------------------------


def test_minute_candles_follow_nxt_key_to_the_last_page() -> None:
    setup = Setup()
    minute_walk(setup)

    series = setup.candles("minute", (date(2026, 11, 27), date(2026, 11, 28)))

    assert series.complete
    times = [c.at for c in series.candles]
    assert times == sorted(times)
    assert len(times) == 12
    assert (times[0], times[-1]) == (at(date(2026, 11, 27), "0000"), at(date(2026, 11, 28), "0000"))
    newest = series.candles[-1]
    assert newest == Candle(
        at(date(2026, 11, 28), "0000"),
        Decimal(7228),
        Decimal("7234.5"),
        Decimal("7225.75"),
        Decimal("7233.75"),
        4705,
    )
    sent = setup.sent(CHART_MINUTE)
    assert [p["nxt_key"] for p in sent] == list(MINUTE_KEYS)
    assert sent[0] == {
        "exch_cd": "FCME",
        "sym": "ESZ26",
        "inq_strt_dt": "20261127",
        "inq_ed_dt": "20261128",
        "req_qty": "495",
        "cidx_yn": "0",
        "nxt_key": "99999999",
        "strt_tm": "000000",
        "ed_tm": "235959",
        "dcnt": "1",
    }


def test_candles_stop_asking_once_the_most_recent_limit_is_in() -> None:
    setup = Setup()
    minute_walk(setup)

    series = setup.candles("minute", (date(2026, 11, 27), date(2026, 11, 28)), limit=3)

    assert series.complete
    assert [c.at for c in series.candles] == [
        at(date(2026, 11, 27), "1547"),
        at(date(2026, 11, 27), "2359"),
        at(date(2026, 11, 28), "0000"),
    ]
    assert len(setup.sent(CHART_MINUTE)) == 1


def test_candles_do_not_page_past_the_start_date() -> None:
    """녹화 첫 쪽에는 11-27 봉이 섞여 있다. 시작일이 11-28이면 그 쪽에서 멈춘다."""
    setup = Setup()
    minute_walk(setup)

    series = setup.candles("minute", (date(2026, 11, 28), date(2026, 11, 28)))

    assert series.complete
    assert [c.at for c in series.candles] == [at(date(2026, 11, 28), "0000")]
    assert len(setup.sent(CHART_MINUTE)) == 1


def test_a_repeated_nxt_key_stops_without_claiming_the_whole_period() -> None:
    setup = Setup()
    again = body("chart-minute-2") | {"nxt_key": MINUTE_KEYS[1]}
    setup.walk(CHART_MINUTE, MINUTE_KEYS[:2], [body("chart-minute-1"), again])

    series = setup.candles("minute", (date(2026, 11, 27), date(2026, 11, 28)))

    assert not series.complete
    assert len(series.candles) == 8
    assert len(setup.sent(CHART_MINUTE)) == 2


def test_minute_candles_page_back_until_a_whole_backtest_stream_is_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """백테스트는 흐름마다 MAX_BARS개 1분봉을 원한다. NH는 월물의 첫 거래까지 준다(측정 2026-12-10)
    그래서 한 쪽 495행이면 51쪽을 따라가 MAX_BARS개를 다 받는다. 초당 호출 제한은 tests/nh에서
    보므로 여기서는 풀어 둔다(51번을 초당 10번으로 기다리면 5초다)."""
    monkeypatch.setitem(limits.PER_SECOND, "quote", 1000)
    setup = Setup()
    rows = int(CHART_PAGE_ROWS["minute"])
    pages = -(-MAX_BARS // rows)
    keys = [MINUTE_KEYS[0], *(f"{n:014d}" + "9" * 18 for n in range(1, pages + 1))]
    newest = at(date(2026, 11, 28), "2359")
    recorded_page = body("chart-minute-1")
    template = rows_of(recorded_page)[0]
    for page in range(pages):
        stamps = [newest - timedelta(minutes=page * rows + i) for i in range(rows)]
        filled = [
            template
            | {"occurs1_ref_dt": s.strftime("%Y%m%d"), "occurs1_exch_tm": s.strftime("%H%M%S")}
            for s in stamps
        ]
        reply = with_rows(recorded_page, filled) | {"nxt_key": keys[page + 1]}
        setup.nh.reply_where(CHART_MINUTE, "nxt_key", keys[page], reply)

    series = setup.candles("minute", (date(2026, 11, 1), date(2026, 11, 28)), limit=MAX_BARS)

    assert series.complete
    assert len(series.candles) == MAX_BARS
    assert series.candles[-1].at == newest
    assert series.candles[0].at == newest - timedelta(minutes=MAX_BARS - 1)
    assert len(setup.sent(CHART_MINUTE)) == pages


def test_daily_candles_walk_two_pages_at_midnight_kst() -> None:
    setup = Setup()
    setup.walk(CHART_DAILY, DAILY_KEYS, [body("chart-daily-1"), body("chart-daily-2")])

    series = setup.candles("day", (date(2024, 1, 1), date(2026, 11, 28)))

    assert series.complete
    assert [c.at.date() for c in series.candles] == [
        date(2024, 1, 2),
        date(2024, 1, 3),
        date(2024, 10, 3),
        date(2024, 10, 4),
        date(2024, 10, 8),
        date(2024, 10, 9),
        date(2026, 11, 26),
        date(2026, 11, 27),
    ]
    assert all(c.at.time() == time(0) and c.at.tzinfo == KST for c in series.candles)
    assert str(series.candles[-1].close) == "7310.5"
    sent = setup.sent(CHART_DAILY)
    assert [p["nxt_key"] for p in sent] == list(DAILY_KEYS)
    assert sent[0]["req_qty"] == "554"
    assert "dcnt" not in sent[0]


def test_candles_of_an_unknown_symbol_are_no_such_symbol() -> None:
    setup = Setup()
    setup.recorded_answer(CHART_MINUTE, "chart-minute-unknown")

    with pytest.raises(NoSuchSymbol):
        setup.candles("minute", (date(2026, 11, 27), date(2026, 11, 28)))


# ---- 계좌 -----------------------------------------------------------------


def test_account_is_the_usd_deposit_with_todays_realized_pnl() -> None:
    setup = Setup()

    account = setup.account()

    assert account == AccountState(
        market="overseas",
        currency="USD",
        deposit=Decimal(99572),
        orderable_amount=Decimal(99572),
        # 오늘 누적손익 행이 없다. 예수금의 cls_pl_amt -300은 11-13에 확정된 손익이라 세지 않는다.
        realized_pnl=Decimal(0),
        unrealized_pnl=Decimal(0),
        positions=[],
        open_orders=[],
        as_of=setup.clock(),
        complete=True,
    )
    assert str(account.deposit) == "99572"
    # biz_dt는 빈 값이면 ETR018이라 보내지 않는다.
    assert setup.sent(DEPOSIT) == [{"cur_cd": "USD", "cvs_div": "1"}]
    assert [p["inq_div"] for p in setup.sent(ORDER_HISTORY)] == ["3"]


def test_realized_pnl_is_the_closed_pnl_before_fees_of_the_product_rows() -> None:
    """녹화한 11-13 응답의 행(구리 실현손익 -300, 수수료 128, 순손익 -428, 같은 값의 합계 행)을
    오늘 것으로 돌려준다. 국내 확정손익처럼 수수료는 넣지 않고, 합계 행은 두 번 세지 않는다."""
    setup = Setup()
    setup.answer(CUMULATIVE_PL, body("cumulative-pl-20261113"))

    assert setup.account().realized_pnl == Decimal(-300)


@pytest.mark.parametrize(
    ("now", "dates"),
    [
        # 예수금 biz_dt(2026-11-30)가 오늘보다 앞이면(KST 자정 뒤, 전 거래일) 그날부터 오늘까지.
        (datetime(2026, 12, 1, 3, 0, tzinfo=KST), ("20261130", "20261201")),
        # biz_dt와 오늘이 같으면 그 하루.
        (datetime(2026, 11, 30, 10, 0, tzinfo=KST), ("20261130", "20261130")),
        # 녹화한 일요일. biz_dt가 다음 영업일(월요일)이라 거기까지.
        (datetime(2026, 11, 29, 15, 0, tzinfo=KST), ("20261129", "20261130")),
    ],
)
def test_realized_pnl_asks_from_the_earlier_to_the_later_of_today_and_the_business_day(
    now: datetime, dates: tuple[str, str]
) -> None:
    setup = Setup()
    setup.clock.now = now

    setup.account()

    assert setup.sent(CUMULATIVE_PL) == [
        {
            "nxt_key": "",
            "inq_strt_dt": dates[0],
            "inq_ed_dt": dates[1],
            "prd_cd": "",
            "cvs_cur_cd": "USD",
            "cur_cd": "USD",
        }
    ]


def cumulative_row(**fields: str) -> JsonObject:
    rows = body("cumulative-pl-20261113")["Occurs1"]
    assert isinstance(rows, list) and isinstance(rows[0], dict)
    return rows[0] | fields


@pytest.mark.parametrize(
    "broken",
    [
        "down",
        "rejected",
        {"nxt_key": ""},  # nrec가 없다: 행이 없는 것인지 모른다
        {"nxt_key": "", "nrec": "0002", "Occurs1": [cumulative_row()]},
        {"nxt_key": "", "nrec": "0001", "Occurs1": [cumulative_row(occurs1_cls_pl_amt="")]},
        {"nxt_key": "", "nrec": "0001", "Occurs1": [cumulative_row(occurs1_cur_cd="EUR")]},
    ],
)
def test_unreadable_realized_pnl_is_unknown(broken: str | JsonObject) -> None:
    setup = Setup()
    if broken == "down":
        setup.nh.down_paths.add(CUMULATIVE_PL)
    elif broken == "rejected":
        setup.answer(CUMULATIVE_PL, {"errorCode": "ETR018", "errorMessage": "입력 오류"}, 400)
    else:
        assert isinstance(broken, dict)
        setup.answer(CUMULATIVE_PL, broken)

    account = setup.account()

    assert account.realized_pnl is None
    assert (account.deposit, account.complete) == (Decimal(99572), True)


def test_without_the_business_day_realized_pnl_is_unknown_and_not_asked() -> None:
    setup = Setup()
    deposit = {k: v for k, v in body("deposit").items() if k != "biz_dt"}
    setup.answer(DEPOSIT, deposit)

    assert setup.account().realized_pnl is None
    assert setup.sent(CUMULATIVE_PL) == []


def test_account_reads_positions_and_resting_orders() -> None:
    setup = Setup()
    setup.answer(OPEN_INTEREST, page("open-interest", position_row()))
    setup.nh.reply_where(
        ORDER_HISTORY, "inq_div", "3", page("order-history", history_row(**RESTING))
    )

    account = setup.account()

    assert account.positions == [
        Position("MGCZ26", "", "sell", 3, 3, Decimal("4047.9"), Decimal(4047), Decimal(27))
    ]
    assert account.open_orders == [
        Order(
            order_no="0000000481",
            original_order_no="0000000000",
            symbol="ESZ26",
            name="",
            side="buy",
            status="접수",
            quantity=1,
            price=Decimal(6800),
            filled_quantity=0,
            filled_price=Decimal(0),
            remaining_quantity=1,
            reject_reason="",
        )
    ]
    assert str(account.positions[0].avg_price) == "4047.9"
    assert account.complete


@pytest.mark.parametrize(
    ("interest", "resting"),
    [
        (position_row(occurs1_trd_tp=""), history_row(**RESTING)),
        (position_row(occurs1_cls_psb_qty="abc"), history_row(**RESTING)),
        (position_row(), history_row(**(RESTING | {"occurs1_ord_rem_qty": ""}))),
    ],
)
def test_an_unreadable_row_makes_the_account_incomplete(
    interest: JsonObject, resting: JsonObject
) -> None:
    setup = Setup()
    setup.answer(OPEN_INTEREST, page("open-interest", interest))
    setup.nh.reply_where(ORDER_HISTORY, "inq_div", "3", page("order-history", resting))

    assert not setup.account().complete


def test_a_deposit_in_another_currency_leaves_the_amounts_unknown() -> None:
    setup = Setup()
    setup.answer(DEPOSIT, body("deposit") | {"cur_cd": "EUR"})

    account = setup.account()

    assert (account.deposit, account.orderable_amount, account.unrealized_pnl) == (None, None, None)
    assert account.realized_pnl is None


# ---- 주문 내역 --------------------------------------------------------------


def test_todays_orders_read_division_state_and_only_todays_receive_time() -> None:
    setup = Setup()
    rows = [
        history_row(),
        # 어제 낸 GTC 지정가(남아 있음): 접수 시각을 오늘 것으로 읽지 않는다.
        history_row(**RESTING, occurs1_ord_rcv_tm="20261130220000"),
        history_row(occurs1_ord_no="0000000482", occurs1_qt_tp="3", occurs1_ord_sts="8"),
        history_row(occurs1_ord_no="0000000483", occurs1_ord_sts="9", occurs1_rejt_rsn="증거금"),
        history_row(occurs1_ord_no="0000000484", occurs1_ord_rcv_tm="2026120109"),
    ]
    setup.answer(ORDER_HISTORY, page("order-history", *rows))

    found = asyncio.run(setup.market.todays_orders(setup.user))

    assert [(r.order.order_no, r.division, r.received, r.state) for r in found] == [
        ("0000000477", "new", time(9, 30, 15), "filled"),
        ("0000000481", "new", None, "accepted"),
        ("0000000482", "cancel", time(9, 30, 15), "cancelled"),
        ("0000000483", "new", time(9, 30, 15), "rejected"),
        ("0000000484", "new", None, "filled"),
    ]
    assert found[0] == OrderRow(
        order=Order(
            order_no="0000000477",
            original_order_no="0000000000",
            symbol="MGCZ26",
            name="",
            side="sell",
            status="전체체결",
            quantity=3,
            price=Decimal(0),
            filled_quantity=3,
            filled_price=Decimal("4047.9"),
            remaining_quantity=0,
            reject_reason="",
        ),
        division="new",
        received=time(9, 30, 15),
        state="filled",
        quantities_read=True,
    )
    assert found[3].order.reject_reason == "증거금"
    assert [p["inq_div"] for p in setup.sent(ORDER_HISTORY)] == ["0"]


def test_an_unknown_status_code_is_shown_as_is_and_counts_as_accepted() -> None:
    setup = Setup()
    setup.answer(ORDER_HISTORY, page("order-history", history_row(occurs1_ord_sts="5")))

    row = asyncio.run(setup.market.todays_orders(setup.user))[0]

    assert (row.order.status, row.state) == ("5", "accepted")


def test_orders_list_history_and_the_days_order_errors() -> None:
    setup = Setup()
    setup.answer(ORDER_HISTORY, page("order-history", history_row()))
    error: JsonObject = {
        "occurs1_inq_dt": "20261201",
        "occurs1_dom_dt": "20261201",
        "occurs1_dom_tm": "093500",
        "occurs1_sym": "ESZ26",
        "occurs1_trd_div_nm": "매수",
        "occurs1_msg_cd": "50039",
        "occurs1_err_msg": "주문가능수량 초과",
        "occurs1_ord_qty": "000000000000000000000005",
        "occurs1_ord_pric": "000000006800.000000000",
        "occurs1_ip_addr": "<redacted>",
    }
    setup.answer(ORDER_ERROR, page("order-error", error))

    orders, errors = asyncio.run(setup.market.orders(setup.user, TODAY))

    assert [o.order_no for o in orders] == ["0000000477"]
    assert errors == [
        OrderError(
            received_at="20261201093500",
            symbol="ESZ26",
            name="",
            side=None,
            code="50039",
            message="주문가능수량 초과",
            quantity=5,
            price=Decimal(6800),
        )
    ]
    assert setup.sent(ORDER_ERROR) == [{"nxt_key": "", "inq_dt": "20261201"}]


def test_todays_fills_are_filled_rows_at_their_average_price() -> None:
    setup = Setup()
    rows = [
        history_row(),
        history_row(**RESTING),  # 체결 없음
        history_row(
            occurs1_sym="ESZ26",
            occurs1_trd_tp="1",
            occurs1_exec_qty="0000002",
            occurs1_ord_avg_pric="000000007310.125000000",
        ),
    ]
    setup.answer(ORDER_HISTORY, page("order-history", *rows))

    fills = asyncio.run(setup.market.todays_fills(setup.user))

    assert fills == [
        Fill("MGCZ26", "sell", 3, Decimal("4047.9")),
        Fill("ESZ26", "buy", 2, Decimal("7310.125")),
    ]


@pytest.mark.parametrize(
    "fields",
    [{"occurs1_trd_tp": "7"}, {"occurs1_exec_qty": ""}, {"occurs1_ord_avg_pric": ""}],
)
def test_an_unreadable_filled_row_makes_the_fills_unknown(fields: dict[str, str]) -> None:
    setup = Setup()
    setup.answer(ORDER_HISTORY, page("order-history", history_row(**fields)))

    assert asyncio.run(setup.market.todays_fills(setup.user)) is None


# ---- 주문 가능 수량 ---------------------------------------------------------


def test_orderable_quantity_asks_once_and_picks_the_side() -> None:
    setup = Setup()
    # 녹화는 두 방향 모두 3계약이다. 매도 쪽만 1로 바꿔 방향을 고르는지 본다.
    reply: dict[str, JsonValue] = body("orderable-quantity-limit") | {
        "new_sel_ord_psb_qty": "00000000000001.000000000"
    }
    setup.answer(ORDERABLE_QTY, reply)
    buy = OrderRequest("overseas", "ESZ26", "buy", "limit", 1, Decimal("6800.00"))
    sell = OrderRequest("overseas", "ESZ26", "sell", "market", 1, None)

    assert asyncio.run(setup.market.orderable_qty(setup.user, buy, None)) == 3
    # 해외에는 상한가가 없다. 넘겨도 쓰지 않고 시장가는 가격 0으로 묻는다.
    assert asyncio.run(setup.market.orderable_qty(setup.user, sell, Decimal(9999))) == 1
    assert setup.sent(ORDERABLE_QTY) == [
        {"sym": "ESZ26", "glb_ord_tp_cd": "2", "ord_pric": "6800.00", "stop_pric": ""},
        {"sym": "ESZ26", "glb_ord_tp_cd": "1", "ord_pric": "0", "stop_pric": ""},
    ]


def test_the_recorded_market_order_answer_is_read() -> None:
    setup = Setup()
    setup.recorded_answer(ORDERABLE_QTY, "orderable-quantity-market")
    order = OrderRequest("overseas", "ESZ26", "buy", "market", 1, None)

    assert asyncio.run(setup.market.orderable_qty(setup.user, order, None)) == 3


def test_a_limit_order_without_a_price_does_not_ask() -> None:
    setup = Setup()
    order = OrderRequest("overseas", "ESZ26", "buy", "limit", 1, None)

    assert asyncio.run(setup.market.orderable_qty(setup.user, order, None)) is None
    assert setup.sent(ORDERABLE_QTY) == []
