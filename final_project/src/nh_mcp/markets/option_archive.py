"""코스피200 월물 옵션 한 만기의 1분봉·일봉을 파일로 떠 둔다. 조회만 한다.

만기 지난 종목은 NH가 시세·차트를 비워서 준다(2026-11-26 측정). 그래서 만기일 장 마감(15:45)
뒤 그날 안에 사람이 한 번 돌린다. 대상은 종목 마스터에서 그 만기의 코스피200 월물 콜·풋 전부와
같은 만기의 코스피200 선물이고, 기간은 만기 120일 전부터 만기일까지다.

실행(final_project 폴더에서):
    uv run --env-file .env python -m nh_mcp.markets.option_archive --expiry 2026-12-10

결과는 `data/option-archive/<만기일>/<종목코드>.json`이다. 다시 돌리면 같은 파일을 덮어쓴다.
응답을 받지 못한 조회는 세 번까지 다시 묻는다. 그래도 안 되면 그 종목을 실패로 적고 다음으로 간다.
"""

import argparse
import asyncio
import contextlib
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from nh_mcp.domain import Candle, Contract, JsonValue
from nh_mcp.markets.domestic import CandleSeries, JsonObject, fetch_candles
from nh_mcp.markets.domestic_master import DomesticMaster
from nh_mcp.markets.options import MONTHLY
from nh_mcp.nh.client import Credentials, NHClient, NHError, NoResponse
from nh_mcp.nh.limits import grade_of

ARCHIVE = Path(__file__).resolve().parents[3] / "data" / "option-archive"
LOOKBACK = timedelta(days=120)
# 응답을 받지 못한 조회를 다시 묻는 횟수. 조회는 다시 보내도 아무것도 바뀌지 않는다.
RETRIES = 3
# 동시에 받는 종목 수. 초당 호출 수는 NHClient의 제한기가 지킨다.
WORKERS = 4
# 기간 안 봉을 모두 받는다. 1분봉은 하루 약 411봉이라 120일이면 이보다 훨씬 적다.
ALL_BARS = 100_000
KINDS = ("call", "put", "future")
PROGRESS_EVERY = 100


class NoTargets(Exception):
    """그 만기의 코스피200 월물 옵션이 종목 마스터에 없다."""


class QueryOnly:
    """주문 등급 API는 보내지 않고, 응답을 받지 못한 조회는 세 번까지 다시 묻는 NH 호출."""

    def __init__(self, client: NHClient) -> None:
        self._client = client

    async def post(self, path: str, payload: Mapping[str, JsonValue]) -> JsonObject:
        if grade_of(path) == "order":
            raise ValueError(f"주문 API는 부르지 않습니다: {path}")
        for _ in range(RETRIES):
            with contextlib.suppress(NoResponse):
                return await self._client.post(path, payload)
        return await self._client.post(path, payload)


@dataclass(frozen=True)
class Bars:
    minute: CandleSeries
    day: CandleSeries


@dataclass(frozen=True)
class Summary:
    symbols: int
    no_minute_bars: list[str]
    failed: list[str]
    # 기간 앞쪽까지 다 받지 못한 종목(NH가 더 과거를 주지 않았거나 요청 상한에 닿음).
    incomplete: list[str]


def targets(contracts: list[Contract], expiry: date) -> list[Contract]:
    """그 만기의 코스피200 월물 콜·풋 전부와 같은 만기의 코스피200 선물, 종목코드 순."""
    return sorted(
        (
            c
            for c in contracts
            if c.underlying == MONTHLY and c.expiry == expiry and c.kind in KINDS
        ),
        key=lambda c: c.symbol,
    )


def _plain(value: Decimal) -> str:
    return format(value, "f")


def _bar(candle: Candle) -> JsonValue:
    return {
        "at": candle.at.isoformat(),
        "open": _plain(candle.open),
        "high": _plain(candle.high),
        "low": _plain(candle.low),
        "close": _plain(candle.close),
        "volume": candle.volume,
    }


def document(contract: Contract, bars: Bars) -> JsonValue:
    return {
        "symbol": contract.symbol,
        "name": contract.name,
        "kind": contract.kind,
        "underlying": contract.underlying,
        "expiry": contract.expiry.isoformat(),
        "strike": None if contract.strike is None else _plain(contract.strike),
        "multiplier": _plain(contract.multiplier),
        "complete": {"minute": bars.minute.complete, "day": bars.day.complete},
        "minute": [_bar(c) for c in bars.minute.candles],
        "day": [_bar(c) for c in bars.day.candles],
    }


def _write(folder: Path, symbol: str, data: JsonValue) -> None:
    """임시 파일에 다 쓴 뒤 이름을 바꾼다. 중간에 멈춰도 반쯤 쓴 파일이 남지 않는다."""
    target = folder / f"{symbol}.json"
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(target)


async def archive(client: NHClient, master: DomesticMaster, expiry: date, root: Path) -> Summary:
    """그 만기의 대상 종목마다 분봉·일봉을 받아 `root/<만기일>/<종목코드>.json`에 쓴다."""
    chosen = targets(await master.contracts(), expiry)
    if not any(c.kind != "future" for c in chosen):
        raise NoTargets(f"{expiry} 만기 코스피200 월물 옵션이 종목 마스터에 없습니다.")
    folder = root / expiry.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    # 토큰을 먼저 받는다. 동시에 시작한 종목들이 저마다 토큰을 받지 않게.
    await client.check_credentials()
    poster = QueryOnly(client)
    period = (expiry - LOOKBACK, expiry)
    gate = asyncio.Semaphore(WORKERS)
    done = 0

    async def one(contract: Contract) -> Bars | None:
        nonlocal done
        async with gate:
            try:
                bars = Bars(
                    minute=await fetch_candles(poster, contract.symbol, "minute", period, ALL_BARS),
                    day=await fetch_candles(poster, contract.symbol, "day", period, ALL_BARS),
                )
            except NHError as error:
                # NH 오류 메시지에는 키·토큰이 들어가지 않는다(nh/client.py).
                print(f"{contract.symbol} 실패: {error}", flush=True)
                bars = None
            else:
                _write(folder, contract.symbol, document(contract, bars))
        done += 1
        if done % PROGRESS_EVERY == 0:
            print(f"{done}/{len(chosen)}", flush=True)
        return bars

    got = list(zip(chosen, await asyncio.gather(*(one(c) for c in chosen)), strict=True))
    saved = [(c.symbol, b) for c, b in got if b is not None]
    return Summary(
        symbols=len(chosen),
        no_minute_bars=[s for s, b in saved if not b.minute.candles],
        failed=[c.symbol for c, b in got if b is None],
        incomplete=[s for s, b in saved if not (b.minute.complete and b.day.complete)],
    )


def report(summary: Summary, seconds: int, folder: Path) -> str:
    def listed(title: str, symbols: list[str]) -> str:
        return f"{title} {len(symbols)}개" + (f": {', '.join(symbols)}" if symbols else "")

    return "\n".join(
        [
            f"종목 {summary.symbols}개, 걸린 시간 {seconds}초, 저장한 곳 {folder}",
            listed("분봉이 0개인 종목", summary.no_minute_bars),
            listed("실패한 종목", summary.failed),
            listed("기간 앞쪽까지 다 받지 못한 종목", summary.incomplete),
        ]
    )


async def _run(expiry: date) -> Summary:
    key = os.environ["NH_DEV_DOMESTIC_APP_KEY"]
    secret = os.environ["NH_DEV_DOMESTIC_APP_SECRET"]

    def clock() -> datetime:
        return datetime.now(UTC)

    client = NHClient(Credentials(key, secret), clock)
    try:
        return await archive(client, DomesticMaster(clock), expiry, ARCHIVE)
    finally:
        await client.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description="코스피200 월물 옵션 분봉·일봉 떠 두기(조회만)")
    parser.add_argument("--expiry", required=True, type=date.fromisoformat, help="예 2026-12-10")
    expiry: date = parser.parse_args().expiry
    started = time.monotonic()
    summary = asyncio.run(_run(expiry))
    print(report(summary, round(time.monotonic() - started), ARCHIVE / expiry.isoformat()))
    if summary.failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
