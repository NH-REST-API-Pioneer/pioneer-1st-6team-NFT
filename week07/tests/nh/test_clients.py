import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from nh_mcp.domain import UserId
from nh_mcp.keys.service import KeyStore
from nh_mcp.keys.vault import Vault
from nh_mcp.nh.client import Credentials
from nh_mcp.nh.clients import ClientPool, KeyNotRegistered
from nh_mcp.store import db, users

NOW = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)


async def accept(_: Credentials) -> None:
    return None


class Setup:
    def __init__(self) -> None:
        self.conn = db.connect(":memory:")
        vault = Vault(bytes(32))
        self.store = KeyStore(self.conn, vault, accept, lambda: NOW)
        self.pool = ClientPool(self.conn, vault, lambda: NOW)
        self.a = users.get_or_create(self.conn, "g-a", "a@example.com", NOW)
        self.b = users.get_or_create(self.conn, "g-b", "b@example.com", NOW)

    def register(self, user: UserId, key: str) -> None:
        asyncio.run(self.store.register(user, "domestic", Credentials(key, "fake-secret-0000")))


def test_no_key_means_key_not_registered() -> None:
    s = Setup()
    with pytest.raises(KeyNotRegistered):
        asyncio.run(s.pool.client_for(s.a, "domestic"))


def test_same_user_and_market_reuses_the_client() -> None:
    s = Setup()
    s.register(s.a, "fake-key-aaaa")

    async def scenario() -> bool:
        return await s.pool.client_for(s.a, "domestic") is await s.pool.client_for(s.a, "domestic")

    assert asyncio.run(scenario())


def test_users_never_share_a_client() -> None:
    s = Setup()
    s.register(s.a, "fake-key-aaaa")
    with pytest.raises(KeyNotRegistered):
        asyncio.run(s.pool.client_for(s.b, "domestic"))
    s.register(s.b, "fake-key-bbbb")

    async def scenario() -> bool:
        return await s.pool.client_for(s.a, "domestic") is not await s.pool.client_for(
            s.b, "domestic"
        )

    assert asyncio.run(scenario())


def test_replaced_or_deleted_key_drops_the_old_client() -> None:
    s = Setup()
    s.register(s.a, "fake-key-aaaa")

    async def first() -> object:
        return await s.pool.client_for(s.a, "domestic")

    old = asyncio.run(first())
    s.register(s.a, "fake-key-cccc")
    assert asyncio.run(first()) is not old

    s.store.delete_all(s.a)
    with pytest.raises(KeyNotRegistered):
        asyncio.run(first())


def test_using_a_key_is_written_at_most_once_an_hour_and_only_for_that_user() -> None:
    now = [NOW]
    conn = db.connect(":memory:")
    vault = Vault(bytes(32))
    store = KeyStore(conn, vault, accept, lambda: now[0])
    pool = ClientPool(conn, vault, lambda: now[0])
    a = users.get_or_create(conn, "g-a", "a@example.com", NOW)
    b = users.get_or_create(conn, "g-b", "b@example.com", NOW)
    for user in (a, b):
        asyncio.run(store.register(user, "domestic", Credentials("fake-key-aaaa", "fake-secret")))

    def last_used(user: UserId) -> str:
        row: tuple[str] = conn.execute(
            "SELECT last_used_at FROM nh_keys WHERE user_id = ?", (user,)
        ).fetchone()
        return row[0]

    def use_at(moment: datetime) -> str:
        now[0] = moment
        asyncio.run(pool.client_for(a, "domestic"))
        return last_used(a)

    hour, tick = timedelta(hours=1), timedelta(microseconds=1)
    # 등록할 때 적힌 값(save와 같은 isoformat)이 한 시간 동안 그대로다.
    assert use_at(NOW + hour) == NOW.isoformat()
    assert use_at(NOW + hour + tick) == (NOW + hour + tick).isoformat()
    assert use_at(NOW + 2 * hour) == (NOW + hour + tick).isoformat()
    assert use_at(NOW + 2 * hour + 2 * tick) == (NOW + 2 * hour + 2 * tick).isoformat()
    assert last_used(b) == NOW.isoformat()
