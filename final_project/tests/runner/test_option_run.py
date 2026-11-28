"""옵션 전략의 자동 주문(M7b): 한 출력 안에서 사는 주문 먼저, 정리는 판 종목을 되사는 것부터, 만료
정리(`on_expiry="liquidate"`), 이 실행의 오늘 옵션 매수 프리미엄(`premium_today`), 자동 묶음.

주문은 진짜 OrderService(사용자 옵션 규칙과 승인 범위 규칙)를 지나 가짜 NH로 나간다. 자동 묶음은
진짜 `ComboService.place_run`을 지난다. 콜 셋의 승수는 250000이고, 상한가는 마스터 5.00, 오늘 시세
6.00이다(시장가 매수는 큰 쪽으로 센다).
"""

import asyncio
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fakes import options_on

from nh_mcp.domain import (
    BarEvent,
    ComboRequest,
    JsonValue,
    OptionLimits,
    OptionScope,
    OptionSet,
    Output,
    RiskLimits,
    RunSnapshot,
    StrategyEvent,
    Streams,
    Target,
    UserId,
)
from nh_mcp.markets.domestic_master import SERIES, UPPER_LIMIT
from nh_mcp.services.combos import ComboResult, ComboStop, LegResult
from nh_mcp.services.runs import Standing
from nh_mcp.store import combos, features, limits, orders, strategy_runs

from .rig import API, CODE, FAK, KEY_A, SYMBOL, T0, Rig, Strategy, approval, flat_bar, held, scope
from .scripts import (
    CALLS,
    EXPIRY,
    LOW_CALLS,
    MINUTE,
    OPTION_MASTER,
    after_minute,
    publish_minutes,
)

C750, C752, C755 = CALLS
MULTIPLIER = 250000
# 선물은 하루 손실 500만·종목별 3계약·1회 2계약. 옵션은 하루 프리미엄 1억, 계약 합계 10, 매도
# 합계 2.
OPTION_LIMITS = RiskLimits(Decimal("5000000"), 3, 2, OptionLimits(Decimal("100000000"), 10, 2))
PLENTY = Decimal("100000000")

type Sent = tuple[datetime, str, str]


def won(price: str) -> Decimal:
    """1계약의 프리미엄(가격 x 승수)."""
    return Decimal(price) * MULTIPLIER


def on_futures_minutes(outputs: Mapping[int, Output], start: datetime = T0) -> Strategy:
    """흐름 종목(선물) 1분봉이 start부터 몇 번째인지에 따라 정해 둔 출력을 낸다. 다른 이벤트에는
    None."""

    def strategy(event: StrategyEvent, _positions: dict[str, int]) -> Output:
        if not isinstance(event, BarEvent) or event.symbol != SYMBOL:
            return None
        return outputs.get(int((event.bar.at - start).total_seconds() // 60))

    return strategy


def build(
    tmp_path: Path, outputs: Mapping[int, Output], start: datetime = T0, sell: bool = False
) -> Rig:
    """'옵션'(sell이면 '옵션 매도'도)을 켜고 옵션 한도를 정한 사용자. 콜 셋의 상한가를 정해 둔다."""
    rig = Rig(tmp_path, on_futures_minutes(outputs, start), start=start)
    cells = [line.split(";") for line in OPTION_MASTER.read_text(encoding="utf-8").splitlines()]
    for row in cells:
        if row[SERIES] in CALLS:
            row[UPPER_LIMIT] = "5.00"
    rig.master.extra["fut_opt"] = "".join(";".join(row) + "\n" for row in cells)
    rig.exchange.upper_limits.update(dict.fromkeys(CALLS, Decimal("6.00")))
    options_on(rig.conn, rig.user)
    if sell:
        features.turn_on(rig.conn, rig.user, "option_sell", start)
    limits.put(rig.conn, rig.user, "domestic", OPTION_LIMITS, start)
    return rig


def option_approval(
    premium: Decimal = PLENTY,
    sell: bool = False,
    expires_at: datetime = T0 + timedelta(days=3),
    max_position: int = 1,
) -> str:
    """1회 1계약, 하루 10번, 만료 정리. 옵션 항목은 새 매도 허용(sell)과 하루 프리미엄(premium)."""
    run_scope = scope(
        on_expiry="liquidate",
        options=OptionScope(sell, premium),
        expires_at=expires_at,
        max_position=max_position,
    )
    return approval(MINUTE, run_scope, options=LOW_CALLS)


def sent(rig: Rig) -> list[Sent]:
    """NH로 나간 주문마다 (보낸 시각, 종목, 방향)."""
    return [
        (at, payload["sym"], "buy" if payload["trd_div"] == "1" else "sell")
        for at, _, path, payload in rig.exchange.requests
        if path == API + "order"
    ]


def blocked(rig: Rig, run_id: str) -> list[tuple[str | None, JsonValue]]:
    """실행 기록에 남은 막힌 주문마다 (종목, 규칙)."""
    return [
        (e.symbol, e.detail.get("rule"))
        for e in strategy_runs.events(rig.conn, rig.user, run_id)
        if e.kind == "warning" and e.detail.get("outcome") == "blocked"
    ]


def left_after_stop(rig: Rig, run_id: str) -> JsonValue:
    """stop 기록에 남은 포지션(멈춘 뒤 상태 도구가 보이는 것)."""
    [stop] = [e for e in strategy_runs.events(rig.conn, rig.user, run_id) if e.kind == "stop"]
    return stop.detail["positions"]


# ---- 한 출력 안 주문 순서 -------------------------------------------------------------


def test_an_option_runs_sell_waits_until_the_same_outputs_buy_is_done(tmp_path: Path) -> None:
    """10:01 출력은 C750을 0으로(매도), C752를 1로(지정가 3.00 매수). 종목 순서로는 매도가 먼저지만
    매수를 먼저 내고, 매도는 그 매수가 체결된 것을 주문 내역으로 본 뒤에 낸다."""
    outputs = {0: {C750: Target(1)}, 1: {C750: Target(0), C752: Target(1, Decimal("3.00"))}}
    rig = build(tmp_path, outputs)
    rig.exchange.market_price = lambda _symbol, _side: Decimal("4.00")
    publish_minutes(rig, ["780.00"] * 4)
    crossed = after_minute(1) + timedelta(seconds=20)

    async def scenario() -> str:
        run_id = await rig.runner.start(rig.user, option_approval(), CODE, None)
        await rig.timer.run_until(crossed)
        rig.exchange.cross(C752, Decimal("2.99"))
        await rig.timer.run_until(after_minute(3))
        await rig.runner.shutdown()
        return run_id

    run_id = asyncio.run(scenario())

    orders = sent(rig)
    assert [(symbol, side) for _, symbol, side in orders] == [
        (C750, "buy"),
        (C752, "buy"),
        (C750, "sell"),
    ]
    assert orders[2][0] > crossed
    assert (held(rig, symbol=C750), held(rig, symbol=C752)) == (0, 1)
    assert rig.row(run_id).state == "running"


def test_a_buy_continued_past_one_order_quantity_still_goes_before_the_sell(tmp_path: Path) -> None:
    """10:01 출력은 C750을 팔고 C752를 2계약 산다(1회 1계약). 남은 매수 1계약을 이어 낼 때도 매수가
    먼저고, C750 매도는 C752 매수 두 건이 모두 체결된 뒤에 나간다."""
    rig = build(tmp_path, {0: {C750: Target(1)}, 1: {C750: Target(0), C752: Target(2)}})
    rig.exchange.market_price = lambda _symbol, _side: Decimal("4.00")
    publish_minutes(rig, ["780.00"] * 3)

    async def scenario() -> None:
        await rig.runner.start(rig.user, option_approval(max_position=2), CODE, None)
        await rig.timer.run_until(after_minute(2))
        await rig.runner.shutdown()

    asyncio.run(scenario())

    assert [(symbol, side) for _, symbol, side in sent(rig)] == [
        (C750, "buy"),
        (C752, "buy"),
        (C752, "buy"),
        (C750, "sell"),
    ]
    assert (held(rig, symbol=C750), held(rig, symbol=C752)) == (0, 2)


def test_a_futures_runs_output_still_goes_out_in_symbol_order_without_waiting(
    tmp_path: Path,
) -> None:
    """선물 전략은 M4b 그대로다. 한 출력의 매도(A016C000)와 매수(A0173000)를 종목 순서로 바로 낸다.
    둘 다 체결되지 않고 걸려 있어도 서로 기다리지 않는다."""
    later = "A0173000"
    rig = Rig(tmp_path, on_futures_minutes({0: {SYMBOL: Target(-1), later: Target(1)}}))
    streams: Streams = {SYMBOL: frozenset({"minute"}), later: frozenset({"minute"})}
    for symbol in (SYMBOL, later):
        for i in range(2):
            bar = flat_bar(T0 + timedelta(minutes=i), "780.00")
            rig.exchange.publish(symbol, bar, timedelta(seconds=2))

    async def scenario() -> None:
        await rig.runner.start(rig.user, approval(streams, scope()), CODE, None)
        await rig.timer.run_until(after_minute(1))
        await rig.runner.shutdown()

    asyncio.run(scenario())

    [(sell_at, *sell), (buy_at, *buy)] = sent(rig)
    assert (sell, buy) == ([SYMBOL, "sell"], [later, "buy"])
    assert sell_at == buy_at


# ---- 정리 순서와 만료 정리 -------------------------------------------------------------


def test_expiry_buys_back_the_short_first_so_selling_off_does_not_block_the_long(
    tmp_path: Path,
) -> None:
    """C750 매수·C755 매도를 연 뒤 사용자가 '옵션 매도'를 껐다. 만료(10:02)에 판 C755를 먼저 되사고
    C750을 판다(종목 순서와 반대). C750을 먼저 팔았다면 보호를 푸는 청산(`option_uncover`)에
    막혔을 것이다. 만료 뒤에도 줄이는 주문은 승인 범위를 지난다."""
    rig = build(tmp_path, {0: {C750: Target(1), C755: Target(-1)}}, sell=True)
    rig.exchange.market_price = lambda _symbol, _side: Decimal("4.00")
    publish_minutes(rig, ["780.00"] * 4)
    expiry = T0 + timedelta(minutes=2)

    async def scenario() -> str:
        payload = option_approval(sell=True, expires_at=expiry)
        run_id = await rig.runner.start(rig.user, payload, CODE, None)
        await rig.timer.run_until(after_minute(0))
        features.turn_off(rig.conn, rig.user, "option_sell")
        await rig.timer.run_until(after_minute(3))
        await rig.runner.shutdown()
        return run_id

    run_id = asyncio.run(scenario())

    opening = [(symbol, side) for at, symbol, side in sent(rig) if at < expiry]
    closing = [(symbol, side) for at, symbol, side in sent(rig) if at >= expiry]
    assert opening == [(C750, "buy"), (C755, "sell")]
    assert closing == [(C755, "buy"), (C750, "sell")]
    assert (held(rig, symbol=C750), held(rig, symbol=C755)) == (0, 0)
    row = rig.row(run_id)
    assert (row.state, row.reason, row.stopped_at) == ("stopped", "expired", expiry)
    assert left_after_stop(rig, run_id) == {}
    assert blocked(rig, run_id) == []


def test_expiry_keeps_the_long_when_the_short_could_not_be_bought_back(tmp_path: Path) -> None:
    """만료에 판 C755를 되사는 주문이 거부되면 산 C750은 팔지 않는다. 팔면 '옵션 매도'를 켠
    사용자에게 보호 없는 C755 매도가 남는다. 두 포지션을 stop 기록에 남기고 멈춘다."""
    rig = build(tmp_path, {0: {C750: Target(1), C755: Target(-1)}}, sell=True)
    rig.exchange.market_price = lambda _symbol, _side: Decimal("4.00")
    publish_minutes(rig, ["780.00"] * 4)
    expiry = T0 + timedelta(minutes=2)

    async def scenario() -> str:
        payload = option_approval(sell=True, expires_at=expiry)
        run_id = await rig.runner.start(rig.user, payload, CODE, None)
        await rig.timer.run_until(after_minute(0))
        rig.exchange.reject_orders = True
        await rig.timer.run_until(after_minute(3))
        await rig.runner.shutdown()
        return run_id

    run_id = asyncio.run(scenario())

    closing = {(symbol, side) for at, symbol, side in sent(rig) if at >= expiry}
    assert closing == {(C755, "buy")}
    assert (held(rig, symbol=C750), held(rig, symbol=C755)) == (1, -1)
    row = rig.row(run_id)
    assert (row.state, row.reason) == ("stopped", "expired")
    assert left_after_stop(rig, run_id) == {C750: 1, C755: -1}


@pytest.mark.parametrize("rejected", [False, True], ids=["sold_at_open", "rejected_at_open"])
def test_expiry_after_the_close_liquidates_at_the_next_open(tmp_path: Path, rejected: bool) -> None:
    """만료 15:50은 장 마감(15:45) 뒤다. 그때 새 진입을 멈추고 정리 주문은 다음 개장 1초 뒤(12-02
    08:45:01)에 낸다. 그동안 상태는 '정리 중'이다. NH가 정리 주문을 거부하면 남은 포지션을 stop
    기록에 남기고 멈춘다."""
    start = T0.replace(hour=15, minute=30)
    rig = build(tmp_path, {0: {C750: Target(1)}}, start=start)
    rig.exchange.market_price = lambda _symbol, _side: Decimal("4.00")
    publish_minutes(rig, ["780.00"] * 5, start)
    expiry = start.replace(minute=50)
    opens = (start + timedelta(days=1)).replace(hour=8, minute=45)

    async def scenario() -> tuple[str, str, Standing | None]:
        payload = option_approval(expires_at=expiry)
        run_id = await rig.runner.start(rig.user, payload, CODE, None)
        await rig.timer.run_until(start.replace(hour=20))
        during = rig.row(run_id).state, rig.runner.standing(rig.user, run_id)
        rig.exchange.reject_orders = rejected
        await rig.timer.run_until(opens + timedelta(seconds=30))
        await rig.runner.shutdown()
        return run_id, *during

    run_id, state, standing = asyncio.run(scenario())

    assert state == "running"
    assert standing is not None
    assert (standing.liquidating, standing.positions[C750]) == ("expired", 1)
    [(_, *bought), (sold_at, *sold)] = sent(rig)
    assert (bought, sold) == ([C750, "buy"], [C750, "sell"])
    assert sold_at == opens + timedelta(seconds=1)
    row = rig.row(run_id)
    assert (row.state, row.reason) == ("stopped", "expired")
    assert left_after_stop(rig, run_id) == ({C750: 1} if rejected else {})
    assert held(rig, symbol=C750) == (1 if rejected else 0)


def test_a_suggest_mode_run_does_not_liquidate_at_expiry(tmp_path: Path) -> None:
    """제안 모드는 주문하지 않는다. 사용자가 제안을 보고 직접 산 C750이 있어도 만료에 정리하지 않고
    (막힐 정리 주문을 내 보지도 않고) expired로 멈춘다."""
    rig = build(tmp_path, {})
    publish_minutes(rig, ["780.00"] * 2)
    expiry = T0 + timedelta(minutes=1)
    run_scope = scope(
        mode="suggest",
        on_expiry="liquidate",
        options=OptionScope(False, PLENTY),
        expires_at=expiry,
    )

    async def scenario() -> str:
        run_id = await rig.runner.start(
            rig.user, approval(MINUTE, run_scope, options=LOW_CALLS), CODE, None
        )
        rig.exchange.positions[(KEY_A, C750)] = 1
        await rig.timer.run_until(after_minute(1))
        await rig.runner.shutdown()
        return run_id

    run_id = asyncio.run(scenario())

    row = rig.row(run_id)
    assert (row.state, row.reason, row.stopped_at) == ("stopped", "expired", expiry)
    assert sent(rig) == []
    events = strategy_runs.events(rig.conn, rig.user, run_id)
    assert [e.detail for e in events if e.kind == "warning"] == []
    assert held(rig, symbol=C750) == 1


# ---- 이 실행의 옵션 매수 프리미엄 ---------------------------------------------------------


@pytest.mark.parametrize("first_filled", [True, False], ids=["filled", "resting"])
@pytest.mark.parametrize(
    ("cap", "placed"),
    [(won("4.00") + won("3.00"), True), (won("4.00") + won("3.00") - 1, False)],
    ids=["at_cap", "over_cap"],
)
def test_the_runs_premium_counts_its_filled_and_resting_option_buys(
    tmp_path: Path, first_filled: bool, cap: Decimal, placed: bool
) -> None:
    """10:00 봉에 C750 지정가 4.00 매수 1(100만, 체결되거나 걸려 있음), 10:01 봉에 C752 지정가 3.00
    매수 1(75만). 합 175만이 승인한 하루 프리미엄 안이면 나가고, 1원이라도 넘으면 scope_premium에
    막힌다."""
    outputs = {0: {C750: Target(1, Decimal("4.00"))}, 1: {C752: Target(1, Decimal("3.00"))}}
    rig = build(tmp_path, outputs)
    publish_minutes(rig, ["780.00"] * 3)

    async def scenario() -> str:
        run_id = await rig.runner.start(rig.user, option_approval(premium=cap), CODE, None)
        await rig.timer.run_until(after_minute(0))
        if first_filled:
            rig.exchange.cross(C750, Decimal("3.99"))
        await rig.timer.run_until(after_minute(2))
        await rig.runner.shutdown()
        return run_id

    run_id = asyncio.run(scenario())

    assert held(rig, symbol=C750) == (1 if first_filled else 0)
    assert [symbol for _, symbol, _ in sent(rig)] == ([C750, C752] if placed else [C750])
    assert blocked(rig, run_id) == ([] if placed else [(C752, "scope_premium")])


@pytest.mark.parametrize(
    ("cap", "placed"),
    [(won("6.00") + won("3.00"), True), (won("6.00") + won("3.00") - 1, False)],
    ids=["at_cap", "over_cap"],
)
def test_a_resting_market_buy_counts_at_the_upper_limit_the_user_rule_uses(
    tmp_path: Path, cap: Decimal, placed: bool
) -> None:
    """10:00 봉의 C750 시장가 매수가 체결되지 않고 걸려 있다. 10:01 봉의 C752 매수(75만)에 그 매수를
    오늘 시세 상한가 6.00(150만)으로 센다. 마스터 상한가 5.00으로 셌다면 둘 다 나갔을 것이다."""
    outputs = {0: {C750: Target(1)}, 1: {C752: Target(1, Decimal("3.00"))}}
    rig = build(tmp_path, outputs)
    publish_minutes(rig, ["780.00"] * 3)

    async def scenario() -> str:
        run_id = await rig.runner.start(rig.user, option_approval(premium=cap), CODE, None)
        await rig.timer.run_until(after_minute(2))
        await rig.runner.shutdown()
        return run_id

    run_id = asyncio.run(scenario())

    assert [symbol for _, symbol, _ in sent(rig)] == ([C750, C752] if placed else [C750])
    assert blocked(rig, run_id) == ([] if placed else [(C752, "scope_premium")])


@pytest.mark.parametrize("quote_down", [False, True], ids=["quote_read", "quote_unreadable"])
def test_an_unknown_upper_limit_of_a_resting_market_buy_blocks_the_next_option_buy(
    tmp_path: Path, quote_down: bool
) -> None:
    """10:00 선물 봉에 C750을 시장가로 산다. NH에서는 바로 체결됐지만 실행기는 아직 주문 내역을 보지
    않아 걸린 매수로 센다. 같은 분의 C752 봉에 C752를 사려는데 시세를 읽지 못해 그 상한가를 모르면
    premium_today를 모르는 것이라 scope_premium이 막는다(사용자 규칙은 NH 체결로 세서 지나간다)."""
    rig = build(tmp_path, {})

    def strategy(event: StrategyEvent, _positions: dict[str, int]) -> Output:
        if not isinstance(event, BarEvent):
            return None
        if event.symbol == SYMBOL:
            return {C750: Target(1)}
        if quote_down:
            rig.exchange.down_paths.add(API + "price")
        return {C752: Target(1, Decimal("3.00"))}

    rig.sessions.strategy = strategy
    rig.exchange.market_price = lambda _symbol, _side: Decimal("4.00")
    publish_minutes(rig, ["780.00"])
    rig.exchange.publish(C752, flat_bar(T0, "3.00"), timedelta(seconds=2))

    async def scenario() -> str:
        run_id = await rig.runner.start(rig.user, option_approval(), CODE, None)
        await rig.timer.run_until(after_minute(0))
        await rig.runner.shutdown()
        return run_id

    run_id = asyncio.run(scenario())

    assert [symbol for _, symbol, _ in sent(rig)] == ([C750] if quote_down else [C750, C752])
    assert blocked(rig, run_id) == ([(C752, "scope_premium")] if quote_down else [])


# ---- 자동 묶음 -------------------------------------------------------------------------

# 옵션 한도에 묶음 최대 손실 1000만을 더했다.
COMBO_LIMITS = RiskLimits(
    Decimal("5000000"), 3, 2, OptionLimits(Decimal("100000000"), 10, 2, Decimal("10000000"))
)
PUT_750 = "C016C750"
CALLS_AND_PUTS = OptionSet(EXPIRY, (Decimal("750"), Decimal("755")), frozenset({"call", "put"}))

type Order = tuple[str, str, int, str | None, str]


def vertical(size: int = 1) -> Output:
    """묶음 v: C750 콜 4.00 매수 · C755 콜 2.00 매도(수직 스프레드 매수형, 한정된 묶음)."""
    return {C750: Target(size, Decimal("4.00"), "v"), C755: Target(-size, Decimal("2.00"), "v")}


def combo_rig(tmp_path: Path, outputs: Mapping[int, Output], sell: bool = False) -> Rig:
    """묶음 한도를 정한 옵션 사용자('옵션 매도'는 sell). 시장가는 3.00에 바로 체결된다."""
    rig = build(tmp_path, outputs, sell=sell)
    limits.put(rig.conn, rig.user, "domestic", COMBO_LIMITS, T0)
    rig.exchange.market_price = lambda _symbol, _side: Decimal("3.00")
    publish_minutes(rig, ["780.00"] * 6)
    return rig


def combo_approval(
    size: int = 1,
    sell: bool = False,
    daily_orders: int = 10,
    options: OptionSet = LOW_CALLS,
) -> str:
    """1회 수량·최대 포지션 size, 만료 정리, 새 옵션 매도 허용 sell, 하루 프리미엄은 넉넉히."""
    run_scope = scope(
        quantity=size,
        max_position=size,
        daily_orders=daily_orders,
        on_expiry="liquidate",
        options=OptionScope(sell, PLENTY),
    )
    return approval(MINUTE, run_scope, options=options)


def run_combo(rig: Rig, payload: str, until: int = 4) -> str:
    async def scenario() -> str:
        run_id = await rig.runner.start(rig.user, payload, CODE, None)
        await rig.timer.run_until(after_minute(until))
        await rig.runner.shutdown()
        return run_id

    return asyncio.run(scenario())


def orders_of(rig: Rig) -> list[Order]:
    """NH로 나간 주문마다 (종목, 방향, 수량, 지정가(시장가는 None), 체결 조건 fak·fas)."""
    return [
        (
            p["sym"],
            "buy" if p["trd_div"] == "1" else "sell",
            int(p["ord_qty"]),
            p["ord_pric"] if p["ord_tp_cd"] == "1" else None,
            "fak" if p["exec_cnd_cd"] == FAK else "fas",
        )
        for p in rig.exchange.order_requests()
    ]


def logged(rig: Rig, run_id: str, kind: str) -> list[dict[str, JsonValue]]:
    return [e.detail for e in strategy_runs.events(rig.conn, rig.user, run_id) if e.kind == kind]


def test_a_filled_combo_feeds_both_legs_to_the_strategy_and_keeps_running(tmp_path: Path) -> None:
    """10:00 출력의 묶음 v를 사는 다리 먼저, 둘 다 FAK 지정가로 낸다. 파는 다리의 지정가는 사는
    다리 체결가 4.00에서 순가격 2.00(허용 폭 0)을 뺀 2.00이다. '옵션 매도'가 꺼진 사용자이고 승인
    범위도 새 매도를 허용하지 않지만, 한정된 묶음의 파는 다리라 나간다. 묶음 행과 다리 주문 행에
    그 실행이 남는다."""
    rig = combo_rig(tmp_path, {0: vertical()})

    run_id = run_combo(rig, combo_approval())

    assert orders_of(rig) == [(C750, "buy", 1, "4.00", "fak"), (C755, "sell", 1, "2.00", "fak")]
    assert (held(rig, symbol=C750), held(rig, symbol=C755)) == (1, -1)
    fills = [(f.symbol, f.side, f.qty, f.price) for f in rig.sessions.fills()]
    assert fills == [(C750, "buy", 1, Decimal("4.00")), (C755, "sell", 1, Decimal("2.00"))]
    [placed] = logged(rig, run_id, "order")
    assert (placed["outcome"], placed["stop"]) == ("filled", None)
    combo_id = placed["combo_id"]
    assert isinstance(combo_id, str)
    row = combos.get(rig.conn, rig.user, combo_id)
    assert row is not None and row.combo.run_id == run_id
    legs = [o for o in orders.list_for(rig.conn, rig.user) if o.combo_id == combo_id]
    assert [(o.symbol, o.run_id) for o in legs] == [(C750, run_id), (C755, run_id)]
    assert (rig.row(run_id).state, logged(rig, run_id, "warning")) == ("running", [])


def test_nothing_filled_drops_both_targets_and_keeps_running(tmp_path: Path) -> None:
    """사는 다리가 하나도 체결되지 않으면 파는 다리를 보내지 않는다. 두 목표를 버려 다음 분에도 한
    종목 주문으로 이어 내지 않는다."""
    rig = combo_rig(tmp_path, {0: vertical()})
    rig.exchange.fak_fills[C750] = [0]

    run_id = run_combo(rig, combo_approval())

    assert orders_of(rig) == [(C750, "buy", 1, "4.00", "fak")]
    [placed] = logged(rig, run_id, "order")
    assert placed["outcome"] == "nothing_filled"
    assert rig.sessions.fills() == []
    assert rig.row(run_id).state == "running"


def test_a_partial_combo_closes_every_filled_contract_short_first_then_stops(
    tmp_path: Path,
) -> None:
    """2계약 묶음. 사는 다리는 2계약, 파는 다리는 처음 1계약만 체결되고 다시 보낸 세 번은 0이다
    (partial). 체결된 세 계약을 모두 시장가로 되돌린다. 판 C755 1계약을 되사는 것부터, 그다음 산
    C750 2계약을 판다. 그리고 combo_partial로 멈춘다."""
    rig = combo_rig(tmp_path, {0: vertical(2)})
    rig.exchange.fak_fills[C755] = [1, 0, 0, 0]

    run_id = run_combo(rig, combo_approval(size=2))

    assert orders_of(rig) == [
        (C750, "buy", 2, "4.00", "fak"),
        (C755, "sell", 2, "2.00", "fak"),
        (C755, "sell", 1, "2.00", "fak"),
        (C755, "sell", 1, "2.00", "fak"),
        (C755, "sell", 1, "2.00", "fak"),
        (C755, "buy", 1, None, "fas"),
        (C750, "sell", 2, None, "fas"),
    ]
    assert (held(rig, symbol=C750), held(rig, symbol=C755)) == (0, 0)
    row = rig.row(run_id)
    assert (row.state, row.reason) == ("stopped", "combo_partial")
    assert left_after_stop(rig, run_id) == {}
    [placed, *_] = logged(rig, run_id, "order")
    assert (placed["outcome"], placed["stop"]) == ("partial", "retries_exhausted")


def test_the_status_says_the_run_is_undoing_a_partial_combo_while_the_undo_orders_go_out(
    tmp_path: Path,
) -> None:
    """상태 도구가 읽는 장부(`standing`)를 NH가 주문을 받는 순간마다 본다. 묶음 다리를 낼 때는 정리
    중이 아니고, 되돌리기 주문(시장가)을 낼 때는 정리 중(combo_partial)이며 되돌릴 포지션이
    보인다."""
    rig = combo_rig(tmp_path, {0: vertical(2)})
    rig.exchange.fak_fills[C755] = [1, 0, 0, 0]
    seen: list[tuple[str, str | None, int, int]] = []

    def watch(payload: dict[str, Any]) -> bool:
        [run_id] = rig.runner.active(rig.user)
        standing = rig.runner.standing(rig.user, run_id)
        assert standing is not None
        kind = "limit" if payload["ord_tp_cd"] == "1" else "market"
        positions = standing.positions
        seen.append((kind, standing.liquidating, positions[C750], positions[C755]))
        return False

    rig.exchange.refuse = watch

    run_id = run_combo(rig, combo_approval(size=2))

    # 다리 다섯(사는 다리, 파는 다리와 다시 보낸 셋)과 되돌리기 둘(C755 되사기, C750 팔기).
    assert [liquidating for kind, liquidating, *_ in seen if kind == "limit"] == [None] * 5
    assert [s for s in seen if s[0] == "market"] == [
        ("market", "combo_partial", 2, -1),
        ("market", "combo_partial", 2, 0),
    ]
    assert (rig.row(run_id).reason, left_after_stop(rig, run_id)) == ("combo_partial", {})


def test_stopping_after_undoing_a_partial_combo_cancels_the_runs_other_resting_orders(
    tmp_path: Path,
) -> None:
    """10:00에 C752 지정가 1.00 매수를 걸어 둔다(체결되지 않음). 10:01 묶음이 한쪽만 체결돼 묶음
    종목만 되돌리고 멈춘다. 멈출 때 걸려 있던 C752 주문도 취소한다. 멈춘 전략의 주문이 NH에 남지
    않는다."""
    rig = combo_rig(tmp_path, {0: {C752: Target(1, Decimal("1.00"))}, 1: vertical(2)})
    rig.exchange.fak_fills[C755] = [1, 0, 0, 0]

    run_id = run_combo(rig, combo_approval(size=2))

    assert (rig.row(run_id).reason, left_after_stop(rig, run_id)) == ("combo_partial", {})
    [resting] = [o for o in rig.exchange.placed if o.symbol == C752]
    assert (resting.filled, resting.remaining) == (0, 0)
    assert [p["org_ord_no"] for p in rig.exchange.calls("cancel")] == [resting.order_no]


def test_undoing_a_partial_combo_keeps_what_was_held_before_it(tmp_path: Path) -> None:
    """10:00에 C750 1계약을 한 종목 주문으로 샀다. 10:01 묶음 v(C750 1 → 2, C755 0 → -1)는 사는
    다리만 체결된다. 되돌리기는 그 묶음이 산 C750 1계약만 판다. 묶음 전에 들고 있던 1계약은 둔다."""
    more: Output = {C750: Target(2, Decimal("4.00"), "v"), C755: Target(-1, Decimal("2.00"), "v")}
    rig = combo_rig(tmp_path, {0: {C750: Target(1)}, 1: more})
    rig.exchange.fak_fills[C755] = [0, 0, 0, 0]

    run_id = run_combo(rig, combo_approval(size=2))

    assert orders_of(rig)[-1] == (C750, "sell", 1, None, "fas")
    assert (held(rig, symbol=C750), held(rig, symbol=C755)) == (1, 0)
    row = rig.row(run_id)
    assert (row.state, row.reason) == ("stopped", "combo_partial")
    assert left_after_stop(rig, run_id) == {C750: 1}


def test_a_partial_combo_keeps_the_long_when_the_short_cannot_be_bought_back(
    tmp_path: Path,
) -> None:
    """되돌리기에서 판 C755를 되사는 주문을 NH가 거부한다. 산 C750은 팔지 않고 두어 그 매도를 덮게
    한다(V5 정리 규칙과 같다). 두 포지션을 stop 기록에 남기고 combo_partial로 멈춘다."""
    rig = combo_rig(tmp_path, {0: vertical(2)})
    rig.exchange.fak_fills[C755] = [1, 0, 0, 0]
    rig.exchange.refuse = lambda p: p["sym"] == C755 and p["trd_div"] == "1"

    run_id = run_combo(rig, combo_approval(size=2))

    undo = [o for o in orders_of(rig) if o[4] == "fas"]
    assert undo == [(C755, "buy", 1, None, "fas")]
    assert (held(rig, symbol=C750), held(rig, symbol=C755)) == (2, -1)
    row = rig.row(run_id)
    assert (row.state, row.reason) == ("stopped", "combo_partial")
    assert left_after_stop(rig, run_id) == {C750: 2, C755: -1}
    assert {"outcome": "kept_to_cover"} in logged(rig, run_id, "warning")


def test_an_unknown_leg_sends_nothing_more_and_stops(tmp_path: Path) -> None:
    """파는 다리의 주문에 NH가 답하지 않는다(나갔는지 모름). 같은 다리를 다시 보내지도, 체결된 사는
    다리를 되돌리지도 않고 unknown_order로 멈춘다. 그 뒤 분의 출력도 내지 않는다."""
    rig = combo_rig(tmp_path, {0: vertical(), 1: vertical(), 2: vertical()})
    rig.exchange.silent_symbols.add(C755)

    run_id = run_combo(rig, combo_approval())

    assert orders_of(rig) == [(C750, "buy", 1, "4.00", "fak"), (C755, "sell", 1, "2.00", "fak")]
    row = rig.row(run_id)
    assert (row.state, row.reason) == ("stopped", "unknown_order")
    assert row.stopped_at is not None and row.stopped_at < T0 + timedelta(minutes=2)
    assert left_after_stop(rig, run_id) == {C750: 1}


def test_a_lost_lease_sends_nothing_back_even_when_one_leg_filled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """묶음 결과가 partial이어도 멈춘 이유가 lease_lost면 다른 실행이 그 묶음을 쥔 것이다.
    되돌리기를 보내지 않고 unknown_order로 멈춘다(불변식 5)."""
    rig = combo_rig(tmp_path, {0: vertical()})

    async def lost(_user: UserId, _run: RunSnapshot, request: ComboRequest) -> ComboResult:
        bought, sold = request.legs
        return ComboResult(
            "c-lost",
            "partial",
            (
                LegResult(bought.symbol, bought.side, 1, 1, bought.price, ("101",)),
                LegResult(sold.symbol, sold.side, 1, 0, None, ()),
            ),
            ComboStop("lease_lost"),
        )

    monkeypatch.setattr(rig.combos, "place_run", lost)

    run_id = run_combo(rig, combo_approval())

    assert orders_of(rig) == []
    row = rig.row(run_id)
    assert (row.state, row.reason) == ("stopped", "unknown_order")


def test_a_leg_outside_the_approved_scope_is_blocked_and_the_run_goes_on(tmp_path: Path) -> None:
    """콜 C755와 풋 C016C750을 함께 파는 스트랭글은 최대 손실이 한정되지 않는다. 사용자는 '옵션
    매도'를 켰지만 승인 범위는 새 매도를 허용하지 않아 첫 다리가 scope_option_sell에 막힌다.
    아무것도 보내지 않고 기록한 뒤 계속 돈다."""
    strangle: Output = {
        C755: Target(-1, Decimal("2.00"), "s"),
        PUT_750: Target(-1, Decimal("2.00"), "s"),
    }
    rig = combo_rig(tmp_path, {0: strangle}, sell=True)

    run_id = run_combo(rig, combo_approval(options=CALLS_AND_PUTS))

    assert orders_of(rig) == []
    [warning] = logged(rig, run_id, "warning")
    assert (warning["outcome"], warning["rule"]) == ("blocked", "scope_option_sell")
    assert rig.row(run_id).state == "running"


@pytest.mark.parametrize(
    "legs",
    [
        {C750: Target(2, Decimal("4.00"), "v"), C755: Target(-2, Decimal("2.00"), "v")},
        {C750: Target(0, Decimal("4.00"), "v"), C755: Target(-1, Decimal("2.00"), "v")},
    ],
    ids=["unequal_sizes", "reducing_leg"],
)
def test_legs_that_are_not_a_combo_are_rejected_without_an_order(
    tmp_path: Path, legs: Output
) -> None:
    """10:00에 C750 1계약을 한 종목 주문으로 산 뒤, 10:01 묶음의 다리(목표 - 보유)가 크기가 다르거나
    한쪽이 포지션을 줄이면 묶음이 아니다. 두 목표를 버리고 combo_rejected를 남긴다(백테스트와
    같다)."""
    rig = combo_rig(tmp_path, {0: {C750: Target(1)}, 1: legs})

    run_id = run_combo(rig, combo_approval(size=2))

    assert orders_of(rig) == [(C750, "buy", 1, None, "fas")]
    assert [w["outcome"] for w in logged(rig, run_id, "warning")] == ["combo_rejected"]
    assert rig.row(run_id).state == "running"


def test_combo_legs_count_in_the_runs_daily_orders(tmp_path: Path) -> None:
    """하루 주문 2번을 승인한 실행. 묶음의 두 다리가 그 실행의 주문으로 세여 묶음 뒤 daily_orders로
    멈춘다."""
    rig = combo_rig(tmp_path, {0: vertical()})

    run_id = run_combo(rig, combo_approval(daily_orders=2))

    assert len(orders_of(rig)) == 2
    row = rig.row(run_id)
    assert (row.state, row.reason) == ("stopped", "daily_orders")
