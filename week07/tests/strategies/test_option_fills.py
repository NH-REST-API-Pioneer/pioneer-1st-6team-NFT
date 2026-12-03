"""옵션 체결 가정(M7a, `docs/strategies.md` "옵션 체결과 결과").

판단 뒤 5분 창, 걸린 옵션 지정가 버림, 묶음은 두 다리가 모두 체결되거나 모두 안 됨, 가장 낮은 호가
아래로 내려가지 않는 시장가 매도. 기대값은 규칙으로 손으로 셈했다. 승수 250000, 수수료 0.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from nh_mcp.domain import (
    KST,
    BarEvent,
    Candle,
    ContractInfo,
    FillEvent,
    MarketEvent,
    OptionKind,
    Output,
    Side,
    SymbolTerms,
    Target,
    TickBand,
)
from nh_mcp.strategies.backtest import (
    ComboCounts,
    EventReport,
    Holding,
    OptionReport,
    PendingOrder,
    Simulator,
    decision_time,
)

EXPIRY = date(2026, 12, 10)
MULTIPLIER = Decimal("250000")
FUT, C750, C760, P750, C750_JAN = "A016C000", "B016C750", "B016C760", "C016C750", "B0171750"
# 코스피200옵션의 가격대별 틱: 10 미만 0.01, 10 이상 0.05.
LADDER = (TickBand(Decimal(0), Decimal("0.01")), TickBand(Decimal(10), Decimal("0.05")))
OPTION_TERMS = SymbolTerms(LADDER, MULTIPLIER, Decimal(0))
TERMS = {
    FUT: SymbolTerms((TickBand(Decimal(0), Decimal("0.05")),), MULTIPLIER, Decimal(0)),
    **dict.fromkeys((C750, C760, P750, C750_JAN), OPTION_TERMS),
}


def option(kind: OptionKind, strike: str, expiry: date = EXPIRY) -> ContractInfo:
    return ContractInfo(kind, expiry, Decimal(strike), MULTIPLIER, "KOSPI")


CONTRACTS = {
    FUT: ContractInfo("future", EXPIRY, None, MULTIPLIER, "KOSPI"),
    C750: option("call", "750"),
    C760: option("call", "760"),
    P750: option("put", "750"),
    C750_JAN: option("call", "750", date(2027, 1, 14)),
}
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=KST)


def at(minutes: int, seconds: int = 0) -> datetime:
    return T0 + timedelta(minutes=minutes, seconds=seconds)


def bar(symbol: str, start: datetime, ohlc: str) -> BarEvent:
    """ohlc는 "시가 고가 저가 종가"."""
    o, h, low, c = (Decimal(v) for v in ohlc.split())
    return BarEvent(symbol, "minute", Candle(start, o, h, low, c, 1))


def flat(symbol: str, start: datetime, price: str) -> BarEvent:
    return bar(symbol, start, f"{price} {price} {price} {price}")


def limit(position: int, price: str, combo: str | None = None) -> Target:
    return Target(position, Decimal(price), combo)


def fill(symbol: str, when: datetime, side: Side, price: str) -> FillEvent:
    return FillEvent(symbol, when, side, 1, Decimal(price))


type Step = tuple[MarketEvent, Output]


def drive(steps: list[Step]) -> tuple[list[FillEvent], EventReport]:
    """이벤트마다 체결을 모으고 그 이벤트의 출력을 넣는다. 체결 이벤트의 출력은 None이다."""
    sim = Simulator(TERMS, CONTRACTS)
    fills: list[FillEvent] = []
    for event, output in steps:
        fills += sim.on_market(event)
        sim.on_output(output, decision_time(event))
    return fills, sim.report()


def options(report: EventReport) -> OptionReport:
    assert report.options is not None
    return report.options


# 선물 09:00 봉이 끝난 09:01에 판단한다. 옵션 창은 [09:01, 09:06)이다.
DECIDE = flat(FUT, at(0), "750")
DECIDED = at(1)
# 창이 지났음을 알리는 선물 봉(시작 09:06).
PAST = flat(FUT, at(6), "750")


# ---- 한 종목 옵션 주문의 5분 창 --------------------------------------------------


def test_an_option_order_with_no_bar_in_five_minutes_is_dropped_as_no_price() -> None:
    fills, report = drive(
        [
            (DECIDE, {C750: Target(1)}),
            *((flat(FUT, at(i), "750"), None) for i in range(1, 6)),
            (PAST, None),
            # 창이 지난 뒤의 봉에서 시가로 체결한 것처럼 하지 않는다.
            (flat(C750, at(7), "4.00"), None),
        ]
    )

    assert fills == []
    assert options(report).no_price == [PendingOrder(C750, 1, None, DECIDED)]
    assert (options(report).expired_limits, report.pending, report.fills) == (0, [], 0)


@pytest.mark.parametrize(
    ("offset", "filled"),
    [
        (timedelta(0), True),  # 판단 시각에 시작한 봉
        (timedelta(minutes=4, seconds=59), True),
        (timedelta(minutes=5), False),  # 창 끝은 들지 않는다
        (timedelta(minutes=-1), False),  # 판단 전에 시작한 봉(같은 분에 끝나 판단 뒤에 온다)
    ],
)
def test_the_window_is_from_the_decision_up_to_but_not_including_five_minutes(
    offset: timedelta, filled: bool
) -> None:
    fills, report = drive(
        [(DECIDE, {C750: Target(1)}), (flat(C750, DECIDED + offset, "4.00"), None), (PAST, None)]
    )

    # 시장가 매수는 시가 4.00에서 1틱(0.01) 불리한 4.01.
    expected = [fill(C750, DECIDED + offset, "buy", "4.01")] if filled else []
    assert fills == expected
    assert options(report).no_price == ([] if filled else [PendingOrder(C750, 1, None, DECIDED)])


def test_a_resting_option_limit_that_saw_bars_but_never_crossed_expires() -> None:
    """09:02 봉은 지정가에 닿기만 했다. 09:06 봉은 넘어서지만 창 밖이라 체결하지 않는다."""
    fills, report = drive(
        [
            (DECIDE, {C750: limit(1, "4.00")}),
            (bar(C750, at(2), "4.10 4.20 4.00 4.10"), None),
            (bar(C750, at(6), "3.90 3.90 3.80 3.85"), None),
        ]
    )

    assert fills == []
    assert (options(report).expired_limits, options(report).no_price) == (1, [])
    assert report.pending == []


def test_a_futures_order_keeps_waiting_without_a_window() -> None:
    fills, report = drive([(DECIDE, {FUT: Target(1)}), (flat(FUT, at(30), "751"), None)])

    assert fills == [fill(FUT, at(30), "buy", "751.05")]
    assert options(report).no_price == []


def test_a_market_sell_from_the_lowest_price_fills_at_the_lowest_price() -> None:
    """0.01에서 한 틱 아래는 0.00이지만 가장 낮은 호가(첫 칸의 틱) 0.01 아래로는 내려가지 않는다."""
    fills, _ = drive(
        [(DECIDE, {C750: Target(-1)}), (bar(C750, at(1), "0.01 0.02 0.01 0.01"), None)]
    )

    assert fills == [fill(C750, at(1), "sell", "0.01")]


# ---- 묶음 ------------------------------------------------------------------------

# 750 콜을 4.10에 사고 760 콜을 1.20에 판다(매수형 콜 수직).
BULL: dict[str, Target] = {C750: limit(1, "4.10", "bull"), C760: limit(-1, "1.20", "bull")}
C750_CROSSES = bar(C750, at(2), "4.20 4.20 4.05 4.15")  # 저가 4.05 < 4.10
C760_TOUCHES = bar(C760, at(3), "1.15 1.20 1.10 1.15")  # 고가 1.20 = 지정가: 닿기만
C760_CROSSES = bar(C760, at(4), "1.20 1.25 1.20 1.22")  # 고가 1.25 > 1.20


def test_a_combo_fills_both_legs_at_their_limits_at_their_own_times() -> None:
    fills, report = drive(
        [(DECIDE, BULL), (C750_CROSSES, None), (C760_TOUCHES, None), (C760_CROSSES, None)]
    )

    # 두 번째 다리가 넘어선 09:04 봉에서 두 체결이 같이 나온다. 시각은 각자 넘어선 봉의 시각이다.
    assert fills == [fill(C750, at(2), "buy", "4.10"), fill(C760, at(4), "sell", "1.20")]
    # 끝난 옵션 포지션은 그 종목 마지막 봉의 종가로 평가하고 그 봉의 시각을 적는다.
    # 750 콜: (4.15 - 4.10) * 250000 = 12500. 760 콜 매도: (1.22 - 1.20) * -250000 = -5000.
    assert report.open_positions == [
        Holding(
            C750,
            "buy",
            1,
            at(2),
            Decimal("4.10"),
            Decimal("4.15"),
            Decimal("12500.00"),
            Decimal(0),
            Decimal(0),
            at(2),
        ),
        Holding(
            C760,
            "sell",
            1,
            at(4),
            Decimal("1.20"),
            Decimal("1.22"),
            Decimal("-5000.00"),
            Decimal(0),
            Decimal(0),
            at(4),
        ),
    ]
    assert options(report).combo == ComboCounts(outputs=1, filled=1, unfilled=0, rejected=0)
    assert options(report).no_price == []


def test_a_combo_whose_second_leg_never_crosses_fills_neither() -> None:
    fills, report = drive(
        [
            (DECIDE, BULL),
            (C750_CROSSES, None),
            (C760_TOUCHES, None),
            (bar(C760, at(5), "1.10 1.20 1.05 1.15"), None),
            (PAST, None),
        ]
    )

    assert fills == []
    assert report.open_positions == []
    assert options(report).combo == ComboCounts(outputs=1, filled=0, unfilled=1, rejected=0)
    assert options(report).no_price == []


def test_a_combo_with_a_leg_that_had_no_bar_is_no_price_for_that_leg() -> None:
    fills, report = drive([(DECIDE, BULL), (C750_CROSSES, None), (PAST, None)])

    assert fills == []
    assert options(report).no_price == [PendingOrder(C760, -1, Decimal("1.20"), DECIDED, "bull")]
    assert options(report).combo == ComboCounts(outputs=1, filled=0, unfilled=0, rejected=0)


REJECTED: list[tuple[str, Output]] = [
    ("sizes_differ", {C750: limit(2, "4.10", "x"), C760: limit(-1, "1.20", "x")}),
    ("one_leg_unchanged", {C750: limit(1, "4.10", "x"), C760: limit(0, "1.20", "x")}),
    ("call_bought_put_sold", {C750: limit(1, "4.10", "x"), P750: limit(-1, "3.00", "x")}),
    ("both_calls_bought", {C750: limit(1, "4.10", "x"), C760: limit(1, "1.20", "x")}),
    ("different_expiry", {C750: limit(1, "4.10", "x"), C750_JAN: limit(-1, "6.00", "x")}),
]


@pytest.mark.parametrize("output", [case[1] for case in REJECTED], ids=[c[0] for c in REJECTED])
def test_a_combo_that_is_not_an_accepted_structure_is_rejected(output: Output) -> None:
    assert output is not None
    crossing = [bar(s, at(2), "0.01 20.00 0.01 4.00") for s in sorted(output)]

    fills, report = drive([(DECIDE, output), *((b, None) for b in crossing), (PAST, None)])

    assert fills == []
    assert report.pending == []
    assert options(report).combo == ComboCounts(outputs=1, filled=0, unfilled=0, rejected=1)
    assert options(report).no_price == []


OPENED: list[Step] = [(DECIDE, BULL), (C750_CROSSES, None), (C760_CROSSES, None)]


def test_a_combo_that_closes_the_legs_is_rejected() -> None:
    """묶음은 둘 다 포지션을 늘려야 한다. 연 수직을 묶음으로 닫으면 버린다(다리마다 따로 닫는다)."""
    close: Output = {C750: limit(0, "4.00", "close"), C760: limit(0, "1.30", "close")}
    fills, report = drive(
        [
            *OPENED[:-1],
            (OPENED[-1][0], close),
            (bar(C750, at(5), "4.00 4.10 3.80 3.90"), None),
            (bar(C760, at(5), "1.40 1.40 1.10 1.20"), None),
        ]
    )

    assert len(fills) == 2  # 여는 두 체결뿐이다
    assert [h.quantity for h in report.open_positions] == [1, 1]
    assert options(report).combo == ComboCounts(outputs=2, filled=1, unfilled=0, rejected=1)


def test_a_new_target_on_a_leg_cancels_the_pending_combo() -> None:
    """09:02에 760 콜에 지금 포지션(0)과 같은 목표를 내면 걸린 묶음이 둘 다 취소된다."""
    fills, report = drive(
        [(DECIDE, BULL), (C750_CROSSES, {C760: Target(0)}), (C760_CROSSES, None), (PAST, None)]
    )

    assert fills == []
    assert report.pending == []
    assert options(report).combo == ComboCounts(outputs=1, filled=0, unfilled=0, rejected=0)
    assert options(report).no_price == []


def test_a_combo_already_at_its_targets_is_not_an_order() -> None:
    _, report = drive([*OPENED[:-1], (OPENED[-1][0], BULL), (PAST, None)])

    assert options(report).combo == ComboCounts(outputs=1, filled=1, unfilled=0, rejected=0)


def test_orders_whose_window_has_not_passed_are_pending_at_the_end() -> None:
    _, report = drive([(DECIDE, {**BULL, P750: limit(1, "3.00")}), (C750_CROSSES, None)])

    assert report.pending == [
        PendingOrder(C750, 1, Decimal("4.10"), DECIDED, "bull"),
        PendingOrder(C760, -1, Decimal("1.20"), DECIDED, "bull"),
        PendingOrder(P750, 1, Decimal("3.00"), DECIDED),
    ]
    assert options(report).no_price == []


def test_the_same_input_gives_the_same_report() -> None:
    steps = [
        *OPENED,
        (PAST, {C750: Target(0), P750: limit(1, "3.00")}),
        (flat(C750, at(7), "4.30"), None),
    ]

    assert drive(steps) == drive(steps)


def test_a_futures_only_run_has_no_option_report() -> None:
    sim = Simulator({FUT: TERMS[FUT]}, {FUT: CONTRACTS[FUT]})
    sim.on_market(DECIDE)

    assert sim.report().options is None
