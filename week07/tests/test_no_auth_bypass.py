"""로그인을 건너뛰는 길이 운영 코드에 없게 막는다(안전 불변식 10)."""

import asyncio
import base64
import inspect
import re
from pathlib import Path

import fastmcp
import httpx2
import pytest
from conftest import Serve
from fastmcp import FastMCP
from fastmcp.server.auth.providers.google import GoogleProvider
from starlette.routing import Route

from nh_mcp.config import Settings, load_settings
from nh_mcp.server import build_server, create_server, run_options
from nh_mcp.store import db

SRC = Path(__file__).resolve().parents[1] / "src"
# 테스트에서만 쓰는 인증기. 운영 코드에 나오면 안 된다.
TEST_ONLY_AUTH = ("StaticTokenVerifier", "DebugTokenVerifier", "InMemoryOAuthProvider")
PUBLIC = "mcp.example.com"
# 로그인 없이 거절 말고 다른 답을 줘도 되는 길. 여기에 없는 길은 로그인 없이 부르면 거절돼야 한다.
# MCP 로그인(FastMCP의 Google OAuth)이 쓰는 공개 메타데이터 둘과, 밖의 감시 서비스가 두드리는
# 상태 점검(M10 사람 승인)뿐이다.
OPEN_PATHS = frozenset(
    {
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource/mcp",
        "/healthz",
    }
)
# 로그인이 없어 거절한 답: 로그인으로 보냄(302·303), 요청이 맞지 않음(400, 로그인 상태·CSRF 없음),
# 인증 없음(401), 막음(403), 없는 메서드(405), 다른 주소(421).
REFUSED = frozenset({302, 303, 400, 401, 403, 405, 421})


def production_settings(tmp_path: Path, orders: bool) -> Settings:
    return load_settings(
        {
            "PUBLIC_BASE_URL": f"https://{PUBLIC}",
            "GOOGLE_CLIENT_ID": "fake-client-id",
            "GOOGLE_CLIENT_SECRET": "fake-google-secret-0000",
            "ADMIN_EMAILS": "admin@example.com",
            "DB_PATH": str(tmp_path / "nh.db"),
            "KEY_ENCRYPTION_KEY": base64.b64encode(bytes(32)).decode(),
            # 닿지 않는 실행기. 상태 점검은 503으로 답한다.
            "SANDBOX_URL": "http://127.0.0.1:9",
            "SANDBOX_TOKEN": "fake-sandbox-token-" + "0" * 16,
            "ORDERS_ENABLED": "true" if orders else "false",
        }
    )


def routes(server: FastMCP) -> list[Route]:
    """운영 앱의 HTTP 길 전부(MCP 입구, OAuth, 웹 화면, 상태 점검)."""
    found = server.http_app().routes
    # Mount처럼 안에 길을 더 품은 것이 생기면 이 검사를 그에 맞게 넓혀야 한다.
    assert all(isinstance(route, Route) for route in found)
    return [route for route in found if isinstance(route, Route)]


async def answers_without_login(
    serve: Serve, server: FastMCP, settings: Settings
) -> dict[tuple[str, str], httpx2.Response]:
    """길마다, 메서드마다 쿠키도 토큰도 없이 부른 답. Host와 Origin은 공개 주소다."""
    options = run_options(settings)
    headers = {"Host": PUBLIC, "Origin": f"https://{PUBLIC}"}
    found: dict[tuple[str, str], httpx2.Response] = {}
    async with (
        serve(
            server,
            allowed_hosts=options["allowed_hosts"],
            allowed_origins=options["allowed_origins"],
        ) as url,
        httpx2.AsyncClient() as http,
    ):
        base = url.removesuffix("/mcp")
        for route in routes(server):
            path = re.sub(r"\{[^}]+\}", "x", route.path)
            for method in sorted(route.methods or ()):
                found[(method, route.path)] = await http.request(
                    method, base + path, headers=headers
                )
    return found


def leaks(answers: dict[tuple[str, str], httpx2.Response]) -> list[tuple[str, str, int]]:
    """열린 길 목록 밖에서 거절하지 않은 답."""
    return [
        (method, path, answer.status_code)
        for (method, path), answer in answers.items()
        if path not in OPEN_PATHS and answer.status_code not in REFUSED
    ]


def test_server_cannot_be_built_without_auth() -> None:
    params = inspect.signature(build_server).parameters
    assert params["auth"].default is inspect.Parameter.empty
    assert params["gate"].default is inspect.Parameter.empty


def test_production_server_uses_google_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Google 로그인이 OAuth 상태를 저장할 폴더를 테스트용으로 돌린다.
    monkeypatch.setattr(fastmcp.settings, "home", tmp_path)
    settings = load_settings(
        {
            "PUBLIC_BASE_URL": "http://localhost:8000",
            "GOOGLE_CLIENT_ID": "fake-client-id",
            "GOOGLE_CLIENT_SECRET": "fake-google-secret-0000",
            "ADMIN_EMAILS": "admin@example.com",
            "DB_PATH": str(tmp_path / "nh.db"),
            "KEY_ENCRYPTION_KEY": base64.b64encode(bytes(32)).decode(),
            "SANDBOX_URL": "http://executor.test",
            "SANDBOX_TOKEN": "fake-sandbox-token-" + "0" * 16,
        }
    )
    server = create_server(settings, db.connect(":memory:"))
    assert isinstance(server.auth, GoogleProvider)


def test_source_has_no_test_only_auth() -> None:
    files = sorted(SRC.rglob("*.py"))
    assert files
    offenders = [
        f"{path.relative_to(SRC)}: {name}"
        for path in files
        for name in TEST_ONLY_AUTH
        if name in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


@pytest.mark.parametrize("orders", [False, True])
def test_only_listed_paths_answer_without_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, serve: Serve, orders: bool
) -> None:
    """로그인 없이 거절 말고 다른 답을 주는 길은 `OPEN_PATHS`뿐이다. 새 길이 로그인을 거치지 않으면
    여기서 걸린다."""
    monkeypatch.setattr(fastmcp.settings, "home", tmp_path)
    settings = production_settings(tmp_path, orders)
    server = create_server(settings, db.connect(":memory:"))

    answers = asyncio.run(answers_without_login(serve, server, settings))

    assert leaks(answers) == []
    # 목록의 길이 모두 실제로 있다(지운 길이 목록에 남아 있지 않다).
    assert OPEN_PATHS.issubset(path for _, path in answers)
    # MCP 입구는 로그인을 요구한다.
    assert {m: answers[(m, "/mcp")].status_code for m in ("GET", "POST", "DELETE")} == {
        "GET": 401,
        "POST": 401,
        "DELETE": 401,
    }
    # 상태 점검은 성공·실패와 실패한 항목 이름만 준다.
    healthz = answers[("GET", "/healthz")]
    assert (healthz.status_code, healthz.json()) == (503, {"ok": False, "failing": ["executor"]})
