"""옵션 예제 전략(M7a): 방향성 매수와 수직 스프레드. 평범한 파이썬으로 ctx를 흉내 내 판단을 보고,
실제 격리 컨테이너로 돌려 체결을 손으로 셈한 값과 맞춘다. 승수 250000, 수수료 0.

ctx.contracts와 이벤트는 실행기가 하네스에 보내는 모양 그대로 만든다(`sandbox.wire`).
"""

import asyncio
import runpy
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from typing import cast

import pytest

from nh_mcp.domain import (
    KST,
    BarEvent,
    Candle,
    ContractInfo,
    JsonValue,
    MarketEvent,
    OptionKind,
    SandboxJob,
    SymbolTerms,
    Target,
    TickBand,
)
from nh_mcp.sandbox.container import run_in_container
from nh_mcp.sandbox.wire import contracts_to_wire, event_to_wire, output_from_wire
from nh_mcp.strategies.backtest import ComboCounts, simulate_events
from nh_mcp.strategies.examples import (
    OPTION_DIRECTIONAL,
    OPTION_DIRECTIONAL_PARAMS,
    OPTION_VERTICAL,
    OPTION_VERTICAL_PARAMS,
)

type Event = dict[str, object]
type OnEvent = Callable[[Event, object], object]
# 격리 테스트(tests/sandbox/conftest.py)의 세션 장치: 전략 이미지를 빌드하고 이름을 준다.
sandbox_image = import_module("sandbox.conftest").sandbox_image

EXPIRY = date(2026, 12, 10)
MULTIPLIER = Decimal("250000")
FUT = "A016C000"
C750, C752, C755, C757, C760, C765 = (
    "B016C750",
    "B016C752",
    "B016C755",
    "B016C757",
    "B016C760",
    "B016C765",
)
P750, P755, P760 = "C016C750", "C016C755", "C016C760"


def option(kind: OptionKind, strike: str) -> ContractInfo:
    return ContractInfo(kind, EXPIRY, Decimal(strike), MULTIPLIER, "KOSPI")


CONTRACTS: dict[str, ContractInfo] = {
    FUT: ContractInfo("future", EXPIRY, None, MULTIPLIER, "KOSPI"),
    C750: option("call", "750"),
    C752: option("call", "752.50"),
    C755: option("call", "755"),
    C757: option("call", "757.50"),
    C760: option("call", "760"),
    C765: option("call", "765"),
    P750: option("put", "750"),
    P755: option("put", "755"),
    P760: option("put", "760"),
}
# 코스피200옵션의 가격대별 틱(10 미만 0.01, 10 이상 0.05)과 선물 틱.
LADDER = (TickBand(Decimal(0), Decimal("0.01")), TickBand(Decimal(10), Decimal("0.05")))
TERMS = {
    s: SymbolTerms(
        LADDER if c.kind != "future" else (TickBand(Decimal(0), Decimal("0.05")),),
        MULTIPLIER,
        Decimal(0),
    )
    for s, c in CONTRACTS.items()
}
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=KST)


def candle(symbol: str, start: datetime, ohlc: str) -> BarEvent:
    """ohlc는 "시가 고가 저가 종가" 또는 값 하나(네 값이 같음)."""
    values = [Decimal(v) for v in ohlc.split()]
    o, h, low, c = values * 4 if len(values) == 1 else values
    return BarEvent(symbol, "minute", Candle(start, o, h, low, c, 1))


def at(minute: int, day: date | None = None) -> datetime:
    start = T0 if day is None else T0.replace(year=day.year, month=day.month, day=day.day)
    return start + timedelta(minutes=minute)


def wire(event: BarEvent) -> Event:
    return dict[str, object](event_to_wire(event))


def fut(minute: int, close: str, day: date | None = None) -> Event:
    return wire(candle(FUT, at(minute, day), close))


def opt(symbol: str, minute: int, close: str) -> Event:
    return wire(candle(symbol, at(minute), close))


def fill(symbol: str, minute: int, side: str, price: str) -> Event:
    when = at(minute).isoformat(timespec="seconds")
    return {"type": "fill", "symbol": symbol, "at": when, "side": side, "qty": 1, "price": price}


class OptionCtx:
    """하네스의 ctx 흉내. contracts는 실행기가 보내는 모양, history는 종목마다 정해 둔 1분봉."""

    def __init__(
        self,
        params: dict[str, JsonValue],
        bars: dict[str, list[Event]] | None = None,
        held: dict[str, int] | None = None,
        contracts: dict[str, ContractInfo] | None = None,
    ) -> None:
        declared = CONTRACTS if contracts is None else contracts
        self.params = dict[str, object](params)
        self.contracts = contracts_to_wire(declared)
        self.positions = dict.fromkeys(declared, 0) | (held or {})
        self.model_path = None
        self.bars = bars or {}

    def history(self, symbol: str, interval: str) -> list[Event]:
        assert interval == "minute"
        return list(self.bars.get(symbol, []))


def load(tmp_path: Path, source: str) -> dict[str, object]:
    # 실행마다 새 컨테이너인 것처럼, 테스트마다 모듈 상태(STATE)가 새로 생긴다.
    path = tmp_path / "strategy.py"
    path.write_text(source, encoding="utf-8")
    return runpy.run_path(str(path))


def on_event_of(tmp_path: Path, source: str) -> OnEvent:
    found = load(tmp_path, source)["on_event"]
    assert callable(found)
    return cast(OnEvent, found)


# 선물 평균 756(창 3). 757.40은 756 * 1.001 = 756.756보다 높아 사는 신호, 755.00은 756 * 0.999 =
# 755.244보다 낮아 파는 신호, 756은 신호 없음이다.
FLAT = [fut(i, "756") for i in range(3)]
UP, DOWN, NEUTRAL = "757.40", "755.00", "756"


# ---- 방향성 매수 ----------------------------------------------------------------------------

DIRECTIONAL: dict[str, JsonValue] = {
    "window": 3,
    "band": "0.001",
    "otm": 0,
    "strike_step": "5",
    "stop": "0.3",
    "exit_days": 2,
    "max_gap": "5",
}


@pytest.mark.parametrize(
    ("changes", "close", "bought"),
    [
        # 5 단위 행사가 750·755·760·765 가운데 757.40에 가장 가까운 것은 755(2.4 < 2.6).
        ({}, UP, C755),
        # 2.5 단위까지 보면 757.5.
        ({"strike_step": "2.5"}, UP, C757),
        # 등가격에서 바깥으로 한 칸: 콜은 위.
        ({"otm": 1}, UP, C760),
        # 755와 760에서 똑같이 떨어진 757.50은 낮은 행사가.
        ({}, "757.50", C755),
        # 파는 신호는 풋을 산다. 755.00에 가장 가까운 풋은 755, 한 칸 바깥은 아래인 750.
        ({}, DOWN, P755),
        ({"otm": 1}, DOWN, P750),
    ],
)
def test_directional_buys_the_option_nearest_the_future_close(
    tmp_path: Path, changes: dict[str, JsonValue], close: str, bought: str
) -> None:
    on_event = on_event_of(tmp_path, OPTION_DIRECTIONAL)
    ctx = OptionCtx(DIRECTIONAL | changes, {FUT: FLAT})

    assert on_event(fut(3, close), ctx) == {bought: {"position": 1}}


def test_directional_stays_out_without_a_signal_or_enough_bars(tmp_path: Path) -> None:
    on_event = on_event_of(tmp_path, OPTION_DIRECTIONAL)

    assert on_event(fut(3, NEUTRAL), OptionCtx(DIRECTIONAL, {FUT: FLAT})) is None
    assert on_event(fut(3, UP), OptionCtx(DIRECTIONAL, {FUT: FLAT[:2]})) is None


@pytest.mark.parametrize(("close", "bought"), [("770.00", C765), ("770.01", None)])
def test_directional_stays_out_when_the_strikes_miss_the_money(
    tmp_path: Path, close: str, bought: str | None
) -> None:
    on_event = on_event_of(tmp_path, OPTION_DIRECTIONAL)
    # 평균 769. 가장 높은 행사가 765가 선물 종가에서 max_gap 5보다 멀면 사지 않는다.
    ctx = OptionCtx(DIRECTIONAL, {FUT: [fut(i, "769") for i in range(3)]})

    expected = None if bought is None else {bought: {"position": 1}}
    assert on_event(fut(3, close), ctx) == expected


def test_directional_waits_six_minutes_then_resends_an_order_that_did_not_fill(
    tmp_path: Path,
) -> None:
    on_event = on_event_of(tmp_path, OPTION_DIRECTIONAL)
    ctx = OptionCtx(DIRECTIONAL, {FUT: FLAT})

    # 3분 봉(09:04에 판단)에 산다. 서버는 09:09까지 그 콜 봉이 없으면 주문을 버린다.
    assert on_event(fut(3, UP), ctx) == {C755: {"position": 1}}
    assert [on_event(fut(m, UP), ctx) for m in range(4, 9)] == [None] * 5
    # 9분 봉이 오면 버려졌거나 체결됐다. 체결이 없어 포지션이 0이니 다시 낸다.
    assert on_event(fut(9, UP), ctx) == {C755: {"position": 1}}


def test_directional_stops_out_and_waits_for_the_signal_to_change(tmp_path: Path) -> None:
    on_event = on_event_of(tmp_path, OPTION_DIRECTIONAL)
    ctx = OptionCtx(DIRECTIONAL, {FUT: FLAT}, held={C755: 1})
    assert on_event(fill(C755, 2, "buy", "4.00"), ctx) is None

    # 마지막 종가 2.81은 4.00 * 0.7 = 2.80보다 높아 그대로 든다.
    ctx.bars[C755] = [opt(C755, 4, "2.81")]
    assert on_event(fut(4, UP), ctx) is None
    # 2.80이면 손절한다. 신호는 아직 사는 쪽이지만 다시 사지 않는다.
    ctx.bars[C755] = [opt(C755, 5, "2.80")]
    assert on_event(fut(5, UP), ctx) == {C755: {"position": 0}}
    assert on_event(fill(C755, 6, "sell", "2.79"), ctx) is None
    ctx.positions[C755] = 0
    assert on_event(fut(11, UP), ctx) is None
    # 신호가 한 번 사라진 뒤 다시 사는 신호가 오면 산다.
    assert on_event(fut(12, NEUTRAL), ctx) is None
    assert on_event(fut(13, UP), ctx) == {C755: {"position": 1}}


def test_directional_switches_sides_on_the_opposite_signal(tmp_path: Path) -> None:
    on_event = on_event_of(tmp_path, OPTION_DIRECTIONAL)
    ctx = OptionCtx(DIRECTIONAL, {FUT: FLAT}, held={C755: 1})

    assert on_event(fut(3, DOWN), ctx) == {C755: {"position": 0}, P755: {"position": 1}}


def test_directional_flattens_near_expiry_and_stops_buying(tmp_path: Path) -> None:
    on_event = on_event_of(tmp_path, OPTION_DIRECTIONAL)
    # 2026-12-08은 만기(12-10)까지 이틀이라 exit_days 2에 든다. 신호가 있어도 새로 사지 않는다.
    held = OptionCtx(DIRECTIONAL, {FUT: FLAT}, held={C755: 1})
    assert on_event(fut(3, UP, date(2026, 12, 8)), held) == {C755: {"position": 0}}

    flat = on_event_of(tmp_path, OPTION_DIRECTIONAL)
    assert flat(fut(3, UP, date(2026, 12, 8)), OptionCtx(DIRECTIONAL, {FUT: FLAT})) is None
    assert flat(fut(3, UP, date(2026, 12, 7)), OptionCtx(DIRECTIONAL, {FUT: FLAT})) == {
        C755: {"position": 1}
    }


def test_directional_decides_only_on_the_future_minute_bars(tmp_path: Path) -> None:
    on_event = on_event_of(tmp_path, OPTION_DIRECTIONAL)
    ctx = OptionCtx(DIRECTIONAL, {FUT: FLAT})

    assert on_event(opt(C755, 3, "4.00"), ctx) is None
    assert on_event(fut(3, UP) | {"interval": "day"}, ctx) is None
    assert on_event(fill(C755, 3, "buy", "4.00"), ctx) is None


@pytest.mark.parametrize(
    ("contracts", "params"),
    [
        ({s: c for s, c in CONTRACTS.items() if s != FUT}, DIRECTIONAL),
        ({FUT: CONTRACTS[FUT]}, DIRECTIONAL),
        (CONTRACTS, DIRECTIONAL | {"stop": "1"}),
        (CONTRACTS, DIRECTIONAL | {"strike_step": "0"}),
    ],
)
def test_directional_init_refuses_a_missing_future_options_or_bad_params(
    tmp_path: Path, contracts: dict[str, ContractInfo], params: dict[str, JsonValue]
) -> None:
    init = load(tmp_path, OPTION_DIRECTIONAL)["init"]
    assert callable(init)

    with pytest.raises(ValueError, match=r"data\.|params"):
        init(OptionCtx(params, contracts=contracts))


# ---- 수직 스프레드 ---------------------------------------------------------------------------

VERTICAL: dict[str, JsonValue] = {
    "window": 3,
    "band": "0.001",
    "width": 1,
    "strike_step": "5",
    "edge": 2,
    "max_age": 10,
    "exit_days": 2,
    "max_gap": "5",
}
SPREAD_JOB = SandboxJob(
    code="",
    params={},
    streams=dict.fromkeys(CONTRACTS, frozenset({"minute"})),
    max_position=1,
    terms=TERMS,
    contracts=CONTRACTS,
    events=[],
)


def spread_ctx(long_close: str = "9.99", short_bar: list[Event] | None = None) -> OptionCtx:
    """755 콜의 마지막 봉은 09:00, 760 콜은 09:01. 선물 평균 756."""
    short = [opt(C760, 1, "4.12")] if short_bar is None else short_bar
    return OptionCtx(VERTICAL, {FUT: FLAT, C755: [opt(C755, 0, long_close)], C760: short})


def test_vertical_opens_a_debit_call_spread_with_on_tick_limit_prices(tmp_path: Path) -> None:
    on_event = on_event_of(tmp_path, OPTION_VERTICAL)

    out = on_event(fut(3, UP), spread_ctx())

    # 757.40에 가장 가까운 5 단위 콜 755를 사고 한 칸 위 760을 판다. 살 다리는 9.99에서 두 틱 위
    # (10.00, 10.05: 10부터 틱이 0.05), 팔 다리는 4.12에서 두 틱 아래 4.10.
    assert out == {
        C755: {"position": 1, "price": "10.05", "combo": "bull"},
        C760: {"position": -1, "price": "4.10", "combo": "bull"},
    }
    # 실행기의 출력 검사가 그대로 받는 묶음이다(틱, combo 두 다리, 옵션 지정가).
    assert output_from_wire(out, SPREAD_JOB) == {
        C755: Target(1, Decimal("10.05"), "bull"),
        C760: Target(-1, Decimal("4.10"), "bull"),
    }


@pytest.mark.parametrize(
    "short_bar",
    [
        [],  # 760 콜에 봉이 없다
        [opt(C760, -8, "4.12")],  # 08:52 봉: 09:03에서 10분보다 오래됐다
    ],
)
def test_vertical_skips_when_a_leg_has_no_recent_bar(
    tmp_path: Path, short_bar: list[Event]
) -> None:
    on_event = on_event_of(tmp_path, OPTION_VERTICAL)

    assert on_event(fut(3, UP), spread_ctx(short_bar=short_bar)) is None


def test_vertical_opens_only_on_a_buy_signal_with_a_call_above(tmp_path: Path) -> None:
    on_event = on_event_of(tmp_path, OPTION_VERTICAL)

    assert on_event(fut(3, NEUTRAL), spread_ctx()) is None
    assert on_event(fut(3, DOWN), spread_ctx()) is None
    # 765는 가장 높은 콜이라 한 칸 위가 없다.
    high = [fut(i, "764") for i in range(3)]
    ctx = OptionCtx(VERTICAL, {FUT: high, C765: [opt(C765, 0, "1.00")]})
    assert on_event(fut(3, "765.00"), ctx) is None
    # 가장 가까운 콜 750이 선물 종가 744.99에서 5 넘게 멀다(평균 744에서 사는 신호).
    low = [fut(i, "744") for i in range(3)]
    bars = {FUT: low, C750: [opt(C750, 0, "9.00")], C755: [opt(C755, 0, "5.00")]}
    assert on_event(fut(3, "744.99"), OptionCtx(VERTICAL, bars)) is None


def test_vertical_closes_both_legs_without_combo(tmp_path: Path) -> None:
    on_event = on_event_of(tmp_path, OPTION_VERTICAL)
    held = {C755: 1, C760: -1}

    # 신호가 사라지기만 해서는 그대로 든다. 파는 신호가 오면 두 다리를 시장가로 정리한다.
    assert on_event(fut(3, NEUTRAL), OptionCtx(VERTICAL, {FUT: FLAT}, held=held)) is None
    assert on_event(fut(4, DOWN), OptionCtx(VERTICAL, {FUT: FLAT}, held=held)) == {
        C755: {"position": 0},
        C760: {"position": 0},
    }


def test_vertical_closes_a_leg_left_over_and_closes_near_expiry(tmp_path: Path) -> None:
    on_event = on_event_of(tmp_path, OPTION_VERTICAL)
    left = OptionCtx(VERTICAL, {FUT: FLAT}, held={C760: -1})
    assert on_event(fut(3, UP), left) == {C760: {"position": 0}}

    near = on_event_of(tmp_path, OPTION_VERTICAL)
    ctx = OptionCtx(VERTICAL, {FUT: FLAT}, held={C755: 1, C760: -1})
    assert near(fut(3, UP, date(2026, 12, 8)), ctx) == {
        C755: {"position": 0},
        C760: {"position": 0},
    }


type Shift = Callable[[Decimal, int], Decimal]


@pytest.mark.parametrize(
    ("price", "ticks", "expected"),
    [
        ("9.99", 2, "10.05"),
        ("10.05", -2, "9.99"),
        ("4.12", -2, "4.10"),
        ("10.03", 0, "10.00"),  # 틱에 맞지 않는 값은 아래 틱으로 맞춘다
        ("0.02", -3, "0.01"),  # 가장 낮은 호가 아래로는 가지 않는다
    ],
)
def test_vertical_moves_prices_by_the_price_band_tick(
    tmp_path: Path, price: str, ticks: int, expected: str
) -> None:
    shift = cast(Shift, load(tmp_path, OPTION_VERTICAL)["shift"])

    assert shift(Decimal(price), ticks) == Decimal(expected)


def test_option_example_params_are_json_safe() -> None:
    assert OPTION_DIRECTIONAL_PARAMS == {
        "window": 20,
        "band": "0.001",
        "otm": 0,
        "strike_step": "5",
        "stop": "0.3",
        "exit_days": 2,
        "max_gap": "5",
    }
    assert OPTION_VERTICAL_PARAMS == {
        "window": 20,
        "band": "0.001",
        "width": 1,
        "strike_step": "5",
        "edge": 2,
        "max_age": 10,
        "exit_days": 2,
        "max_gap": "5",
    }


# ---- 실제 컨테이너 -----------------------------------------------------------------------------


def job(code: str, params: dict[str, JsonValue], events: list[MarketEvent]) -> SandboxJob:
    symbols = {FUT, C755, C760, P755}
    return replace(
        SPREAD_JOB,
        code=code,
        params=params,
        streams=dict.fromkeys(symbols, frozenset({"minute"})),
        terms={s: TERMS[s] for s in symbols},
        contracts={s: CONTRACTS[s] for s in symbols},
        events=events,
    )


# 창 2. 09:02 봉(757.40 > 평균 756 * 1.001)에 755 콜을 시장가로 사고 09:04 봉 시가 4.00 + 1틱 =
# 4.01에 산다. 09:08 봉에서 마지막 콜 종가 2.80 ≤ 4.01 * 0.7 = 2.807이라 손절하고 09:10 봉 시가
# 2.75 - 1틱 = 2.74에 판다. 09:14 봉(755.00 < 평균 757.40 * 0.999)에 755 풋을 사지만 09:15~09:20에
# 풋 봉이 없어 버려지고(no_price), 09:20 봉에서 다시 내 09:22 봉 시가 3.50 + 1틱 = 3.51에 산다.
DIRECTIONAL_FEED: list[MarketEvent] = [
    candle(FUT, at(0), "756"),
    candle(FUT, at(1), "756"),
    candle(FUT, at(2), "757.40"),
    candle(C755, at(4), "4.00 4.10 3.95 4.05"),
    candle(C755, at(5), "3.00 3.00 2.70 2.80"),
    candle(FUT, at(8), "757.40"),
    candle(C755, at(10), "2.75 2.80 2.70 2.72"),
    candle(FUT, at(14), "755.00"),
    candle(FUT, at(20), "755.00"),
    candle(P755, at(22), "3.50 3.60 3.40 3.55"),
]


@pytest.mark.docker
def test_directional_example_runs_in_the_real_container(sandbox_image: str) -> None:
    params = DIRECTIONAL | {"window": 2}
    work = job(OPTION_DIRECTIONAL, params, DIRECTIONAL_FEED)

    reply = asyncio.run(run_in_container(work, sandbox_image, wall_seconds=8.0))

    assert reply.status == "ok", reply
    report = simulate_events(work.events, reply.outputs, work.terms, work.contracts)
    assert [(t.symbol, t.side, t.entry_price, t.exit_price, t.pnl) for t in report.trades] == [
        (C755, "buy", Decimal("4.01"), Decimal("2.74"), Decimal("-317500"))
    ]
    [held] = report.open_positions
    assert (held.symbol, held.entry_price, held.mark_price) == (
        P755,
        Decimal("3.51"),
        Decimal("3.55"),
    )
    assert report.options is not None
    [dropped] = report.options.no_price
    assert (dropped.symbol, dropped.target, dropped.decided_at) == (P755, 1, at(15))
    assert report.fills == 3
    assert len(reply.outputs) == len(DIRECTIONAL_FEED) + report.fills


# 창 2, 한 틱. 09:02 봉(사는 신호)에 755 콜 4.00 + 1틱 = 4.01 매수, 760 콜 1.20 - 1틱 = 1.19 매도
# 묶음을 낸다. 755 콜은 09:04 저가 4.00 < 4.01, 760 콜은 09:06 고가 1.25 > 1.19로 5분 안에 둘 다
# 넘어서 각자의 지정가에 체결된다. 09:08 봉(755.00 < 평균 756.70 * 0.999)에 두 다리를 시장가로
# 정리한다: 755 콜 09:10 시가 3.50 - 1틱 = 3.49, 760 콜 09:11 시가 0.80 + 1틱 = 0.81.
VERTICAL_FEED: list[MarketEvent] = [
    candle(FUT, at(0), "756"),
    candle(C755, at(0), "4.00"),
    candle(C760, at(0), "1.20"),
    candle(FUT, at(1), "756"),
    candle(FUT, at(2), "757.40"),
    candle(C755, at(4), "4.05 4.10 4.00 4.05"),
    candle(C760, at(6), "1.20 1.25 1.18 1.22"),
    candle(FUT, at(8), "755.00"),
    candle(C755, at(10), "3.50 3.55 3.45 3.50"),
    candle(C760, at(11), "0.80 0.85 0.78 0.82"),
]


@pytest.mark.docker
def test_vertical_example_fills_both_legs_in_the_real_container(sandbox_image: str) -> None:
    params = VERTICAL | {"window": 2, "edge": 1}
    work = job(OPTION_VERTICAL, params, VERTICAL_FEED)

    reply = asyncio.run(run_in_container(work, sandbox_image, wall_seconds=8.0))

    assert reply.status == "ok", reply
    assert reply.outputs[4] == {
        C755: Target(1, Decimal("4.01"), "bull"),
        C760: Target(-1, Decimal("1.19"), "bull"),
    }
    report = simulate_events(work.events, reply.outputs, work.terms, work.contracts)
    trades = [(t.symbol, t.side, t.entry_price, t.exit_price, t.pnl) for t in report.trades]
    assert sorted(trades) == [
        (C755, "buy", Decimal("4.01"), Decimal("3.49"), Decimal("-130000")),
        (C760, "sell", Decimal("1.19"), Decimal("0.81"), Decimal("95000")),
    ]
    assert report.open_positions == []
    assert report.options is not None
    assert report.options.combo == ComboCounts(outputs=1, filled=1, unfilled=0, rejected=0)
    assert report.options.no_price == []
    assert len(reply.outputs) == len(VERTICAL_FEED) + report.fills == len(VERTICAL_FEED) + 4
