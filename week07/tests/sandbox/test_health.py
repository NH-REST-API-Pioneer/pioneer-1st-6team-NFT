"""실행기 `GET /health`와 서버 쪽 `SandboxClient.health()`: 상태 점검이 실행기 죽음을 아는 길."""

import asyncio
from collections.abc import Callable, Coroutine

import httpx2
import pytest

from nh_mcp.domain import SandboxJob, SandboxResult, SessionFailed, SessionJob
from nh_mcp.sandbox import client as sandbox_client
from nh_mcp.sandbox.client import HEALTH_TIMEOUT_SECONDS, SandboxClient
from nh_mcp.sandbox.executor import make_app
from nh_mcp.sandbox.wire import TOKEN_HEADER

TOKEN = "t" * 40

type Handler = Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]]


async def no_run(work: SandboxJob) -> SandboxResult:
    raise AssertionError("상태 점검은 전략을 돌리지 않는다")


async def no_sessions(work: SessionJob) -> SessionFailed:
    raise AssertionError("상태 점검은 세션을 열지 않는다")


def executor() -> httpx2.ASGITransport:
    return httpx2.ASGITransport(app=make_app(TOKEN, no_run, no_sessions))


@pytest.mark.parametrize(
    ("headers", "status", "body"),
    [
        ({TOKEN_HEADER: TOKEN}, 200, {"status": "ok"}),
        ({}, 401, {"status": "unauthorized"}),
        ({TOKEN_HEADER: "wrong"}, 401, {"status": "unauthorized"}),
    ],
)
def test_executor_health_needs_the_token_and_says_only_ok(
    headers: dict[str, str], status: int, body: dict[str, str]
) -> None:
    async def scenario() -> httpx2.Response:
        async with httpx2.AsyncClient(transport=executor(), base_url="http://executor") as http:
            return await http.get("/health", headers=headers)

    response = asyncio.run(scenario())
    assert (response.status_code, response.json()) == (status, body)


def probe(token: str, transport: httpx2.AsyncBaseTransport) -> bool:
    async def scenario() -> bool:
        sandbox = SandboxClient("http://executor:8100", token, transport)
        try:
            return await sandbox.health()
        finally:
            await sandbox.aclose()

    return asyncio.run(scenario())


def test_client_health_is_true_against_the_real_executor_app() -> None:
    assert probe(TOKEN, executor()) is True


def test_client_health_is_false_when_the_token_does_not_match() -> None:
    assert probe("other-token-" + "0" * 30, executor()) is False


async def refused(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("refused", request=request)


async def broken(_: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(500)


async def strange(_: httpx2.Request) -> httpx2.Response:
    raise RuntimeError("예상하지 못한 실패")


@pytest.mark.parametrize("handler", [refused, broken, strange])
def test_client_health_is_false_on_any_failure(handler: Handler) -> None:
    assert probe(TOKEN, httpx2.MockTransport(handler)) is False


def test_client_health_gives_up_at_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """답이 오지 않는 실행기. 마감을 짧게 줄여 벽시계를 오래 기다리지 않는다."""
    monkeypatch.setattr(sandbox_client, "HEALTH_TIMEOUT_SECONDS", 0.01)

    async def hanging(_: httpx2.Request) -> httpx2.Response:
        await asyncio.Event().wait()
        raise AssertionError("닿지 않는다")

    assert probe(TOKEN, httpx2.MockTransport(hanging)) is False


def test_client_health_deadline_is_three_seconds() -> None:
    assert HEALTH_TIMEOUT_SECONDS == 3.0
