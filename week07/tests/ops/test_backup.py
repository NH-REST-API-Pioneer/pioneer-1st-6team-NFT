"""백업과 복구 명령. 서버의 /data와 같은 모양(nh.db, models/, ticks.db, FastMCP 집)의 폴더로 돈다.

FastMCP 집은 진짜 Google 로그인(OAuth 프록시)이 등록한 클라이언트로 채운다. 복구한 뒤 새 프록시가
그 클라이언트를 찾으면 로그인 상태가 돌아온 것이다.
"""

import asyncio
import base64
import hashlib
import secrets
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import fastmcp
import pytest
from fakes import accept_any_key
from held_lock import held_by_another_process
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from nh_mcp.auth.google import google_provider
from nh_mcp.config import Settings, load_settings
from nh_mcp.domain import UserId, model_hash
from nh_mcp.keys.service import KeyStore
from nh_mcp.keys.vault import Slot, Vault
from nh_mcp.nh.client import Credentials
from nh_mcp.ops.backup import KEEP, BackupFailed, DataPaths, backup, main, restore
from nh_mcp.store import db, models, nh_keys, users
from nh_mcp.store.models import ModelRow

# 2026-12-01 10:00:00 KST
T0 = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)
FIRST = "nh-mcp-20261201-100000"
SECOND = timedelta(seconds=1)
KEY = base64.b64encode(secrets.token_bytes(32)).decode()
APP_KEY = "PSfakeDemoAppKey" + secrets.token_hex(8)
APP_SECRET = "fakeDemoAppSecret" + secrets.token_hex(16)
MODEL = b"model-bytes-" + secrets.token_bytes(64)
TICKS = b"ticks.db stays where it is"


class Data:
    """서버의 /data 하나. 키는 운영과 같은 보관함으로 봉해 넣는다."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dir = root / "data"
        self.dir.mkdir()
        self.backups = root / "backups"
        self.backups.mkdir()
        self.settings: Settings = load_settings(
            {
                "PUBLIC_BASE_URL": "http://localhost:8000",
                "GOOGLE_CLIENT_ID": "fake-client-id",
                "GOOGLE_CLIENT_SECRET": "fake-google-secret-0000",
                "ADMIN_EMAILS": "admin@example.com",
                "DB_PATH": str(self.dir / "nh.db"),
                "KEY_ENCRYPTION_KEY": KEY,
                "SANDBOX_URL": "http://executor.test",
                "SANDBOX_TOKEN": "fake-sandbox-token-" + "0" * 16,
            }
        )
        monkeypatch.setattr(fastmcp.settings, "home", self.dir / "fastmcp")
        self.paths = DataPaths(self.settings.db_path, self.dir / "fastmcp")
        self.conn = db.connect(self.settings.db_path)
        self.vault = Vault(self.settings.key_encryption_key)
        self.keys = KeyStore(self.conn, self.vault, accept_any_key, lambda: T0)
        (self.dir / "ticks.db").write_bytes(TICKS)
        self.owner = self.user("a")

    def user(self, name: str) -> UserId:
        return users.get_or_create(self.conn, f"g-{name}", f"{name}@example.com", T0)

    def register(self, user: UserId) -> None:
        asyncio.run(self.keys.register(user, "domestic", Credentials(APP_KEY, APP_SECRET)))

    def app_key(self, user: UserId) -> str | None:
        pair = nh_keys.load(self.conn, user, "domestic")
        if pair is None:
            return None
        return self.vault.unseal(pair.sealed_app_key, Slot(user, "domestic", "app_key"))

    def model(self, user: UserId, content: bytes) -> Path:
        sha = hashlib.sha256(content).hexdigest()
        path = self.settings.models_dir / str(user) / sha
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        hashed = model_hash(sha)
        assert hashed is not None
        models.add(self.conn, user, ModelRow(hashed, "m.pkl", len(content), T0))
        return path

    def login_client(self, client_id: str) -> None:
        client = OAuthClientInformationFull(
            client_id=client_id, redirect_uris=[AnyUrl("http://localhost:9999/callback")]
        )
        asyncio.run(google_provider(self.settings).register_client(client))

    def has_login_client(self, client_id: str) -> bool:
        """새로 켠 서버의 Google 로그인이 이 클라이언트를 아는가."""
        return asyncio.run(google_provider(self.settings).get_client(client_id)) is not None

    def emails(self) -> list[str]:
        return [str(e) for (e,) in self.conn.execute("SELECT email FROM users ORDER BY id")]

    def reopen(self) -> None:
        """복구는 서버가 멈춘 뒤에 한다. 다시 켠 서버처럼 DB를 새로 연다."""
        self.conn.close()
        self.conn = db.connect(self.settings.db_path)
        self.keys = KeyStore(self.conn, self.vault, accept_any_key, lambda: T0)


def run(data: Data, argv: list[str], at: datetime, capsys: pytest.CaptureFixture[str]) -> str:
    """컨테이너 안처럼 서버의 환경 변수(열쇠 포함)를 다 가진 채 명령을 돌린다."""
    main(argv, {"DB_PATH": str(data.settings.db_path), "KEY_ENCRYPTION_KEY": KEY}, lambda: at)
    return capsys.readouterr().out


def files(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def dump(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return list(conn.iterdump())


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Data:
    data = Data(tmp_path, monkeypatch)
    data.register(data.owner)
    data.model(data.owner, MODEL)
    data.login_client("client-a")
    return data


# ---- 백업 ---------------------------------------------------------------------


def test_backup_holds_the_db_models_and_login_state_and_says_only_its_name_and_sizes(
    data: Data, capsys: pytest.CaptureFixture[str]
) -> None:
    # 받는 중인 모델과 FastMCP가 쓰는 중인 파일은 다 쓴 파일이 아니다.
    (data.settings.models_dir / str(data.owner) / ".upload-abc").write_bytes(b"half")
    (data.dir / "fastmcp" / "oauth-proxy" / "half.tmp").write_bytes(b"half")
    live = files(data.dir)

    out = run(data, ["--dest", str(data.backups)], T0, capsys)

    made = data.backups / FIRST
    login = sum(len(body) for body in files(made / "fastmcp").values())
    assert out.splitlines() == [
        f"백업 {FIRST}: nh.db {(made / 'nh.db').stat().st_size}바이트, "
        f"models {len(MODEL)}바이트, fastmcp {login}바이트, 지운 옛 백업 0개"
    ]
    assert "@" not in out and APP_KEY[-4:] not in out
    assert sorted(p.name for p in made.iterdir()) == ["fastmcp", "models", "nh.db"]
    names = files(made)
    assert not any(name.endswith(("ticks.db", ".tmp")) or ".upload-" in name for name in names)
    with closing(sqlite3.connect(made / "nh.db")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    sha = hashlib.sha256(MODEL).hexdigest()
    assert names[f"models/{data.owner}/{sha}"] == MODEL
    assert any(name.startswith("fastmcp/oauth-proxy/") for name in names)
    assert sorted(p.name for p in data.backups.iterdir()) == [FIRST]
    # 서버 쪽은 그대로다(읽기 전용으로 열고, 잠금도 잡지 않는다).
    assert files(data.dir) == live


def test_backup_never_holds_the_encryption_key_or_a_plain_nh_key(
    data: Data, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEY_ENCRYPTION_KEY", KEY)

    run(data, ["--dest", str(data.backups)], T0, capsys)

    secrets_ = (KEY.encode(), base64.b64decode(KEY), APP_KEY.encode(), APP_SECRET.encode())
    leaks = [name for name, body in files(data.backups).items() for s in secrets_ if s in body]
    assert leaks == []
    # 키는 암호문으로 들어 있어, 같은 열쇠가 있으면 풀린다.
    with closing(sqlite3.connect(data.backups / FIRST / "nh.db")) as copy:
        pair = nh_keys.load(copy, data.owner, "domestic")
    assert pair is not None
    assert (
        data.vault.unseal(pair.sealed_app_key, Slot(data.owner, "domestic", "app_key")) == APP_KEY
    )


def test_backup_never_holds_a_write_the_server_has_not_committed(data: Data) -> None:
    """서버가 큰 트랜잭션을 쓰는 중이면 SQLite는 아직 커밋하지 않은 페이지를 DB 파일에 쓴다(캐시가
    넘침). 파일을 그대로 복사하면 그것이 사본에 들어간다. 백업은 그 트랜잭션이 끝나기를 기다린다."""
    user = data.user("writer")
    writer = db.connect(data.settings.db_path)
    writer.execute("PRAGMA cache_size = 10")
    writer.execute("BEGIN")
    writer.executemany(
        "INSERT INTO audit_log (user_id, at, action, detail) VALUES (?, ?, 'uncommitted', ?)",
        [(user, T0.isoformat(), "x" * 400) for _ in range(5_000)],
    )
    made: list[str] = []
    copying = threading.Thread(
        target=lambda: made.append(backup(data.paths, data.backups, T0).name)
    )
    copying.start()
    copying.join(timeout=1)
    # 서버의 트랜잭션이 끝나지 않았으니 백업도 끝나지 않았다.
    assert made == []
    writer.rollback()
    copying.join(timeout=10)

    with closing(sqlite3.connect(data.backups / made[0] / "nh.db")) as copy:
        assert copy.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert copy.execute(
            "SELECT COUNT(*) FROM audit_log WHERE action = 'uncommitted'"
        ).fetchone() == (0,)


def test_backup_while_the_server_writes_is_a_consistent_copy(data: Data) -> None:
    """서버 연결이 쉬지 않고 쓰는 동안 다섯 번 뜬다. 서버의 쓰기는 실패하지 않는다(백업이 읽는 동안
    기다릴 뿐이다). 한 트랜잭션은 감사 두 줄이라, 사본의 줄 수가 홀수면 쓰는 중간을 뜬 것이다."""
    user = data.user("writer")
    with data.conn:
        data.conn.executemany(
            "INSERT INTO audit_log (user_id, at, action, detail) VALUES (?, ?, 'pad', ?)",
            [(user, T0.isoformat(), "x" * 400) for _ in range(20_000)],
        )
    writer = db.connect(data.settings.db_path)
    stop = threading.Event()
    errors: list[BaseException] = []

    def write() -> None:
        try:
            while not stop.is_set():
                with writer:
                    for _ in range(2):
                        writer.execute(
                            "INSERT INTO audit_log (user_id, at, action, detail) "
                            "VALUES (?, ?, 'pair', '{}')",
                            (user, T0.isoformat()),
                        )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=write)
    thread.start()
    try:
        counts: list[int] = []
        for i in range(5):
            made = backup(data.paths, data.backups, T0 + i * SECOND)
            with closing(sqlite3.connect(data.backups / made.name / "nh.db")) as conn:
                assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                (pairs,) = conn.execute(
                    "SELECT COUNT(*) FROM audit_log WHERE action = 'pair'"
                ).fetchone()
            counts.append(int(pairs))
    finally:
        stop.set()
        thread.join()

    assert errors == []
    assert all(count % 2 == 0 for count in counts), counts
    assert counts == sorted(counts) and counts[-1] > 0


def test_the_fifteenth_backup_removes_the_oldest_and_nothing_else(
    data: Data, capsys: pytest.CaptureFixture[str]
) -> None:
    (data.backups / "keep-me").mkdir()
    (data.backups / "nh-mcp-manual").mkdir()
    (data.backups / "nh-mcp-notes.txt").write_text("not a backup")
    # 지난 백업이 쓰다 죽었다.
    (data.backups / ".partial-dead").mkdir()

    outs = [
        run(data, ["--dest", str(data.backups)], T0 + i * SECOND, capsys) for i in range(KEEP + 1)
    ]

    kept = sorted(p.name for p in data.backups.iterdir() if p.name.startswith("nh-mcp-2"))
    assert len(kept) == KEEP
    assert FIRST not in kept and kept[-1] == "nh-mcp-20261201-100014"
    assert outs[KEEP - 1].endswith("지운 옛 백업 0개\n")
    assert outs[KEEP].endswith("지운 옛 백업 1개\n")
    for other in ("keep-me", "nh-mcp-manual"):
        assert (data.backups / other).is_dir(), other
    assert (data.backups / "nh-mcp-notes.txt").is_file()
    assert not (data.backups / ".partial-dead").exists()


def test_a_failed_backup_leaves_nothing_behind(
    data: Data, capsys: pytest.CaptureFixture[str]
) -> None:
    data.conn.close()
    data.settings.db_path.unlink()

    with pytest.raises(SystemExit) as exit_:
        run(data, ["--dest", str(data.backups)], T0, capsys)

    assert exit_.value.code == 1
    assert "DB를 읽기 전용으로 열 수 없습니다" in capsys.readouterr().err
    assert list(data.backups.iterdir()) == []
    assert not data.settings.db_path.exists()


# ---- 복구 ---------------------------------------------------------------------


def test_restore_brings_the_backup_back_and_keeps_what_it_replaced(
    data: Data, capsys: pytest.CaptureFixture[str]
) -> None:
    run(data, ["--dest", str(data.backups)], T0, capsys)
    # 백업 뒤에 일어난 일: 키를 지우고, 새 사용자가 오고, 모델 파일과 로그인 상태를 잃었다.
    data.keys.delete_all(data.owner)
    data.user("late")
    for path in data.settings.models_dir.rglob("*"):
        if path.is_file():
            path.unlink()
    data.login_client("client-late")
    for path in (data.dir / "fastmcp").rglob("S_client_a-*"):
        path.unlink()
    (data.dir / "ticks.db").write_bytes(TICKS + b" and kept new rows")
    before = dump(data.settings.db_path)
    data.conn.close()
    # 서버가 쓰다 죽어 남은 저널. 새 DB 옆에 남으면 다음에 열 때 새 DB에 적용된다(SQLite가 여는
    # 순간 다루므로 DB를 다 닫은 뒤에 둔다).
    (data.dir / "nh.db-journal").write_bytes(b"journal of the old db")
    at = T0 + timedelta(hours=1)

    out = run(data, ["restore", "--from", str(data.backups / FIRST)], at, capsys)

    assert out.startswith(f"복구 {FIRST}: ") and "before-restore-20261201-110000" in out
    data.reopen()
    assert data.app_key(data.owner) == APP_KEY
    assert data.emails() == ["a@example.com"]
    sha = hashlib.sha256(MODEL).hexdigest()
    assert (data.settings.models_dir / str(data.owner) / sha).read_bytes() == MODEL
    assert data.has_login_client("client-a") and not data.has_login_client("client-late")
    assert (data.dir / "ticks.db").read_bytes() == TICKS + b" and kept new rows"
    # 바뀐 옛것은 이름만 바꿔 남아 있다(이름을 되돌리면 복구 전으로 돌아간다).
    aside = ".before-restore-20261201-110000"
    assert dump(data.dir / f"nh.db{aside}") == before
    assert (data.dir / f"nh.db-journal{aside}").read_bytes() == b"journal of the old db"
    assert not (data.dir / "nh.db-journal").exists()
    assert files(data.dir / f"models{aside}") == {}
    assert any("S_client_late" in name for name in files(data.dir / f"fastmcp{aside}"))
    assert not list(data.dir.glob(".*.restoring"))


def test_restoring_twice_gives_the_same_state(
    data: Data, capsys: pytest.CaptureFixture[str]
) -> None:
    run(data, ["--dest", str(data.backups)], T0, capsys)
    source = data.backups / FIRST
    data.user("late")
    data.conn.close()

    def state() -> tuple[list[str], dict[str, bytes], dict[str, bytes]]:
        return (
            dump(data.settings.db_path),
            files(data.settings.models_dir),
            files(data.dir / "fastmcp"),
        )

    run(data, ["restore", "--from", str(source)], T0 + timedelta(hours=1), capsys)
    once = state()
    run(data, ["restore", "--from", str(source)], T0 + timedelta(hours=2), capsys)

    assert state() == once
    assert once == (dump(source / "nh.db"), files(source / "models"), files(source / "fastmcp"))


def test_a_second_restore_in_the_same_second_keeps_the_first_set_aside_copy(
    data: Data, capsys: pytest.CaptureFixture[str]
) -> None:
    """비켜 둔 사본은 복구 전 원본이다. 같은 이름으로 다시 비켜 두면 원본이 덮여 되돌릴 수 없다."""
    run(data, ["--dest", str(data.backups)], T0, capsys)
    data.user("late")
    original = dump(data.settings.db_path)
    data.conn.close()
    at = T0 + timedelta(hours=1)
    source = data.backups / FIRST
    run(data, ["restore", "--from", str(source)], at, capsys)

    with pytest.raises(SystemExit) as exit_:
        run(data, ["restore", "--from", str(source)], at, capsys)

    assert exit_.value.code == 1
    assert "같은 시각의 복구 흔적" in capsys.readouterr().err
    assert dump(data.dir / "nh.db.before-restore-20261201-110000") == original


def test_restore_refuses_while_the_server_holds_the_lock(
    data: Data, capsys: pytest.CaptureFixture[str]
) -> None:
    run(data, ["--dest", str(data.backups)], T0, capsys)
    data.user("late")

    with held_by_another_process(data.dir):
        before = files(data.dir)
        with pytest.raises(SystemExit) as exit_:
            run(data, ["restore", "--from", str(data.backups / FIRST)], T0 + SECOND, capsys)
        assert files(data.dir) == before

    assert exit_.value.code == 1
    assert "서버가 떠 있어 복구하지 않았습니다" in capsys.readouterr().err
    assert data.emails() == ["a@example.com", "late@example.com"]


def test_restore_refuses_a_damaged_backup_and_changes_nothing(
    data: Data, capsys: pytest.CaptureFixture[str]
) -> None:
    run(data, ["--dest", str(data.backups)], T0, capsys)
    copy = data.backups / FIRST / "nh.db"
    body = bytearray(copy.read_bytes())
    body[100:4096] = bytes(4096 - 100)
    copy.write_bytes(bytes(body))
    data.conn.close()
    before = files(data.dir)

    with pytest.raises(SystemExit):
        run(data, ["restore", "--from", str(data.backups / FIRST)], T0 + SECOND, capsys)
    err = capsys.readouterr().err
    assert "무결성 검사를 통과하지 못했습니다" in err or "SQLite DB로 열 수 없습니다" in err
    with pytest.raises(BackupFailed, match="백업 폴더"):
        restore(data.paths, data.backups, T0 + SECOND)

    # 잠금 파일만 생겼다.
    assert files(data.dir) == {**before, "server.lock": b""}
