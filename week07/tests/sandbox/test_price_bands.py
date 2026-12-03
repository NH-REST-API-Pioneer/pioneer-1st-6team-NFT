"""가격대별 틱(코스피200옵션: 10 미만 0.01, 10 이상 0.05)으로 보는 출력 가격 검사."""

import asyncio
from dataclasses import replace
from decimal import Decimal

import pytest

from nh_mcp.domain import SandboxJob, SymbolTerms, Target, TickBand
from nh_mcp.sandbox.container import run_in_container
from nh_mcp.sandbox.wire import BadOutput, output_from_wire

from .wire import SYMBOL, job

LADDER = (TickBand(Decimal(0), Decimal("0.01")), TickBand(Decimal(10), Decimal("0.05")))
TERMS = {SYMBOL: SymbolTerms(LADDER, Decimal("250000"), Decimal(0))}


def option_job(code: str = "def on_event(event, ctx):\n    return None\n") -> SandboxJob:
    return replace(job(code), terms=TERMS)


@pytest.mark.parametrize("price", ["0.01", "9.99", "10.00", "10.05", "12.35"])
def test_a_price_on_its_bands_tick_passes(price: str) -> None:
    output = output_from_wire({SYMBOL: {"position": 1, "price": price}}, option_job())
    assert output == {SYMBOL: Target(1, Decimal(price))}


@pytest.mark.parametrize("price", ["10.01", "10.04", "9.995", "0.005"])
def test_a_price_off_its_bands_tick_is_refused(price: str) -> None:
    with pytest.raises(BadOutput):
        output_from_wire({SYMBOL: {"position": 1, "price": price}}, option_job())


@pytest.mark.docker
def test_off_band_target_is_invalid_output_in_the_real_container(sandbox_image: str) -> None:
    """9.99와 10.05는 받고, 세 번째 봉(index 2)에서 낸 10.01에서 멈춘다."""
    code = (
        "def on_event(event, ctx):\n"
        "    prices = ['9.99', '10.05', '10.01']\n"
        "    return {'A': {'position': 1, 'price': prices[len(ctx.history('A', 'minute'))]}}\n"
    )
    reply = asyncio.run(run_in_container(option_job(code), sandbox_image, wall_seconds=8.0))
    assert (reply.status, reply.index) == ("invalid_output", 2), reply
    assert reply.detail == '{"A": {"position": 1, "price": "10.01"}}'
