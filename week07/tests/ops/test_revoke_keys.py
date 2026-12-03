"""키 전체 폐기 명령. 서버가 멈춘 /data의 DB 파일에 직접 돈다."""

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fakes import accept_any_key
from held_lock import held_by_another_process

from nh_mcp.domain import Market, StrategyScope, Streams, UserId
from nh_mcp.keys.service import KeyStore
from nh_mcp.keys.vault import Vault
from nh_mcp.nh.client import Credentials
from nh_mcp.ops.revoke_keys import main
from nh_mcp.runner import machine
from nh_mcp.store import db, nh_keys, recordings, strategy_runs, users
from nh_mcp.store.strategy_runs import Change, RunState, StrategyRun
from nh_mcp.store.ticks import Sub

T0 = datetime(2026, 11, 30, 1, 0, tzinfo=UTC)
# UTC로는 11월 30일, KST로는 12월 1일 00:30이다.
NOW = datetime(2026, 11, 30, 15, 30, tzinfo=UTC)
TODAY = "2026-12-01"
SYMBOL = "A016C000"
SCOPE = StrategyScope(1, 2, 10, Decimal("300000"), T0 + timedelta(days=2), "liquidate", "auto")
PATHS: dict[RunState, list[Change]] = {
    "starting": [],
    "running": [Change("starting", "running", None)],
    "paused": [Change("starting", "running", None), Change("running", "paused", "server_restart")],
    "stopped": [Change("starting", "running", None), Change("running", "stopped", "user")],
}


class Data:
    """멈춘 서버의 DB. 사용자 a(두 시장 키, 돌던·일시정지·멈춘 전략, 틱 저장 둘), b(키 하나, 켜던
    전략, 틱 저장 하나), c(키도 전략도 없음)."""

    def __init__(self, root: Path) -> None:
        self.dir = root / "data"
        self.dir.mkdir()
        self.path = self.dir / "nh.db"
        self.conn = db.connect(self.path)
        self.keys = KeyStore(self.conn, Vault(bytes(32)), accept_any_key, lambda: T0)
        self.a, self.b, self.c = (
            users.get_or_create(self.conn, f"g-{n}", f"{n}@example.com", T0) for n in "abc"
        )
        self.register(self.a, "domestic")
        self.register(self.a, "overseas")
        self.register(self.b, "domestic")
        self.run(self.a, "a-running", "running")
        strategy_runs.set_session(self.conn, self.a, "a-running", "session-a")
        self.run(self.a, "a-paused", "paused")
        self.run(self.a, "a-stopped", "stopped")
        self.run(self.b, "b-starting", "starting")
        both = frozenset({Sub(SYMBOL, "tick"), Sub(SYMBOL, "book")})
        recordings.replace(self.conn, self.a, both, T0)
        recordings.replace(self.conn, self.b, frozenset({Sub(SYMBOL, "tick")}), T0)

    def register(self, user: UserId, market: Market) -> None:
        credentials = Credentials(f"fake-app-key-{user}{market}", "fake-app-secret-0000")
        asyncio.run(self.keys.register(user, market, credentials))

    def run(self, user: UserId, run_id: str, state: RunState) -> None:
        streams: Streams = {SYMBOL: frozenset({"minute"})}
        run = StrategyRun(run_id, user, "domestic", streams, "c" * 64, {}, None, SCOPE, T0)
        strategy_runs.insert(self.conn, run)
        for change in PATHS[state]:
            assert strategy_runs.set_state(self.conn, user, run_id, change, T0)

    def row(self, user: UserId, run_id: str) -> strategy_runs.RunRow:
        found = strategy_runs.get(self.conn, user, run_id)
        assert found is not None
        return found

    def revoked_audit(self) -> list[tuple[int, str]]:
        rows = self.conn.execute(
            "SELECT user_id, detail FROM audit_log WHERE action = 'keys.revoked' ORDER BY id"
        ).fetchall()
        return [(int(user), str(detail)) for user, detail in rows]

    def counts(self) -> tuple[int, int, int]:
        """(키 행, 멈추지 않은 실행, 틱 저장 행)"""
        keys = self.conn.execute("SELECT COUNT(*) FROM nh_keys").fetchone()[0]
        live = self.conn.execute(
            "SELECT COUNT(*) FROM strategy_runs WHERE state != 'stopped'"
        ).fetchone()[0]
        ticks = self.conn.execute("SELECT COUNT(*) FROM tick_recordings").fetchone()[0]
        return int(keys), int(live), int(ticks)


def revoke(data: Data, confirm: str, capsys: pytest.CaptureFixture[str]) -> str:
    main(["--confirm", confirm], {"DB_PATH": str(data.path)}, lambda: NOW)
    return capsys.readouterr().out


def test_revoke_removes_every_key_and_stops_what_used_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = Data(tmp_path)
    unstopped = [(data.a, "a-running"), (data.a, "a-paused"), (data.b, "b-starting")]
    before: dict[str, RunState] = {run_id: data.row(u, run_id).state for u, run_id in unstopped}

    out = revoke(data, TODAY, capsys)

    assert out == (
        "키 전체 폐기: 키가 있던 사용자 2명, 멈춘 전략 3개, 지운 틱 저장 3건. "
        "NH에 걸린 미체결 주문은 취소하지 못했습니다.\n"
    )
    assert "@" not in out
    assert data.counts() == (0, 0, 0)
    for user in (data.a, data.b, data.c):
        assert nh_keys.registered_markets(data.conn, user) == []
        assert recordings.load(data.conn, user) == frozenset()
    for user, run_id in unstopped:
        row = data.row(user, run_id)
        assert (row.state, row.reason, row.stopped_at) == ("stopped", "key_revoked", NOW)
        # 실행기가 멈출 때처럼 stop 기록을 남긴다.
        last = strategy_runs.events(data.conn, user, run_id)[-1]
        assert (last.at, last.kind, last.detail) == (NOW, "stop", {"reason": "key_revoked"})
        # 표에 있는 전이다(실행기가 쓰는 같은 표).
        machine.check(before[run_id], "stopped", "key_revoked")
    # 세션은 남겨 다시 켤 때 실행기가 닫는다.
    assert data.row(data.a, "a-running").session_id == "session-a"
    # 이미 멈춘 실행은 그대로다.
    stopped = data.row(data.a, "a-stopped")
    assert (stopped.reason, stopped.stopped_at) == ("user", T0)
    # 키가 있던 사용자마다 한 번. /keys가 이것을 읽어 폐기 안내를 보인다.
    assert data.revoked_audit() == [(data.a, "{}"), (data.b, "{}")]
    assert (data.keys.revoked(data.a), data.keys.revoked(data.b)) == (True, True)
    assert data.keys.revoked(data.c) is False
    at = data.conn.execute("SELECT at FROM audit_log WHERE action = 'keys.revoked'").fetchone()
    assert datetime.fromisoformat(str(at[0])) == NOW


def test_a_second_revoke_finds_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = Data(tmp_path)
    revoke(data, TODAY, capsys)
    audit_rows = data.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()

    out = revoke(data, TODAY, capsys)

    assert out.startswith("키 전체 폐기: 키가 있던 사용자 0명, 멈춘 전략 0개, 지운 틱 저장 0건.")
    assert data.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone() == audit_rows


def test_a_registration_after_the_revoke_clears_the_notice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = Data(tmp_path)
    revoke(data, TODAY, capsys)

    data.register(data.a, "domestic")

    assert data.keys.revoked(data.a) is False
    assert data.keys.revoked(data.b) is True


@pytest.mark.parametrize("confirm", ["2026-11-30", "2026-12-02", "2026-12-1", "yes"])
def test_revoke_refuses_any_date_but_today_in_kst(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], confirm: str
) -> None:
    data = Data(tmp_path)

    with pytest.raises(SystemExit) as exit_:
        revoke(data, confirm, capsys)

    assert exit_.value.code == 2
    assert f"오늘 KST 날짜({TODAY})가 아닙니다" in capsys.readouterr().err
    assert data.counts() == (3, 3, 3)


def test_revoke_refuses_while_the_server_holds_the_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = Data(tmp_path)

    with held_by_another_process(data.dir), pytest.raises(SystemExit) as exit_:
        revoke(data, TODAY, capsys)

    assert exit_.value.code == 1
    assert "서버가 떠 있어 아무것도 지우지 않았습니다" in capsys.readouterr().err
    assert data.counts() == (3, 3, 3)
    assert data.revoked_audit() == []


def test_a_revoke_that_fails_midway_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """마지막 걸음(감사)에서 실패해도 앞의 걸음이 남지 않는다. 한 트랜잭션이다."""
    data = Data(tmp_path)
    data.conn.execute(
        "CREATE TRIGGER no_revoke BEFORE INSERT ON audit_log WHEN NEW.action = 'keys.revoked' "
        "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )

    with pytest.raises(sqlite3.IntegrityError):
        revoke(data, TODAY, capsys)

    assert data.counts() == (3, 3, 3)
    assert data.row(data.a, "a-running").state == "running"
    assert strategy_runs.events(data.conn, data.a, "a-running") == []


def test_revoke_does_not_make_a_database_that_is_not_there(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "data" / "nh.db"

    with pytest.raises(SystemExit):
        main(["--confirm", TODAY], {"DB_PATH": str(missing)}, lambda: NOW)

    assert "DB가 없습니다" in capsys.readouterr().err
    assert not missing.exists()
