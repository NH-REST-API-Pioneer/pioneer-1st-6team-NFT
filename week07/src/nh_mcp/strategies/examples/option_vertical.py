"""예제 전략(옵션 묶음, 매수형 콜 스프레드): 선물 1분봉 종가가 최근 평균보다 band 넘게 위면 등가격
콜을 사고 width칸 위 콜을 파는 묶음(combo)을 연다. 평균보다 band 넘게 아래로 가거나 만기 exit_days일
전부터는 두 다리를 묶음 없이 시장가로 정리한다.

data 예: {"streams": {"A016C000": ["minute"]}, "options": {"expiry": "2026-12-10",
"strikes": ["750", "765"], "kinds": ["call"]}, "start": "2026-11-02", "end": "2026-11-27"}.
params: window(평균을 낼 선물 1분봉 수, 기본 20), band(신호 문턱 비율, 기본 "0.001"), width(두
행사가 사이 칸 수, 기본 1), strike_step(이 값의 배수인 행사가만 고른다, 기본 "5"), edge(다리마다
마지막 종가에서 불리한 쪽으로 몇 틱 얹어 지정가를 낼지, 기본 2), max_age(다리의 마지막 1분봉이 몇 분
안이어야 여는지, 기본 10), exit_days(만기 며칠 전부터 정리, 기본 2), max_gap(살 콜의 행사가가 선물
종가에서 이보다 멀면 열지 않는다, 기본 "5"), quantity(계약 수, 기본 1). settings.max_position은
quantity 이상으로 둔다.

묶음에서 알아 둘 것:
- 두 목표에 같은 "combo" 값을 달면 묶음 하나다. 둘 다 data.options로 고른 종목이고 둘 다 지정가여야
  한다(아니면 실패한다).
- 서버는 지금 포지션과의 차이를 다리로 본다. 두 차이의 크기가 같고 둘 다 포지션을 늘리고 받는
  구조(수직 스프레드, 스트래들, 스트랭글)여야 묶음이다. 아니면 두 목표를 버린다(combo.rejected).
- 판단 뒤 5분 안에 두 다리 모두 지정가를 넘어서는 봉이 있어야 둘 다 각자의 지정가에 체결된다.
  하나라도 없으면 둘 다 버린다(봉이 없었으면 no_price, 넘어서지 못했으면 combo.unfilled). 실제 자동
  실행(M7b)은 다리를 차례로 보내 한쪽만 체결될 수 있다.
- 지정가는 그 다리의 마지막 1분봉 종가에서 edge틱 불리한 쪽(살 때 위, 팔 때 아래)이다. 틱은
  가격대별이다(코스피200 옵션은 10 미만 0.01, 10 이상 0.05). 틱에 맞지 않는 가격은 실패한다.
- 마지막 봉이 max_age분보다 오래된 다리가 있으면 열지 않는다. 오래된 종가로 낸 지정가는 뜻이 없다.
- 정리는 묶음이 아니다. combo 없이 두 다리를 0으로 낸다. 한 다리만 정리됐으면 남은 다리를 다시 낸다.
- 주문을 낸 뒤 6분(봉 시작 시각으로)은 새로 판단하지 않는다. 그 사이 서버가 체결하거나 버린다.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Protocol

type Event = dict[str, object]
type Contract = dict[str, str | None]

COMBO = "bull"
# 묶음은 다리 둘이다(살 콜 하나, 팔 콜 하나).
LEGS = 2
# 판단 뒤 5분 창이 끝난 것을 서버가 아는 봉(시작 시각이 판단 + 5분인 봉)까지 기다린다.
RETRY_AFTER = timedelta(minutes=6)
# 코스피200 옵션의 가격대별 틱: BAND_EDGE 미만은 LOW_TICK, 이상은 HIGH_TICK.
BAND_EDGE = Decimal(10)
LOW_TICK, HIGH_TICK = Decimal("0.01"), Decimal("0.05")


class Context(Protocol):
    """하네스가 넘기는 ctx 가운데 이 예제가 쓰는 것."""

    params: dict[str, object]
    positions: dict[str, int]
    contracts: dict[str, Contract]

    def history(self, symbol: str, interval: str) -> list[Event]: ...


@dataclass(frozen=True)
class Rules:
    window: int
    band: Decimal
    width: int
    strike_step: Decimal
    edge: int
    max_age: timedelta
    exit_days: int
    max_gap: Decimal
    quantity: int


def rules(params: dict[str, object]) -> Rules:
    return Rules(
        window=int(str(params.get("window", 20))),
        band=Decimal(str(params.get("band", "0.001"))),
        width=int(str(params.get("width", 1))),
        strike_step=Decimal(str(params.get("strike_step", "5"))),
        edge=int(str(params.get("edge", 2))),
        max_age=timedelta(minutes=int(str(params.get("max_age", 10)))),
        exit_days=int(str(params.get("exit_days", 2))),
        max_gap=Decimal(str(params.get("max_gap", "5"))),
        quantity=int(str(params.get("quantity", 1))),
    )


@dataclass
class State:
    """wait_until 전에 시작한 봉에서는 판단하지 않는다."""

    wait_until: datetime | None = None


STATE = State()


def underlying(ctx: Context) -> str:
    return next(s for s, c in sorted(ctx.contracts.items()) if c["kind"] == "future")


def init(ctx: Context) -> None:
    # 처음 한 번 부른다. 여기서 오류를 내면 봉을 넣기 전에 멈춘다.
    kinds = [c["kind"] for c in ctx.contracts.values()]
    if kinds.count("future") != 1:
        raise ValueError('data.streams에 기초자산 선물 하나를 ["minute"]으로 넣어 주세요')
    if kinds.count("call") < LEGS:
        raise ValueError('data.options에 "call"을 넣어 콜을 둘 이상 골라 주세요')
    r = rules(ctx.params)
    if r.width < 1 or r.strike_step <= 0 or r.edge < 0 or r.window < 1:
        raise ValueError('params: width는 1 이상, strike_step은 0보다 큰 문자열(예: "5")')


def tick(price: Decimal) -> Decimal:
    return HIGH_TICK if price >= BAND_EDGE else LOW_TICK


def shift(price: Decimal, ticks: int) -> Decimal:
    """price를 그 가격대 틱에 맞춘 뒤(아래로) ticks틱 위(음수면 아래)로. 한 틱씩 가며 가격대마다 그
    틱을 쓴다(9.99 → 10.00 → 10.05). 가장 낮은 호가 0.01 아래로는 내려가지 않는다."""
    price = price // tick(price) * tick(price)
    for _ in range(abs(ticks)):
        if ticks > 0:
            price += tick(price)
        else:
            price = max(price - tick(price - LOW_TICK), LOW_TICK)
    return price


def signal(close: Decimal, closes: list[Decimal], band: Decimal) -> int:
    """평균보다 band 넘게 위면 +1, 아래면 -1, 아니면 0."""
    mean = sum(closes, Decimal(0)) / len(closes)
    if close > mean * (1 + band):
        return 1
    if close < mean * (1 - band):
        return -1
    return 0


def legs(ctx: Context, price: Decimal, r: Rules) -> tuple[str, str] | None:
    """(살 콜, 팔 콜). 행사가가 price에 가장 가까운 콜(같으면 낮은 행사가)과 그보다 width칸 위
    콜."""
    calls = sorted(
        (Decimal(str(c["strike"])), s)
        for s, c in ctx.contracts.items()
        if c["kind"] == "call" and Decimal(str(c["strike"])) % r.strike_step == 0
    )
    if not calls:
        return None
    near = min(range(len(calls)), key=lambda i: (abs(calls[i][0] - price), calls[i][0]))
    if abs(calls[near][0] - price) > r.max_gap or near + r.width >= len(calls):
        return None
    return calls[near][1], calls[near + r.width][1]


def fresh_close(ctx: Context, symbol: str, now: datetime, max_age: timedelta) -> Decimal | None:
    """그 종목 마지막 1분봉의 종가. 봉이 없거나 max_age보다 오래됐으면 None."""
    bars = ctx.history(symbol, "minute")
    if not bars or datetime.fromisoformat(str(bars[-1]["at"])) < now - max_age:
        return None
    return Decimal(str(bars[-1]["close"]))


def days_left(ctx: Context, symbol: str, today: date) -> int:
    return (date.fromisoformat(str(ctx.contracts[symbol]["expiry"])) - today).days


def spread(ctx: Context, close: Decimal, now: datetime, r: Rules) -> dict[str, dict[str, object]]:
    """여는 묶음. 다리를 못 고르거나, 만기가 가깝거나, 최근 봉이 없는 다리가 있으면 빈 것."""
    pair = legs(ctx, close, r)
    if pair is None or days_left(ctx, pair[0], now.date()) <= r.exit_days:
        return {}
    buy, sell = pair
    bought, sold = fresh_close(ctx, buy, now, r.max_age), fresh_close(ctx, sell, now, r.max_age)
    if bought is None or sold is None:
        return {}
    return {
        buy: {"position": r.quantity, "price": str(shift(bought, r.edge)), "combo": COMBO},
        sell: {"position": -r.quantity, "price": str(shift(sold, -r.edge)), "combo": COMBO},
    }


def on_event(event: Event, ctx: Context) -> dict[str, dict[str, object]] | None:
    # 선물 1분봉에서만 판단한다. 내 체결, 옵션 봉, 일봉에는 목표를 그대로 둔다.
    future = underlying(ctx)
    if event["type"] != "bar" or event["interval"] != "minute" or event["symbol"] != future:
        return None
    now = datetime.fromisoformat(str(event["at"]))
    if STATE.wait_until is not None and now < STATE.wait_until:
        return None
    r = rules(ctx.params)
    history = ctx.history(future, "minute")
    if len(history) < r.window:
        return None
    close = Decimal(str(event["close"]))
    side = signal(close, [Decimal(str(b["close"])) for b in history[-r.window :]], r.band)
    held = [s for s, q in sorted(ctx.positions.items()) if q != 0]
    if held:
        expiring = any(days_left(ctx, s, now.date()) <= r.exit_days for s in held)
        # 두 다리가 함께 열리므로 하나만 남았으면 정리하다 만 것이다.
        if side >= 0 and not expiring and len(held) == LEGS:
            return None
        out: dict[str, dict[str, object]] = {s: {"position": 0} for s in held}
    else:
        out = spread(ctx, close, now, r) if side > 0 else {}
    if not out:
        return None
    STATE.wait_until = now + RETRY_AFTER
    return out
