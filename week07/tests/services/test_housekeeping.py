"""정리 작업: 만료 토큰, 90일 지난 감사 로그·백테스트 기록, 30일 쓰지 않은 키, 서버 수명의 루프."""

import asyncio
import base64
import json
import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import fastmcp
import httpx2
import pytest
from fakes import T0, World

from nh_mcp.config import load_settings
from nh_mcp.domain import JsonValue, Market, OptionSet, StrategyScope, Streams, UserId
from nh_mcp.markets.domestic import DomesticMarket
from nh_mcp.markets.domestic_master import DomesticMaster
from nh_mcp.nh.client import Credentials
from nh_mcp.server import create_server
from nh_mcp.services.backtest import code_hash, run_key
from nh_mcp.services.connection import ConnectionService
from nh_mcp.services.housekeeping import SWEEP_EVERY, Housekeeping, SweepResult
from nh_mcp.services.queries import QueryService
from nh_mcp.services.recording import RecordingService
from nh_mcp.store import (
    audit,
    backtests,
    confirm_tokens,
    db,
    nh_keys,
    recordings,
    strategy_runs,
    users,
)
from nh_mcp.store.backtests import NewRun, RunKey
from nh_mcp.store.confirm_tokens import NewToken
from nh_mcp.store.strategy_runs import Change, RunState, StrategyRun
from nh_mcp.store.ticks import Sub

TICK = timedelta(microseconds=1)
DAY = timedelta(days=1)
SYMBOL = "A016C000"
CODE = "def on_event(event, ctx):\n    return None\n"
PARAMS: dict[str, JsonValue] = {"window": 3, "band": "0.02"}
STREAMS: Streams = {SYMBOL: frozenset({"minute", "day"})}
DECEMBER = OptionSet(date(2026, 12, 10), (Decimal("750"), Decimal("755")), frozenset({"call"}))
SCOPE = StrategyScope(1, 2, 10, Decimal("300000"), T0 + 2 * DAY, "liquidate", "auto")
# 실행 상태마다 그 상태로 가는 길(runner/machine.py의 전이 표 안).
PATHS: dict[RunState, list[Change]] = {
    "starting": [],
    "running": [Change("starting", "running", None)],
    "paused": [Change("starting", "running", None), Change("running", "paused", "server_restart")],
    "stopped": [Change("starting", "running", None), Change("running", "stopped", "user")],
}


class Rig:
    """가짜 서버 하나와, 운영과 같은 끊기(`ConnectionService`)로 키를 지우는 정리 작업.

    전략 멈춤 자리(`stop_strategies`)는 끊기만 부른다. 부른 사용자와 그때 남아 있던 키의 시장을
    `stopped`에 남긴다. `fail_next`를 걸면 그 한 번은 예외를 낸다.
    """

    def __init__(self) -> None:
        self.world = World()
        self.conn = self.world.conn
        self.stopped: list[tuple[UserId, list[Market]]] = []
        self.fail_next: Exception | None = None
        master = DomesticMaster(self.world.clock, transport=httpx2.MockTransport(self.world.master))
        market = DomesticMarket(self.world.pool, master, self.world.clock)
        recording = RecordingService(
            self.conn,
            self.world.recorder,
            QueryService({"domestic": market}),
            self.world.models,
            "",
        )
        connection = ConnectionService(self.world.store, self.world.pool, recording, "", self._stop)
        self.housekeeping = Housekeeping(self.conn, connection)

    async def _stop(self, user: UserId) -> None:
        if self.fail_next is not None:
            failure, self.fail_next = self.fail_next, None
            raise failure
        self.stopped.append((user, nh_keys.registered_markets(self.conn, user)))

    def user(self, name: str) -> UserId:
        return users.get_or_create(self.conn, f"g-{name}", f"{name}@example.com", T0)

    def register(self, user: UserId, market: Market = "domestic") -> None:
        """서버 시계의 지금 시각에 키를 등록한다."""
        credentials = Credentials(f"fake-app-key-{user}", "fake-app-secret-0000")
        asyncio.run(self.world.store.register(user, market, credentials))

    def use(self, user: UserId, at: datetime, market: Market = "domestic") -> None:
        """도구나 전략이 그 시각에 키로 NH 클라이언트를 받은 것처럼."""
        self.world.clock.now = at
        asyncio.run(self.world.pool.client_for(user, market))

    def sweep(self, now: datetime) -> SweepResult:
        # 운영에서는 정리와 감사 기록이 같은 서버 시계를 쓴다.
        self.world.clock.now = now
        return asyncio.run(self.housekeeping.sweep(now))

    def markets(self, user: UserId) -> list[Market]:
        return nh_keys.registered_markets(self.conn, user)

    def actions(self) -> list[tuple[str, dict[str, object]]]:
        rows = self.conn.execute("SELECT action, detail FROM audit_log ORDER BY id").fetchall()
        return [(str(action), json.loads(str(detail))) for action, detail in rows]


def add_run(
    conn: sqlite3.Connection,
    user: UserId,
    state: RunState,
    run_id: str,
    options: OptionSet | None = None,
) -> None:
    """실행기가 승인 내용으로 켠 것과 같은 실행 한 줄을 state까지 옮긴다."""
    run = StrategyRun(
        run_id, user, "domestic", STREAMS, code_hash(CODE), PARAMS, None, SCOPE, T0, options
    )
    strategy_runs.insert(conn, run)
    for change in PATHS[state]:
        assert strategy_runs.set_state(conn, user, run_id, change, T0)


def backtest(
    conn: sqlite3.Connection, user: UserId, key: RunKey, at: datetime, status: str = "ok"
) -> None:
    """백테스트 서비스가 남기는 것과 같은 기록 한 건."""
    run = NewRun(
        user, key, CODE, "{}", (date(2026, 11, 1), date(2026, 11, 20)), None, None, 0, status, None
    )
    backtests.record(conn, run, at)


FUTURES = run_key(CODE, PARAMS, STREAMS, None, None)
OPTIONS = run_key(CODE, PARAMS, STREAMS, None, DECEMBER)
OTHER_PARAMS = run_key(CODE, {"window": 4, "band": "0.02"}, STREAMS, None, None)


# ---- 한 번 더 돌리면 ----------------------------------------------------------


def test_a_second_sweep_finds_nothing_left_to_delete() -> None:
    rig = Rig()
    user = rig.user("a")
    rig.register(user)
    confirm_tokens.issue(rig.conn, NewToken(user, "order", "{}"), T0, timedelta(minutes=2))
    backtest(rig.conn, user, FUTURES, T0)
    now = T0 + 91 * DAY

    # 감사 로그 하나는 키를 등록할 때 남은 keys.registered다.
    assert rig.sweep(now) == SweepResult(tokens=1, audit=1, backtests=1, keys=1)
    assert rig.sweep(now) == SweepResult(0, 0, 0, 0)
    assert rig.sweep(now + SWEEP_EVERY) == SweepResult(0, 0, 0, 0)
    assert rig.actions() == [("keys.deleted", {"reason": "unused"})]


# ---- 경계 시각 ----------------------------------------------------------------


def test_a_token_stays_until_a_full_day_after_it_expires() -> None:
    rig = Rig()
    user = rig.user("a")
    token, expires_at = confirm_tokens.issue(
        rig.conn, NewToken(user, "order", "{}"), T0, timedelta(minutes=2)
    )

    assert rig.sweep(expires_at + DAY).tokens == 0
    assert confirm_tokens.find(rig.conn, token) is not None
    assert rig.sweep(expires_at + DAY + TICK).tokens == 1
    assert confirm_tokens.find(rig.conn, token) is None


# 기준 시각(지금 - 90일)이 딱 초일 때와 소수 초일 때. isoformat은 마이크로초가 0이면 소수 자리를
# 빼서, 둘 다 소수 자리가 있는 행과 없는 행을 견주게 된다.
@pytest.mark.parametrize("now", [T0 + 90 * DAY, T0 + 90 * DAY + timedelta(milliseconds=500)])
def test_audit_rows_older_than_ninety_days_go_and_exactly_ninety_days_stays(now: datetime) -> None:
    rig = Rig()
    user = rig.user("a")
    cutoff = now - 90 * DAY
    half = timedelta(milliseconds=500)
    offsets = {"older.half": -half, "older.tick": -TICK, "at": timedelta(0), "newer.tick": TICK}
    offsets["newer.half"] = half
    for action, offset in offsets.items():
        audit.record(rig.conn, user, action, {}, cutoff + offset)

    assert rig.sweep(now).audit == 2
    assert [action for action, _ in rig.actions()] == ["at", "newer.tick", "newer.half"]


def test_backtests_older_than_ninety_days_go_and_exactly_ninety_days_stays() -> None:
    rig = Rig()
    user = rig.user("a")
    now = T0 + 90 * DAY
    backtest(rig.conn, user, OTHER_PARAMS, T0 - TICK)
    backtest(rig.conn, user, FUTURES, T0)

    assert rig.sweep(now).backtests == 1
    assert not backtests.has_success(rig.conn, user, OTHER_PARAMS)
    assert backtests.has_success(rig.conn, user, FUTURES)


def test_a_key_unused_for_exactly_thirty_days_stays_and_a_moment_later_goes() -> None:
    rig = Rig()
    user = rig.user("a")
    rig.register(user)

    assert rig.sweep(T0 + 30 * DAY).keys == 0
    assert rig.markets(user) == ["domestic"]
    assert rig.sweep(T0 + 30 * DAY + TICK).keys == 1
    assert rig.markets(user) == []


# ---- 키 -----------------------------------------------------------------------


def test_an_unused_users_keys_go_through_the_same_disconnect_as_the_user_deleting_them() -> None:
    rig = Rig()
    user, other = rig.user("a"), rig.user("b")
    rig.register(user)
    rig.register(user, "overseas")
    rig.register(other)
    rig.use(user, T0)
    rig.use(other, T0 + 10 * DAY)

    assert rig.sweep(T0 + 31 * DAY).keys == 1

    # 키를 지우기 전에(두 시장 키가 다 남아 있을 때) 전략을 멈췄다.
    assert rig.stopped == [(user, ["domestic", "overseas"])]
    assert rig.markets(user) == []
    assert rig.markets(other) == ["domestic"]
    assert rig.actions()[-1] == ("keys.deleted", {"reason": "unused"})


def test_a_user_stays_while_any_market_key_was_used_in_the_last_thirty_days() -> None:
    rig = Rig()
    user = rig.user("a")
    rig.register(user)
    rig.register(user, "overseas")
    rig.use(user, T0 + 20 * DAY, "overseas")

    assert rig.sweep(T0 + 31 * DAY).keys == 0
    assert rig.markets(user) == ["domestic", "overseas"]
    assert rig.sweep(T0 + 50 * DAY + TICK).keys == 1
    assert rig.markets(user) == []


def test_keys_stay_while_a_strategy_is_not_stopped_or_ticks_are_being_recorded() -> None:
    rig = Rig()
    live: tuple[RunState, ...] = ("starting", "running", "paused")
    held: dict[RunState, UserId] = {state: rig.user(state) for state in live}
    recording, stopped, idle = rig.user("recording"), rig.user("stopped"), rig.user("idle")
    for user in [*held.values(), recording, stopped, idle]:
        rig.register(user)
    for state, user in held.items():
        add_run(rig.conn, user, state, f"run-{state}")
    add_run(rig.conn, stopped, "stopped", "run-stopped")
    recordings.replace(rig.conn, recording, frozenset({Sub(SYMBOL, "tick")}), T0)

    assert rig.sweep(T0 + 31 * DAY).keys == 2

    assert [user for user, _ in rig.stopped] == [stopped, idle]
    kept = [*held.values(), recording]
    assert [rig.markets(user) for user in kept] == [["domestic"]] * 4
    assert rig.markets(stopped) == rig.markets(idle) == []


# ---- 백테스트 기록 --------------------------------------------------------------


def test_old_backtests_a_strategy_still_depends_on_survive_until_it_stops() -> None:
    rig = Rig()
    user, other = rig.user("a"), rig.user("b")
    add_run(rig.conn, user, "paused", "futures")
    add_run(rig.conn, user, "running", "options", DECEMBER)
    backtest(rig.conn, user, FUTURES, T0)
    backtest(rig.conn, user, OPTIONS, T0)
    # 같은 키라도 실패한 기록, 다른 파라미터, 남의 기록은 아무 실행도 기대지 않는다.
    backtest(rig.conn, user, FUTURES, T0, status="timeout")
    backtest(rig.conn, user, OTHER_PARAMS, T0)
    backtest(rig.conn, other, FUTURES, T0)
    now = T0 + 91 * DAY

    assert rig.sweep(now).backtests == 3
    assert backtests.code_for(rig.conn, user, FUTURES) == CODE
    assert backtests.code_for(rig.conn, user, OPTIONS) == CODE
    assert not backtests.has_success(rig.conn, user, OTHER_PARAMS)
    assert not backtests.has_success(rig.conn, other, FUTURES)

    stop = Change("paused", "stopped", "user")
    assert strategy_runs.set_state(rig.conn, user, "futures", stop, now)
    assert rig.sweep(now).backtests == 1
    assert not backtests.has_success(rig.conn, user, FUTURES)
    assert backtests.has_success(rig.conn, user, OPTIONS)


# ---- 서버 수명 ----------------------------------------------------------------


def test_the_loop_sweeps_at_start_then_every_hour_and_outlives_a_failed_sweep(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = Rig()
    user = rig.user("a")
    rig.register(user)
    rig.world.clock.now = T0 + 31 * DAY
    # 실패한 정리의 예외 문구에 비밀값이 들어 있어도 로그에는 남지 않는다.
    rig.fail_next = RuntimeError("a@example.com fake-app-key-1")
    name = "nh_mcp.services.housekeeping"
    logged_before_sleep: list[int] = []
    gaps: list[timedelta] = []

    def lines() -> list[str]:
        return [record.getMessage() for record in caplog.records if record.name == name]

    async def sleep(gap: timedelta) -> None:
        logged_before_sleep.append(len(lines()))
        gaps.append(gap)
        rig.world.clock.now += gap
        await asyncio.sleep(0)

    async def scenario() -> None:
        # 루프가 죽으면 기다리지 않고 실패한다.
        async with rig.housekeeping.running(rig.world.clock, sleep), asyncio.timeout(5):
            while len(gaps) < 3:
                await asyncio.sleep(0)

    with caplog.at_level(logging.INFO, logger=name):
        asyncio.run(scenario())

    assert lines()[:3] == [
        "정리 작업이 실패했습니다(RuntimeError). 다음 차례에 다시 합니다.",
        "정리 작업: 확인 토큰 0, 감사 로그 0, 백테스트 기록 0, 키를 지운 사용자 1",
        "정리 작업: 확인 토큰 0, 감사 로그 0, 백테스트 기록 0, 키를 지운 사용자 0",
    ]
    assert logged_before_sleep[:3] == [1, 2, 3]
    assert gaps[:3] == [SWEEP_EVERY] * 3
    assert rig.markets(user) == []
    assert "example.com" not in caplog.text and "fake-app-key" not in caplog.text


def test_the_server_sweeps_when_it_starts_and_stops_the_loop_when_it_shuts_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(fastmcp.settings, "home", tmp_path)
    settings = load_settings(
        {
            "PUBLIC_BASE_URL": "http://localhost:8000",
            "GOOGLE_CLIENT_ID": "fake-client-id",
            "GOOGLE_CLIENT_SECRET": "fake-google-secret-0000",
            "ADMIN_EMAILS": "admin@example.com",
            "DB_PATH": str(tmp_path / "nh.db"),
            "KEY_ENCRYPTION_KEY": base64.b64encode(bytes(32)).decode(),
            "SANDBOX_URL": "http://executor.test",
            "SANDBOX_TOKEN": "fake-sandbox-token-" + "0" * 16,
        }
    )
    conn = db.connect(settings.db_path)
    now = datetime.now(UTC)
    user = users.get_or_create(conn, "g-a", "a@example.com", now)
    token, _ = confirm_tokens.issue(
        conn, NewToken(user, "order", "{}"), now - 3 * DAY, timedelta(minutes=2)
    )
    audit.record(conn, user, "test.old", {}, now - 91 * DAY)
    app = create_server(settings, conn).http_app()

    async def scenario() -> bool:
        async with app.router.lifespan_context(app):
            for _ in range(500):
                if confirm_tokens.find(conn, token) is None:
                    return True
                await asyncio.sleep(0.01)
        return False

    assert asyncio.run(scenario())
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone() == (0,)
