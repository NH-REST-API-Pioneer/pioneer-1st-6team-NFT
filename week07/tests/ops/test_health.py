"""상태 점검(`/healthz`): 5분 창의 셈, 30초 묶음, 로그인 없이 받는 답의 모양."""

import asyncio
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
from conftest import Serve
from fakes import Clock, FakeNH, World
from fastmcp import Client
from fastmcp.tools import ToolResult

from nh_mcp.nh.client import Credentials
from nh_mcp.ops.health import Check, ErrorWindow, Health, HealthCheck, ToolErrors
from nh_mcp.store import db, users

ONE_SECOND = timedelta(seconds=1)
FIVE_MINUTES = timedelta(minutes=5)
CACHE = timedelta(seconds=30)
NOTHING: frozenset[Check] = frozenset()
NH = frozenset({Check.NH})


def nh_calls(window: ErrorWindow, ok: int, failed: int) -> None:
    for _ in range(ok):
        window.nh_call(True)
    for _ in range(failed):
        window.nh_call(False)


@pytest.mark.parametrize(
    ("ok", "failed", "failing"),
    [
        (10, 10, NH),  # 20번에 절반 실패: 문턱
        (11, 9, NOTHING),  # 20번에 45%
        (0, 19, NOTHING),  # 모두 실패지만 19번
        (0, 20, NH),
    ],
)
def test_nh_fails_from_twenty_calls_at_half_failed(
    ok: int, failed: int, failing: frozenset[Check]
) -> None:
    window = ErrorWindow(Clock())

    nh_calls(window, ok, failed)

    assert window.failing() == failing


def test_nh_failures_leave_after_five_minutes() -> None:
    clock = Clock()
    window = ErrorWindow(clock)
    nh_calls(window, 0, 20)

    clock.now += FIVE_MINUTES - ONE_SECOND
    assert window.failing() == {Check.NH}
    clock.now += ONE_SECOND
    assert window.failing() == set()


def test_old_successes_do_not_dilute_new_failures() -> None:
    clock = Clock()
    window = ErrorWindow(clock)
    nh_calls(window, 100, 0)
    clock.now += FIVE_MINUTES

    nh_calls(window, 0, 20)

    assert window.failing() == {Check.NH}


def test_errors_fail_from_thirty_unavailable_answers_in_five_minutes() -> None:
    clock = Clock()
    window = ErrorWindow(clock)
    for _ in range(29):
        window.tool_unavailable()
    assert window.failing() == set()

    window.tool_unavailable()
    assert window.failing() == {Check.ERRORS}

    clock.now += FIVE_MINUTES
    assert window.failing() == set()


class Executor:
    """실행기 확인 흉내. 부른 횟수를 센다."""

    def __init__(self) -> None:
        self.alive = True
        self.calls = 0

    async def __call__(self) -> bool:
        self.calls += 1
        return self.alive


def test_dead_executor_stays_reported_for_the_cache_window_then_recovers() -> None:
    clock = Clock()
    executor = Executor()
    check = HealthCheck(db.connect(":memory:"), executor, ErrorWindow(clock), clock)

    async def scenario() -> list[Health]:
        executor.alive = False
        seen = [await check.health()]
        executor.alive = True
        clock.now += CACHE - ONE_SECOND
        seen.append(await check.health())
        clock.now += ONE_SECOND
        seen.append(await check.health())
        return seen

    assert asyncio.run(scenario()) == [
        Health(frozenset({Check.EXECUTOR})),
        Health(frozenset({Check.EXECUTOR})),
        Health(frozenset()),
    ]
    # 묶어 둔 동안은 실행기를 다시 부르지 않는다.
    assert executor.calls == 2


def test_concurrent_checks_call_the_executor_once() -> None:
    clock = Clock()
    executor = Executor()
    check = HealthCheck(db.connect(":memory:"), executor, ErrorWindow(clock), clock)

    async def scenario() -> list[Health]:
        return list(await asyncio.gather(*(check.health() for _ in range(10))))

    assert asyncio.run(scenario()) == [Health(frozenset())] * 10
    assert executor.calls == 1


def test_db_that_does_not_answer_fails() -> None:
    clock = Clock()
    conn = db.connect(":memory:")
    conn.close()
    check = HealthCheck(conn, Executor(), ErrorWindow(clock), clock)

    assert asyncio.run(check.health()) == Health(frozenset({Check.DB}))


def test_corrupt_db_file_fails(tmp_path: Path) -> None:
    """`SELECT 1`은 파일을 읽지 않아 깨진 DB에도 답한다. 점검은 파일을 읽는다."""
    clock = Clock()
    path = tmp_path / "nh.db"
    conn = db.connect(path)
    path.write_bytes(b"not a database" * 100)
    check = HealthCheck(conn, Executor(), ErrorWindow(clock), clock)

    assert conn.execute("SELECT 1").fetchall() == [(1,)]
    assert asyncio.run(check.health()) == Health(frozenset({Check.DB}))


@pytest.mark.parametrize("orders_enabled", [False, True])
def test_healthz_reports_a_dead_executor_until_the_cache_window_passes(
    serve: Serve, orders_enabled: bool
) -> None:
    """주문 스위치가 꺼져도 실행기(백테스트용)를 본다."""
    world = World(orders_enabled=orders_enabled)

    async def scenario() -> list[httpx2.Response]:
        async with serve(world.mcp) as url, httpx2.AsyncClient() as http:
            path = url.removesuffix("/mcp") + "/healthz"
            world.sandbox.down = True
            dead = await http.get(path)
            world.sandbox.down = False
            cached = await http.get(path)
            world.clock.now += CACHE
            return [dead, cached, await http.get(path)]

    dead, cached, alive = asyncio.run(scenario())
    assert (dead.status_code, dead.json()) == (503, {"ok": False, "failing": ["executor"]})
    assert (cached.status_code, cached.json()) == (503, {"ok": False, "failing": ["executor"]})
    assert (alive.status_code, alive.json()) == (200, {"ok": True})
    # 실행기 확인은 일로 기록되지 않는다.
    assert world.sandbox.jobs == []


PRICE = "/trade/v1/domestic/price"
# (도구 이름, 인자).
type Call = tuple[str, dict[str, Any]]
# 속도 제한(분당 10번)을 넘겨 30번 거절받는다. options는 국내만이라 제한 안의 10번은
# INVALID_INPUT이다.
OVERSEAS_OPTIONS: dict[str, Any] = {
    "daily_loss": "1000",
    "max_position": 2,
    "max_order_qty": 1,
    "market": "overseas",
    "options": {"premium_daily": "500000", "max_position": 10, "max_short": 2},
}


def quoted_world(nh: FakeNH) -> World:
    world = World(nh=httpx2.MockTransport(nh))
    user = users.get_or_create(world.conn, "g-admin", "admin@example.com", world.clock())
    asyncio.run(world.store.register(user, "domestic", Credentials("fake-key-0000", "fake-0000")))
    return world


def call_then_check(
    serve: Serve, world: World, calls: Sequence[Call]
) -> tuple[list[object], httpx2.Response]:
    """도구를 차례로 부르고 `/healthz`를 두드린다. 도구 답의 error.code(성공이면 None)와 그 답."""

    async def scenario() -> tuple[list[object], httpx2.Response]:
        async with serve(world.mcp) as url, Client(url, auth="admin-token") as client:
            codes: list[object] = []
            for tool, args in calls:
                content = (await client.call_tool(tool, args)).structured_content or {}
                codes.append(content["error"]["code"] if "error" in content else None)
            async with httpx2.AsyncClient() as http:
                answer = await http.get(url.removesuffix("/mcp") + "/healthz")
        return codes, answer

    return asyncio.run(scenario())


QUOTE: Call = ("get_quote", {"symbol": "A016C000"})


def test_healthz_counts_nh_failures_and_unavailable_tool_answers(serve: Serve) -> None:
    nh = FakeNH()
    nh.down = True

    codes, answer = call_then_check(serve, quoted_world(nh), [QUOTE] * 30)

    assert codes == ["TEMPORARILY_UNAVAILABLE"] * 30
    # 본문은 ok와 실패한 항목 이름뿐이다. 수치·사용자·오류 문구가 없다.
    assert (answer.status_code, answer.json()) == (
        503,
        {"ok": False, "failing": ["errors", "nh"]},
    )


@pytest.mark.parametrize(
    ("status", "body", "failing"),
    [
        (200, {"errorCode": "ETR029", "errorMessage": "종목 정보 없음"}, []),  # 본문 오류 코드
        (400, {"errorMessage": "잘못된 요청"}, []),
        (403, {"errorMessage": "권한 없음"}, []),
        (500, {"errorMessage": "서버 오류"}, ["nh"]),
        (503, {"errorMessage": "점검 중"}, ["nh"]),
    ],
)
def test_healthz_trips_nh_only_on_server_errors(
    serve: Serve, status: int, body: dict[str, object], failing: list[str]
) -> None:
    """NH가 답한 거절(4xx·본문 오류 코드)은 사용자 일이다. 5xx만 NH 문제로 센다."""
    nh = FakeNH()
    nh.reply(PRICE, body, status)

    codes, answer = call_then_check(serve, quoted_world(nh), [QUOTE] * 30)

    assert codes == ["BROKER_REJECTED"] * 30
    assert answer.json() == ({"ok": False, "failing": failing} if failing else {"ok": True})


def test_healthz_ignores_rate_limited_answers(serve: Serve) -> None:
    """속도 제한은 한 사용자가 너무 자주 부른 것이다. TEMPORARILY_UNAVAILABLE 30번이어도
    세지 않는다."""
    calls: list[Call] = [("set_risk_limits", OVERSEAS_OPTIONS)] * 40

    codes, answer = call_then_check(serve, World(), calls)

    assert codes == ["INVALID_INPUT"] * 10 + ["TEMPORARILY_UNAVAILABLE"] * 30
    assert (answer.status_code, answer.json()) == (200, {"ok": True})


def test_healthz_ignores_other_tool_errors(serve: Serve) -> None:
    """키가 없다는 답(KEY_NOT_REGISTERED)은 서버 문제가 아니다. 30번이어도 세지 않는다."""
    codes, answer = call_then_check(serve, World(), [QUOTE] * 30)

    assert codes == ["KEY_NOT_REGISTERED"] * 30
    assert (answer.status_code, answer.json()) == (200, {"ok": True})


def test_healthz_goes_through_the_host_allowlist(serve: Serve) -> None:
    world = World()

    async def scenario() -> tuple[int, int]:
        async with (
            serve(world.mcp, allowed_hosts=["mcp.example.com"]) as url,
            httpx2.AsyncClient() as http,
        ):
            path = url.removesuffix("/mcp") + "/healthz"
            foreign = await http.get(path, headers={"Host": "evil.example.com"})
            ours = await http.get(path, headers={"Host": "mcp.example.com"})
        return foreign.status_code, ours.status_code

    foreign, ours = asyncio.run(scenario())
    assert foreign in (400, 403, 421)
    assert ours == 200


@pytest.mark.parametrize(
    ("rule", "counted"),
    [("rate_limited", False), ("starting", False), ("server_full", True), (None, True)],
)
def test_only_server_trouble_counts_as_a_tool_error(rule: str | None, counted: bool) -> None:
    """속도 제한과 켜는 중인 전략은 사용자 행동을 따라가는 답이라 세지 않는다. 용량이 찬 것과
    rule 없는 TEMPORARILY_UNAVAILABLE은 센다."""
    window = ErrorWindow(Clock())
    error: dict[str, Any] = {"code": "TEMPORARILY_UNAVAILABLE", "message": "", "retryable": True}
    if rule is not None:
        error["rule"] = rule
    answer = ToolResult(structured_content={"ok": False, "error": error})

    async def call_next(context: object) -> ToolResult:
        return answer

    for _ in range(30):
        asyncio.run(ToolErrors(window).on_call_tool(cast(Any, None), call_next))

    assert (Check.ERRORS in window.failing()) is counted
