"""전략 코드가 보는 종목 정보(`ctx.contracts`, M7a). 실제 Docker로 돈다.

선언한 모든 종목(흐름의 선물과 옵션 종목 묶음에서 고른 옵션)에 문자열 값으로 들어간다. 백테스트
컨테이너와 띄워 두는 컨테이너가 같다.
"""

import asyncio
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from nh_mcp.domain import ContractInfo, SandboxJob, SymbolTerms, Target, TickBand
from nh_mcp.sandbox.container import run_in_container

from .resident import run_resident
from .wire import FUTURE, SYMBOL, TERMS, job

pytestmark = pytest.mark.docker

CALL = "B016C752"
CALL_INFO = ContractInfo("call", date(2026, 12, 10), Decimal("752.50"), Decimal("250000"), "KOSPI")
LADDER = (TickBand(Decimal(0), Decimal("0.01")), TickBand(Decimal(10), Decimal("0.05")))
SEEN = {
    SYMBOL: {
        "kind": "future",
        "expiry": "2026-12-10",
        "strike": None,
        "multiplier": "250000",
        "underlying": "KOSPI",
    },
    CALL: {
        "kind": "call",
        "expiry": "2026-12-10",
        "strike": "752.5",
        "multiplier": "250000",
        "underlying": "KOSPI",
    },
}
# init과 on_event 모두에서 본다. 다르면 본 값을 예외로 알리고, 같으면 콜 한 계약을 지정가로 산다.
CODE = f"""
EXPECTED = {SEEN!r}

def check(ctx):
    if ctx.contracts != EXPECTED:
        raise ValueError(repr(ctx.contracts))

def init(ctx):
    check(ctx)

def on_event(event, ctx):
    check(ctx)
    return {{"{CALL}": {{"position": 1, "price": "4.10"}}}}
"""
BUY = {CALL: Target(1, Decimal("4.10"))}


def option_job() -> SandboxJob:
    """선물 A의 1분봉 셋. 옵션 하나를 선언했지만 그 봉은 없어 체결은 나지 않는다."""
    return replace(
        job(CODE),
        streams={SYMBOL: frozenset({"minute"}), CALL: frozenset({"minute"})},
        terms={**TERMS, CALL: SymbolTerms(LADDER, Decimal("250000"), Decimal(0))},
        contracts={SYMBOL: FUTURE, CALL: CALL_INFO},
    )


def test_a_backtest_container_sees_the_contracts(sandbox_image: str) -> None:
    reply = asyncio.run(run_in_container(option_job(), sandbox_image, wall_seconds=8.0))

    assert reply.status == "ok", reply
    assert reply.outputs == [BUY, BUY, BUY]


def test_a_resident_session_sees_the_contracts(sandbox_image: str) -> None:
    reply = run_resident(option_job(), sandbox_image)

    assert reply.status == "ok", reply
    assert reply.outputs == [BUY, BUY, BUY]
