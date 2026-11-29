"""여러 계층이 함께 쓰는 타입. 다른 nh_mcp 모듈을 import하지 않는다."""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Literal, NewType, cast

# 한국은 서머타임이 없어 고정 오프셋으로 충분하다.
KST = timezone(timedelta(hours=9))

# NH는 모의 서버만 쓴다. 다른 환경 값은 두지 않는다.
type Env = Literal["demo"]

type Market = Literal["domestic", "overseas"]
# 사람이 보는 화면과 승인 문구의 시장 이름.
MARKET_NAMES: Mapping[Market, str] = {"domestic": "국내", "overseas": "해외"}

# 돈이 걸리는 곳(서버 안내, 주문·묶음·전략 미리보기와 승인 창, 키 등록 화면)에 함께 밝히는 고지.
DISCLAIMER = (
    "NH선물 모의 계좌로만 주문합니다. 투자 권유나 자문이 아니며, 전략과 주문의 결과는 사용자 "
    "책임입니다."
)

# 로그인한 사용자. 키, 한도, 주문, 전략은 모두 이 값으로 나뉜다.
UserId = NewType("UserId", int)

# float는 넣지 않는다. 가격과 금액은 Decimal을 문자열로 바꿔 담는다.
type JsonValue = str | int | bool | list[JsonValue] | dict[str, JsonValue] | None

# 지금 시각을 돌려주는 함수. 테스트가 시간을 고정할 수 있게 주입한다.
type Clock = Callable[[], datetime]

type ContractKind = Literal["future", "spread", "call", "put"]

# 옵션인 종목 종류. 주문 규칙, 출력 검사, 체결 계산이 모두 이것으로 옵션을 가른다.
OPTION_KINDS: frozenset[ContractKind] = frozenset({"call", "put"})


@dataclass(frozen=True)
class Contract:
    """종목 하나. 국내는 종목 마스터에서 온다. upper_limit은 마스터의 그날 상한가(모르면 None).

    주문 검사(services)는 upper_limit을 오늘 시세의 상한가와 견주어 큰 값으로 바꿔 규칙에 넘긴다.
    """

    market: Market
    symbol: str
    name: str
    underlying: str
    kind: ContractKind
    expiry: date
    multiplier: Decimal
    strike: Decimal | None
    upper_limit: Decimal | None = None

    def info(self) -> "ContractInfo":
        return ContractInfo(self.kind, self.expiry, self.strike, self.multiplier, self.underlying)


@dataclass(frozen=True)
class ContractInfo:
    """전략 코드가 `ctx.contracts`로 보는 종목 하나(M7a). 종목 마스터의 값 그대로다.

    strike는 콜·풋에만 있다. underlying은 마스터의 기초자산 이름이다(코스피200 선물과 월물 옵션은
    둘 다 "KOSPI").
    """

    kind: ContractKind
    expiry: date
    strike: Decimal | None
    multiplier: Decimal
    underlying: str


type OptionKind = Literal["call", "put"]


@dataclass(frozen=True)
class OptionSet:
    """백테스트가 쓸 옵션 종목의 범위(M7a). 서버가 종목 마스터에서 코스피200 월물 옵션 가운데 만기가
    expiry이고 종류가 kinds에 들고 행사가가 strikes(아래, 위, 둘 다 포함) 안인 것을 고른다.
    """

    expiry: date
    strikes: tuple[Decimal, Decimal]
    kinds: frozenset[OptionKind]

    def __post_init__(self) -> None:
        if not self.kinds or self.strikes[0] > self.strikes[1]:
            raise ValueError("kinds는 하나 이상, 행사가는 아래 ≤ 위여야 합니다.")


def strike_text(value: Decimal) -> str:
    """행사가 문자열. 정규화해서 "745"와 "745.0"이 같게 쓴다."""
    return format(value.normalize(), "f")


def option_set_data(options: OptionSet) -> dict[str, JsonValue]:
    """옵션 종목 묶음의 범위를 JSON 값으로. 백테스트 키, 확인 토큰, 실행 행이 모두 이 모양이다."""
    low, high = options.strikes
    return {
        "expiry": options.expiry.isoformat(),
        "strikes": [strike_text(low), strike_text(high)],
        "kinds": [*sorted(options.kinds)],
    }


def parse_option_set(raw: object) -> OptionSet | None:
    """`option_set_data`가 쓴 값을 다시 읽는다. 모양이 하나라도 다르면 None."""
    if not isinstance(raw, dict):
        return None
    values = cast(dict[str, object], raw)
    expiry, strikes, kinds = values.get("expiry"), values.get("strikes"), values.get("kinds")
    if not (isinstance(expiry, str) and isinstance(strikes, list) and isinstance(kinds, list)):
        return None
    match cast(list[object], strikes):
        case [str() as low_text, str() as high_text]:
            pass
        case _:
            return None
    names = cast(list[object], kinds)
    picked: frozenset[OptionKind] = frozenset(k for k in ("call", "put") if k in names)
    try:
        low, high = Decimal(low_text), Decimal(high_text)
        if not (low.is_finite() and high.is_finite()):
            return None
        options = OptionSet(date.fromisoformat(expiry), (low, high), picked)
    except (ArithmeticError, ValueError):
        return None
    return options if option_set_data(options) == values else None


type Side = Literal["buy", "sell"]


@dataclass(frozen=True)
class BookLevel:
    bid: Decimal | None
    bid_qty: int | None
    ask: Decimal | None
    ask_qty: int | None


@dataclass(frozen=True)
class Quote:
    symbol: str
    name: str
    last: Decimal | None
    change: Decimal | None
    change_rate: Decimal | None
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    volume: int | None
    upper_limit: Decimal | None
    lower_limit: Decimal | None
    book: list[BookLevel]
    # 내재변동성, 델타, 이론가. 선물 시세에도 칸은 있지만 도구는 옵션 종목에만 보여 준다.
    iv: Decimal | None
    delta: Decimal | None
    theoretical: Decimal | None


@dataclass(frozen=True)
class OptionSide:
    """전광판의 콜 또는 풋 한 칸. 호가가 없으면 bid·ask가 None이다."""

    symbol: str
    last: Decimal | None
    bid: Decimal | None
    ask: Decimal | None
    volume: int
    open_interest: int
    iv: Decimal | None
    delta: Decimal | None
    theoretical: Decimal | None


@dataclass(frozen=True)
class ChainRow:
    """행사가 하나. 종목코드가 종목 마스터의 같은 종목이 아니면 그 칸은 None이다."""

    strike: Decimal
    call: OptionSide | None
    put: OptionSide | None


@dataclass(frozen=True)
class OptionChain:
    """한 만기의 옵션 전광판. rows는 행사가 오름차순이다.

    종목코드는 종목 마스터에 있는 것만 들어온다. dropped는 전광판에 있었지만 마스터에 없어 비운
    종목코드 수다(대응 선물 코드도 센다).
    """

    underlying: str
    expiry: date
    spot: Decimal
    future_symbol: str | None
    future_price: Decimal | None
    rows: tuple[ChainRow, ...]
    dropped: int


@dataclass(frozen=True)
class Candle:
    at: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int | None


@dataclass(frozen=True)
class Position:
    symbol: str
    name: str
    side: Side
    quantity: int
    closable: int
    avg_price: Decimal | None
    close_price: Decimal | None
    unrealized_pnl: Decimal | None


@dataclass(frozen=True)
class Order:
    order_no: str
    original_order_no: str
    symbol: str
    name: str
    side: Side
    status: str
    quantity: int
    price: Decimal | None
    filled_quantity: int
    filled_price: Decimal | None
    remaining_quantity: int
    reject_reason: str


@dataclass(frozen=True)
class OrderError:
    received_at: str
    symbol: str
    name: str
    side: Side | None
    code: str
    message: str
    quantity: int | None
    price: Decimal | None


@dataclass(frozen=True)
class AccountState:
    """get_account와 리스크 규칙이 함께 쓴다. 손익은 확정과 평가를 따로 둔다.

    `complete`는 보유·미체결을 빠짐없이 읽었을 때만 True다. 읽지 못한 행이 있거나 페이지를
    끝까지 받지 못했으면 False이고, 그러면 리스크 규칙은 모든 주문을 막는다.
    """

    market: Market
    currency: str
    deposit: Decimal | None
    orderable_amount: Decimal | None
    realized_pnl: Decimal | None
    unrealized_pnl: Decimal | None
    positions: list[Position]
    open_orders: list[Order]
    as_of: datetime
    complete: bool


# 사람이 읽는 금액의 단위. 계좌 통화(`AccountState.currency`, 국내 KRW·해외 USD)로 고른다.
CURRENCY_UNITS: Mapping[str, str] = {"KRW": "원", "USD": "달러"}


def money(amount: Decimal, currency: str) -> str:
    """금액 문구. 지수 표기 없이 쓰고 단위를 붙인다(`1000000원`, `500달러`). 표에 없는 통화는
    코드를 띄어 붙인다(`500 EUR`). 단위에 따라 조사가 달라지므로 금액 바로 뒤에는 `에`, `.`, `)`처럼
    받침과 상관없는 것만 온다."""
    unit = CURRENCY_UNITS.get(currency)
    text = format(amount, "f")
    return text + unit if unit is not None else f"{text} {currency}"


type OrderType = Literal["limit", "market"]
# 체결 조건. 한 종목 주문은 fas, 묶음 다리만 fak(M6). NH는 시장가에 FAS만 받는다.
type FillCondition = Literal["fas", "fak"]


@dataclass(frozen=True)
class OrderRequest:
    """주문 한 건의 내용. 확인 토큰에 담기고, 실행 때 이 값으로만 보낸다."""

    market: Market
    symbol: str
    side: Side
    type: OrderType
    quantity: int
    price: Decimal | None
    fill: FillCondition = "fas"

    def __post_init__(self) -> None:
        if self.fill == "fak" and self.type == "market":
            raise ValueError("시장가 주문은 FAS만 됩니다.")


@dataclass(frozen=True)
class Leg:
    """옵션 묶음의 다리 하나. 지정가만 받는다. price는 계약당 프리미엄(포인트)."""

    symbol: str
    side: Side
    price: Decimal


@dataclass(frozen=True)
class ComboRequest:
    """옵션 묶음 주문 요청. 다리는 둘이고 수량은 다리마다 같다(1:1).

    slippage는 순가격 허용 폭(포인트, 0 이상, 0.01 단위)이다.
    """

    market: Market
    legs: tuple[Leg, Leg]
    quantity: int
    slippage: Decimal


# guard가 다리에서 읽은 묶음 구조. AI가 붙인 이름은 믿지 않는다(`docs/options.md` "묶음 주문").
type Structure = Literal[
    "debit_vertical",
    "credit_vertical",
    "long_straddle",
    "long_strangle",
    "short_straddle",
    "short_strangle",
]

# 묶음의 다리 수. 주문 묶음(ComboRequest.legs)과 출력의 combo 표시가 같다.
COMBO_LEGS = 2

# 콜 하나·풋 하나를 같은 방향으로: (방향, 행사가가 같은가) -> 구조.
_CALL_AND_PUT: dict[tuple[Side, bool], Structure] = {
    ("buy", True): "long_straddle",
    ("buy", False): "long_strangle",
    ("sell", True): "short_straddle",
    ("sell", False): "short_strangle",
}


def classify(
    sides: tuple[Side, Side], contracts: tuple[ContractInfo, ContractInfo]
) -> Structure | None:
    """두 다리의 방향과 종목 정보에서 묶음 구조를 읽는다. 받는 구조가 아니면 None.

    두 다리는 같은 품목·만기·승수의 행사가 있는 옵션이어야 한다. 수직 스프레드의 매수형·매도형은
    가격이 아니라 행사가로 가른다. 콜은 낮은 행사가를, 풋은 높은 행사가를 사면 매수형이다.
    주문 묶음(`guard.combo`)과 백테스트 묶음(`strategies.backtest`)이 같이 쓴다.
    """
    (a, b), (ca, cb) = sides, contracts
    same_series = (
        ca.underlying == cb.underlying and ca.expiry == cb.expiry and ca.multiplier == cb.multiplier
    )
    ka, kb = ca.strike, cb.strike
    if not same_series or ka is None or kb is None:
        return None
    if ca.kind not in OPTION_KINDS or cb.kind not in OPTION_KINDS:
        return None
    if ca.kind == cb.kind:
        if a == b or ka == kb:
            return None
        bought, sold = (ka, kb) if a == "buy" else (kb, ka)
        debit = bought < sold if ca.kind == "call" else bought > sold
        return "debit_vertical" if debit else "credit_vertical"
    if a != b:
        return None
    return _CALL_AND_PUT[a, ka == kb]


@dataclass(frozen=True)
class Unbounded:
    """최대 손실이 한정되지 않는다(기초자산이 오를수록 손실이 커진다)."""


# 묶음 전체의 최대 손실(원).
type MaxLoss = Decimal | Unbounded


@dataclass(frozen=True)
class ComboPlan:
    """guard가 묶음 요청에서 만든 계획. 확인 토큰에 묶여 승인 뒤에 바뀌지 않는다.

    sequence는 보낼 다리 순서(legs의 위치)다. 사는 다리가 먼저, 둘 다 같은 방향이면 콜이 먼저다.
    net_debit은 계약당 (사는 가격 합 - 파는 가격 합)이고 받는 구조는 음수다. worst_net_debit은
    net_debit + slippage, max_loss는 worst_net_debit 기준이다.
    """

    structure: Structure
    sequence: tuple[int, int]
    net_debit: Decimal
    worst_net_debit: Decimal
    max_loss: MaxLoss


@dataclass(frozen=True)
class ComboContext:
    """묶음 경로에서 온 다리가 guard에 넘기는 그 묶음. 승인된 요청과 계획이다.

    guard는 요청의 다리에서 파는 다리를 덮을 사는 다리 종목을 찾는다. 서비스가 따로 알려 주지
    않는다.
    """

    request: ComboRequest
    plan: ComboPlan


@dataclass(frozen=True)
class OptionLimits:
    """옵션 한도. 앞의 셋은 함께 있다. 없으면 RiskLimits.options가 None이다.

    max_combo_loss(M6)는 선택이다. 없으면 묶음 주문만 막힌다.
    """

    premium_daily: Decimal  # 원. 오늘 옵션 매수에 쓸 수 있는 프리미엄 합계
    max_position: int  # 모든 옵션 종목의 계약 수 합계 상한(매수·매도 합)
    max_short: int  # 매도 포지션 계약 수 합계 상한. 매도를 켠 사용자에게만 의미가 있다
    max_combo_loss: Decimal | None = None  # 원. 묶음 하나의 최대 손실 상한

    def raises(self, new: "OptionLimits") -> bool:
        """묶음 한도를 처음 정하는 것도 올리기다. 지우는 것은 묶음 주문을 막을 뿐이라 낮추기다."""
        combo_up = new.max_combo_loss is not None and (
            self.max_combo_loss is None or new.max_combo_loss > self.max_combo_loss
        )
        return (
            combo_up
            or new.premium_daily > self.premium_daily
            or new.max_position > self.max_position
            or new.max_short > self.max_short
        )


@dataclass(frozen=True)
class RiskLimits:
    """사용자별 한도. 하나라도 없으면 주문은 막힌다. options가 없으면 늘리는 옵션 주문이 막힌다."""

    daily_loss: Decimal
    max_position: int  # 선물. 종목별
    max_order_qty: int  # 선물·옵션 같이
    options: OptionLimits | None = None

    def raises(self, new: "RiskLimits") -> bool:
        """새 한도가 하나라도 더 커지면 True. 한도를 올리는 변경은 확인을 거친다.

        옵션 한도를 처음 정하는 것도 올리기다. 지우는 것은 옵션 주문을 막을 뿐이라 낮추기다.
        """
        options_up = new.options is not None and (
            self.options is None or self.options.raises(new.options)
        )
        return (
            options_up
            or new.daily_loss > self.daily_loss
            or new.max_position > self.max_position
            or new.max_order_qty > self.max_order_qty
        )


@dataclass(frozen=True)
class Session:
    """거래 시간(KST). 주문은 opens <= t < closes에 허용, closing_auction <= t는 종가 단일가."""

    opens: time
    closing_auction: time
    closes: time


@dataclass(frozen=True)
class TickBand:
    """from_price 이상의 가격에 쓰는 호가 단위."""

    from_price: Decimal
    tick: Decimal


def tick_at(ticks: tuple[TickBand, ...], price: Decimal) -> Decimal:
    """그 가격의 호가 단위. 칸 경계 가격은 위 칸을 쓴다. 맞는 칸이 없으면 0(모름).

    ticks는 from_price 오름차순이고 첫 칸은 0에서 시작한다. 선물은 칸이 하나다.
    """
    return next((b.tick for b in reversed(ticks) if price >= b.from_price), Decimal(0))


@dataclass(frozen=True)
class InstrumentRules:
    """ticks는 from_price 오름차순이고 첫 칸은 0에서 시작한다. 선물은 칸이 하나다."""

    contract: Contract
    ticks: tuple[TickBand, ...]
    session: Session

    def tick_at(self, price: Decimal) -> Decimal:
        return tick_at(self.ticks, price)


@dataclass(frozen=True)
class OptionSeries:
    """품목(기초자산 이름)·만기·종류(콜 또는 풋)가 같은 옵션들. 스프레드 매도 다리의 보호와 보호를
    풀어 버리는 청산을 이 단위로 센다. 품목이 다르면(미니·코스닥150) 승수가 달라 서로 덮지 않는다.
    """

    underlying: str
    expiry: date
    kind: ContractKind


@dataclass(frozen=True)
class SeriesCount:
    """한 계열 또는 한 종목의 옵션 계약 수. 미체결 매도는 종목마다 보유 매수까지가 청산이고, 넘는
    만큼이 새 매도다.
    """

    long: int  # 보유 매수
    short: int  # 보유 매도
    pending_short: int  # 미체결 새 매도
    pending_close_long: int  # 보유 매수를 되파는 미체결 매도

    def plus(self, other: "SeriesCount") -> "SeriesCount":
        return SeriesCount(
            self.long + other.long,
            self.short + other.short,
            self.pending_short + other.pending_short,
            self.pending_close_long + other.pending_close_long,
        )


@dataclass(frozen=True)
class OptionBook:
    """옵션 규칙이 보는 계좌의 옵션 쪽. 모든 옵션 종목의 합이고 선물은 들어가지 않는다.

    pending_increase는 다 체결되면 포지션을 늘리는 미체결 옵션 주문의 수량, pending_short는 그중
    새 매도다. 금액은 가격·승수·수량의 곱(원)이고, 시장가 매수는 오늘 시세와 마스터의 상한가 중
    큰 값으로 센다. series는 같은 보유·미체결을 계열마다 나눈 것이고, 보유나 미체결 매도가 있는
    계열만 들어 있다. symbols는 같은 수를 종목마다 센 것이다(묶음 파는 다리의 보호를 사는 다리
    종목으로 셀 때 쓴다).
    """

    long_total: int  # 보유 옵션 매수 계약 합
    short_total: int  # 보유 옵션 매도 계약 합
    pending_increase: int
    pending_short: int
    premium_spent: Decimal  # 오늘 체결된 옵션 매수(청산 매수 포함)
    premium_pending: Decimal  # 미체결 옵션 매수(청산 매수 포함)
    series: Mapping[OptionSeries, SeriesCount]
    symbols: Mapping[str, SeriesCount]


@dataclass(frozen=True)
class RiskInput:
    """리스크 규칙이 보는 모든 것. 없는 값은 None이고, None이면 막는다.

    options_enabled·option_sell은 사용자의 "옵션"·"옵션 매도" 스위치다. option_book은 옵션
    주문에만 채우고, 만들지 못했으면 None이다. 선물 주문은 셋을 보지 않는다.

    combo는 묶음 경로에서 온 다리일 때 그 묶음이고, 한 종목 주문은 None이다. 최대 손실이 한정된
    묶음의 파는 다리는 그 묶음 사는 다리 종목의 보유로 덮일 때만 나간다(`docs/options.md`).
    """

    order: OrderRequest
    env: Env
    instrument: InstrumentRules | None
    limits: RiskLimits | None
    account: AccountState
    orderable_qty: int | None
    now: datetime
    orders_enabled: bool
    options_enabled: bool
    option_sell: bool
    option_book: OptionBook | None
    combo: ComboContext | None = None


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    rule: str | None
    message: str
    warnings: list[str]
    increases_position: bool


type TokenPurpose = Literal["order", "limits", "strategy", "combo"]


@dataclass(frozen=True)
class TokenRow:
    """확인 토큰 저장 행. payload는 주문 또는 한도 내용을 담은 JSON 문자열."""

    user_id: UserId
    purpose: TokenPurpose
    payload: str
    expires_at: datetime
    used_at: datetime | None


# 전략이 받는 데이터 흐름. 봉 실행은 minute·day, 틱 실행은 tick·book·day.
type Stream = Literal["tick", "book", "minute", "day"]
# 종목코드 → 받는 흐름. 저장·비교할 때는 종목·흐름을 정렬한 JSON으로 쓴다.
type Streams = Mapping[str, frozenset[Stream]]


@dataclass(frozen=True)
class BarEvent:
    """봉 하나. bar.at은 봉이 시작한 시각이다(NH 분봉은 시작 시각으로 찍힌다)."""

    symbol: str
    interval: Literal["minute", "day"]
    bar: Candle


@dataclass(frozen=True)
class TickEvent:
    """체결 하나. bid·ask는 그때의 최우선 호가(없으면 None)."""

    symbol: str
    at: datetime
    price: Decimal
    qty: int
    bid: Decimal | None
    ask: Decimal | None


@dataclass(frozen=True)
class BookEvent:
    """호가. 단계마다 (가격, 잔량), 최우선부터."""

    symbol: str
    at: datetime
    bids: tuple[tuple[Decimal, int], ...]
    asks: tuple[tuple[Decimal, int], ...]


@dataclass(frozen=True)
class FillEvent:
    """서버가 만든 체결. 백테스트는 모의 체결, 실시간은 NH 체결."""

    symbol: str
    at: datetime
    side: Side
    qty: int
    price: Decimal


type MarketEvent = BarEvent | TickEvent | BookEvent
type StrategyEvent = MarketEvent | FillEvent


@dataclass(frozen=True)
class Target:
    """종목 하나의 목표 포지션(부호 있는 계약 수). price가 None이면 시장가, 있으면 지정가.

    combo는 옵션 묶음 표시다(M7a). 한 출력에서 같은 값을 단 두 목표가 묶음 하나다.
    """

    position: int
    price: Decimal | None = None
    combo: str | None = None


# 이벤트 하나에 대한 전략 출력. None은 그대로 둔다.
type Output = Mapping[str, Target] | None


@dataclass(frozen=True)
class SymbolTerms:
    """종목 하나의 체결 조건. 수수료는 체결 1건·1계약당 금액이다.

    ticks는 `InstrumentRules.ticks`와 같은 가격대별 호가 단위이고 `tick_at`으로 고른다.
    """

    ticks: tuple[TickBand, ...]
    multiplier: Decimal
    fee_per_fill: Decimal


# 격리 실행이 실패한 이유. 사용자 말로 바꾸는 일은 위쪽 계층이 한다.
type SandboxFailure = Literal[
    "invalid_code",
    "invalid_output",
    "exception",
    "cpu",
    "memory",
    "processes",
    "output",
    "timeout",
]


# 사용자가 올리는 모델 파일 하나의 상한. 50MiB(사람 결정, 2026-11-25).
MAX_MODEL_BYTES = 50 * 1024 * 1024

# 모델 파일 내용의 SHA-256(소문자 16진수 64자). 전략은 이 값으로 모델을 고르고, 보관 경로와
# 백테스트 키에도 이 값이 들어간다. model_hash를 지난 값만 이 타입이 된다.
ModelHash = NewType("ModelHash", str)
_MODEL_HASH = re.compile(r"[0-9a-f]{64}")


def model_hash(text: str) -> ModelHash | None:
    """소문자 16진수 64자면 ModelHash, 아니면 None."""
    return ModelHash(text) if _MODEL_HASH.fullmatch(text) else None


@dataclass(frozen=True)
class SandboxJob:
    """격리 실행기에 보내는 일 한 건. 코드는 문자열 그대로 넘기기만 한다.

    streams는 종목마다 받는 흐름이다. 전략은 이 종목에만 목표를 낼 수 있고, 목표의 절댓값은
    max_position을 넘을 수 없다. terms는 streams와 같은 종목마다 체결 조건, contracts는 같은
    종목마다 전략에 보이는 종목 정보(`ctx.contracts`)다.
    model은 사용자가 올린 모델 파일의 내용(없으면 None)이다. 서버는 열어 보지 않고 넘기기만 하고,
    전략 컨테이너 안에서만 읽힌다. 수십 MB라 repr에 넣지 않는다.
    """

    code: str
    params: dict[str, JsonValue]
    streams: Streams
    max_position: int
    terms: Mapping[str, SymbolTerms]
    contracts: Mapping[str, ContractInfo]
    events: list[MarketEvent]
    model: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class SandboxResult:
    """격리 실행 결과. 출력은 전략에 넣은 순서(체결 이벤트 포함)와 한 줄씩 맞는다.

    실패하면 outputs는 비고, index는 문제가 난 시장 이벤트의 순번이다(그 이벤트가 낸 체결
    이벤트에서 났어도 같다. 모르면 None).
    """

    status: Literal["ok"] | SandboxFailure
    outputs: list[Output]
    index: int | None
    detail: str


@dataclass(frozen=True)
class SessionJob:
    """띄워 두는 전략 컨테이너 하나를 여는 일(M4b 자동 실행).

    SandboxJob에서 이벤트를 빼고 만료를 더했다. 이벤트는 연 뒤에 하나씩 넣는다. 체결 계산은 없고
    체결 이벤트도 부르는 쪽(실시간이면 NH 체결)이 넣는다. expires_at(승인 만료, 실행기가 최대 7일로
    자른다)이 지나면 실행기가 닫는다.
    """

    code: str
    params: dict[str, JsonValue]
    streams: Streams
    max_position: int
    terms: Mapping[str, SymbolTerms]
    contracts: Mapping[str, ContractInfo]
    expires_at: datetime
    model: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class SessionFailed:
    """띄워 둔 전략 컨테이너가 실패로 끝났다. 컨테이너는 이미 지웠고 그 세션은 다시 쓸 수 없다."""

    reason: SandboxFailure
    detail: str


# 하루 손실 한도에 닿았을 때: 정리하고 멈춘다 / 그대로 두고 멈춘다.
type OnLoss = Literal["liquidate", "hold"]
# auto: 목표대로 주문한다. suggest: 제안만 하고 사용자가 확인한다.
type StrategyMode = Literal["auto", "suggest"]
# 승인 만료 시각에: 포지션을 정리하고 멈춘다 / 걸린 주문만 취소하고 멈춘다.
type OnExpiry = Literal["liquidate", "hold"]


@dataclass(frozen=True)
class OptionScope:
    """옵션 전략 승인 범위의 옵션 항목(M7b).

    sell은 이 전략의 새 옵션 매도를 허용하는지다. 최대 손실이 한정된 묶음의 파는 다리는 이 값과
    상관없이 나간다. premium_daily는 이 전략이 하루에 낼 옵션 매수 프리미엄 상한(원)이다.
    """

    sell: bool
    premium_daily: Decimal


@dataclass(frozen=True)
class StrategyScope:
    """전략을 돌리는 범위. 확인 토큰에 담기고, 실행 중에는 이 안에서만 움직인다.

    options는 옵션 종목을 받는 전략에만 있다. 없으면 그 전략의 옵션 주문은 막힌다.
    """

    quantity: int
    max_position: int
    daily_orders: int
    daily_loss: Decimal
    expires_at: datetime
    on_loss: OnLoss
    mode: StrategyMode
    on_expiry: OnExpiry = "hold"
    options: OptionScope | None = None


@dataclass(frozen=True)
class RunSnapshot:
    """실행 중인 전략의 지금 모습. 자동 주문 한 건마다 실행기가 채워 `place_auto`에 넘긴다.

    symbols는 그 전략이 쓰는 종목 전부(흐름 종목과 켤 때 고른 옵션 종목), resting_qty는 그 전략이
    그 종목에 걸어 둔 미체결(매수 +, 매도 -), orders_today는 오늘 그 전략이 낸 주문 수,
    strategy_pnl은 오늘 그 전략의 손익(실제 체결, 미청산은 마지막 가격 평가)이다. premium_today는
    오늘 그 전략의 옵션 매수 프리미엄(원): 체결한 매수와 걸어 둔 매수의 합이고, 시장가 매수는
    상한가로 센다. 모르는 값은 None이고, None이면 막는다.
    """

    run_id: str
    scope: StrategyScope
    symbols: frozenset[str]
    resting_qty: int | None
    orders_today: int | None
    strategy_pnl: Decimal | None
    premium_today: Decimal | None


@dataclass(frozen=True)
class ScopeInput:
    """승인 범위 규칙이 보는 모든 것. position은 계좌에서 읽은 그 종목의 순포지션(매수 +).

    contract는 주문 검사가 리스크 규칙에 넘긴 그 종목이다(상한가는 오늘 시세와 마스터 중 큰 값).
    옵션인지와 이번 주문의 프리미엄을 여기서 읽는다. combo는 묶음의 다리일 때 그 묶음이고 한 종목
    주문은 None이다(`RiskInput.combo`와 같다). currency는 금액 문구의 통화(계좌 통화)다. 자동
    실행은 국내뿐이라 빼면 원이다.
    """

    run: RunSnapshot
    order: OrderRequest
    position: int
    now: datetime
    contract: Contract
    combo: ComboContext | None = None
    currency: str = "KRW"


@dataclass(frozen=True)
class ScopeDecision:
    """승인 범위 규칙의 결과. 통과면 rule이 None이다."""

    rule: str | None
    message: str
