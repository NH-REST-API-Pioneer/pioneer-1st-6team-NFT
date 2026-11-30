"""운영 지표 명령: 손으로 넣은 감사 로그·주문·실행 행을 손 계산과 맞춘다.

행은 서버가 쓰는 store 함수로 넣고, 감사 detail은 그 행을 쓰는 서비스 코드의 모양을 따른다(막힘은
`services.orders.failure` 그대로).
"""

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast

import pytest

from nh_mcp.domain import KST, JsonValue, OrderRequest, StrategyScope, UserId
from nh_mcp.ops.metrics import Metrics, compute, main, open_read_only
from nh_mcp.services.orders import RiskBlocked, failure
from nh_mcp.services.queries import Unavailable
from nh_mcp.store import audit, db, orders, strategy_runs
from nh_mcp.store.orders import OrderStatus, Origin, Outcome
from nh_mcp.store.strategy_runs import Change, StrategyRun

ALICE = UserId(987001)
BOB = UserId(987002)
EMAILS = {ALICE: "alice-metrics@example.com", BOB: "bob-metrics@example.com"}
FUT = "A0565000"
OPT = "B0566355"
OTHER = "A0569000"
RUN = "run-7f3a9c"
SINCE = datetime(2026, 11, 2, tzinfo=KST)
UNTIL = datetime(2026, 11, 4, tzinfo=KST)
SCOPE = StrategyScope(
    quantity=2,
    max_position=4,
    daily_orders=3,
    daily_loss=Decimal("500000"),
    expires_at=datetime(2026, 11, 3, 15, tzinfo=KST),
    on_loss="hold",
    mode="auto",
)
FUTURE = OrderRequest("domestic", FUT, "buy", "limit", 1, Decimal("350.25"))
OPTION = replace(FUTURE, symbol=OPT)
ELSEWHERE = replace(FUTURE, symbol=OTHER)
ORDER_JSON: dict[str, JsonValue] = {
    "market": "domestic",
    "symbol": FUT,
    "side": "buy",
    "type": "limit",
    "quantity": 1,
    "price": "350.25",
}


def kst(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=KST)


TEN = kst(2, 10)


def join(conn: sqlite3.Connection, user: UserId, at: datetime) -> None:
    """가입(`store.users.get_or_create`처럼 UTC isoformat). 이미 있으면 가입 시각만 바꾼다."""
    with conn:
        conn.execute(
            "INSERT INTO users (id, google_sub, email, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET created_at = excluded.created_at",
            (user, f"g-{user}", EMAILS.get(user, f"u{user}@example.com"), stamp_of(at)),
        )


def stamp_of(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


@pytest.fixture
def path(tmp_path: Path) -> Path:
    """빈 DB. ALICE·BOB은 기간 전에 가입해 있다."""
    target = tmp_path / "nh.db"
    with closing(db.connect(target)) as conn:
        join(conn, ALICE, kst(1, 9))
        join(conn, BOB, kst(1, 9))
    return target


def measure(path: Path, since: datetime = SINCE, until: datetime = UNTIL) -> Metrics:
    with closing(open_read_only(path)) as read_only:
        return compute(read_only, since, until)


def log(
    conn: sqlite3.Connection, action: str, detail: Mapping[str, JsonValue], at: datetime = TEN
) -> None:
    audit.record(conn, ALICE, action, {**detail, "elapsed_ms": 3}, at.astimezone(UTC))


def blocked(rule: str) -> dict[str, JsonValue]:
    return failure(RiskBlocked(rule, "막혔습니다."))


def placed(order_id: int) -> dict[str, JsonValue]:
    """`OrderService._placed`가 남기는 보낸 결과."""
    return {"outcome": "accepted", "order_id": order_id, "msg_cd": None}


def start_run(
    conn: sqlite3.Connection,
    user: UserId = ALICE,
    run_id: str = RUN,
    scope: StrategyScope = SCOPE,
    stopped: datetime | None = None,
) -> None:
    run = StrategyRun(
        run_id=run_id,
        user_id=user,
        market="domestic",
        streams={FUT: frozenset({"minute"})},
        code_hash="c" * 64,
        params={},
        model_hash=None,
        scope=scope,
        started_at=kst(2, 8).astimezone(UTC),
        option_symbols=frozenset({OPT}),
    )
    strategy_runs.insert(conn, run)
    strategy_runs.set_state(conn, user, run_id, Change("starting", "running", None), kst(2, 8))
    if stopped is not None:
        change = Change("running", "stopped", "user")
        strategy_runs.set_state(conn, user, run_id, change, stopped.astimezone(UTC))


def send(
    conn: sqlite3.Connection,
    at: datetime,
    *,
    who: tuple[UserId, str | None] = (ALICE, RUN),
    order: OrderRequest = FUTURE,
    status: OrderStatus = "ACCEPTED",
) -> None:
    """`OrderService._submit`처럼 SUBMITTED 행을 쓰고 응답으로 바꾼다. who는 (사용자, run_id)."""
    user, run_id = who
    moment = at.astimezone(UTC)
    order_id = orders.insert_submitted(conn, user, order, moment, Origin(run_id=run_id))
    orders.update(conn, user, order_id, Outcome(status, nh_order_no=str(order_id)), moment)


# ---- 차단율 -------------------------------------------------------------------


def test_previews_are_checks_and_only_their_blocks_count_as_blocked(path: Path) -> None:
    with closing(db.connect(path)) as conn:
        for action in ("order.preview", "order.preview", "combo.preview", "strategy.preview"):
            log(conn, action, {"outcome": "issued", "warnings": []})
        log(conn, "order.preview", {"order": ORDER_JSON} | blocked("max_position"))
        log(conn, "combo.preview", {"resume": False} | blocked("combo_loss_limit"))
        # services/strategy.py `_failure`: StartRefused는 refused이고 rule이 있다.
        log(conn, "strategy.preview", {"outcome": "refused", "rule": "symbol_in_use"})
        log(conn, "order.preview", {"order": ORDER_JSON} | failure(Unavailable()))
        log(conn, "strategy.preview", {"outcome": "invalid"})

    metrics = measure(path)

    assert metrics.checks == 7
    assert metrics.blocked == 3
    assert metrics.blocked_by_rule == {
        "combo_loss_limit": 1,
        "max_position": 1,
        "symbol_in_use": 1,
    }
    assert metrics.undecided == 2
    assert metrics.block_rate == Decimal("0.4286")


def test_auto_orders_legs_and_auto_combo_judgements_are_checks(path: Path) -> None:
    auto: dict[str, JsonValue] = {"order": ORDER_JSON, "run_id": RUN}
    leg: dict[str, JsonValue] = {"order": ORDER_JSON, "combo_id": "c0ffee"}
    with closing(db.connect(path)) as conn:
        log(conn, "order.place", auto | {"warnings": []} | placed(1))
        log(conn, "order.place", auto | {"warnings": [], "outcome": "unknown", "cancelled": True})
        log(conn, "order.place", auto | blocked("scope_symbol"))
        log(conn, "order.place", auto | blocked("max_position"))
        log(conn, "order.place", auto | failure(Unavailable()))
        log(conn, "order.place", leg | {"run_id": RUN, "warnings": []} | placed(2))
        log(conn, "order.place", leg | {"run_id": RUN} | blocked("scope_premium"))
        log(conn, "order.place", leg | placed(3))
        combo: dict[str, JsonValue] = {"combo": {}, "run_id": RUN}
        log(conn, "combo.place", combo | blocked("combo_loss_limit"))
        settled: dict[str, JsonValue] = {"combo_id": "c0ffee", "outcome": "partial", "rule": None}
        log(conn, "combo.place", combo | settled)
        # 보낸 다리의 체결 기록. 그 다리의 order.place가 이미 검사다.
        log(conn, "combo.leg", {"combo_id": "c0ffee", "order_id": 2, "outcome": "filled"})

    metrics = measure(path)

    assert metrics.checks == 9
    assert metrics.blocked == 4
    assert metrics.blocked_by_rule == {
        "combo_loss_limit": 1,
        "max_position": 1,
        "scope_premium": 1,
        "scope_symbol": 1,
    }
    assert metrics.undecided == 1
    assert metrics.scope_blocked == 2


def test_rechecks_after_approval_are_counted_apart_from_the_rate(path: Path) -> None:
    manual: dict[str, JsonValue] = {"order": ORDER_JSON}
    with closing(db.connect(path)) as conn:
        log(conn, "order.preview", {"outcome": "issued", "warnings": []})
        log(conn, "order.approve", manual | {"outcome": "approved"})
        log(conn, "order.place", manual | blocked("warning_changed"))
        log(conn, "order.approve", manual | {"outcome": "approved"})
        log(conn, "order.place", manual | placed(1))
        # 거절한 승인은 다시 검사하지 않는다(order.place 행이 없다).
        log(conn, "order.approve", manual | {"outcome": "declined"})
        log(conn, "order.place", {"outcome": "invalid_token"})
        log(conn, "strategy.approve", {"outcome": "approved"})
        log(conn, "strategy.start", {"outcome": "refused", "rule": "symbol_in_use"})
        log(conn, "strategy.start", {"outcome": "started", "run_id": RUN})
        log(conn, "combo.approve", {"combo_id": "c0ffee", "outcome": "approved"})
        log(conn, "combo.place", {"combo_id": "c0ffee"} | blocked("combo_running"))

    metrics = measure(path)

    assert (metrics.checks, metrics.blocked, metrics.undecided) == (1, 0, 0)
    assert metrics.block_rate == Decimal("0.0000")
    assert metrics.blocked_after_approval == 3


def test_the_period_takes_since_and_stops_before_until(path: Path) -> None:
    tick = timedelta(microseconds=1)
    with closing(db.connect(path)) as conn:
        for i, at in enumerate((SINCE - tick, SINCE, UNTIL - tick, UNTIL)):
            log(conn, "order.preview", {"order": ORDER_JSON} | blocked("max_position"), at)
            join(conn, UserId(987200 + i), at)
        start_run(conn)
        for at in (SINCE - tick, SINCE + timedelta(hours=9), UNTIL - tick, UNTIL):
            send(conn, at)

    metrics = measure(path)

    assert (metrics.checks, metrics.blocked) == (2, 2)
    assert metrics.first_order.users == 2
    assert metrics.auto_sent == 2


def test_nothing_recorded_gives_zeros_and_no_rate(path: Path) -> None:
    metrics = measure(path)

    assert (metrics.checks, metrics.blocked, metrics.auto_sent, metrics.out_of_scope_sent) == (
        0,
        0,
        0,
        0,
    )
    assert metrics.block_rate is None
    assert metrics.first_order.median_seconds is None


# ---- 승인 범위 ----------------------------------------------------------------


def test_a_blocked_auto_order_is_scope_blocked_and_was_never_sent(path: Path) -> None:
    with closing(db.connect(path)) as conn:
        start_run(conn)
        log(conn, "order.place", {"order": ORDER_JSON, "run_id": RUN} | blocked("scope_expired"))

    metrics = measure(path)

    assert metrics.scope_blocked == 1
    assert (metrics.auto_sent, metrics.out_of_scope_sent) == (0, 0)


def test_auto_orders_on_the_runs_futures_and_options_are_in_scope(path: Path) -> None:
    with closing(db.connect(path)) as conn:
        start_run(conn)
        send(conn, kst(2, 9))
        send(conn, kst(2, 10), order=OPTION, status="REJECTED")
        send(conn, kst(2, 11), who=(ALICE, None), order=ELSEWHERE)

    metrics = measure(path)

    assert metrics.auto_sent == 2
    assert metrics.out_of_scope_sent == 0
    assert metrics.out_of_scope_by_reason == {}
    assert metrics.allowed_only_if_reducing == {}


def test_an_auto_order_on_a_symbol_the_run_did_not_approve_is_out_of_scope(path: Path) -> None:
    with closing(db.connect(path)) as conn:
        start_run(conn)
        send(conn, kst(2, 9))
        send(conn, kst(2, 10), order=ELSEWHERE)

    metrics = measure(path)

    assert metrics.auto_sent == 2
    assert metrics.out_of_scope_sent == 1
    assert metrics.out_of_scope_by_reason == {"symbol": 1}


def test_orders_outside_the_run_window_a_suggest_run_or_an_unknown_run_are_out_of_scope(
    path: Path,
) -> None:
    with closing(db.connect(path)) as conn:
        start_run(conn, stopped=kst(2, 12))
        start_run(conn, run_id="suggest", scope=replace(SCOPE, mode="suggest"))
        start_run(conn, user=BOB, run_id="bobs")
        send(conn, kst(2, 7))  # 시작 전
        send(conn, kst(2, 11))
        send(conn, kst(2, 13))  # 멈춘 뒤
        send(conn, kst(2, 9), who=(ALICE, "suggest"))
        send(conn, kst(2, 9), who=(ALICE, "nowhere"))
        send(conn, kst(2, 9), who=(ALICE, "bobs"))  # 남의 실행

    metrics = measure(path)

    assert metrics.auto_sent == 6
    assert metrics.out_of_scope_sent == 5
    assert metrics.out_of_scope_by_reason == {
        "outside_run": 2,
        "suggest_mode": 1,
        "unknown_run": 2,
    }


def test_expiry_daily_orders_and_quantity_are_reported_apart_not_flagged(path: Path) -> None:
    with closing(db.connect(path)) as conn:
        start_run(conn, scope=replace(SCOPE, daily_orders=2))
        send(conn, kst(2, 9))
        send(conn, kst(2, 9, 1))
        send(conn, kst(2, 9, 2))  # 그날 셋째 주문
        send(
            conn, kst(3, 0, 30), order=replace(FUTURE, quantity=5)
        )  # KST로는 다음 날 첫 주문(UTC로는 같은 날)
        send(conn, kst(3, 15))  # 만료 시각

    metrics = measure(path)

    assert metrics.auto_sent == 5
    assert metrics.out_of_scope_sent == 0
    assert metrics.allowed_only_if_reducing == {
        "after_expiry": 1,
        "over_daily_orders": 1,
        "over_quantity": 1,
    }


def test_the_daily_count_includes_that_days_orders_before_since(path: Path) -> None:
    with closing(db.connect(path)) as conn:
        start_run(conn, scope=replace(SCOPE, daily_orders=2))
        send(conn, kst(2, 9))
        send(conn, kst(2, 9, 1))
        send(conn, kst(2, 9, 2))

    metrics = measure(path, since=kst(2, 9, 2))

    assert metrics.auto_sent == 1
    assert metrics.allowed_only_if_reducing == {"over_daily_orders": 1}


# ---- 첫 주문 ------------------------------------------------------------------


def test_time_to_first_accepted_order_and_first_key_from_signup(path: Path) -> None:
    carol, dave, erin = UserId(987003), UserId(987004), UserId(987005)
    with closing(db.connect(path)) as conn:
        join(conn, ALICE, kst(2, 9))
        join(conn, BOB, kst(2, 10))
        join(conn, carol, kst(1, 9))  # 기간 전 가입
        join(conn, dave, kst(3, 12))  # 키도 주문도 없음
        join(conn, erin, kst(3, 20))  # 첫 주문이 until 뒤
        for user, at in ((ALICE, kst(2, 9, 10)), (ALICE, kst(3, 9)), (BOB, kst(2, 10, 30))):
            audit.record(conn, user, "keys.registered", {"market": "domestic"}, at.astimezone(UTC))
        send(conn, kst(2, 9, 1), who=(ALICE, None), status="REJECTED")
        send(conn, kst(2, 9, 30), who=(ALICE, None))
        send(conn, kst(3, 10), who=(BOB, None), status="FILLED")
        send(conn, kst(2, 9), who=(carol, None))
        send(conn, kst(4, 1), who=(erin, None))

    first = measure(path).first_order

    assert (first.users, first.ordered, first.keyed) == (4, 2, 2)
    assert (first.median_seconds, first.p90_seconds) == (1800, 86400)
    assert first.key_median_seconds == 600


def test_percentiles_are_real_values_by_nearest_rank(path: Path) -> None:
    with closing(db.connect(path)) as conn:
        for k in range(1, 11):
            user = UserId(987100 + k)
            join(conn, user, kst(2, 0))
            send(conn, kst(2, k), who=(user, None))

    first = measure(path).first_order

    assert (first.users, first.ordered) == (10, 10)
    assert (first.median_seconds, first.p90_seconds) == (5 * 3600, 9 * 3600)


# ---- 읽기 전용과 출력 ---------------------------------------------------------


def test_the_read_only_connection_refuses_writes_and_creates_no_file(
    path: Path, tmp_path: Path
) -> None:
    with closing(open_read_only(path)) as read_only, pytest.raises(sqlite3.OperationalError):
        read_only.execute(
            "INSERT INTO audit_log (user_id, at, action, detail) VALUES (1, '', '', '')"
        )
    missing = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        open_read_only(missing)
    assert not missing.exists()


def build_everything(conn: sqlite3.Connection) -> None:
    join(conn, ALICE, kst(2, 9))
    join(conn, BOB, kst(2, 10))
    start_run(conn)
    key: dict[str, JsonValue] = {"market": "domestic", "last4": "9f3c"}
    audit.record(conn, ALICE, "keys.registered", key, kst(2, 9, 5).astimezone(UTC))
    log(conn, "order.preview", {"outcome": "issued", "warnings": []})
    log(conn, "order.preview", {"order": ORDER_JSON} | blocked("max_position"))
    log(conn, "order.place", {"order": ORDER_JSON, "run_id": RUN} | placed(1))
    send(conn, kst(2, 9, 30))
    send(conn, kst(2, 10), order=ELSEWHERE)


def test_compute_reads_no_email_and_no_keys(path: Path) -> None:
    with closing(db.connect(path)) as conn:
        build_everything(conn)

    def guard(action: int, table: str | None, column: str | None, *_: str | None) -> int:
        secret = (table, column) == ("users", "email") or table in ("nh_keys", "confirm_tokens")
        return (
            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and secret else sqlite3.SQLITE_OK
        )

    with closing(open_read_only(path)) as read_only:
        read_only.set_authorizer(guard)
        metrics = compute(read_only, SINCE, UNTIL)

    assert metrics.out_of_scope_sent == 1


def run_main(path: Path, capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    main(["--since", "2026-11-02", "--until", "2026-11-04", *argv], {"DB_PATH": str(path)})
    return capsys.readouterr().out


def test_main_prints_the_metrics_of_the_db_in_db_path(
    path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(db.connect(path)) as conn:
        build_everything(conn)

    printed = json.loads(run_main(path, capsys))

    assert printed["since"] == "2026-11-02T00:00:00+09:00"
    assert printed["until"] == "2026-11-04T00:00:00+09:00"
    assert printed["block_rate"] == {
        "checks": 3,
        "blocked": 1,
        "rate": "0.3333",
        "by_rule": {"max_position": 1},
        "undecided": 0,
        "blocked_after_approval": 0,
    }
    assert printed["out_of_scope"] == {
        "auto_sent": 2,
        "out_of_scope_sent": 1,
        "by_reason": {"symbol": 1},
        "allowed_only_if_reducing": {},
        "scope_blocked": 0,
    }
    assert printed["first_order"] == {
        "users": 2,
        "ordered": 1,
        "median_seconds": 1800,
        "p90_seconds": 1800,
        "keyed": 1,
        "key_median_seconds": 300,
    }
    assert any("최대 포지션" in line for line in printed["limits"])


def scalars(value: object) -> Iterator[object]:
    if isinstance(value, dict):
        for key, item in cast(dict[str, object], value).items():
            yield key
            yield from scalars(item)
    elif isinstance(value, list):
        for item in cast(list[object], value):
            yield from scalars(item)
    else:
        yield value


def test_the_output_has_no_user_ids_emails_or_run_ids(
    path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(db.connect(path)) as conn:
        build_everything(conn)

    out = run_main(path, capsys)

    values = list(scalars(json.loads(out)))
    assert ALICE not in values
    assert BOB not in values
    for secret in (*EMAILS.values(), "alice-metrics", str(ALICE), str(BOB), RUN, "9f3c"):
        assert secret not in out


def test_main_refuses_an_empty_db_path_and_a_backwards_period(path: Path) -> None:
    with pytest.raises(SystemExit):
        main(["--since", "2026-11-02"], {"DB_PATH": " "})
    with pytest.raises(SystemExit):
        main(["--since", "2026-11-04", "--until", "2026-11-02"], {"DB_PATH": str(path)})
