"""예제 전략(옵션, 방향성 매수): 선물 1분봉 종가가 최근 평균보다 band 넘게 위면 등가격 콜을, 아래면
등가격 풋을 산다. 반대 신호가 오면 갈아타고, 산 값보다 stop 비율만큼 떨어지면 팔고, 만기 exit_days일
전부터는 모두 정리하고 새로 사지 않는다. 주문은 모두 시장가다.

data 예: {"streams": {"A016C000": ["minute"]}, "options": {"expiry": "2026-12-10",
"strikes": ["750", "765"], "kinds": ["call", "put"]}, "start": "2026-11-02", "end": "2026-11-27"}.
streams에는 기초자산 선물 하나를 1분봉으로 넣는다. 살 옵션은 코드가 ctx.contracts에서 고른다.
params: window(평균을 낼 선물 1분봉 수, 기본 20), band(신호 문턱 비율, 기본 "0.001"), otm(등가격에서
바깥으로 몇 칸, 콜은 위·풋은 아래, 기본 0), strike_step(이 값의 배수인 행사가만 고른다, 기본 "5"),
stop(손절 비율, 기본 "0.3"), exit_days(만기 며칠 전부터 정리, 기본 2), max_gap(가장 가까운 행사가가
선물 종가에서 이보다 멀면 범위가 등가격을 벗어난 것이라 사지 않는다, 기본 "5"), quantity(계약 수,
기본 1). settings.max_position은 quantity 이상으로 둔다. data.options의 행사가 범위는 고정이라 기간
중 선물이 범위 밖으로 나가면 그동안은 사지 않는다.

옵션 백테스트에서 알아 둘 것:
- 행사가와 만기는 종목코드가 아니라 ctx.contracts[종목]의 "strike"·"expiry"(문자열)로 읽는다.
- 옵션 1분봉은 거래가 있던 분에만 있다. 2.5 단위 행사가는 거래가 드물어 strike_step "5"로 뺀다.
- 옵션 주문은 판단(봉이 끝난 시각) 뒤 5분 안에 그 종목 봉이 없으면 체결되지 않고 버려진다(결과의
  no_price). 그래서 주문을 낸 뒤 6분(봉 시작 시각으로)은 새로 판단하지 않는다. 그때 포지션이
  그대로면 같은 주문을 다시 낸다. 그 전에 다시 내면 걸린 주문이 취소되고 새로 걸린다.
- 판단은 선물 1분봉에서만 한다. 옵션 봉은 history에 쌓이기만 한다. 같은 분이면 선물(A…) 봉이
  옵션(B…·C…) 봉보다 먼저 온다(종목코드 순). 일봉에서 낸 옵션 주문은 늘 no_price다.
- 산 값은 내 체결(fill) 이벤트의 price다. 손절은 그 옵션의 마지막 1분봉 종가로 본다.
- 실행마다 새 컨테이너라 모듈 변수(STATE)는 그 실행 안에서만 산다.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Protocol

type Event = dict[str, object]
type Contract = dict[str, str | None]

# 판단 뒤 5분 창이 끝난 것을 서버가 아는 봉(시작 시각이 판단 + 5분인 봉)까지 기다린다.
RETRY_AFTER = timedelta(minutes=6)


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
    otm: int
    strike_step: Decimal
    stop: Decimal
    exit_days: int
    max_gap: Decimal
    quantity: int


def rules(params: dict[str, object]) -> Rules:
    return Rules(
        window=int(str(params.get("window", 20))),
        band=Decimal(str(params.get("band", "0.001"))),
        otm=int(str(params.get("otm", 0))),
        strike_step=Decimal(str(params.get("strike_step", "5"))),
        stop=Decimal(str(params.get("stop", "0.3"))),
        exit_days=int(str(params.get("exit_days", 2))),
        max_gap=Decimal(str(params.get("max_gap", "5"))),
        quantity=int(str(params.get("quantity", 1))),
    )


@dataclass
class State:
    """entry는 들고 있는 옵션의 산 값, wait_until은 이 시각 전에 시작한 봉에서는 판단하지 않는다는
    표시, stopped는 손절한 방향(콜 +1, 풋 -1)이다. 신호가 그 방향이 아니게 될 때까지 다시 사지
    않는다."""

    entry: dict[str, Decimal] = field(default_factory=dict[str, Decimal])
    wait_until: datetime | None = None
    stopped: int = 0


STATE = State()


def underlying(ctx: Context) -> str:
    return next(s for s, c in sorted(ctx.contracts.items()) if c["kind"] == "future")


def init(ctx: Context) -> None:
    # 처음 한 번 부른다. 여기서 오류를 내면 봉을 넣기 전에 멈춘다.
    kinds = [c["kind"] for c in ctx.contracts.values()]
    if kinds.count("future") != 1:
        raise ValueError('data.streams에 기초자산 선물 하나를 ["minute"]으로 넣어 주세요')
    if "call" not in kinds and "put" not in kinds:
        raise ValueError("data.options로 옵션 종목을 골라 주세요")
    r = rules(ctx.params)
    if not 0 < r.stop < 1 or r.strike_step <= 0 or r.window < 1:
        raise ValueError('params: stop은 0과 1 사이, strike_step은 0보다 큰 문자열(예: "5")')


def signal(close: Decimal, closes: list[Decimal], band: Decimal) -> int:
    """평균보다 band 넘게 위면 +1, 아래면 -1, 아니면 0."""
    mean = sum(closes, Decimal(0)) / len(closes)
    if close > mean * (1 + band):
        return 1
    if close < mean * (1 - band):
        return -1
    return 0


def pick(ctx: Context, kind: str, price: Decimal, r: Rules) -> str | None:
    """kind 옵션 가운데 행사가가 price에 가장 가까운 것(같으면 낮은 행사가)에서 바깥으로 otm칸.
    가장 가까운 것도 max_gap보다 멀면 None이다."""
    listed = sorted(
        (Decimal(str(c["strike"])), s)
        for s, c in ctx.contracts.items()
        if c["kind"] == kind and Decimal(str(c["strike"])) % r.strike_step == 0
    )
    if not listed:
        return None
    near = min(range(len(listed)), key=lambda i: (abs(listed[i][0] - price), listed[i][0]))
    if abs(listed[near][0] - price) > r.max_gap:
        return None
    at = near + r.otm if kind == "call" else near - r.otm
    return listed[at][1] if 0 <= at < len(listed) else None


def days_left(ctx: Context, symbol: str, today: date) -> int:
    return (date.fromisoformat(str(ctx.contracts[symbol]["expiry"])) - today).days


def lost(ctx: Context, symbol: str, stop: Decimal) -> bool:
    """마지막 1분봉 종가가 산 값보다 stop 비율 넘게 떨어졌는가."""
    bars, entry = ctx.history(symbol, "minute"), STATE.entry.get(symbol)
    if not bars or entry is None:
        return False
    return Decimal(str(bars[-1]["close"])) <= entry * (1 - stop)


def decide(ctx: Context, side: int, close: Decimal, today: date, r: Rules) -> dict[str, int]:
    """종목 → 목표 계약 수. 먼저 정리할 것을 고르고, 남은 것이 없으면 신호 쪽으로 산다."""
    goal: dict[str, int] = {}
    held = [s for s, q in sorted(ctx.positions.items()) if q != 0]
    for symbol in held:
        direction = 1 if ctx.contracts[symbol]["kind"] == "call" else -1
        stopped = lost(ctx, symbol, r.stop)
        if stopped:
            STATE.stopped = direction
        if stopped or side == -direction or days_left(ctx, symbol, today) <= r.exit_days:
            goal[symbol] = 0
    if side in (0, STATE.stopped) or len(goal) < len(held):
        return goal
    symbol = pick(ctx, "call" if side > 0 else "put", close, r)
    if symbol is not None and days_left(ctx, symbol, today) > r.exit_days:
        goal[symbol] = r.quantity
    return goal


def on_event(event: Event, ctx: Context) -> dict[str, dict[str, object]] | None:
    if event["type"] == "fill":
        symbol = str(event["symbol"])
        if event["side"] == "buy":
            STATE.entry[symbol] = Decimal(str(event["price"]))
        else:
            STATE.entry.pop(symbol, None)
        return None
    # 선물 1분봉에서만 판단한다. 옵션 봉과 일봉에는 목표를 그대로 둔다.
    future = underlying(ctx)
    if event["type"] != "bar" or event["interval"] != "minute" or event["symbol"] != future:
        return None
    started = datetime.fromisoformat(str(event["at"]))
    if STATE.wait_until is not None and started < STATE.wait_until:
        return None
    r = rules(ctx.params)
    history = ctx.history(future, "minute")
    if len(history) < r.window:
        return None
    close = Decimal(str(event["close"]))
    side = signal(close, [Decimal(str(b["close"])) for b in history[-r.window :]], r.band)
    if side != STATE.stopped:
        STATE.stopped = 0
    goal = decide(ctx, side, close, started.date(), r)
    if not goal:
        return None
    STATE.wait_until = started + RETRY_AFTER
    return {symbol: {"position": position} for symbol, position in goal.items()}
