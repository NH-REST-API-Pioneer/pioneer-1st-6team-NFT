"""감사 로그. 키와 NH 토큰은 처음부터 넣지 않는다."""

import json
import sqlite3
from datetime import datetime

from nh_mcp.domain import JsonValue, UserId


def record(
    conn: sqlite3.Connection,
    user_id: UserId,
    action: str,
    detail: dict[str, JsonValue],
    now: datetime,
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO audit_log (user_id, at, action, detail) VALUES (?, ?, ?, ?)",
            (user_id, now.isoformat(), action, json.dumps(detail, ensure_ascii=False)),
        )


def delete_before(conn: sqlite3.Connection, before: datetime) -> int:
    """`at`이 `before`보다 이른 행을 지우고 지운 수를 돌려준다. 정리 작업만 쓴다(사용자를 가로지름).

    `at`은 `record`가 쓴 `isoformat()`이라 기준 시각도 같은 형식으로 견준다. 서버 시계가 UTC라
    모든 행의 오프셋이 `+00:00`이고, 한 오프셋 안에서는 문자열 순서가 시각 순서와 같다. 마이크로초가
    0이면 `isoformat`이 소수 자리를 빼지만(`…:00+00:00`), `+`가 `.`보다 앞이라 순서는 그대로다.
    """
    with conn:
        cursor = conn.execute("DELETE FROM audit_log WHERE at < ?", (before.isoformat(),))
    return cursor.rowcount
