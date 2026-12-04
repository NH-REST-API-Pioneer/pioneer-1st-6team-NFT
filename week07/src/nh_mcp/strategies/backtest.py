"""목표 포지션으로 체결을 흉내 내고 성과를 계산한다. 이벤트 하나씩 나아가는 순수 계산이다.

주문은 판단 시각 이후에 시작한 그 종목의 체결 이벤트(봉·틱)에서만 체결된다. 호가로는 체결하지
않는다. 시장가는 그 이벤트 가격(봉은 시가)에서 불리한 쪽으로 한 호가(그 가격대의 틱. 가장 낮은
호가 아래로는 내려가지 않는다), 지정가는 체결가가 지정가를 넘어설 때만 지정가에 전량이다.

옵션(종목 정보의 kind가 콜·풋인 종목)은 규칙이 더해진다(M7a, `docs/strategies.md` "옵션 체결과
결과").
- 판단 시각 t의 주문은 t ≤ 시각 < t + 5분인 그 종목 체결 이벤트에서만 체결한다. 창이 지나도록 그
  종목 체결 이벤트가 없으면 버리고 no_price에 적는다. 체결 이벤트는 있었는데 넘어서지 않은
  지정가는 버리고 expired_limits에 센다. 창이 지났는지는 이벤트의 시각(봉은 시작 시각)으로 안다.
- combo 표시가 같은 두 목표는 묶음 하나다. 지금 포지션과의 차이가 다리다. 두 차이의 크기가 같고,
  둘 다 포지션을 늘리고, 받는 구조(`domain.classify`)여야 묶음이다. 아니면 두 목표를 버린다. 창
  안에 두 다리 모두 지정가를 넘어서는 체결 이벤트가 있으면 두 다리를 각자의 지정가에, 각자 넘어선
  시각으로 체결한다. 아니면 둘 다 버린다(한 다리라도 창 안에 체결 이벤트가 없었으면 no_price,
  아니면 unfilled).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from nh_mcp.domain import (
    COMBO_LEGS,
    OPTION_KINDS,
    BarEvent,
    BookEvent,
    ContractInfo,
    FillEvent,
    MarketEvent,
    Output,
    Side,
    StrategyEvent,
    SymbolTerms,
    Target,
    TickBand,
    TickEvent,
    classify,
    tick_at,
)

# 승률은 소수 넷째 자리까지 쓴다.
_RATE_STEP = Decimal("0.0001")
_ZERO = Decimal(0)
# 옵션 주문을 체결할 수 있는 판단 뒤 시간. 고정이고 설정으로 열지 않는다(M7 설계 11절 4).
OPTION_WINDOW = timedelta(minutes=5)


@dataclass(frozen=True)
class Trade:
    """끝난 거래 하나. 포지션이 0을 떠나 다시 0이 되거나 뒤집힐 때까지다.

    quantity는 거래 중 가장 컸던 계약 수, 가격은 진입·청산 체결의 평균이다.
    pnl은 이 거래의 모든 체결 수수료를 뺀 값이다.
    """

    symbol: str
    side: Side
    quantity: int
    entry_at: datetime
    entry_price: Decimal
    exit_at: datetime
    exit_price: Decimal
    pnl: Decimal


@dataclass(frozen=True)
class Holding:
    """끝까지 정리되지 않은 포지션. 마지막 체결가로 평가만 하고 거래로 치지 않는다.

    entry_price는 지금 포지션의 평균 단가다. realized_pnl은 이 거래에서 이미 줄인 계약의
    확정 손익(수수료 전), fees는 이 거래의 체결 수수료다. mark_at은 옵션에만 있고, 평가한 가격이
    나온 체결 이벤트(봉은 시작 시각)의 시각이다. 거래가 드문 옵션은 그 가격이 오래됐을 수 있다.
    """

    symbol: str
    side: Side
    quantity: int
    entry_at: datetime
    entry_price: Decimal
    mark_price: Decimal
    unrealized_pnl: Decimal
    realized_pnl: Decimal
    fees: Decimal
    mark_at: datetime | None = None


@dataclass(frozen=True)
class PendingOrder:
    """아직 체결되지 않은 주문. 목표 포지션과 지정가(None이면 시장가)를 담는다. combo는 묶음
    다리의 표시(없으면 None)다."""

    symbol: str
    target: int
    price: Decimal | None
    decided_at: datetime
    combo: str | None = None


@dataclass(frozen=True)
class ComboCounts:
    """묶음 출력과 그 끝. outputs는 다리 하나라도 지금 포지션과 다른 묶음 출력 수다.

    filled는 두 다리 모두 체결, unfilled는 창 안에 두 다리 모두 시세는 있었지만 둘 다 넘어서지는
    못함, rejected는 묶음이 아니어서 버림이다. 시세가 없어 버린 묶음은 no_price에 있다.
    """

    outputs: int = 0
    filled: int = 0
    unfilled: int = 0
    rejected: int = 0


@dataclass(frozen=True)
class OptionReport:
    """옵션 종목이 있는 실행에만 있는 결과.

    no_price는 창 안에 시세가 없어 버린 주문(버린 순서)이다. 묶음은 한 건이고, 창 안에 체결
    이벤트가 없던 다리(둘 다면 종목코드가 앞선 다리)의 주문으로 적는다. expired_limits는 시세는
    있었지만 창 안에 넘어서지 않아 버린 한 종목 지정가 수다.
    """

    no_price: list[PendingOrder]
    expired_limits: int
    combo: ComboCounts


@dataclass(frozen=True)
class SymbolSummary:
    symbol: str
    trades: int
    fills: int
    net_pnl: Decimal
    fees: Decimal


@dataclass(frozen=True)
class EquityPoint:
    """시장 이벤트 하나를 지난 뒤의 자본: 확정 손익 + 진행 중 거래의 평가(수수료 뺌). at은 그
    이벤트가 알려 주는 시각(봉은 시작 시각)이다."""

    at: datetime
    equity: Decimal


@dataclass(frozen=True)
class EventReport:
    """net_pnl은 끝난 거래의 합이다. fees에는 남은 포지션의 수수료도 들어 있다. equity는 시장
    이벤트마다 하나다."""

    trades: list[Trade]
    fills: int
    win_rate: Decimal | None
    net_pnl: Decimal
    max_drawdown: Decimal
    fees: Decimal
    open_positions: list[Holding]
    pending: list[PendingOrder]
    symbols: list[SymbolSummary]
    equity: list[EquityPoint]
    options: OptionReport | None = None


def decision_time(event: StrategyEvent) -> datetime:
    """이 이벤트에 낸 출력의 판단 시각. 봉은 봉이 끝난 시각, 나머지는 이벤트 시각이다."""
    match event:
        case BarEvent(interval="minute", bar=bar):
            return bar.at + timedelta(minutes=1)
        case BarEvent(bar=bar):
            return bar.at + timedelta(days=1)
        case TickEvent(at=at) | BookEvent(at=at) | FillEvent(at=at):
            return at


@dataclass(frozen=True)
class _Print:
    """체결 이벤트 하나를 봉 모양으로. 틱은 네 값이 모두 체결가다."""

    at: datetime
    open: Decimal
    low: Decimal
    high: Decimal
    close: Decimal


def _print(event: MarketEvent) -> _Print | None:
    match event:
        case BarEvent(bar=bar):
            return _Print(bar.at, bar.open, bar.low, bar.high, bar.close)
        case TickEvent(at=at, price=price):
            return _Print(at, price, price, price, price)
        case BookEvent():
            return None


def _clock(event: MarketEvent) -> datetime:
    """이 이벤트가 알려 주는 시각. 봉은 시작 시각이다. 봉은 끝난 시각 순서로 오므로, 시작 시각이
    t 이상인 이벤트가 오면 t 전에 시작한 1분봉은 모두 이미 왔다."""
    match event:
        case BarEvent(bar=bar):
            return bar.at
        case TickEvent(at=at) | BookEvent(at=at):
            return at


@dataclass
class _Order:
    """걸린 주문 하나. deadline은 한 종목 옵션 주문만 있고(묶음은 _Combo에), 그 시각부터는 체결하지
    않고 버린다. seen은 창 안에 그 종목 체결 이벤트가 왔는지, crossed는 묶음 다리가 지정가를 넘어선
    첫 체결 이벤트의 (시각, 체결 가격)이다.
    """

    pending: PendingOrder
    deadline: datetime | None
    seen: bool = False
    crossed: tuple[datetime, Decimal] | None = None


@dataclass
class _Combo:
    """걸린 묶음 하나. 다리는 종목코드 순이다."""

    legs: tuple[_Order, _Order]
    deadline: datetime

    def leg(self, symbol: str) -> _Order | None:
        return next((leg for leg in self.legs if leg.pending.symbol == symbol), None)


@dataclass
class _OpenTrade:
    """진행 중인 거래. cost는 지금 포지션의 평균 단가에 계약 수를 곱한 값이다."""

    direction: int
    entry_at: datetime
    peak: int = 0
    cost: Decimal = _ZERO
    entry_value: Decimal = _ZERO
    entry_qty: int = 0
    exit_value: Decimal = _ZERO
    exit_qty: int = 0
    fees: Decimal = _ZERO

    @property
    def held(self) -> int:
        return self.entry_qty - self.exit_qty


def _side(direction: int) -> Side:
    return "buy" if direction > 0 else "sell"


@dataclass
class _Book:
    """종목 하나의 상태. 진행 중인 거래가 없으면 포지션은 0이다."""

    symbol: str
    terms: SymbolTerms
    info: ContractInfo
    last: Decimal = _ZERO
    last_at: datetime | None = None
    order: _Order | None = None
    trade: _OpenTrade | None = None
    fills: int = 0
    fees: Decimal = _ZERO

    @property
    def position(self) -> int:
        return 0 if self.trade is None else self.trade.direction * self.trade.held

    @property
    def option(self) -> bool:
        return self.info.kind in OPTION_KINDS

    def fill(self, at: datetime, direction: int, qty: int, price: Decimal) -> Trade | None:
        """0을 넘지 않는 체결 한 건을 적는다. 포지션이 0이 되면 끝난 거래를 돌려준다."""
        fee = self.terms.fee_per_fill * qty
        self.fills += 1
        self.fees += fee
        if self.trade is None:
            self.trade = _OpenTrade(direction, at)
        trade = self.trade
        trade.fees += fee
        if direction == trade.direction:
            trade.entry_value += price * qty
            trade.entry_qty += qty
            trade.cost += price * qty
            trade.peak = max(trade.peak, trade.held)
            return None
        # 줄여도 평균 단가는 그대로다. 다 줄이면 남은 cost를 통째로 덜어 나눗셈 오차를 없앤다.
        held = trade.held
        trade.cost = _ZERO if qty == held else trade.cost - trade.cost * qty / held
        trade.exit_value += price * qty
        trade.exit_qty += qty
        if trade.held > 0:
            return None
        self.trade = None
        gross = (trade.exit_value - trade.entry_value) * trade.direction
        return Trade(
            symbol=self.symbol,
            side=_side(trade.direction),
            quantity=trade.peak,
            entry_at=trade.entry_at,
            entry_price=trade.entry_value / trade.entry_qty,
            exit_at=at,
            exit_price=trade.exit_value / trade.exit_qty,
            pnl=gross * self.terms.multiplier - trade.fees,
        )

    def open_equity(self) -> Decimal:
        """진행 중 거래의 확정 + 평가 - 수수료. 평가는 마지막 체결가로 한다."""
        t = self.trade
        if t is None:
            return _ZERO
        gross = (t.exit_value - t.entry_value + self.last * t.held) * t.direction
        return gross * self.terms.multiplier - t.fees

    def holding(self) -> Holding | None:
        t = self.trade
        if t is None:
            return None
        held = t.held
        scale = self.terms.multiplier * t.direction
        return Holding(
            symbol=self.symbol,
            side=_side(t.direction),
            quantity=held,
            entry_at=t.entry_at,
            entry_price=t.cost / held,
            mark_price=self.last,
            unrealized_pnl=(self.last * held - t.cost) * scale,
            realized_pnl=(t.exit_value - t.entry_value + t.cost) * scale,
            fees=t.fees,
            mark_at=self.last_at if self.option else None,
        )


def _next_price(ticks: tuple[TickBand, ...], price: Decimal, direction: int) -> Decimal:
    """호가 단위에 맞는 price의 바로 위(direction > 0) 또는 바로 아래 호가.

    칸 경계 가격은 위 칸이라 위로는 price의 틱만큼 오른다(9.99 → 10.00 → 10.05). 아래로는 위 칸의
    틱만큼 내려 본 가격이 든 칸의 틱만큼 내린다. 그래서 경계 바로 아래로 간다(10.05 → 10.00 → 9.99).
    가장 낮은 호가(첫 칸의 틱, 옵션은 0.01) 아래로는 내려가지 않는다.
    """
    if direction > 0:
        return price + tick_at(ticks, price)
    return max(price - tick_at(ticks, price - tick_at(ticks, price)), ticks[0].tick)


def _fill_price(
    order: PendingOrder, p: _Print, direction: int, ticks: tuple[TickBand, ...]
) -> Decimal | None:
    if order.price is None:
        return _next_price(ticks, p.open, direction)
    crossed = p.low < order.price if direction > 0 else p.high > order.price
    return order.price if crossed else None


def _is_combo(legs: list[tuple[int, Target, ContractInfo]]) -> bool:
    """(지금 포지션, 목표, 종목 정보) 두 다리가 받는 묶음인가.

    두 차이의 크기가 같고, 둘 다 포지션을 늘리고(0에서 열거나 같은 쪽으로 더함), 받는 구조여야 한다.
    """
    (p1, t1, c1), (p2, t2, c2) = legs
    d1, d2 = t1.position - p1, t2.position - p2
    if d1 == 0 or abs(d1) != abs(d2) or p1 * d1 < 0 or p2 * d2 < 0:
        return False
    return classify((_side(d1), _side(d2)), (c1, c2)) is not None


class Simulator:
    """체결 계산기. on_market으로 이벤트를, on_output으로 그 이벤트에 낸 출력을 넣는다.

    terms와 contracts는 같은 종목마다 체결 조건과 종목 정보다. 종목 정보의 kind가 콜·풋인 종목이
    옵션이다(실행기의 대화와 서버의 다시 셈이 같은 일의 contracts를 넣는다).
    """

    def __init__(
        self, terms: Mapping[str, SymbolTerms], contracts: Mapping[str, ContractInfo]
    ) -> None:
        if set(terms) != set(contracts):
            raise ValueError("체결 조건과 종목 정보의 종목이 다르다")
        self._books = {s: _Book(s, t, contracts[s]) for s, t in sorted(terms.items())}
        self._combos: list[_Combo] = []
        self._trades: list[Trade] = []
        self._closed_pnl = _ZERO
        self._peak = _ZERO  # 시작 자본 0도 최고점에 든다.
        self._max_drawdown = _ZERO
        self._equity: list[EquityPoint] = []
        self._no_price: list[PendingOrder] = []
        self._expired_limits = 0
        self._counts = ComboCounts()

    @property
    def positions(self) -> Mapping[str, int]:
        return {symbol: book.position for symbol, book in self._books.items()}

    def on_market(self, event: MarketEvent) -> list[FillEvent]:
        """창이 지난 옵션 주문을 버리고, 걸린 주문을 이 이벤트에서 체결하고, 자본을 잰다.

        체결은 이 이벤트보다 먼저 전략에 간다.
        """
        book = self._book(event.symbol)
        self._expire(_clock(event))
        fills: list[FillEvent] = []
        p = _print(event)
        if p is not None:
            fills = self._match(book, p)
            book.last, book.last_at = p.close, p.at
        equity = self._closed_pnl + sum((b.open_equity() for b in self._books.values()), _ZERO)
        self._peak = max(self._peak, equity)
        self._max_drawdown = max(self._max_drawdown, self._peak - equity)
        self._equity.append(EquityPoint(_clock(event), equity))
        return fills

    def on_output(self, output: Output, decided_at: datetime) -> None:
        """출력에 든 종목마다 걸린 주문(그 종목이 다리인 묶음 전체도)을 취소하고, 지금 포지션과
        목표가 다르면 새로 건다. combo 표시가 같은 두 목표는 묶음 하나로 건다."""
        if output is None:
            return
        combos: dict[str, list[str]] = {}
        for symbol, target in output.items():
            book = self._book(symbol)
            self._cancel(symbol)
            if target.combo is not None:
                combos.setdefault(target.combo, []).append(symbol)
            elif target.position != book.position:
                deadline = decided_at + OPTION_WINDOW if book.option else None
                pending = PendingOrder(symbol, target.position, target.price, decided_at)
                book.order = _Order(pending, deadline)
        for label, symbols in sorted(combos.items()):
            self._place_combo(label, symbols, output, decided_at)

    def report(self) -> EventReport:
        books = list(self._books.values())
        trades = list(self._trades)
        wins = sum(1 for t in trades if t.pnl > 0)
        win_rate = (
            (Decimal(wins) / Decimal(len(trades))).quantize(_RATE_STEP, rounding=ROUND_HALF_EVEN)
            if trades
            else None
        )
        options = (
            OptionReport(list(self._no_price), self._expired_limits, self._counts)
            if any(b.option for b in books)
            else None
        )
        return EventReport(
            trades=trades,
            fills=sum(b.fills for b in books),
            win_rate=win_rate,
            net_pnl=self._closed_pnl,
            max_drawdown=self._max_drawdown,
            fees=sum((b.fees for b in books), _ZERO),
            open_positions=[h for b in books if (h := b.holding()) is not None],
            pending=[o.pending for b in books if (o := self._resting(b.symbol)) is not None],
            symbols=[
                SymbolSummary(
                    symbol=b.symbol,
                    trades=sum(1 for t in trades if t.symbol == b.symbol),
                    fills=b.fills,
                    net_pnl=sum((t.pnl for t in trades if t.symbol == b.symbol), _ZERO),
                    fees=b.fees,
                )
                for b in books
            ],
            equity=list(self._equity),
            options=options,
        )

    def _book(self, symbol: str) -> _Book:
        book = self._books.get(symbol)
        if book is None:
            raise ValueError(f"체결 조건이 없는 종목이다: {symbol}")
        return book

    def _combo_on(self, symbol: str) -> _Combo | None:
        return next((c for c in self._combos if c.leg(symbol) is not None), None)

    def _resting(self, symbol: str) -> _Order | None:
        """그 종목에 걸린 주문(한 종목 주문 또는 묶음 다리). 한 종목에는 하나뿐이다."""
        order = self._books[symbol].order
        combo = self._combo_on(symbol)
        return order if combo is None else combo.leg(symbol)

    def _cancel(self, symbol: str) -> None:
        self._books[symbol].order = None
        self._combos = [c for c in self._combos if c.leg(symbol) is None]

    def _place_combo(
        self, label: str, symbols: list[str], output: Mapping[str, Target], decided_at: datetime
    ) -> None:
        """묶음 하나를 건다. 실행기 출력 검사(`sandbox.wire`)를 지난 출력이라 다리 모양이 틀리면
        부른 쪽의 잘못이다. 두 다리 모두 지금 포지션과 같으면 주문이 아니다."""
        books = [self._books[s] for s in sorted(symbols)]
        if len(books) != COMBO_LEGS or any(
            not b.option or output[b.symbol].price is None for b in books
        ):
            raise ValueError(f"묶음 {label}은(는) 옵션 지정가 목표 둘이어야 한다: {symbols}")
        legs = [(b.position, output[b.symbol], b.info) for b in books]
        if all(target.position == held for held, target, _ in legs):
            return
        self._counts = replace(self._counts, outputs=self._counts.outputs + 1)
        if not _is_combo(legs):
            self._counts = replace(self._counts, rejected=self._counts.rejected + 1)
            return
        first, second = (
            _Order(PendingOrder(b.symbol, t.position, t.price, decided_at, label), None)
            for b, (_, t, _) in zip(books, legs, strict=True)
        )
        self._combos.append(_Combo((first, second), decided_at + OPTION_WINDOW))

    def _expire(self, now: datetime) -> None:
        """창이 now까지 지난 옵션 주문과 묶음을 버린다. 종목코드 순, 묶음은 건 순서다."""
        for book in self._books.values():
            order = book.order
            if order is None or order.deadline is None or now < order.deadline:
                continue
            book.order = None
            if order.seen:
                self._expired_limits += 1
            else:
                self._no_price.append(order.pending)
        for combo in [c for c in self._combos if now >= c.deadline]:
            self._combos.remove(combo)
            unseen = [leg.pending for leg in combo.legs if not leg.seen]
            if unseen:
                self._no_price.append(unseen[0])
            else:
                self._counts = replace(self._counts, unfilled=self._counts.unfilled + 1)

    def _match(self, book: _Book, p: _Print) -> list[FillEvent]:
        """이 체결 이벤트에서 그 종목에 걸린 주문을 체결한다. 묶음은 두 다리 모두 넘어섰을 때만."""
        order = self._resting(book.symbol)
        if order is None or p.at < order.pending.decided_at:
            return []
        order.seen = True
        pending = order.pending
        direction = 1 if pending.target > book.position else -1
        price = _fill_price(pending, p, direction, book.terms.ticks)
        if price is None:
            return []
        combo = self._combo_on(book.symbol)
        if combo is None:
            book.order = None
            return self._fill(book, pending.target, p.at, price)
        if order.crossed is None:
            order.crossed = (p.at, price)
        crossings = [(leg.crossed, leg.pending) for leg in combo.legs if leg.crossed is not None]
        if len(crossings) < COMBO_LEGS:
            return []
        self._combos.remove(combo)
        self._counts = replace(self._counts, filled=self._counts.filled + 1)
        fills: list[FillEvent] = []
        for (at, leg_price), leg in sorted(crossings, key=lambda c: (c[0][0], c[1].symbol)):
            fills += self._fill(self._books[leg.symbol], leg.target, at, leg_price)
        return fills

    def _fill(self, book: _Book, target: int, at: datetime, price: Decimal) -> list[FillEvent]:
        """목표까지 체결한다. 0을 넘어 뒤집으면 청산과 진입 두 건이고 가격은 같다."""
        position = book.position
        direction = 1 if target > position else -1
        if position * direction < 0 < target * direction:
            legs = [abs(position), abs(target)]
        else:
            legs = [abs(target - position)]
        fills: list[FillEvent] = []
        for qty in legs:
            closed = book.fill(at, direction, qty, price)
            if closed is not None:
                self._trades.append(closed)
                self._closed_pnl += closed.pnl
            fills.append(FillEvent(book.symbol, at, _side(direction), qty, price))
        return fills


def simulate_events(
    events: Sequence[MarketEvent],
    outputs: Sequence[Output],
    terms: Mapping[str, SymbolTerms],
    contracts: Mapping[str, ContractInfo],
) -> EventReport:
    """기록한 실행을 다시 계산한다.

    출력은 전략에 넣은 순서와 한 줄씩 맞아야 한다. 이벤트마다 그 이벤트가 낸 체결들이 먼저,
    이벤트 자신이 다음이다.
    """
    sim = Simulator(terms, contracts)
    used = 0
    for event in events:
        for fed in [*sim.on_market(event), event]:
            if used == len(outputs):
                raise ValueError(f"출력이 {used}개뿐이라 넣은 이벤트보다 적다")
            sim.on_output(outputs[used], decision_time(fed))
            used += 1
    if used != len(outputs):
        raise ValueError(f"출력 {len(outputs)}개가 넣은 이벤트 {used}개보다 많다")
    return sim.report()
