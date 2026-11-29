"""승인 범위 규칙: 규칙마다 통과·차단·경계, 줄이는 주문, 모르는 값.

선물 주문은 A016C000(코스피200 F 202612), 옵션 주문은 B016C725(코스피200 C 202612 725.0, 승수
250000, 상한가 103.25)이다. 옵션 기본 주문은 2.00 지정가 매수 1계약(프리미엄 50만 원).
"""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from builders import (
    NOW,
    OPTION,
    SYMBOL,
    contract,
    option_instrument,
    option_order,
    order,
    position,
)

from nh_mcp.domain import (
    ComboContext,
    ComboPlan,
    ComboRequest,
    Contract,
    Leg,
    OptionScope,
    OrderRequest,
    RunSnapshot,
    ScopeInput,
    StrategyScope,
    Unbounded,
)
from nh_mcp.guard.strategy_scope import (
    SCOPE_DAILY_LOSS,
    SCOPE_DAILY_ORDERS,
    SCOPE_EXPIRED,
    SCOPE_MODE,
    SCOPE_OPTION_SELL,
    SCOPE_POSITION,
    SCOPE_PREMIUM,
    SCOPE_QUANTITY,
    SCOPE_SYMBOL,
    evaluate_scope,
    net_position,
)

OTHER = "A656C000"
# 1회 2계약, 최대 3계약, 하루 5번, 손실 30만 원, 내일 이 시각 만료.
SCOPE = StrategyScope(2, 3, 5, Decimal("300000"), NOW + timedelta(days=1), "hold", "auto")
LOSS_HIT = Decimal("-300000")
FUTURE = contract()
CALL = option_instrument().contract


def run(**changes: object) -> RunSnapshot:
    base = RunSnapshot("run-1", SCOPE, frozenset({SYMBOL}), 0, 0, Decimal("0"), Decimal("0"))
    return replace(base, **changes)


def rule(
    order_: OrderRequest | None = None,
    position_: int = 0,
    now: datetime = NOW,
    **changes: object,
) -> str | None:
    """이 선물 주문·보유·시각에 run(**changes)로 돌린 결과의 규칙 이름(통과면 None)."""
    inp = ScopeInput(run(**changes), order_ or order(), position_, now, FUTURE)
    return evaluate_scope(inp).rule


def scope(**changes: object) -> StrategyScope:
    return replace(SCOPE, **changes)


def buy(quantity: int = 1) -> OrderRequest:
    return order(quantity=quantity)


def sell(quantity: int = 1) -> OrderRequest:
    return order(side="sell", quantity=quantity)


def test_an_order_inside_the_scope_passes() -> None:
    decision = evaluate_scope(ScopeInput(run(), order(), 0, NOW, FUTURE))

    assert (decision.rule, decision.message) == (None, "")


def test_a_suggest_mode_run_places_nothing_not_even_a_closing_order() -> None:
    assert rule(scope=scope(mode="suggest")) == SCOPE_MODE
    assert rule(sell(), position_=1, scope=scope(mode="suggest")) == SCOPE_MODE


def test_a_symbol_outside_the_runs_streams_is_blocked() -> None:
    assert rule(symbols=frozenset({OTHER})) == SCOPE_SYMBOL
    assert rule(symbols=frozenset({OTHER, SYMBOL})) is None


@pytest.mark.parametrize(
    ("now", "blocked"),
    [
        (SCOPE.expires_at - timedelta(microseconds=1), False),
        (SCOPE.expires_at, True),
        (SCOPE.expires_at + timedelta(minutes=1), True),
    ],
)
def test_expiry_boundary(now: datetime, blocked: bool) -> None:
    assert rule(now=now) == (SCOPE_EXPIRED if blocked else None)


def test_after_expiry_a_closing_order_passes_and_an_increasing_one_is_blocked() -> None:
    # 만료 시각에 시작한 정리(on_expiry=liquidate)가 막히지 않아야 한다.
    after = SCOPE.expires_at + timedelta(minutes=1)
    assert rule(sell(), position_=1, now=SCOPE.expires_at) is None
    assert rule(buy(2), position_=-2, now=after) is None
    assert rule(sell(), position_=0, now=SCOPE.expires_at) == SCOPE_EXPIRED
    assert rule(sell(2), position_=1, now=after) == SCOPE_EXPIRED  # 0을 넘어 뒤집으면 늘린다


@pytest.mark.parametrize(
    ("orders_today", "blocked"), [(0, False), (4, False), (5, True), (6, True)]
)
def test_daily_orders_boundary(orders_today: int, blocked: bool) -> None:
    assert rule(orders_today=orders_today) == (SCOPE_DAILY_ORDERS if blocked else None)


def test_unknown_daily_order_count_blocks_increasing_orders() -> None:
    assert rule(orders_today=None) == SCOPE_DAILY_ORDERS


def test_quantity_boundary_applies_to_increasing_orders() -> None:
    assert rule(buy(2)) is None
    assert rule(buy(3)) == SCOPE_QUANTITY


def test_closing_orders_pass_after_the_daily_orders_and_quantity_caps() -> None:
    # 손실 한도에서 정리(on_loss=liquidate)할 때 하루 주문 수·1회 수량에 막히면 포지션에 갇힌다.
    assert rule(sell(3), position_=3) is None
    assert rule(sell(), position_=1, orders_today=None) is None
    assert rule(sell(), position_=1, orders_today=99) is None
    assert rule(buy(), position_=1, orders_today=99) == SCOPE_DAILY_ORDERS
    assert rule(sell(4), position_=3) == SCOPE_QUANTITY  # 0을 넘어 뒤집으면 늘리는 주문이다


@pytest.mark.parametrize(
    ("order_", "position_", "resting", "blocked"),
    [
        (buy(1), 2, 0, False),  # 2 + 1 = 3: 딱 최대
        (buy(1), 3, 0, True),  # 3 + 1 = 4
        (buy(2), 1, 1, True),  # 보유 1 + 이 전략 미체결 1 + 2 = 4
        (buy(2), 1, 0, False),
        (sell(2), -1, 0, False),  # -1 - 2 = -3: 딱 최대
        (sell(2), -2, 0, True),  # -4
        (sell(2), 0, -2, True),  # 걸어 둔 매도 2 + 2 = -4
    ],
)
def test_position_boundary_counts_the_position_and_the_runs_resting_orders(
    order_: OrderRequest, position_: int, resting: int, blocked: bool
) -> None:
    assert rule(order_, position_, resting_qty=resting) == (SCOPE_POSITION if blocked else None)


def test_the_position_message_shows_the_sum() -> None:
    inp = ScopeInput(run(resting_qty=1), buy(2), 1, NOW, FUTURE)

    decision = evaluate_scope(inp)

    assert decision.rule == SCOPE_POSITION
    assert decision.message == (
        "이 전략의 최대 포지션 3계약을 넘습니다. "
        "보유와 이 전략의 미체결 +2, 이번 주문 +2, 합계 +4계약."
    )
    short = evaluate_scope(ScopeInput(run(), sell(2), -2, NOW, FUTURE))
    assert "+2" not in short.message
    assert "합계 -4계약" in short.message


def test_unknown_resting_quantity_blocks_even_a_closing_order() -> None:
    assert rule(sell(), position_=1, resting_qty=None) == SCOPE_POSITION
    assert rule(buy(), resting_qty=None) == SCOPE_POSITION


@pytest.mark.parametrize(
    ("pnl", "blocked"),
    [
        (Decimal("0"), False),
        (Decimal("-299999.99"), False),
        (LOSS_HIT, True),  # 딱 -daily_loss면 막는다(guard.risk와 같다)
        (Decimal("-1000000"), True),
    ],
)
def test_daily_loss_boundary_for_increasing_orders(pnl: Decimal, blocked: bool) -> None:
    assert rule(strategy_pnl=pnl) == (SCOPE_DAILY_LOSS if blocked else None)


def test_unknown_strategy_pnl_blocks_increasing_orders_only() -> None:
    assert rule(strategy_pnl=None) == SCOPE_DAILY_LOSS
    assert rule(sell(), position_=1, strategy_pnl=None) is None


@pytest.mark.parametrize(
    ("order_", "position_", "resting"),
    [
        (sell(1), 1, 0),  # 정리
        (sell(1), 2, 0),  # 일부 정리
        (buy(2), -2, 0),  # 매도 정리
        (sell(1), 2, -1),  # 매도 1이 걸린 채 1 더 정리 (2 - 1 - 1 = 0)
    ],
)
def test_closing_orders_pass_when_the_strategy_loss_limit_is_hit(
    order_: OrderRequest, position_: int, resting: int
) -> None:
    assert rule(order_, position_, resting_qty=resting, strategy_pnl=LOSS_HIT) is None


def test_a_closing_order_passes_even_when_the_position_is_already_over_the_scope() -> None:
    # 수동 주문으로 범위보다 많이 들고 있어도 줄이는 것은 막지 않는다.
    assert rule(sell(1), position_=5) is None
    assert rule(buy(1), position_=5) == SCOPE_POSITION


def test_flipping_through_zero_counts_as_increasing() -> None:
    # 매수 1 보유에 매도 2: 매도 1 신규 진입. 크기는 범위 안이지만 손실 한도에 걸린다.
    assert rule(sell(2), position_=1) is None
    assert rule(sell(2), position_=1, strategy_pnl=LOSS_HIT) == SCOPE_DAILY_LOSS


def test_a_resting_closing_order_leaves_nothing_more_to_close() -> None:
    # 매수 1 보유, 이 전략이 매도 1을 이미 걸어 둠: 매도 1 더는 신규 진입이다.
    assert rule(sell(1), 1, resting_qty=-1, strategy_pnl=LOSS_HIT) == SCOPE_DAILY_LOSS


@pytest.mark.parametrize(
    ("changes", "first"),
    [
        ({"scope": scope(mode="suggest"), "symbols": frozenset({OTHER})}, SCOPE_MODE),
        ({"symbols": frozenset({OTHER}), "orders_today": 5}, SCOPE_SYMBOL),
        ({"scope": scope(expires_at=NOW), "orders_today": 5}, SCOPE_EXPIRED),
        ({"orders_today": 5, "scope": scope(quantity=0)}, SCOPE_DAILY_ORDERS),
        ({"scope": scope(quantity=0, max_position=0)}, SCOPE_QUANTITY),
        ({"scope": scope(max_position=0), "strategy_pnl": LOSS_HIT}, SCOPE_POSITION),
    ],
)
def test_rules_run_in_order_and_stop_at_the_first_block(
    changes: dict[str, object], first: str
) -> None:
    assert evaluate_scope(ScopeInput(run(**changes), order(), 0, NOW, FUTURE)).rule == first


def test_net_position_is_buys_minus_sells_of_that_symbol() -> None:
    other = replace(position(quantity=7), symbol=OTHER)
    rows = [position("buy", 3), position("sell", 1), other]

    assert net_position(rows, SYMBOL) == 2
    assert net_position([position("sell", 2)], SYMBOL) == -2
    assert net_position([], SYMBOL) == 0


# ---- 옵션 항목(M7b) --------------------------------------------------------------------

# 새 매도는 허용하지 않고, 하루 프리미엄 100만 원. 만료 때 정리한다.
OPTIONS = OptionScope(sell=False, premium_daily=Decimal("1000000"))
OPTION_SCOPE = replace(SCOPE, on_expiry="liquidate", options=OPTIONS)
# 시장가 매수 1계약을 상한가 103.25로 센 프리미엄.
AT_UPPER = Decimal("103.25") * 250000
BOUGHT = "B016C720"
VERTICAL = ComboContext(
    ComboRequest(
        "domestic",
        (Leg(BOUGHT, "buy", Decimal("2.00")), Leg(OPTION, "sell", Decimal("1.00"))),
        1,
        Decimal(0),
    ),
    ComboPlan("debit_vertical", (0, 1), Decimal("1.00"), Decimal("1.00"), Decimal("250000")),
)
STRADDLE = ComboContext(
    ComboRequest(
        "domestic",
        (Leg(OPTION, "sell", Decimal("1.50")), Leg("C016C725", "sell", Decimal("1.50"))),
        1,
        Decimal(0),
    ),
    ComboPlan("short_straddle", (0, 1), Decimal("-3.00"), Decimal("-3.00"), Unbounded()),
)


def option_run(**changes: object) -> RunSnapshot:
    """옵션 항목을 승인받은 전략(종목 B016C725). 바꿀 것만 넘긴다."""
    base: dict[str, object] = {"scope": OPTION_SCOPE, "symbols": frozenset({OPTION})}
    return run(**(base | changes))


def option_rule(
    order_: OrderRequest | None = None,
    position_: int = 0,
    combo: ComboContext | None = None,
    contract_: Contract = CALL,
    now: datetime = NOW,
    **changes: object,
) -> str | None:
    """option_run(**changes)의 옵션 주문 결과(통과면 None)."""
    inp = ScopeInput(
        option_run(**changes), order_ or option_order(), position_, now, contract_, combo
    )
    return evaluate_scope(inp).rule


def option_sell(quantity: int = 1) -> OrderRequest:
    return option_order(side="sell", quantity=quantity)


def options(**changes: object) -> StrategyScope:
    return replace(OPTION_SCOPE, options=replace(OPTIONS, **changes))


def test_an_option_order_inside_the_option_scope_passes() -> None:
    assert option_rule() is None


def test_an_option_order_needs_the_option_items_of_the_scope_even_to_close() -> None:
    assert option_rule(scope=SCOPE) == SCOPE_SYMBOL
    assert option_rule(option_sell(), position_=1, scope=SCOPE) == SCOPE_SYMBOL


@pytest.mark.parametrize(
    ("order_", "position_", "resting", "blocked"),
    [
        (option_sell(), 0, 0, True),  # 보유 없는 새 매도
        (option_sell(2), 1, 0, True),  # 보유 1에 매도 2: 매도 1 새 진입
        (option_sell(), 1, -1, True),  # 되파는 매도가 이미 걸려 있어 이것은 새 매도
        (option_sell(), 1, 0, False),  # 보유 콜을 되파는 청산
        (option_order(), -1, 0, False),  # 판 콜을 되사는 청산
        (option_order(), 0, 0, False),  # 새 매수는 이 규칙이 아니다
    ],
)
def test_option_sell_off_blocks_only_new_option_sells(
    order_: OrderRequest, position_: int, resting: int, blocked: bool
) -> None:
    assert option_rule(order_, position_, resting_qty=resting) == (
        SCOPE_OPTION_SELL if blocked else None
    )


def test_option_sell_on_lets_a_new_option_sell_through() -> None:
    assert option_rule(option_sell(), scope=options(sell=True)) is None


def test_the_sell_leg_of_a_bounded_combo_passes_with_selling_off() -> None:
    # 보호(사는 다리 보유)는 guard.risk의 combo_uncovered가 계좌에서 다시 센다.
    assert option_rule(option_sell(), combo=VERTICAL) is None


def test_a_sell_that_is_not_the_bounded_sell_leg_is_still_a_new_sell() -> None:
    assert option_rule(option_sell(), combo=STRADDLE) == SCOPE_OPTION_SELL  # 한정되지 않는 묶음
    other_leg = replace(option_sell(), symbol=BOUGHT)
    other = option_rule(other_leg, combo=VERTICAL, symbols=frozenset({OPTION, BOUGHT}))
    assert other == SCOPE_OPTION_SELL  # 묶음의 사는 다리 종목을 판다


@pytest.mark.parametrize(
    ("today", "price", "blocked"),
    [
        (Decimal("0"), Decimal("2.00"), False),
        (Decimal("500000"), Decimal("2.00"), False),  # 50만 + 50만 = 100만: 딱 한도
        (Decimal("500000.01"), Decimal("2.00"), True),
        (Decimal("500000"), Decimal("2.01"), True),  # 50만 + 50.25만
        (Decimal("1000000"), Decimal("0.01"), True),
    ],
)
def test_premium_boundary_counts_todays_premium_and_this_order(
    today: Decimal, price: Decimal, blocked: bool
) -> None:
    assert option_rule(option_order(price=price), premium_today=today) == (
        SCOPE_PREMIUM if blocked else None
    )


def test_a_market_buy_counts_at_the_contracts_upper_limit() -> None:
    market = option_order(type_="market")

    assert option_rule(market, scope=options(premium_daily=AT_UPPER)) is None
    assert option_rule(market, scope=options(premium_daily=AT_UPPER - 1)) == SCOPE_PREMIUM
    unknown = replace(CALL, upper_limit=None)
    assert option_rule(market, contract_=unknown, scope=options(premium_daily=AT_UPPER)) == (
        SCOPE_PREMIUM
    )


def test_scope_messages_use_the_given_currency() -> None:
    premium = ScopeInput(
        option_run(premium_today=Decimal("600000")), option_order(), 0, NOW, CALL, currency="USD"
    )
    loss = ScopeInput(run(strategy_pnl=LOSS_HIT), order(), 0, NOW, FUTURE, currency="USD")

    message = evaluate_scope(premium).message

    assert message.startswith("이 전략의 하루 옵션 프리미엄(1000000달러)을 넘습니다. ")
    assert message.endswith(" = 1100000.00달러.")
    assert evaluate_scope(loss).message == "이 전략의 일일 손실 한도 300000달러에 닿았습니다."


def test_the_premium_message_shows_the_sum() -> None:
    inp = ScopeInput(option_run(premium_today=Decimal("600000")), option_order(), 0, NOW, CALL)

    decision = evaluate_scope(inp)

    assert decision.rule == SCOPE_PREMIUM
    assert decision.message == (
        "이 전략의 하루 옵션 프리미엄(1000000원)을 넘습니다. "
        "오늘 이 전략의 매수(체결과 미체결) 600000 + 이번 주문 500000.00 = 1100000.00원."
    )


def test_unknown_premium_today_blocks_option_buys_only() -> None:
    assert option_rule(premium_today=None) == SCOPE_PREMIUM
    assert option_rule(option_order(), position_=-1, premium_today=None) is None  # 되사는 청산
    assert option_rule(option_sell(), scope=options(sell=True), premium_today=None) is None


def test_futures_orders_in_an_option_run_skip_the_option_rules() -> None:
    # 흐름 종목(선물)은 옵션 항목과 상관없이 지금 규칙만 지난다.
    both = option_run(symbols=frozenset({SYMBOL, OPTION}), premium_today=None)
    for order_ in (sell(), buy()):
        assert evaluate_scope(ScopeInput(both, order_, 0, NOW, FUTURE)).rule is None
    assert rule(buy(), premium_today=None) is None


def test_after_expiry_an_option_position_can_still_be_closed() -> None:
    after = SCOPE.expires_at + timedelta(minutes=1)

    assert option_rule(option_sell(), position_=1, now=after) is None
    assert option_rule(option_order(), position_=-1, now=after) is None
    assert option_rule(now=after) == SCOPE_EXPIRED


@pytest.mark.parametrize(
    ("order_", "changes", "first"),
    [
        (option_order(), {"scope": SCOPE, "resting_qty": None}, SCOPE_SYMBOL),
        (option_sell(2), {"scope": replace(OPTION_SCOPE, quantity=1)}, SCOPE_QUANTITY),
        (option_sell(), {"scope": replace(OPTION_SCOPE, max_position=0)}, SCOPE_OPTION_SELL),
        (
            option_order(),
            {"scope": replace(OPTION_SCOPE, max_position=0), "premium_today": None},
            SCOPE_POSITION,
        ),
        (option_order(), {"premium_today": None, "strategy_pnl": LOSS_HIT}, SCOPE_PREMIUM),
    ],
)
def test_option_rules_run_in_order(
    order_: OrderRequest, changes: dict[str, object], first: str
) -> None:
    assert evaluate_scope(ScopeInput(option_run(**changes), order_, 0, NOW, CALL)).rule == first
