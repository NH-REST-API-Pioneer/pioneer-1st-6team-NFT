"""서버 잠금: 한 DB 폴더에는 서버(또는 복구·키 전체 폐기 명령) 하나만."""

import asyncio
import base64
import signal
from pathlib import Path

import fastmcp
import pytest
from held_lock import held_by_another_process

from nh_mcp.config import Settings, load_settings
from nh_mcp.ops.server_lock import ServerRunning, server_lock
from nh_mcp.server import create_server
from nh_mcp.store import db


def settings_in(data: Path) -> Settings:
    return load_settings(
        {
            "PUBLIC_BASE_URL": "http://localhost:8000",
            "GOOGLE_CLIENT_ID": "fake-client-id",
            "GOOGLE_CLIENT_SECRET": "fake-google-secret-0000",
            "ADMIN_EMAILS": "admin@example.com",
            "DB_PATH": str(data / "nh.db"),
            "KEY_ENCRYPTION_KEY": base64.b64encode(bytes(32)).decode(),
            "SANDBOX_URL": "http://executor.test",
            "SANDBOX_TOKEN": "fake-sandbox-token-" + "0" * 16,
        }
    )


def test_the_server_does_not_start_while_another_process_holds_the_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(fastmcp.settings, "home", tmp_path / "fastmcp")
    settings = settings_in(tmp_path)
    app = create_server(settings, db.connect(settings.db_path)).http_app()

    async def start() -> None:
        async with app.router.lifespan_context(app):
            pytest.fail("잠금을 쥔 프로세스가 있는데 서버가 떴습니다.")

    with held_by_another_process(tmp_path), pytest.raises(ServerRunning):
        asyncio.run(start())


def test_the_running_server_keeps_operator_commands_out_until_it_shuts_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(fastmcp.settings, "home", tmp_path / "fastmcp")
    settings = settings_in(tmp_path)
    app = create_server(settings, db.connect(settings.db_path)).http_app()

    async def while_up() -> None:
        async with app.router.lifespan_context(app):
            with pytest.raises(ServerRunning), server_lock(tmp_path):
                pass

    asyncio.run(while_up())

    with server_lock(tmp_path):
        pass


def test_a_lock_left_by_a_process_that_died_does_not_block(tmp_path: Path) -> None:
    with held_by_another_process(tmp_path) as holder:
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=10)

        with server_lock(tmp_path):
            assert (tmp_path / "server.lock").exists()
