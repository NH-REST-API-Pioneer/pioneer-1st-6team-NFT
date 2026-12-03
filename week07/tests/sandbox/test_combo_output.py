"""출력의 묶음 표시 검사(M7a): 같은 combo 값은 옵션 종목의 지정가 목표 꼭 둘에만."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from nh_mcp.domain import ContractInfo, SandboxJob, SymbolTerms, Target, TickBand
from nh_mcp.sandbox.wire import BadOutput, output_from_wire, output_to_wire

from .wire import FUTURE, SYMBOL, TERMS, job

C750, C755, C760 = "B016C750", "B016C755", "B016C760"
LADDER = (TickBand(Decimal(0), Decimal("0.01")), TickBand(Decimal(10), Decimal("0.05")))
OPTION_TERMS = SymbolTerms(LADDER, Decimal("250000"), Decimal(0))


def call(strike: str) -> ContractInfo:
    return ContractInfo("call", date(2026, 12, 10), Decimal(strike), Decimal("250000"), "KOSPI")


def option_job() -> SandboxJob:
    """선물 A와 콜 셋을 선언한 일."""
    symbols = (SYMBOL, C750, C755, C760)
    return replace(
        job("def on_event(event, ctx):\n    return None\n"),
        streams={s: frozenset({"minute"}) for s in symbols},
        terms={**TERMS, C750: OPTION_TERMS, C755: OPTION_TERMS, C760: OPTION_TERMS},
        contracts={SYMBOL: FUTURE, C750: call("750"), C755: call("755"), C760: call("760")},
        max_position=2,
    )


def leg(position: int, price: str | None, combo: object = "bull") -> dict[str, object]:
    return {"position": position, "price": price, "combo": combo}


def test_two_option_limits_with_the_same_combo_pass_and_round_trip() -> None:
    raw = {C750: leg(1, "4.10"), C760: leg(-1, "1.20"), SYMBOL: {"position": 1}}

    output = output_from_wire(raw, option_job())

    assert output == {
        C750: Target(1, Decimal("4.10"), "bull"),
        C760: Target(-1, Decimal("1.20"), "bull"),
        SYMBOL: Target(1),
    }
    assert output_from_wire(output_to_wire(output), option_job()) == output


def test_two_combos_in_one_output_pass() -> None:
    raw = {C750: leg(1, "4.10", "a"), C755: leg(-1, "2.50", "a"), C760: {"position": 1}}

    output = output_from_wire(raw, option_job())

    assert output is not None and output[C760] == Target(1)


def test_a_null_combo_is_no_combo() -> None:
    assert output_from_wire({C750: leg(1, "4.10", None)}, option_job()) == {
        C750: Target(1, Decimal("4.10"))
    }


def test_a_target_without_combo_keeps_its_old_wire_shape() -> None:
    assert output_to_wire({SYMBOL: Target(1)}) == {SYMBOL: {"position": 1, "price": None}}


@pytest.mark.parametrize(
    "raw",
    [
        {C750: leg(1, "4.10")},  # 한 목표뿐
        {C750: leg(1, "4.10"), C755: leg(-1, "2.50"), C760: leg(-1, "1.20")},  # 셋
        {C750: leg(1, "4.10"), SYMBOL: leg(-1, "750.00")},  # 선물 다리
        {C750: leg(1, "4.10"), C760: leg(-1, None)},  # 시장가 다리
        {C750: {"position": 1, "combo": "bull"}, C760: leg(-1, "1.20")},  # 가격 없음
        {C750: leg(1, "4.10", "a"), C760: leg(-1, "1.20", "b")},  # 표시가 다름
    ],
    ids=["one", "three", "futures_leg", "market_leg", "no_price_key", "different_labels"],
)
def test_a_combo_that_is_not_two_option_limits_is_refused(raw: dict[str, object]) -> None:
    with pytest.raises(BadOutput):
        output_from_wire(raw, option_job())


@pytest.mark.parametrize("label", ["", "x" * 33, "a b", "묶음", 1, True, ["bull"]])
def test_a_combo_label_must_be_a_short_plain_name(label: object) -> None:
    with pytest.raises(BadOutput):
        output_from_wire({C750: leg(1, "4.10", label), C760: leg(-1, "1.20", label)}, option_job())


def test_an_unknown_target_key_is_still_refused() -> None:
    with pytest.raises(BadOutput):
        output_from_wire({C750: {"position": 1, "price": "4.10", "leg": 1}}, option_job())
