"""묶음 출력이 실제 컨테이너를 지나, 실행기 쪽 체결 계산(대화 안)과 서버 쪽 체결 계산(다시 셈)에서
같은 결과를 낸다(M7a). 실제 Docker로 돈다.

실행기 쪽 체결은 전략이 받은 체결 이벤트로 확인한다(다르면 전략이 예외를 낸다). 서버 쪽은 같은
출력으로 다시 센 결과다. 두 쪽의 체결 수가 다르면 출력 줄 수가 맞지 않아 다시 셈이 실패한다.
"""

import asyncio
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from nh_mcp.domain import (
    BarEvent,
    Candle,
    ContractInfo,
    MarketEvent,
    SandboxJob,
    SymbolTerms,
    Target,
    TickBand,
)
from nh_mcp.sandbox.container import run_in_container
from nh_mcp.strategies.backtest import ComboCounts, simulate_events

from .wire import FUTURE, SYMBOL, T0, TERMS, job

pytestmark = pytest.mark.docker

C750, C760 = "B016C750", "B016C760"
LADDER = (TickBand(Decimal(0), Decimal("0.01")), TickBand(Decimal(10), Decimal("0.05")))
OPTION_TERMS = SymbolTerms(LADDER, Decimal("250000"), Decimal(0))


def call(strike: str) -> ContractInfo:
    return ContractInfo("call", date(2026, 12, 10), Decimal(strike), Decimal("250000"), "KOSPI")


# 선물 첫 봉에서 750 콜 4.10 매수 · 760 콜 1.20 매도 묶음을 낸다. 체결 이벤트 둘을 받으면 값과
# ctx.positions를 확인하고, 다르면 본 것을 예외로 알린다.
CODE = f"""
EXPECTED = [
    ("{C750}", "2026-11-02T09:02:00+09:00", "buy", 1, "4.10"),
    ("{C760}", "2026-11-02T09:04:00+09:00", "sell", 1, "1.20"),
]
SEEN = []

def on_event(event, ctx):
    if event["type"] == "fill":
        SEEN.append((event["symbol"], event["at"], event["side"], event["qty"], event["price"]))
        held = (ctx.positions["{C750}"], ctx.positions["{C760}"])
        if len(SEEN) == 2 and (SEEN != EXPECTED or held != (1, -1)):
            raise ValueError(repr((SEEN, held)))
        return None
    if event["symbol"] == "{SYMBOL}" and not ctx.history("{SYMBOL}", "minute"):
        return {{
            "{C750}": {{"position": 1, "price": "4.10", "combo": "bull"}},
            "{C760}": {{"position": -1, "price": "1.20", "combo": "bull"}},
        }}
    return None
"""


def bar(symbol: str, minute: int, ohlc: str) -> BarEvent:
    o, h, low, c = (Decimal(v) for v in ohlc.split())
    return BarEvent(symbol, "minute", Candle(T0 + timedelta(minutes=minute), o, h, low, c, 1))


# 넣는 순서(봉이 끝난 시각 순). 750 콜은 09:02에 넘어서고, 760 콜은 09:03에 닿기만 하고 09:04에
# 넘어선다.
EVENTS: list[MarketEvent] = [
    bar(SYMBOL, 0, "750 750 750 750"),
    bar(C750, 2, "4.20 4.20 4.05 4.15"),
    bar(C760, 3, "1.15 1.20 1.10 1.15"),
    bar(C760, 4, "1.20 1.25 1.20 1.22"),
    bar(SYMBOL, 5, "751 751 751 751"),
]
BULL = {C750: Target(1, Decimal("4.10"), "bull"), C760: Target(-1, Decimal("1.20"), "bull")}


def combo_job() -> SandboxJob:
    minute = frozenset({"minute"})
    return replace(
        job(CODE, EVENTS),
        streams={SYMBOL: minute, C750: minute, C760: minute},
        terms={**TERMS, C750: OPTION_TERMS, C760: OPTION_TERMS},
        contracts={SYMBOL: FUTURE, C750: call("750"), C760: call("760")},
    )


def test_executor_and_server_agree_on_a_combo_and_repeat_it(sandbox_image: str) -> None:
    work = combo_job()

    replies = [
        asyncio.run(run_in_container(work, sandbox_image, wall_seconds=8.0)) for _ in range(2)
    ]

    first, second = replies
    assert first.status == "ok", first
    # 봉 다섯 개와, 760 콜 09:04 봉 앞에 넣은 체결 이벤트 둘에 출력이 하나씩이다.
    assert first.outputs == [BULL, None, None, None, None, None, None]
    report = simulate_events(work.events, first.outputs, work.terms, work.contracts)
    assert [(f.symbol, f.side, f.entry_price) for f in report.open_positions] == [
        (C750, "buy", Decimal("4.10")),
        (C760, "sell", Decimal("1.20")),
    ]
    assert report.options is not None
    assert report.options.combo == ComboCounts(outputs=1, filled=1, unfilled=0, rejected=0)
    # 같은 입력이면 같은 결과다.
    assert second == first
    assert simulate_events(work.events, second.outputs, work.terms, work.contracts) == report
