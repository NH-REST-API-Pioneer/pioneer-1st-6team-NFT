"""실행기 테스트가 같이 쓰는 대본: 봉마다 목표를 내는 전략, 봉 올리기, 켜고 돌리기, 옵션 전략."""

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from fakes import options_on

from nh_mcp.domain import (
    BarEvent,
    OptionScope,
    OptionSet,
    Output,
    StrategyEvent,
    StrategyScope,
    Streams,
    Target,
)

from .rig import CODE, SYMBOL, T0, Rig, Strategy, approval, flat_bar, scope

MINUTE: Streams = {SYMBOL: frozenset({"minute"})}
TICK: Streams = {SYMBOL: frozenset({"tick"})}

OPTION_MASTER = Path(__file__).resolve().parents[1] / "fixtures" / "master" / "kospi200_options.mst"
EXPIRY = date(2026, 12, 10)
CALLS = ["B016C750", "B016C752", "B016C755"]
LOW_CALLS = OptionSet(EXPIRY, (Decimal("750"), Decimal("755")), frozenset({"call"}))


def option_rig(tmp_path: Path) -> Rig:
    """마스터에 2026-12물 옵션이 있고 "옵션"을 켠 사용자."""
    rig = Rig(tmp_path)
    rig.master.extra["fut_opt"] = OPTION_MASTER.read_text(encoding="utf-8")
    options_on(rig.conn, rig.user)
    return rig


def option_approval(options: OptionSet = LOW_CALLS, streams: Streams = MINUTE) -> str:
    run_scope = scope(on_expiry="liquidate", options=OptionScope(False, Decimal("500000")))
    return approval(streams, run_scope, options=options)


def by_minute(targets: Mapping[int, Target], start: datetime = T0) -> Strategy:
    """start부터 몇 번째 1분봉인지에 따라 정해 둔 목표를 낸다. 체결·다른 이벤트에는 None."""

    def strategy(event: StrategyEvent, _positions: dict[str, int]) -> Output:
        if not isinstance(event, BarEvent) or event.interval != "minute":
            return None
        index = int((event.bar.at - start).total_seconds() // 60)
        target = targets.get(index)
        return None if target is None else {SYMBOL: target}

    return strategy


def publish_minutes(
    rig: Rig, closes: list[str], start: datetime = T0, delay: timedelta = timedelta(seconds=2)
) -> None:
    for i, close in enumerate(closes):
        rig.exchange.publish(SYMBOL, flat_bar(start + timedelta(minutes=i), close), delay)


async def start(rig: Rig, streams: Streams = MINUTE, run_scope: StrategyScope | None = None) -> str:
    return await rig.runner.start(rig.user, approval(streams, run_scope or scope()), CODE, None)


def after_minute(index: int, start: datetime = T0) -> datetime:
    """index번째 1분봉을 받아 처리하고도 남는 시각(그 봉 마감 30초 뒤)."""
    return start + timedelta(minutes=index + 1, seconds=30)
