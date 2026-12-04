"""백테스트 차트에 실을 점 줄이기(M11). 순수 함수다.

결과 화면이 그리는 것은 자산 곡선, 종목마다 가격선, 매수·매도 표시다. 시장 이벤트는 9만 개까지라
그대로 실으면 도구 응답과 저장이 커진다. 점을 이벤트 순서로 CHART_BUCKETS개 구간에 나눠 자산은
구간마다 가장 낮은 점과 가장 높은 점을(낙폭이 사라지지 않게), 가격은 마지막 점을 남긴다. JSON으로
바꾸는 일은 `services/backtest.py`의 `chart_data`가 한다.
"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from nh_mcp.domain import BarEvent, MarketEvent, Side, TickEvent
from nh_mcp.strategies.backtest import Holding, Trade

CHART_BUCKETS = 300
# 매수·매도 표시 수. 넘으면 최근 것만 남긴다.
MAX_CHART_MARKS = 500

type Point = tuple[datetime, Decimal]


@dataclass(frozen=True)
class Mark:
    """체결 표시 하나. 끝난 거래는 진입·청산 둘, 끝까지 남은 포지션은 진입 하나다. 가격은 그
    거래의 평균 단가다."""

    at: datetime
    symbol: str
    side: Side
    price: Decimal
    kind: str


def _buckets[T](points: Sequence[T]) -> Iterator[Sequence[T]]:
    n = len(points)
    for i in range(CHART_BUCKETS):
        yield points[i * n // CHART_BUCKETS : (i + 1) * n // CHART_BUCKETS]


def extremes(points: Sequence[Point]) -> list[Point]:
    """구간마다 가장 낮은 점과 가장 높은 점, 시각 순. 점이 CHART_BUCKETS개 이하면 그대로다."""
    if len(points) <= CHART_BUCKETS:
        return list(points)
    kept: list[Point] = []
    for bucket in _buckets(points):
        low = min(range(len(bucket)), key=lambda i: bucket[i][1])
        high = max(range(len(bucket)), key=lambda i: bucket[i][1])
        kept += [bucket[i] for i in sorted({low, high})]
    return kept


def lasts(points: Sequence[Point]) -> list[Point]:
    """구간마다 마지막 점. 점이 CHART_BUCKETS개 이하면 그대로다."""
    if len(points) <= CHART_BUCKETS:
        return list(points)
    return [bucket[-1] for bucket in _buckets(points)]


def prices(events: Sequence[MarketEvent]) -> dict[str, list[Point]]:
    """종목마다 가격선: 봉은 (시작 시각, 종가), 체결은 (시각, 체결가). 호가는 넣지 않는다."""
    lines: dict[str, list[Point]] = {}
    for event in events:
        match event:
            case BarEvent(symbol=symbol, bar=bar):
                lines.setdefault(symbol, []).append((bar.at, bar.close))
            case TickEvent(symbol=symbol, at=at, price=price):
                lines.setdefault(symbol, []).append((at, price))
            case _:
                pass
    return {symbol: lasts(line) for symbol, line in sorted(lines.items())}


def _opposite(side: Side) -> Side:
    return "sell" if side == "buy" else "buy"


def marks(trades: Sequence[Trade], holdings: Sequence[Holding]) -> list[Mark]:
    """끝난 거래의 진입·청산과 남은 포지션의 진입, 시각 순. 가장 최근 MAX_CHART_MARKS개."""
    found = [
        mark
        for t in trades
        for mark in (
            Mark(t.entry_at, t.symbol, t.side, t.entry_price, "entry"),
            Mark(t.exit_at, t.symbol, _opposite(t.side), t.exit_price, "exit"),
        )
    ]
    found += [Mark(h.entry_at, h.symbol, h.side, h.entry_price, "entry") for h in holdings]
    found.sort(key=lambda m: (m.at, m.symbol))
    return found[-MAX_CHART_MARKS:]
