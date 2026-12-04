import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime

from nh_mcp.domain import UserId
from nh_mcp.store import backtests, db, users
from nh_mcp.store.backtests import NewRun, RunKey

NOW = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)
STREAMS = '{"A016C000":["minute"]}'
KEY = RunKey("domestic", STREAMS, "ab" * 32, '{"window":"20"}', None, None)
DECEMBER = '{"expiry":"2026-12-10","kinds":["call"],"strikes":["750","760"]}'


def two_users(conn: sqlite3.Connection) -> tuple[UserId, UserId]:
    return (
        users.get_or_create(conn, "sub-a", "a@example.com", NOW),
        users.get_or_create(conn, "sub-b", "b@example.com", NOW),
    )


def run_for(user_id: UserId, key: RunKey = KEY, status: str = "ok") -> NewRun:
    return NewRun(
        user_id=user_id,
        key=key,
        code="def on_event(event, ctx): return None",
        settings='{"fee":"0"}',
        requested=(date(2026, 11, 1), date(2026, 11, 20)),
        first_bar_at=NOW,
        last_bar_at=NOW,
        bar_count=120,
        status=status,
        result='{"trades":0}' if status == "ok" else None,
    )


def test_success_is_found_only_for_the_same_key() -> None:
    conn = db.connect(":memory:")
    user_a, _ = two_users(conn)
    backtests.record(conn, run_for(user_a), NOW)

    assert backtests.has_success(conn, user_a, KEY) is True
    for other in (
        replace(KEY, streams='{"A016C000":["day"]}'),
        replace(KEY, streams='{"A016C000":["day","minute"]}'),
        replace(KEY, streams='{"A016C000":["minute"],"A0173000":["minute"]}'),
        replace(KEY, streams='{"A0173000":["minute"]}'),
        replace(KEY, code_hash="cd" * 32),
        replace(KEY, params='{"window":"21"}'),
        replace(KEY, model_hash="ef" * 32),
        replace(KEY, options=DECEMBER),
        replace(KEY, market="overseas"),
    ):
        assert backtests.has_success(conn, user_a, other) is False


def test_model_hash_matches_only_the_same_hash_or_both_none() -> None:
    conn = db.connect(":memory:")
    user_a, _ = two_users(conn)
    with_model = replace(KEY, model_hash="ef" * 32)
    backtests.record(conn, run_for(user_a, with_model), NOW)

    assert backtests.has_success(conn, user_a, with_model) is True
    # 모델 없는 실행(NULL)은 모델을 쓴 실행과 다르다.
    assert backtests.has_success(conn, user_a, KEY) is False
    assert backtests.has_success(conn, user_a, replace(KEY, model_hash="00" * 32)) is False
    backtests.record(conn, run_for(user_a), NOW)
    assert backtests.has_success(conn, user_a, KEY) is True


def test_option_range_matches_only_the_same_range_or_both_none() -> None:
    """옵션으로 돌린 기록은 옵션 없는 키(preview_strategy)와 다르다. 범위가 같아야 같다."""
    conn = db.connect(":memory:")
    user_a, _ = two_users(conn)
    with_options = replace(KEY, options=DECEMBER)
    run_id = backtests.record(conn, run_for(user_a, with_options), NOW)

    assert backtests.has_success(conn, user_a, with_options) is True
    assert backtests.code_for(conn, user_a, with_options) is not None
    assert backtests.has_success(conn, user_a, KEY) is False
    assert backtests.code_for(conn, user_a, KEY) is None
    wider = DECEMBER.replace('"760"', '"765"')
    assert backtests.has_success(conn, user_a, replace(KEY, options=wider)) is False
    row = conn.execute("SELECT options FROM backtest_runs WHERE id = ?", (run_id,)).fetchone()
    assert row == (DECEMBER,)


def test_streams_and_null_model_are_stored_as_given() -> None:
    conn = db.connect(":memory:")
    user_a, _ = two_users(conn)
    run_id = backtests.record(conn, run_for(user_a), NOW)

    row = conn.execute(
        "SELECT user_id, streams, model_hash, options FROM backtest_runs WHERE id = ?", (run_id,)
    ).fetchone()
    assert row == (user_a, STREAMS, None, None)


def test_failed_runs_do_not_count() -> None:
    conn = db.connect(":memory:")
    user_a, _ = two_users(conn)
    backtests.record(conn, run_for(user_a, status="failed"), NOW)

    assert backtests.has_success(conn, user_a, KEY) is False


def test_another_users_success_does_not_count() -> None:
    conn = db.connect(":memory:")
    user_a, user_b = two_users(conn)
    backtests.record(conn, run_for(user_a), NOW)

    assert backtests.has_success(conn, user_b, KEY) is False


def test_record_returns_distinct_ids_and_keeps_the_bar_range() -> None:
    conn = db.connect(":memory:")
    user_a, _ = two_users(conn)
    first = backtests.record(conn, run_for(user_a), NOW)
    second = backtests.record(
        conn, replace(run_for(user_a), first_bar_at=None, last_bar_at=None, bar_count=0), NOW
    )

    assert first != second
    row = conn.execute(
        "SELECT requested_start, requested_end, first_bar_at, bar_count FROM backtest_runs "
        "WHERE id = ?",
        (second,),
    ).fetchone()
    assert row == ("2026-11-01", "2026-11-20", None, 0)


def test_chart_is_read_only_for_its_owner_and_a_successful_run() -> None:
    conn = db.connect(":memory:")
    user_a, user_b = two_users(conn)
    charted = backtests.record(conn, replace(run_for(user_a), chart='{"marks":[]}'), NOW)
    failed = backtests.record(conn, replace(run_for(user_a, status="timeout"), chart="{}"), NOW)
    before_charts = backtests.record(conn, run_for(user_a), NOW)

    assert backtests.chart_for(conn, user_a, charted) == '{"marks":[]}'
    assert backtests.chart_for(conn, user_b, charted) is None
    assert backtests.chart_for(conn, user_a, failed) is None
    assert backtests.chart_for(conn, user_a, before_charts) is None
    assert backtests.chart_for(conn, user_a, charted + 100) is None
