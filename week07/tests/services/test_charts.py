"""차트 점 줄이기(M11): 구간 경계, 구간마다 최저·최고 보존, 적으면 그대로, 표시는 최근 것."""

from datetime import datetime, timedelta
from decimal import Decimal

from nh_mcp.domain import KST, BarEvent, BookEvent, Candle, TickEvent
from nh_mcp.services.charts import (
    CHART_BUCKETS,
    MAX_CHART_MARKS,
    Point,
    extremes,
    lasts,
    marks,
    prices,
)
from nh_mcp.strategies.backtest import Holding, Trade

T0 = datetime(2026, 11, 2, 9, 0, tzinfo=KST)


def line(values: list[int]) -> list[Point]:
    return [(T0 + timedelta(minutes=i), Decimal(v)) for i, v in enumerate(values)]


def test_short_lines_are_kept_as_they_are() -> None:
    points = line(list(range(CHART_BUCKETS)))

    assert extremes(points) == points
    assert lasts(points) == points


def test_each_bucket_keeps_its_low_and_high_in_time_order() -> None:
    # 구간마다 4점: 높은 점이 낮은 점보다 먼저 온다. 가운데 둘은 버려진다.
    values = [v for i in range(CHART_BUCKETS) for v in (i, i + 100, i + 50, i - 100)]
    points = line(values)

    kept = extremes(points)

    assert len(kept) == 2 * CHART_BUCKETS
    assert [v for _, v in kept[:4]] == [Decimal(100), Decimal(-100), Decimal(101), Decimal(-99)]
    # 시각이 뒤로 가지 않는다.
    assert [at for at, _ in kept] == sorted(at for at, _ in kept)
    # 가장 깊은 낙폭을 만드는 최고·최저가 남는다.
    assert max(v for _, v in kept) == max(Decimal(v) for v in values)
    assert min(v for _, v in kept) == min(Decimal(v) for v in values)


def test_a_flat_bucket_keeps_one_point() -> None:
    points = line([7] * (CHART_BUCKETS * 3))

    assert len(extremes(points)) == CHART_BUCKETS


def test_bucket_edges_split_by_index_and_lasts_end_on_the_last_point() -> None:
    n = CHART_BUCKETS * 2 + 1
    points = line(list(range(n)))

    kept = lasts(points)

    assert len(kept) == CHART_BUCKETS
    # 구간 i는 [i*n//300, (i+1)*n//300) 이다. 마지막 구간의 끝은 마지막 점이다.
    assert kept[0] == points[n // CHART_BUCKETS - 1]
    assert kept[-1] == points[-1]


def test_prices_take_bar_closes_and_tick_prices_but_not_books() -> None:
    bar = Candle(T0, Decimal("780.00"), Decimal("781.00"), Decimal("779.00"), Decimal("780.50"), 1)
    events = [
        BarEvent("B", "minute", bar),
        TickEvent("A", T0, Decimal("781.05"), 1, None, None),
        BookEvent("A", T0, ((Decimal("781.00"), 3),), ((Decimal("781.10"), 2),)),
    ]

    assert prices(events) == {
        "A": [(T0, Decimal("781.05"))],
        "B": [(T0, Decimal("780.50"))],
    }


def trade(i: int) -> Trade:
    at = T0 + timedelta(minutes=2 * i)
    return Trade(
        "A", "sell", 1, at, Decimal(100), at + timedelta(minutes=1), Decimal(99), Decimal(1)
    )


def test_marks_are_entries_and_exits_in_time_order_with_the_open_entry() -> None:
    held = Holding(
        "A",
        "buy",
        2,
        T0 + timedelta(minutes=5),
        Decimal("98"),
        Decimal("99"),
        Decimal(0),
        Decimal(0),
        Decimal(0),
    )

    found = marks([trade(0), trade(1)], [held])

    assert [(m.kind, m.side, m.at) for m in found] == [
        ("entry", "sell", T0),
        ("exit", "buy", T0 + timedelta(minutes=1)),
        ("entry", "sell", T0 + timedelta(minutes=2)),
        ("exit", "buy", T0 + timedelta(minutes=3)),
        ("entry", "buy", T0 + timedelta(minutes=5)),
    ]


def test_marks_keep_the_most_recent_ones() -> None:
    found = marks([trade(i) for i in range(MAX_CHART_MARKS)], [])

    assert len(found) == MAX_CHART_MARKS
    assert found[-1].at == trade(MAX_CHART_MARKS - 1).exit_at
    assert found[0].at == trade(MAX_CHART_MARKS // 2).entry_at
