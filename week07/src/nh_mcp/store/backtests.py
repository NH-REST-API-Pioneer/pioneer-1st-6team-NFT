"""백테스트 기록. 성공한 기록이 있어야 `preview_strategy`가 통과하고, `start_strategy`는 그 기록의
코드 원문을 돌린다. 사용자 조건을 항상 건다."""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime

from nh_mcp.domain import Market, UserId
from nh_mcp.store.db import stamp

# 성공으로 치는 기록의 상태. 그 밖의 상태(실패·시간 초과 등)는 미리보기를 통과시키지 못한다.
SUCCESS = "ok"


@dataclass(frozen=True)
class RunKey:
    """같은 백테스트인지 가르는 값.

    `streams`(종목 → 흐름)와 `params`는 정렬한 JSON 문자열이다. 모델 파일을 쓰지 않은 실행이면
    `model_hash`는 None이고, None끼리만 같다. `options`는 옵션 종목 묶음의 범위(고른 종목 목록이
    아니다)를 정렬한 JSON 문자열이고, 옵션 없는 실행이면 None이다(None끼리만 같다).
    """

    market: Market
    streams: str
    code_hash: str
    params: str
    model_hash: str | None
    options: str | None


@dataclass(frozen=True)
class NewRun:
    """남길 백테스트 한 건. 봉이 없었으면 `first_bar_at`·`last_bar_at`은 None. `chart`는 성공한
    실행에만 있다(M11)."""

    user_id: UserId
    key: RunKey
    code: str
    settings: str
    requested: tuple[date, date]
    first_bar_at: datetime | None
    last_bar_at: datetime | None
    bar_count: int
    status: str
    result: str | None
    chart: str | None = None


def record(conn: sqlite3.Connection, run: NewRun, now: datetime) -> int:
    """기록을 남기고 id를 돌려준다."""
    key = run.key
    with conn:
        cursor = conn.execute(
            "INSERT INTO backtest_runs (user_id, market, streams, options, code_hash, model_hash, "
            "code, params, settings, requested_start, requested_end, first_bar_at, last_bar_at, "
            "bar_count, status, result, created_at, chart) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run.user_id,
                key.market,
                key.streams,
                key.options,
                key.code_hash,
                key.model_hash,
                run.code,
                key.params,
                run.settings,
                run.requested[0].isoformat(),
                run.requested[1].isoformat(),
                None if run.first_bar_at is None else stamp(run.first_bar_at),
                None if run.last_bar_at is None else stamp(run.last_bar_at),
                run.bar_count,
                run.status,
                run.result,
                stamp(now),
                run.chart,
            ),
        )
    if cursor.lastrowid is None:
        raise RuntimeError("백테스트 기록의 id를 받지 못했습니다.")
    return cursor.lastrowid


# 같은 키의 성공한 기록. `IS`는 NULL끼리도 같다고 본다(모델 없는 실행끼리, 옵션 없는 실행끼리).
_SAME_KEY = (
    "user_id = ? AND market = ? AND streams = ? AND options IS ? AND code_hash = ? "
    "AND params = ? AND model_hash IS ? AND status = ?"
)


def _key_values(
    user_id: UserId, key: RunKey
) -> tuple[int, str, str, str | None, str, str, str | None, str]:
    return (
        user_id,
        key.market,
        key.streams,
        key.options,
        key.code_hash,
        key.params,
        key.model_hash,
        SUCCESS,
    )


def has_success(conn: sqlite3.Connection, user_id: UserId, key: RunKey) -> bool:
    """이 사용자가 같은 흐름·옵션 범위·코드·파라미터·모델로 성공한 백테스트가 있는가."""
    row = conn.execute(
        f"SELECT 1 FROM backtest_runs WHERE {_SAME_KEY} LIMIT 1", _key_values(user_id, key)
    ).fetchone()
    return row is not None


def code_for(conn: sqlite3.Connection, user_id: UserId, key: RunKey) -> str | None:
    """이 사용자가 같은 키로 성공한 백테스트의 코드 원문(가장 최근 것)."""
    row = conn.execute(
        f"SELECT code FROM backtest_runs WHERE {_SAME_KEY} ORDER BY id DESC LIMIT 1",
        _key_values(user_id, key),
    ).fetchone()
    return None if row is None else str(row[0])


# 멈추지 않은 전략 실행 가운데 이 기록과 사용자·키가 같은 것. 실행 표의 칸은 백테스트 기록과 같은
# 모양으로 쓴다(`strategy_runs.streams_text`·`_canonical`, 옵션·모델 없음은 NULL).
_HELD_BY_A_RUN = (
    "EXISTS (SELECT 1 FROM strategy_runs AS r WHERE r.state != 'stopped' "
    "AND r.user_id = backtest_runs.user_id AND r.market = backtest_runs.market "
    "AND r.streams = backtest_runs.streams AND r.options IS backtest_runs.options "
    "AND r.code_hash = backtest_runs.code_hash AND r.params = backtest_runs.params "
    "AND r.model_hash IS backtest_runs.model_hash)"
)


def delete_stale(conn: sqlite3.Connection, before: datetime) -> int:
    """`before`보다 먼저 남긴 기록을 지우고 지운 수를 돌려준다. 정리 작업만 쓴다(사용자를 가로지름).

    멈추지 않은 실행(`starting`·`running`·`paused`)과 사용자·키가 같은 성공 기록은 나이와 상관없이
    남긴다. 실행이 돌리는 코드 원문은 그 기록에만 있고, 같은 전략을 다시 켜는
    `has_success`·`code_for`가 그 키로 찾는다.
    """
    with conn:
        cursor = conn.execute(
            "DELETE FROM backtest_runs WHERE created_at < ? "
            f"AND NOT (status = ? AND {_HELD_BY_A_RUN})",
            (stamp(before), SUCCESS),
        )
    return cursor.rowcount


def chart_for(conn: sqlite3.Connection, user_id: UserId, backtest_id: int) -> str | None:
    """이 사용자의 성공한 기록 backtest_id의 차트 JSON. 남의 것·없는 것·실패한 것·차트가 없는 옛
    기록은 모두 None이다."""
    row = conn.execute(
        "SELECT chart FROM backtest_runs WHERE id = ? AND user_id = ? AND status = ? "
        "AND chart IS NOT NULL",
        (backtest_id, user_id, SUCCESS),
    ).fetchone()
    return None if row is None else str(row[0])
