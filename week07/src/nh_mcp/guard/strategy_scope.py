"""자동 주문의 승인 범위 규칙. 순수 함수이고 입력이 모자라면 막는다.

계좌 규칙(한도, 증거금, 거래 시간, 옵션 규칙 등)은 수동 주문과 똑같이 `guard.risk`가 먼저 본다. 이
규칙은 그 위에 `start_strategy`에서 사람이 승인한 범위를 더한다.

순서(첫 차단에서 멈춘다):

1. 모든 주문: 모드(`scope_mode`), 종목(`scope_symbol`), 옵션 주문이면 옵션 항목을 승인받았는지
   (`scope_symbol`), 이 전략의 미체결 수량을 아는지(`scope_position`).
2. 줄이는 주문은 여기서 통과한다. 승인이 만료됐거나 하루 주문 수를 다 써도 정리는 된다.
3. 늘리는 주문: 만료(`scope_expired`), 하루 주문 수(`scope_daily_orders`), 1회 수량
   (`scope_quantity`), 옵션 새 매도(`scope_option_sell`), 최대 포지션(`scope_position`), 옵션
   매수 프리미엄(`scope_premium`), 손실(`scope_daily_loss`).
"""

from decimal import Decimal

from nh_mcp.domain import (
    OPTION_KINDS,
    OrderRequest,
    Position,
    ScopeDecision,
    ScopeInput,
    Unbounded,
    money,
)
from nh_mcp.guard.risk import premium

SCOPE_MODE = "scope_mode"
SCOPE_SYMBOL = "scope_symbol"
SCOPE_EXPIRED = "scope_expired"
SCOPE_DAILY_ORDERS = "scope_daily_orders"
SCOPE_QUANTITY = "scope_quantity"
SCOPE_OPTION_SELL = "scope_option_sell"
SCOPE_POSITION = "scope_position"
SCOPE_PREMIUM = "scope_premium"
SCOPE_DAILY_LOSS = "scope_daily_loss"

type Block = tuple[str, str]


def _plain(value: Decimal) -> str:
    return format(value, "f")


def net_position(positions: list[Position], symbol: str) -> int:
    """그 종목의 순포지션. 매수는 +, 매도는 -."""
    return sum(
        p.quantity if p.side == "buy" else -p.quantity for p in positions if p.symbol == symbol
    )


def _signed(order: OrderRequest) -> int:
    return order.quantity if order.side == "buy" else -order.quantity


def _reduces(exposure: int, delta: int) -> bool:
    """줄이는 주문인가: 걸린 쪽의 반대 방향이고 0을 넘어 뒤집지 않는다."""
    return exposure * delta < 0 and abs(delta) <= abs(exposure)


def _is_option(inp: ScopeInput) -> bool:
    return inp.contract.kind in OPTION_KINDS


def _bounded_sell_leg(inp: ScopeInput) -> bool:
    """최대 손실이 한정된 묶음의 파는 다리인가. 그 보호는 `guard.risk`가 계좌에서 다시 센다
    (`combo_uncovered`).
    """
    combo = inp.combo
    if combo is None or isinstance(combo.plan.max_loss, Unbounded):
        return False
    return any(leg.symbol == inp.order.symbol and leg.side == "sell" for leg in combo.request.legs)


def _check_mode(inp: ScopeInput) -> Block | None:
    if inp.run.scope.mode == "auto":
        return None
    return SCOPE_MODE, "제안 모드 전략은 주문하지 않습니다."


def _check_symbol(inp: ScopeInput) -> Block | None:
    if inp.order.symbol in inp.run.symbols:
        return None
    return SCOPE_SYMBOL, f"{inp.order.symbol}은(는) 이 전략이 승인받은 종목이 아닙니다."


def _check_option_scope(inp: ScopeInput) -> Block | None:
    if not _is_option(inp) or inp.run.scope.options is not None:
        return None
    return SCOPE_SYMBOL, "이 전략은 옵션 항목을 승인받지 않아 옵션 주문을 낼 수 없습니다."


def _check_expiry(inp: ScopeInput) -> Block | None:
    if inp.now < inp.run.scope.expires_at:
        return None
    return SCOPE_EXPIRED, "전략 승인이 만료돼 포지션을 늘리는 주문은 막습니다."


def _check_daily_orders(inp: ScopeInput) -> Block | None:
    count, cap = inp.run.orders_today, inp.run.scope.daily_orders
    if count is None:
        return SCOPE_DAILY_ORDERS, "오늘 이 전략이 낸 주문 수를 알 수 없어 주문을 막습니다."
    if count < cap:
        return None
    return SCOPE_DAILY_ORDERS, f"이 전략의 하루 주문 횟수 {cap}번을 다 썼습니다."


def _check_quantity(inp: ScopeInput) -> Block | None:
    cap = inp.run.scope.quantity
    if inp.order.quantity <= cap:
        return None
    return SCOPE_QUANTITY, f"이 전략의 1회 수량 {cap}계약을 넘었습니다."


def _check_option_sell(inp: ScopeInput) -> Block | None:
    """늘리는 옵션 매도는 승인 범위가 매도를 허용해야 한다. 한정된 묶음의 파는 다리는 예외다."""
    options = inp.run.scope.options
    if not _is_option(inp) or options is None or options.sell or inp.order.side == "buy":
        return None
    if _bounded_sell_leg(inp):
        return None
    return (
        SCOPE_OPTION_SELL,
        "이 전략은 옵션 새 매도를 승인받지 않았습니다. 보유 옵션을 되파는 청산과 최대 손실이 "
        "한정된 묶음의 파는 다리는 됩니다.",
    )


def _check_position(inp: ScopeInput, exposure: int, delta: int) -> Block | None:
    """수량은 부호 있는 값(매수 +, 매도 -)으로 보여 준다."""
    cap, after = inp.run.scope.max_position, exposure + delta
    if abs(after) <= cap:
        return None
    return (
        SCOPE_POSITION,
        f"이 전략의 최대 포지션 {cap}계약을 넘습니다. "
        f"보유와 이 전략의 미체결 {exposure:+d}, 이번 주문 {delta:+d}, 합계 {after:+d}계약.",
    )


def _check_premium(inp: ScopeInput) -> Block | None:
    """늘리는 옵션 매수: 이 전략의 오늘 프리미엄 + 이번 주문 프리미엄 ≤ 승인한 하루 프리미엄.

    이번 주문은 사용자 프리미엄 규칙과 같은 `premium`으로 센다(시장가는 inp.contract의 상한가).
    """
    options = inp.run.scope.options
    if not _is_option(inp) or options is None or inp.order.side == "sell":
        return None
    spent = inp.run.premium_today
    if spent is None:
        return SCOPE_PREMIUM, "이 전략의 오늘 옵션 매수 프리미엄을 알 수 없어 옵션 매수를 막습니다."
    cost = premium(inp.order, inp.contract)
    if cost is None:
        return SCOPE_PREMIUM, "상한가를 몰라 시장가 매수의 프리미엄을 셀 수 없어 막습니다."
    total, cap = spent + cost, options.premium_daily
    if total <= cap:
        return None
    return (
        SCOPE_PREMIUM,
        f"이 전략의 하루 옵션 프리미엄({money(cap, inp.currency)})을 넘습니다. "
        f"오늘 이 전략의 매수(체결과 미체결) {_plain(spent)} + 이번 주문 {_plain(cost)} = "
        f"{money(total, inp.currency)}.",
    )


def _check_daily_loss(inp: ScopeInput) -> Block | None:
    pnl, cap = inp.run.strategy_pnl, inp.run.scope.daily_loss
    if pnl is None:
        return SCOPE_DAILY_LOSS, "이 전략의 오늘 손익을 알 수 없어 포지션을 늘리는 주문은 막습니다."
    if pnl > -cap:
        return None
    return SCOPE_DAILY_LOSS, f"이 전략의 일일 손실 한도 {money(cap, inp.currency)}에 닿았습니다."


def _first_block(inp: ScopeInput) -> Block | None:
    for check in (_check_mode, _check_symbol, _check_option_scope):
        block = check(inp)
        if block is not None:
            return block
    resting = inp.run.resting_qty
    if resting is None:
        # 걸어 둔 수량을 모르면 이 주문이 줄이는지도 알 수 없다.
        return SCOPE_POSITION, "이 전략의 미체결 수량을 알 수 없어 주문을 막습니다."
    exposure, delta = inp.position + resting, _signed(inp.order)
    if _reduces(exposure, delta):
        # 만료 뒤에도, 하루 주문 수·1회 수량을 다 써도 정리는 된다(만료 정리와 손실 한도 정리).
        return None
    for check in (_check_expiry, _check_daily_orders, _check_quantity, _check_option_sell):
        block = check(inp)
        if block is not None:
            return block
    return _check_position(inp, exposure, delta) or _check_premium(inp) or _check_daily_loss(inp)


def evaluate_scope(inp: ScopeInput) -> ScopeDecision:
    """규칙을 모듈 설명의 순서대로 돌려 첫 차단에서 멈춘다.

    청산 주문은 막지 않는다(`guard.risk`와 같은 원칙). 줄이는 주문은 (보유 + 이 전략의 미체결)의
    반대 방향이고 0을 넘어 뒤집지 않는 주문이다.
    """
    block = _first_block(inp)
    if block is None:
        return ScopeDecision(None, "")
    return ScopeDecision(block[0], block[1])
