"""격리 테스트가 함께 쓰는 일 만들기. 한 종목 A의 1분봉 실행이다."""

from datetime import date, datetime, timedelta
from decimal import Decimal

from nh_mcp.domain import (
    KST,
    BarEvent,
    Candle,
    ContractInfo,
    JsonValue,
    MarketEvent,
    SandboxJob,
    SymbolTerms,
    TickBand,
)

SYMBOL = "A"
TICK = Decimal("0.05")
TERMS = {SYMBOL: SymbolTerms((TickBand(Decimal(0), TICK),), Decimal("250000"), Decimal("0"))}
# 코스피200 F 202612와 같은 종목 정보(마스터의 기초자산 이름은 "KOSPI").
FUTURE = ContractInfo("future", date(2026, 12, 10), None, Decimal("250000"), "KOSPI")
CONTRACTS = {SYMBOL: FUTURE}


def futures(*symbols: str) -> dict[str, ContractInfo]:
    """종목마다 같은 선물 종목 정보."""
    return dict.fromkeys(symbols, FUTURE)


T0 = datetime(2026, 11, 2, 9, 0, tzinfo=KST)


def bars(n: int) -> list[MarketEvent]:
    """A의 1분봉 n개. 가격은 350~356을 돈다."""
    out: list[MarketEvent] = []
    for i in range(n):
        price = Decimal(350 + i % 7)
        candle = Candle(T0 + timedelta(minutes=i), price, price, price, price, 10 + i)
        out.append(BarEvent(SYMBOL, "minute", candle))
    return out


def job(
    code: str,
    events: list[MarketEvent] | None = None,
    params: dict[str, JsonValue] | None = None,
    max_position: int = 1,
) -> SandboxJob:
    """A의 1분봉 실행. 이벤트를 주지 않으면 봉 3개."""
    return SandboxJob(
        code=code,
        params=params or {},
        streams={SYMBOL: frozenset({"minute"})},
        max_position=max_position,
        terms=TERMS,
        contracts=CONTRACTS,
        events=bars(3) if events is None else events,
    )
