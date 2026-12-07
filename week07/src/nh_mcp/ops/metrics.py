"""운영 지표 명령(M9). 감사 로그와 주문·실행 표에서 지표 셋을 뽑아 합계와 분포만 JSON으로 찍는다.

    uv run --env-file .env python -m nh_mcp.ops.metrics --since 2026-11-01 [--until 2026-12-01]

사용자를 가로질러 읽는다(불변식 8). 서버·도구·에이전트·실행기·서비스는 이 모듈을 import하지 못한다
(`pyproject.toml` 금지 계약). 사용자 id는 사용자별로 나눠 읽는 데만 쓰고 출력하지 않는다. 이메일은
읽지 않는다. DB는 읽기 전용(`mode=ro`)으로 연다. 기간은 KST 날짜로 [since, until)이다.

차단율. 감사 로그에서 서버 검사 행을 고르고 그중 막힌 것을 센다.
- 검사 행: `order.preview`·`combo.preview`·`strategy.preview`, 자동 주문(`order.place`에 run_id),
  묶음 다리(`order.place`에 combo_id, `place_leg`가 쓴다), 자동 묶음 판정(`combo.place`에 run_id,
  `place_run`이 다리 전에 묶음 규칙을 본다).
- 막힘: outcome이 blocked 또는 refused(`strategy.preview`의 `StartRefused`). 둘 다 rule이 있다.
- 통과: 미리보기는 issued. 주문과 다리는 보낸 행(order_id가 있거나 cancelled, 실패 행에는 둘 다
  없다). 자동 묶음 판정은 combo_id가 있는 행(판정을 지난 뒤에만 detail에 넣는다).
- 둘 다 아닌 검사 행(invalid, invalid_token, 조회 중 NH 거부 rejected, error)은 undecided로 따로
  세고 분모에서 뺀다.
- `combo.leg`는 보낸 다리의 체결 기록이라 검사가 아니다(그 다리의 `order.place`가 검사다).
- 승인 뒤 막힘: 사람이 승인한 것을 다시 보는 행(run_id·combo_id가 없는 `order.place`, run_id가 없는
  `combo.place`, `strategy.start`)의 막힘. 같은 주문의 두 번째 검사라 분모에 넣지 않는다.
- scope_blocked: 막힌 자동 검사 행 중 rule이 `scope_`로 시작하는 것.
- 세지 못하는 것: 묶음 두 번째 다리의 호가 단위를 몰라 보내지 않고 멈춘 경우는 다리 주문 행이
  없다(`combo.place`의 stop만 남는다).

승인 범위를 벗어난 자동 주문. 보낸 자동 주문(orders의 run_id 행, 보내기 전에 쓴다. 거부·모름
포함)을 같은 사용자의 그 실행 행과 다시 대조한다. 모든 주문에 걸리는 규칙만 위반으로 센다.
- unknown_run: 그 사용자에게 그 실행이 없다.
- outside_run: 실행 시작 전이나 멈춘(일시정지 포함) 뒤에 보냈다.
- suggest_mode: 제안 모드 실행이다(`scope_mode`).
- symbol: 그 실행의 흐름 종목·옵션 종목이 아니다(`scope_symbol`).
만료·하루 주문 수·1회 수량은 늘리는 주문에만 걸리고 줄이는 주문은 받는다(`guard/strategy_scope.py`).
주문 당시 포지션이 남지 않아 가를 수 없으므로 위반으로 세지 않고 allowed_only_if_reducing에 센다.
하루는 KST 날짜이고, 그날 그 실행이 앞서 낸 주문이 daily_orders개 이상이면 넘은 것이다(실행기의
`_orders_today`와 같은 셈).

첫 주문까지 걸린 시간. 기간 안에 가입한 사용자(`users.created_at`)의 가입부터 until 전 첫 접수
주문(ACCEPTED·FILLED·CANCELLED, 손 주문이든 자동이든)과 첫 키 등록(`keys.registered`)까지의 초.
백분위는 가까운 순위(nearest-rank)로 고른 실제 값이고, 중앙값은 짝수 개면 아래쪽 값이다.
"""

import argparse
import json
import os
import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal, cast

from nh_mcp.domain import KST, JsonValue, StrategyScope, UserId
from nh_mcp.store import orders, strategy_runs
from nh_mcp.store.db import parse_stamp
from nh_mcp.store.orders import StoredOrder
from nh_mcp.store.strategy_runs import RunRow

PREVIEWS = frozenset({"order.preview", "combo.preview", "strategy.preview"})
AUDITED = (*sorted(PREVIEWS), "order.place", "combo.place", "strategy.start")
# 서비스가 쓰지만 차단율이 세지 않는 행동(검사가 아니다). 새 행동은 AUDITED나 여기에 넣어야 한다
# (`tests/ops/test_metrics_end_to_end.py`가 서비스 코드의 행동 이름과 맞춘다).
NOT_CHECKS = frozenset(
    {
        "order.approve",
        "order.cancel",
        "order.reconcile",
        "combo.approve",
        "combo.leg",
        "strategy.approve",
        "strategy.auto_run",
        "strategy.stop",
        "limits.set",
        "limits.approve",
        "options.switch",
        "keys.registered",
        "keys.rejected",
        "keys.unverified",
        "keys.deleted",
    }
)
BLOCKS = frozenset({"blocked", "refused"})
ACCEPTED = ("ACCEPTED", "FILLED", "CANCELLED")
RATE_PLACES = Decimal("0.0001")
NOT_CHECKED = (
    "포지션이 필요한 승인 범위 규칙(최대 포지션, 옵션 새 매도, 프리미엄, 손실)은 다시 대조하지"
    " 않는다. 주문 당시 계좌가 남지 않는다.",
    "만료 뒤, 하루 주문 수를 넘어, 1회 수량을 넘어 보낸 자동 주문은 줄이는 주문이면 규칙이"
    " 받는다. 포지션을 몰라 위반으로 세지 않고 allowed_only_if_reducing에 따로 센다.",
    "묶음 두 번째 다리의 호가 단위를 몰라 보내지 않고 멈춘 경우는 차단율에 들어가지 않는다.",
)

type Stage = Literal["check", "recheck"]
type Verdict = Literal["passed", "blocked", "undecided"]


@dataclass(frozen=True)
class Audited:
    """감사 로그 한 줄에서 차단율이 보는 것."""

    stage: Stage
    verdict: Verdict
    rule: str
    automatic: bool


@dataclass(frozen=True)
class FirstOrder:
    users: int  # 기간 안에 가입한 사용자
    ordered: int  # 그중 until 전에 접수된 주문이 있는 사용자
    median_seconds: int | None
    p90_seconds: int | None
    keyed: int  # 그중 until 전에 키를 등록한 사용자
    key_median_seconds: int | None


@dataclass(frozen=True)
class Metrics:
    since: datetime
    until: datetime
    checks: int  # 통과하거나 막힌 서버 검사(분모)
    blocked: int
    blocked_by_rule: Mapping[str, int]
    undecided: int  # 통과도 차단도 아닌 검사 행(분모 밖)
    blocked_after_approval: int  # 승인 뒤 다시 검사에서 막힘(분모 밖)
    auto_sent: int
    out_of_scope_sent: int  # 목표 0
    out_of_scope_by_reason: Mapping[str, int]
    allowed_only_if_reducing: Mapping[str, int]
    scope_blocked: int
    first_order: FirstOrder

    @property
    def block_rate(self) -> Decimal | None:
        if self.checks == 0:
            return None
        return (Decimal(self.blocked) / Decimal(self.checks)).quantize(RATE_PLACES)


@dataclass(frozen=True)
class Sent:
    """보낸 자동 주문 하나와 그것을 낸 실행(없으면 None)."""

    order: StoredOrder
    run: RunRow | None
    earlier_today: int  # 같은 KST 날짜에 그 실행이 앞서 낸 주문 수


def open_read_only(path: Path) -> sqlite3.Connection:
    """읽기 전용으로 연다. 파일이 없으면 만들지 않고 `sqlite3.OperationalError`다."""
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def compute(conn: sqlite3.Connection, since: datetime, until: datetime) -> Metrics:
    audited = list(_audited(conn, since, until))
    checks = [row for row in audited if row.stage == "check"]
    blocked = [row for row in checks if row.verdict == "blocked"]
    sent = _sent(conn, since, until)
    outside: list[str] = []
    reducing: list[str] = []
    for item in sent:
        if item.run is None:
            outside.append("unknown_run")
        elif (reason := _forbidden(item.order, item.run)) is not None:
            outside.append(reason)
        elif loose := _reducing_only(item.order, item.run.run.scope, item.earlier_today):
            reducing.append(loose)
    return Metrics(
        since=since,
        until=until,
        checks=sum(row.verdict != "undecided" for row in checks),
        blocked=len(blocked),
        blocked_by_rule=_tally(row.rule for row in blocked),
        undecided=sum(row.verdict == "undecided" for row in checks),
        blocked_after_approval=sum(
            row.stage == "recheck" and row.verdict == "blocked" for row in audited
        ),
        auto_sent=len(sent),
        out_of_scope_sent=len(outside),
        out_of_scope_by_reason=_tally(outside),
        allowed_only_if_reducing=_tally(reducing),
        scope_blocked=sum(row.automatic and row.rule.startswith("scope_") for row in blocked),
        first_order=_first_order(conn, since, until),
    )


def report(metrics: Metrics) -> dict[str, JsonValue]:
    """찍을 JSON. 합계와 분포만 있다."""
    rate = metrics.block_rate
    first = metrics.first_order
    return {
        "since": metrics.since.isoformat(),
        "until": metrics.until.isoformat(),
        "block_rate": {
            "checks": metrics.checks,
            "blocked": metrics.blocked,
            "rate": None if rate is None else str(rate),
            "by_rule": dict[str, JsonValue](metrics.blocked_by_rule),
            "undecided": metrics.undecided,
            "blocked_after_approval": metrics.blocked_after_approval,
        },
        "out_of_scope": {
            "auto_sent": metrics.auto_sent,
            "out_of_scope_sent": metrics.out_of_scope_sent,
            "by_reason": dict[str, JsonValue](metrics.out_of_scope_by_reason),
            "allowed_only_if_reducing": dict[str, JsonValue](metrics.allowed_only_if_reducing),
            "scope_blocked": metrics.scope_blocked,
        },
        "first_order": {
            "users": first.users,
            "ordered": first.ordered,
            "median_seconds": first.median_seconds,
            "p90_seconds": first.p90_seconds,
            "keyed": first.keyed,
            "key_median_seconds": first.key_median_seconds,
        },
        "limits": list[JsonValue](NOT_CHECKED),
    }


# ---- 차단율 -------------------------------------------------------------------


def _audited(conn: sqlite3.Connection, since: datetime, until: datetime) -> Iterable[Audited]:
    marks = ", ".join("?" * len(AUDITED))
    rows = conn.execute(
        f"SELECT at, action, detail FROM audit_log WHERE action IN ({marks}) ORDER BY id", AUDITED
    )
    for at, action, text in rows:
        if since <= parse_stamp(str(at)) < until:
            yield _classify(str(action), _object(json.loads(str(text))))


def _classify(action: str, detail: Mapping[str, object]) -> Audited:
    automatic = "run_id" in detail
    if action in PREVIEWS:
        stage: Stage = "check"
        passed = detail.get("outcome") == "issued"
    elif action == "order.place":
        stage = "check" if automatic or "combo_id" in detail else "recheck"
        passed = "order_id" in detail or detail.get("cancelled") is True
    elif action == "combo.place":
        stage = "check" if automatic else "recheck"
        passed = "combo_id" in detail
    elif action == "strategy.start":
        stage = "recheck"
        passed = detail.get("outcome") == "started"
    else:
        raise ValueError(f"차단율이 세는 행동이 아닙니다: {action}")
    verdict: Verdict = "passed" if passed else "undecided"
    if detail.get("outcome") in BLOCKS:
        verdict = "blocked"
    rule = detail.get("rule")
    return Audited(stage, verdict, rule if isinstance(rule, str) else "unknown", automatic)


def _object(raw: object) -> Mapping[str, object]:
    if not isinstance(raw, dict):
        raise ValueError("감사 로그 detail이 JSON 객체가 아닙니다.")
    return cast(dict[str, object], raw)


# ---- 승인 범위 ----------------------------------------------------------------


def _sent(conn: sqlite3.Connection, since: datetime, until: datetime) -> list[Sent]:
    """기간 안에 보낸 자동 주문. 하루 주문 수는 기간 밖 주문까지 보고 센다."""
    users = conn.execute("SELECT DISTINCT user_id FROM orders WHERE run_id IS NOT NULL ORDER BY 1")
    out: list[Sent] = []
    for (user,) in users.fetchall():
        uid = UserId(int(user))
        runs = {row.run.run_id: row for row in strategy_runs.list_for(conn, uid)}
        seen: Counter[tuple[str, date]] = Counter()
        for order in orders.list_for(conn, uid):
            if order.run_id is None:
                continue
            day = (order.run_id, order.submitted_at.astimezone(KST).date())
            if since <= order.submitted_at < until:
                out.append(Sent(order, runs.get(order.run_id), seen[day]))
            seen[day] += 1
    return out


def _forbidden(order: StoredOrder, row: RunRow) -> str | None:
    """모든 주문에 걸리는 규칙 중 어긴 것. 실행 창, 모드, 종목 순으로 첫째."""
    run, at = row.run, order.submitted_at
    if at < run.started_at or (row.stopped_at is not None and at > row.stopped_at):
        return "outside_run"
    if run.scope.mode != "auto":
        return "suggest_mode"
    if order.symbol not in run.symbols:
        return "symbol"
    return None


def _reducing_only(order: StoredOrder, scope: StrategyScope, earlier_today: int) -> str | None:
    """늘리는 주문이면 막혔을 규칙. `evaluate_scope`의 순서(만료, 하루 주문 수, 1회 수량)."""
    if order.submitted_at >= scope.expires_at:
        return "after_expiry"
    if earlier_today >= scope.daily_orders:
        return "over_daily_orders"
    if order.quantity > scope.quantity:
        return "over_quantity"
    return None


# ---- 첫 주문 ------------------------------------------------------------------


def _first_order(conn: sqlite3.Connection, since: datetime, until: datetime) -> FirstOrder:
    joined = {
        UserId(int(user)): parse_stamp(str(at))
        for user, at in conn.execute("SELECT id, created_at FROM users")
    }
    cohort = {user: at for user, at in joined.items() if since <= at < until}
    marks = ", ".join("?" * len(ACCEPTED))
    ordered = _firsts(
        conn.execute(
            f"SELECT user_id, submitted_at FROM orders WHERE status IN ({marks})", ACCEPTED
        ),
        until,
    )
    keyed = _firsts(
        conn.execute("SELECT user_id, at FROM audit_log WHERE action = 'keys.registered'"), until
    )
    to_order = [_seconds(ordered[u] - at) for u, at in cohort.items() if u in ordered]
    to_key = [_seconds(keyed[u] - at) for u, at in cohort.items() if u in keyed]
    return FirstOrder(
        users=len(cohort),
        ordered=len(to_order),
        median_seconds=_rank(to_order, 50),
        p90_seconds=_rank(to_order, 90),
        keyed=len(to_key),
        key_median_seconds=_rank(to_key, 50),
    )


def _firsts(rows: sqlite3.Cursor, until: datetime) -> dict[UserId, datetime]:
    """사용자마다 until 전 가장 이른 시각."""
    first: dict[UserId, datetime] = {}
    for user, at in rows:
        uid, moment = UserId(int(user)), parse_stamp(str(at))
        if moment < until and (uid not in first or moment < first[uid]):
            first[uid] = moment
    return first


def _seconds(span: timedelta) -> int:
    return span // timedelta(seconds=1)


def _rank(values: Sequence[int], percent: int) -> int | None:
    """가까운 순위 백분위: 작은 쪽부터 ceil(percent·n/100)번째 값."""
    if not values:
        return None
    return sorted(values)[-(-percent * len(values) // 100) - 1]


def _tally(keys: Iterable[str]) -> dict[str, int]:
    return dict(sorted(Counter(keys).items()))


# ---- 명령 ---------------------------------------------------------------------


def _kst_midnight(day: date) -> datetime:
    return datetime.combine(day, time(), KST)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] = os.environ) -> None:
    parser = argparse.ArgumentParser(
        description="운영 지표: 차단율, 승인 범위를 벗어난 자동 주문, 첫 주문까지 걸린 시간(읽기만)"
    )
    parser.add_argument("--since", required=True, type=date.fromisoformat, help="KST, 그날부터")
    parser.add_argument("--until", type=date.fromisoformat, help="KST, 그날 전까지(없으면 지금)")
    args = parser.parse_args(argv)
    since = _kst_midnight(args.since)
    until = datetime.now(KST) if args.until is None else _kst_midnight(args.until)
    if until <= since:
        parser.error("--until은 --since보다 뒤여야 합니다.")
    path = environ.get("DB_PATH", "").strip()
    if not path:
        parser.error("DB_PATH가 비어 있습니다.")
    try:
        conn = open_read_only(Path(path))
    except sqlite3.OperationalError:
        parser.error(f"DB를 읽기 전용으로 열 수 없습니다: {path}")
    with closing(conn):
        metrics = compute(conn, since, until)
    print(json.dumps(report(metrics), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
