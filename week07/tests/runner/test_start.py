"""켜기: 승인받은 것만, 실행할 종목이 비어 있을 때만, 계좌를 알 때만 켠다.

켜다 실패하면 멈춤으로 남는다."""

import asyncio
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from nh_mcp.domain import (
    BarEvent,
    ContractInfo,
    OptionSet,
    SessionFailed,
    Streams,
    Target,
    TickBand,
)
from nh_mcp.services.runs import StartRefused
from nh_mcp.store import strategy_runs

from .rig import API, CODE, KEY_A, SYMBOL, T0, Placed, Rig, approval, flat_bar, held, scope
from .scripts import CALLS, EXPIRY, LOW_CALLS, MINUTE, option_approval, option_rig

MARCH = "A0173000"  # 코스피200 F 202703. 옵션 전략 둘이 서로 다른 흐름 종목을 쓸 때.


def refused(rig: Rig, payload: str | None = None, code: str = CODE) -> StartRefused:
    async def scenario() -> None:
        await rig.runner.start(rig.user, payload or approval(MINUTE, scope()), code, None)

    with pytest.raises(StartRefused) as caught:
        asyncio.run(scenario())
    return caught.value


def nothing_started(rig: Rig) -> bool:
    return strategy_runs.list_for(rig.conn, rig.user) == [] and rig.sessions.opened == []


def test_the_session_gets_the_master_contract_of_each_symbol(tmp_path: Path) -> None:
    """전략은 켠 뒤에도 백테스트와 같은 ctx.contracts를 본다(마스터의 값, 기초자산 이름 "KOSPI")."""
    rig = Rig(tmp_path)

    async def scenario() -> None:
        await rig.runner.start(rig.user, approval(MINUTE, scope()), CODE, None)
        await rig.runner.shutdown()

    asyncio.run(scenario())

    [job] = rig.sessions.opened
    future = ContractInfo("future", date(2026, 12, 10), None, Decimal("250000"), "KOSPI")
    assert job.contracts == {SYMBOL: future}


def test_refuses_when_the_account_holds_a_position_in_the_symbol(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.exchange.positions[(KEY_A, SYMBOL)] = 1

    error = refused(rig)

    assert error.rule == "account_not_flat"
    assert nothing_started(rig)
    assert rig.exchange.order_requests() == []


def test_refuses_when_the_account_has_an_open_order_in_the_symbol(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    waiting = Placed(KEY_A, "0000000001", SYMBOL, "buy", "limit", 1, Decimal("770.00"), T0)
    rig.exchange.placed.append(waiting)

    error = refused(rig)

    assert error.rule == "account_not_flat"
    assert nothing_started(rig)


def test_refuses_when_the_account_cannot_be_read(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.exchange.down_paths.add(API + "open-interest")

    error = refused(rig)

    assert error.rule == "account_unknown"
    assert nothing_started(rig)


def test_refuses_code_or_model_other_than_the_approved_one(tmp_path: Path) -> None:
    rig = Rig(tmp_path)

    assert refused(rig, code=CODE + "\n# 바꿈\n").rule == "not_approved_code"

    async def with_model() -> None:
        await rig.runner.start(rig.user, approval(MINUTE, scope()), CODE, b"model")

    with pytest.raises(StartRefused) as caught:
        asyncio.run(with_model())
    assert caught.value.rule == "not_approved_model"
    assert refused(rig, payload='{"market": "domestic"}').rule == "invalid_approval"
    assert nothing_started(rig)


def test_a_strategy_that_fails_to_open_is_left_stopped(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.sessions.open_failure = SessionFailed("invalid_code", "on_event 함수가 없습니다")

    error = refused(rig)

    assert error.rule == "sandbox_failed"
    [row] = strategy_runs.list_for(rig.conn, rig.user)
    assert (row.state, row.reason) == ("stopped", "sandbox_failed")
    assert rig.sessions.closed == []


def test_invalid_output_during_warm_up_stops_the_run_and_closes_the_session(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path, strategy=lambda _e, _p: {SYMBOL: Target(5)})
    rig.exchange.publish(SYMBOL, flat_bar(T0 - timedelta(minutes=1), "780.00"), timedelta(0))

    error = refused(rig)

    assert error.rule == "invalid_output"
    [row] = strategy_runs.list_for(rig.conn, rig.user)
    assert (row.state, row.reason, row.session_id) == ("stopped", "invalid_output", None)
    assert len(rig.sessions.closed) == 1
    assert [type(e) for e in rig.sessions.fed] == [BarEvent]
    assert rig.exchange.order_requests() == []
    assert held(rig) == 0


# ---- 옵션 전략(M7b) -----------------------------------------------------------


def test_an_option_run_picks_its_range_at_start_and_declares_the_options_to_the_session(
    tmp_path: Path,
) -> None:
    """범위를 켤 때 마스터에서 다시 고른다. 고른 옵션은 1분봉 흐름으로 세션에 선언되고 종목 정보·
    가격대별 틱이 간다. 데우기는 옵션 종목의 1분봉도 받는다."""
    rig = option_rig(tmp_path)

    async def scenario() -> str:
        run_id = await rig.runner.start(rig.user, option_approval(), CODE, None)
        await rig.runner.shutdown()
        return run_id

    run_id = asyncio.run(scenario())

    run = rig.row(run_id).run
    assert (run.options, run.option_symbols) == (LOW_CALLS, frozenset(CALLS))
    assert run.symbols == {SYMBOL, *CALLS}
    [job] = rig.sessions.opened
    assert job.streams == {SYMBOL: frozenset({"minute"})} | dict.fromkeys(
        CALLS, frozenset({"minute"})
    )
    call = ContractInfo("call", EXPIRY, Decimal("752.50"), Decimal("250000"), "KOSPI")
    assert job.contracts["B016C752"] == call
    assert set(job.contracts) == set(job.terms) == {SYMBOL, *CALLS}
    ladder = (TickBand(Decimal(0), Decimal("0.01")), TickBand(Decimal(10), Decimal("0.05")))
    assert job.terms["B016C750"].ticks == ladder
    assert {c["sym"] for c in rig.exchange.calls("chart-minute")} == {SYMBOL, *CALLS}


@pytest.mark.parametrize("waiting", [False, True], ids=["position", "open_order"])
def test_refuses_when_the_account_has_a_position_or_order_in_a_picked_option(
    tmp_path: Path, waiting: bool
) -> None:
    rig = option_rig(tmp_path)
    if waiting:
        order = Placed(KEY_A, "0000000001", "B016C755", "buy", "limit", 1, Decimal("4.10"), T0)
        rig.exchange.placed.append(order)
    else:
        rig.exchange.positions[(KEY_A, "B016C755")] = -1

    error = refused(rig, option_approval())

    assert error.rule == "account_not_flat"
    assert "B016C755" in error.message
    assert nothing_started(rig)


def test_two_runs_whose_picked_options_overlap_cannot_both_run(tmp_path: Path) -> None:
    """흐름 종목이 달라도 고른 옵션 종목이 하나라도 겹치면 둘째는 켜지 않는다."""
    rig = option_rig(tmp_path)
    higher = OptionSet(EXPIRY, (Decimal("755"), Decimal("760")), frozenset({"call"}))

    async def scenario() -> tuple[str, StartRefused]:
        first = await rig.runner.start(rig.user, option_approval(), CODE, None)
        march: Streams = {MARCH: frozenset({"minute"})}
        try:
            await rig.runner.start(rig.user, option_approval(higher, march), CODE, None)
        except StartRefused as exc:
            return first, exc
        finally:
            await rig.runner.shutdown()
        raise AssertionError("둘째 실행이 켜졌다")

    first, error = asyncio.run(scenario())

    assert error.rule == "symbol_in_use"
    assert f"B016C755(run_id {first})" in error.message
    assert [r.run.run_id for r in strategy_runs.list_for(rig.conn, rig.user)] == [first]
    assert len(rig.sessions.opened) == 1


def test_an_option_run_is_refused_at_start_when_the_options_switch_is_off(tmp_path: Path) -> None:
    rig = option_rig(tmp_path)
    rig.conn.execute("DELETE FROM user_features WHERE feature = 'options'")

    error = refused(rig, option_approval())

    assert error.rule == "options_off"
    assert nothing_started(rig)


def test_an_option_range_with_nothing_listed_at_start_is_refused(tmp_path: Path) -> None:
    rig = option_rig(tmp_path)
    nothing = OptionSet(EXPIRY, (Decimal("1"), Decimal("2")), frozenset({"call"}))

    error = refused(rig, option_approval(nothing))

    assert error.rule == "option_range"
    assert "strategy.options" in error.message
    assert nothing_started(rig)
