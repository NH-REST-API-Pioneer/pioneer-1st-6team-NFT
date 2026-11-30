"""옵션 전략의 1분봉(M7b): 선물 봉을 받은 뒤 옵션 종목마다 한 번 조회한다.

옵션은 거래가 있던 분에만 봉이 있어서(모의: 유동성 있는 행사가 하루 10~126봉, 나머지 2~9봉) 기다리지
않고, 봉이 없는 분을 놓침으로 세지 않는다. 시세 끊김은 흐름 종목(선물)으로만 안다.
"""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from nh_mcp.domain import BarEvent, Output, StrategyEvent, Streams

from .rig import API, CODE, SYMBOL, T0, Rig, approval, flat_bar, scope
from .scripts import CALLS, MINUTE, option_approval, option_rig

C750, C752, C755 = CALLS
ONE_SECOND = timedelta(seconds=1)

type Fed = tuple[datetime, str, datetime]


def minute(offset: int) -> datetime:
    return T0 + timedelta(minutes=offset)


def poll(offset: int, seconds: int = 3) -> datetime:
    """offset번째 분(T0 기준)이 끝나고 seconds 뒤."""
    return minute(offset + 1) + timedelta(seconds=seconds)


def record(rig: Rig) -> list[Fed]:
    """전략이 받은 봉마다 (받은 시각, 종목, 봉 시작 시각)."""
    fed: list[Fed] = []

    def strategy(event: StrategyEvent, _positions: dict[str, int]) -> Output:
        if isinstance(event, BarEvent):
            fed.append((rig.timer.now(), event.symbol, event.bar.at))
        return None

    rig.sessions.strategy = strategy
    return fed


def polls(rig: Rig) -> list[tuple[datetime, str]]:
    """켠 뒤(데우기 다음) 1분봉 조회마다 (시각, 종목)."""
    return [
        (at, payload["sym"])
        for at, _, path, payload in rig.exchange.requests
        if path == API + "chart-minute" and at > T0
    ]


def publish(rig: Rig, symbol: str, offsets: range, delay: timedelta = ONE_SECOND) -> None:
    for i in offsets:
        rig.exchange.publish(symbol, flat_bar(minute(i), f"{780 + i}.00"), delay)


def run(rig: Rig, payload: str, until: datetime) -> str:
    async def scenario() -> str:
        run_id = await rig.runner.start(rig.user, payload, CODE, None)
        await rig.timer.run_until(until)
        await rig.runner.shutdown()
        return run_id

    return asyncio.run(scenario())


def test_minutes_without_option_bars_neither_wait_nor_stop_the_run(tmp_path: Path) -> None:
    """옵션 둘은 6분 내내 봉이 없다(3분 규칙이면 멈췄을 것). 조회는 분마다 종목마다 한 번, 선물 봉을
    받은 그 자리(마감 3초 뒤)에서 하고 기다리지 않는다."""
    rig = option_rig(tmp_path)
    fed = record(rig)
    publish(rig, SYMBOL, range(6))
    publish(rig, C752, range(2, 3))

    run_id = run(rig, option_approval(), minute(6) + timedelta(seconds=30))

    assert rig.row(run_id).state == "running"
    assert fed == [
        (poll(0), SYMBOL, minute(0)),
        (poll(1), SYMBOL, minute(1)),
        (poll(2), SYMBOL, minute(2)),
        (poll(2), C752, minute(2)),
        (poll(3), SYMBOL, minute(3)),
        (poll(4), SYMBOL, minute(4)),
        (poll(5), SYMBOL, minute(5)),
    ]
    assert polls(rig) == [(poll(i), s) for i in range(6) for s in (SYMBOL, *CALLS)]


def test_an_option_query_without_a_response_skips_only_that_option_until_the_next_minute(
    tmp_path: Path,
) -> None:
    """10:01 분의 B016C752 조회에 NH가 답하지 않는다. 다른 옵션은 그 분에 들어가고, B016C752의 10:01
    봉은 다시 조회하지 않고 다음 분 조회가 가져와 그 묶음의 맨 앞(끝난 시각 순)에 넣는다."""
    rig = option_rig(tmp_path)
    fed = record(rig)
    for symbol in (SYMBOL, *CALLS):
        publish(rig, symbol, range(3))

    async def scenario() -> str:
        run_id = await rig.runner.start(rig.user, option_approval(), CODE, None)
        await rig.timer.run_until(minute(2))
        rig.exchange.down_charts.add(C752)
        await rig.timer.run_until(minute(2) + timedelta(seconds=10))
        rig.exchange.down_charts.clear()
        await rig.timer.run_until(minute(3) + timedelta(seconds=30))
        await rig.runner.shutdown()
        return run_id

    run_id = asyncio.run(scenario())

    assert rig.row(run_id).state == "running"
    assert fed == [
        *[(poll(0), s, minute(0)) for s in (SYMBOL, *CALLS)],
        (poll(1), SYMBOL, minute(1)),
        (poll(1), C750, minute(1)),
        (poll(1), C755, minute(1)),
        (poll(2), C752, minute(1)),
        *[(poll(2), s, minute(2)) for s in (SYMBOL, *CALLS)],
    ]
    assert polls(rig) == [(poll(i), s) for i in range(3) for s in (SYMBOL, *CALLS)]


def test_an_option_bar_published_after_the_poll_goes_first_in_the_next_minute(
    tmp_path: Path,
) -> None:
    """NH가 B016C750의 10:00 봉을 조회 뒤(마감 30초 뒤)에야 올렸다. 버리지 않고 다음 분 묶음에
    끝난 시각 순서로 넣는다. 백테스트와 이벤트 순서가 어긋나는 경우다."""
    rig = option_rig(tmp_path)
    fed = record(rig)
    publish(rig, SYMBOL, range(2))
    publish(rig, C750, range(1), timedelta(seconds=30))
    publish(rig, C750, range(1, 2))

    run_id = run(rig, option_approval(), minute(2) + timedelta(seconds=30))

    assert rig.row(run_id).state == "running"
    assert fed == [
        (poll(0), SYMBOL, minute(0)),
        (poll(1), C750, minute(0)),
        (poll(1), SYMBOL, minute(1)),
        (poll(1), C750, minute(1)),
    ]


def test_futures_silence_still_stops_an_option_run_with_stale_feed(tmp_path: Path) -> None:
    """옵션 봉이 분마다 와도 선물 봉이 장중 3분 연달아 없으면 멈춘다(선물만 전략과 같은 시각)."""
    rig = option_rig(tmp_path)
    fed = record(rig)
    publish(rig, SYMBOL, range(2))
    publish(rig, C750, range(6))

    run_id = run(rig, option_approval(), minute(6))

    row = rig.row(run_id)
    assert (row.state, row.reason) == ("stopped", "stale_feed")
    assert row.stopped_at == poll(4, seconds=20)
    assert [(s, at) for _, s, at in fed] == [
        (SYMBOL, minute(0)),
        (C750, minute(0)),
        (SYMBOL, minute(1)),
        (C750, minute(1)),
        (C750, minute(2)),
        (C750, minute(3)),
        (C750, minute(4)),
    ]


@pytest.mark.parametrize("with_options", [False, True], ids=["futures_only", "options"])
def test_the_futures_are_polled_on_the_m4b_schedule_and_each_option_once_after(
    tmp_path: Path, with_options: bool
) -> None:
    """선물 10:00 봉이 마감 7초 뒤에 올라온다. 선물은 마감 3초 뒤부터 2초마다(M4b 규칙 그대로),
    옵션은 선물 봉을 받은 뒤 한 번씩이다. 선물 전략의 조회는 옵션이 생기기 전과 같다."""
    rig = option_rig(tmp_path)
    publish(rig, SYMBOL, range(1), timedelta(seconds=7))
    payload = option_approval() if with_options else approval(MINUTE, scope())

    run(rig, payload, minute(1) + timedelta(seconds=30))

    futures = [(poll(0, s), SYMBOL) for s in (3, 5, 7)]
    options = [(poll(0, 7), s) for s in CALLS] if with_options else []
    assert polls(rig) == futures + options


def test_warm_up_feeds_option_bars_in_feed_order_and_an_option_without_bars_is_fine(
    tmp_path: Path,
) -> None:
    """데우기에 옵션 종목의 최근 봉(흐름 종목과 같은 기간)을 백테스트 순서로 넣는다. B016C752는 봉이
    하나도 없어도 켠다. 켠 뒤에는 데운 봉을 다시 넣지 않는다."""
    rig = option_rig(tmp_path)
    fed = record(rig)
    monday = (T0 - timedelta(days=1)).replace(hour=9)
    rig.exchange.publish(SYMBOL, flat_bar(monday, "779.00"), timedelta(0))
    rig.exchange.publish(C750, flat_bar(monday, "4.00"), timedelta(0))
    rig.exchange.publish(C750, flat_bar(minute(-2), "4.10"), timedelta(0))
    rig.exchange.publish(SYMBOL, flat_bar(minute(-1), "780.00"), timedelta(0))
    rig.exchange.publish(C755, flat_bar(minute(-1), "2.10"), timedelta(0))
    publish(rig, SYMBOL, range(1))
    publish(rig, C750, range(1))

    run_id = run(rig, option_approval(), minute(1) + timedelta(seconds=30))

    assert rig.row(run_id).state == "running"
    assert fed == [
        (T0, SYMBOL, monday),
        (T0, C750, monday),
        (T0, C750, minute(-2)),
        (T0, SYMBOL, minute(-1)),
        (T0, C755, minute(-1)),
        (poll(0), SYMBOL, minute(0)),
        (poll(0), C750, minute(0)),
    ]
    warm = [p["sym"] for at, _, path, p in rig.exchange.requests if at == T0 and "chart" in path]
    assert warm == [SYMBOL, *CALLS]
    assert rig.exchange.order_requests() == []


def test_an_option_run_with_daily_futures_still_gets_option_minutes(tmp_path: Path) -> None:
    """흐름 종목이 일봉뿐이어도 옵션 1분봉은 분마다 받는다(기다릴 선물 1분봉이 없어 마감 3초 뒤)."""
    rig = option_rig(tmp_path)
    fed = record(rig)
    publish(rig, C755, range(2))
    daily: Streams = {SYMBOL: frozenset({"day"})}

    run_id = run(rig, option_approval(streams=daily), minute(2) + timedelta(seconds=30))

    assert rig.row(run_id).state == "running"
    assert fed == [(poll(0), C755, minute(0)), (poll(1), C755, minute(1))]
    assert polls(rig) == [(poll(i), s) for i in range(2) for s in CALLS]
