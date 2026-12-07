"""키 전체 폐기(M10, 사고 대응). 키가 샜을 수 있을 때 운영자가 서버를 멈추고 돌린다.

    docker compose ... stop mcp
    docker compose ... run --rm --no-deps mcp python -m nh_mcp.ops.revoke_keys --confirm 2026-11-30

`--confirm`은 오늘 KST 날짜여야 한다. 셸 기록에서 지난 명령을 다시 돌려 실수로 지우는 것을 막는다.
서버 잠금(`server.lock`)을 잡지 못하면(서버가 떠 있으면) 아무것도 바꾸지 않는다. 명령이 도는
동안에는 서버가 뜨지 않는다.

한 트랜잭션에서 한다(중간에 죽으면 아무것도 바뀌지 않는다).
- 모든 `nh_keys` 행을 지운다.
- 멈추지 않은 전략(`starting`·`running`·`paused`)을 `stopped(key_revoked)`로 바꾸고 실행기처럼 stop
  기록을 남긴다. 세션 칸은 그대로 둔다. 다시 켤 때 실행기가 남은 전략 컨테이너를 닫는다.
- 틱 저장 목록(`tick_recordings`)을 비운다. 저장한 틱(`ticks.db`)은 그대로다.
- 키가 있던 사용자마다 감사 `keys.revoked`를 남긴다. 다시 켜면 `/keys`가 그 사용자에게 폐기 안내를
  보인다. 감사 행은 `store/audit.py`의 `record`와 같은 모양이다(그 함수는 스스로 커밋해 쓰지
  않는다).

출력은 센 수뿐이다(사용자 id·이메일 없음). 두 번 돌리면 두 번째는 모두 0이다.

못 하는 것. NH에 걸린 미체결 주문은 취소하지 못한다. 서버가 멈춰 있고, 지우는 키로 NH를 부르지
않는다. 전략이 남긴 포지션도 정리하지 않는다. 모의 계좌라 받아들인다(`operations.md`). 키 자체를
NH에서 무효로 하는 것은 사용자가 NH선물에서 다시 발급하는 것뿐이다(Q24).

사용자를 가로질러 쓴다(불변식 8). 서버·도구·에이전트·실행기·서비스는 이 모듈을 import하지 못한다
(`pyproject.toml` 금지 계약).
"""

import argparse
import os
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from nh_mcp.domain import KST, Clock, UserId
from nh_mcp.keys.service import REVOKED_ACTION
from nh_mcp.ops.server_lock import ServerRunning, server_lock
from nh_mcp.store import strategy_runs
from nh_mcp.store.db import stamp
from nh_mcp.store.strategy_runs import RunEvent, StopReason

REASON: StopReason = "key_revoked"
UNSTOPPED = "state IN ('starting', 'running', 'paused')"


@dataclass(frozen=True)
class Revoked:
    users: int  # 키가 있던 사용자
    runs: int  # 멈춘 전략
    recordings: int  # 지운 틱 저장 (종목, 흐름)


def revoke_all(conn: sqlite3.Connection, now: datetime) -> Revoked:
    """모든 키를 지우고 그 뒤를 정리한다. 한 트랜잭션이다."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        keyed = [
            UserId(int(user))
            for (user,) in conn.execute("SELECT DISTINCT user_id FROM nh_keys ORDER BY user_id")
        ]
        runs = [
            (UserId(int(user)), str(run_id))
            for user, run_id in conn.execute(
                f"SELECT user_id, run_id FROM strategy_runs WHERE {UNSTOPPED}"
            ).fetchall()
        ]
        conn.execute(
            "UPDATE strategy_runs SET state = 'stopped', reason = ?, stopped_at = ? "
            f"WHERE {UNSTOPPED}",
            (REASON, stamp(now)),
        )
        for user, run_id in runs:
            event = RunEvent(now, "stop", None, {"reason": REASON})
            strategy_runs.add_event(conn, user, run_id, event)
        recordings = conn.execute("DELETE FROM tick_recordings").rowcount
        conn.execute("DELETE FROM nh_keys")
        conn.executemany(
            "INSERT INTO audit_log (user_id, at, action, detail) VALUES (?, ?, ?, '{}')",
            [(user, now.isoformat(), REVOKED_ACTION) for user in keyed],
        )
    return Revoked(len(keyed), len(runs), recordings)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] = os.environ,
    clock: Clock = _utc_now,
) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m nh_mcp.ops.revoke_keys",
        description="등록된 NH 키 전체 폐기. 서버를 멈춘 뒤에만 돈다.",
    )
    parser.add_argument("--confirm", required=True, help="오늘 KST 날짜(YYYY-MM-DD)")
    args = parser.parse_args(argv)
    now = clock()
    today = now.astimezone(KST).date().isoformat()
    if args.confirm != today:
        parser.error(f"--confirm이 오늘 KST 날짜({today})가 아닙니다. 아무것도 지우지 않았습니다.")
    db = environ.get("DB_PATH", "").strip()
    if not db:
        parser.error("DB_PATH가 비어 있습니다.")
    path = Path(db)
    if not path.is_file():
        parser.error(f"DB가 없습니다: {path}")
    try:
        with server_lock(path.parent), closing(_open(path)) as conn:
            revoked = revoke_all(conn, now)
    except ServerRunning as exc:
        parser.exit(
            1, f"서버가 떠 있어 아무것도 지우지 않았습니다. 서버를 멈춘 뒤 다시 하세요. {exc}\n"
        )
    print(
        f"키 전체 폐기: 키가 있던 사용자 {revoked.users}명, 멈춘 전략 {revoked.runs}개, "
        f"지운 틱 저장 {revoked.recordings}건. NH에 걸린 미체결 주문은 취소하지 못했습니다."
    )


def _open(path: Path) -> sqlite3.Connection:
    """있는 DB만 연다(`mode=rw`라 없으면 만들지 않는다)."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


if __name__ == "__main__":
    main()
