"""암호화된 NH 키. 평문 키는 이 모듈에 들어오지 않는다.

모든 조회에 사용자 조건을 건다. 정리 작업(M10)이 쓰는 `unused_users`만 사용자를 가로지르고, 키가
아니라 사용자 id만 돌려준다.

`registered_at`·`last_used_at`은 서버 시계(UTC)의 `isoformat()`이다. 오프셋이 모두 `+00:00`이라
문자열 순서가 시각 순서와 같다(마이크로초가 0이면 소수 자리가 빠지지만 `+`가 `.`보다 앞이다).
"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from nh_mcp.domain import Market, UserId

# `last_used_at`을 다시 적는 간격. 30일 미사용을 세는 데는 1시간이면 충분하고, NH를 부를 때마다 쓰지
# 않는다.
TOUCH_EVERY = timedelta(hours=1)


@dataclass(frozen=True)
class SealedKeyPair:
    sealed_app_key: bytes
    sealed_app_secret: bytes
    app_key_last4: str


def save(
    conn: sqlite3.Connection, user_id: UserId, market: Market, pair: SealedKeyPair, now: datetime
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO nh_keys (user_id, market, sealed_app_key, sealed_app_secret, "
            "app_key_last4, registered_at, last_used_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (user_id, market) DO UPDATE SET "
            "sealed_app_key = excluded.sealed_app_key, "
            "sealed_app_secret = excluded.sealed_app_secret, "
            "app_key_last4 = excluded.app_key_last4, "
            "registered_at = excluded.registered_at, last_used_at = excluded.last_used_at",
            (
                user_id,
                market,
                pair.sealed_app_key,
                pair.sealed_app_secret,
                pair.app_key_last4,
                now.isoformat(),
                now.isoformat(),
            ),
        )


def load(conn: sqlite3.Connection, user_id: UserId, market: Market) -> SealedKeyPair | None:
    row = conn.execute(
        "SELECT sealed_app_key, sealed_app_secret, app_key_last4 FROM nh_keys "
        "WHERE user_id = ? AND market = ?",
        (user_id, market),
    ).fetchone()
    if row is None:
        return None
    return SealedKeyPair(bytes(row[0]), bytes(row[1]), str(row[2]))


def registered_markets(conn: sqlite3.Connection, user_id: UserId) -> list[Market]:
    rows = conn.execute(
        "SELECT market FROM nh_keys WHERE user_id = ? ORDER BY market", (user_id,)
    ).fetchall()
    markets: list[Market] = []
    for (market,) in rows:
        if market == "domestic":
            markets.append("domestic")
        elif market == "overseas":
            markets.append("overseas")
    return markets


def touch(conn: sqlite3.Connection, user_id: UserId, market: Market, now: datetime) -> None:
    """이 키를 지금 썼다고 적는다. 마지막으로 적은 지 TOUCH_EVERY가 지났을 때만 바뀐다."""
    with conn:
        conn.execute(
            "UPDATE nh_keys SET last_used_at = ? "
            "WHERE user_id = ? AND market = ? AND last_used_at < ?",
            (now.isoformat(), user_id, market, (now - TOUCH_EVERY).isoformat()),
        )


def unused_users(conn: sqlite3.Connection, before: datetime) -> list[UserId]:
    """키가 있고, 등록한 모든 시장의 키를 `before`보다 전에 마지막으로 쓴 사용자(id 순)."""
    rows = conn.execute(
        "SELECT user_id FROM nh_keys GROUP BY user_id HAVING MAX(last_used_at) < ? "
        "ORDER BY user_id",
        (before.isoformat(),),
    ).fetchall()
    return [UserId(int(user_id)) for (user_id,) in rows]


def delete_all(conn: sqlite3.Connection, user_id: UserId) -> None:
    with conn:
        conn.execute("DELETE FROM nh_keys WHERE user_id = ?", (user_id,))
