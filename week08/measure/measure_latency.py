"""장중 자동 주문 속도 측정 결과를 DB에서 뽑는다. 읽기 전용이고 숫자만 찍는다(사용자·이메일·키 없음).

서버의 week07 폴더에서:
    docker compose -p nh-mcp --env-file .env -f deploy/compose.yaml exec -T mcp \
        python - <run_id> < ../week08/measure/measure_latency.py

주문 한 건을 전략의 결정부터 NH 응답까지 네 시각으로 나눈다(모두 같은 서버 시계, µs로 저장됨).
- 결정: strategy_events `output`의 시각(전략이 목표를 돌려준 때).
- 검사 시작: 감사 로그 `order.place`의 시각 - elapsed_ms(`place_auto`에 들어선 때, ms 내림이라 1ms 안쪽 오차).
- 전송 시작: orders.submitted_at(NH 주문 API를 부르기 바로 앞).
- 전송 끝: orders.updated_at(NH 주문 API 응답을 받은 바로 뒤).
"""

import json
import os
import sqlite3
import statistics
import sys
from datetime import datetime, timedelta


def stats(name: str, xs: list[float], unit: str) -> None:
    if not xs:
        print(f"{name}: 없음")
        return
    xs = sorted(xs)
    p95 = xs[min(len(xs) - 1, round(0.95 * (len(xs) - 1)))]
    print(
        f"{name}: n={len(xs)} 중앙값={statistics.median(xs):.1f}{unit} "
        f"p95={p95:.1f}{unit} 최소={xs[0]:.1f}{unit} 최대={xs[-1]:.1f}{unit}"
    )


def ms(later: datetime, earlier: datetime) -> float:
    return (later - earlier).total_seconds() * 1000


run_id = sys.argv[1]
conn = sqlite3.connect(f"file:{os.environ['DB_PATH']}?mode=ro", uri=True)
row = conn.execute("SELECT user_id FROM strategy_runs WHERE run_id = ?", (run_id,)).fetchone()
if row is None:
    sys.exit("그 run_id가 없습니다")
user = row[0]
events = conn.execute(
    "SELECT at, kind, detail FROM strategy_events WHERE run_id = ? ORDER BY id", (run_id,)
).fetchall()
if not events:
    sys.exit("그 run의 이벤트가 없습니다")

sent: dict[int, tuple[str, datetime, datetime]] = {
    order_id: (status, datetime.fromisoformat(submitted), datetime.fromisoformat(updated))
    for order_id, status, submitted, updated in conn.execute(
        "SELECT id, status, submitted_at, updated_at FROM orders WHERE user_id = ? AND run_id = ?",
        (user, run_id),
    )
}
checked: dict[int, datetime] = {}
for at, detail in conn.execute(
    "SELECT at, detail FROM audit_log WHERE user_id = ? AND action = 'order.place'", (user,)
):
    d = json.loads(detail)
    if d.get("run_id") == run_id and "order_id" in d and "elapsed_ms" in d:
        checked[int(d["order_id"])] = datetime.fromisoformat(at) - timedelta(
            milliseconds=int(d["elapsed_ms"])
        )

# 출력 바로 다음의 접수된 주문만 그 결정의 주문으로 본다. 멈출 때 정리 주문처럼 출력 없이 난 주문은 뺀다.
decided: dict[int, datetime] = {}
after_close: list[float] = []
pending: datetime | None = None
for at, kind, detail in events:
    when = datetime.fromisoformat(at)
    if kind == "output":
        after_close.append((when - when.replace(second=0, microsecond=0)).total_seconds())
        pending = when
    elif kind in ("order", "warning"):
        order_id = json.loads(detail).get("order_id")
        if pending is not None and order_id is not None:
            decided[int(order_id)] = pending
        pending = None

prep: list[float] = []
check: list[float] = []
send: list[float] = []
total: list[float] = []
for order_id, decision in decided.items():
    status, submitted, updated = sent[order_id]
    start = checked.get(order_id)
    if status != "ACCEPTED" or start is None:
        continue
    prep.append(ms(start, decision))
    check.append(ms(submitted, start))
    send.append(ms(updated, submitted))
    total.append(ms(updated, decision))

statuses: dict[str, int] = {}
for status, _, _ in sent.values():
    statuses[status] = statuses.get(status, 0) + 1
first = datetime.fromisoformat(events[0][0])
last = datetime.fromisoformat(events[-1][0])
print(
    f"측정 구간(UTC): {first.isoformat(timespec='seconds')} ~ {last.isoformat(timespec='seconds')}"
)
print(f"이 실행의 주문 상태: {statuses}, 결정과 짝지은 접수 주문: {len(total)}건")
stats("봉 마감 → 결정(전략 출력)", after_close, "초")
stats("결정 → NH 응답 (합계)", total, "ms")
stats("  1. 실행기 준비(걸린 주문 정리, 계좌 읽기)", prep, "ms")
stats("  2. 주문 전 검사(시세, 계좌, 주문 가능 수량, 규칙)", check, "ms")
stats("  3. NH 주문 API 왕복", send, "ms")
