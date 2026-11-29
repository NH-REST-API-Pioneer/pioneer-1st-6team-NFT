"""상태 점검(`operations.md` "상태 점검"): 밖의 감시 서비스가 두드리는 `GET /healthz`.

로그인 없이 열린 유일한 길이다(불변식 10, M10 사람 승인). 답은 200 `{"ok": true}` 또는 503
`{"ok": false, "failing": [...]}`뿐이다. 사용자 정보, 수치, 오류 문구는 싣지 않는다.

NH·도구 오류는 프로세스 안 5분 창에서 센다(서버 한 대, 프로세스 하나). 다시 시작하면 빈 창으로
시작한다. NH 클라이언트는 이 모듈을 모른다. 서버 조립이 `ErrorWindow.nh_call`을 넣어 준다.
"""

import asyncio
import sqlite3
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, cast

import mcp_types
from fastmcp import FastMCP
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from nh_mcp import envelope
from nh_mcp.domain import Clock

HEALTH_PATH = "/healthz"
# NH 호출과 도구 오류를 세는 창.
WINDOW = timedelta(minutes=5)
# 문턱(잠정, 추측). NH는 창 안에서 이만큼 이상 불렀고 실패가 이 비율 이상이면 실패다.
NH_MIN_CALLS = 20
NH_FAIL_PERCENT = 50
# 창 안의 도구 응답 TEMPORARILY_UNAVAILABLE가 이만큼 이상이면 실패다.
UNAVAILABLE_LIMIT = 30
# 결과를 묶어 두는 시간. 밖에서 자주 두드려도 실행기를 매번 부르지 않는다.
CACHE = timedelta(seconds=30)
HTTP_FAILING = 503
UNAVAILABLE: envelope.ErrorCode = "TEMPORARILY_UNAVAILABLE"
# 사용자별 속도 제한에 걸린 답의 rule(tools.context.ToolContext.too_many). 한 사용자가 너무 자주
# 부른 것이라 서버 문제가 아니다.
RATE_LIMITED = "rate_limited"
# 켜는 중인 전략을 끄려 할 때의 답(tools.strategy). 사용자 행동을 따라가는 잠깐의 상태다.
STARTING = "starting"
# TEMPORARILY_UNAVAILABLE이어도 서버 문제가 아니라 세지 않는 rule.
NOT_TROUBLE = frozenset({RATE_LIMITED, STARTING})


class Check(StrEnum):
    DB = "db"
    EXECUTOR = "executor"
    NH = "nh"
    ERRORS = "errors"


@dataclass(frozen=True)
class Health:
    failing: frozenset[Check]


# 실행기가 살아 있는가(SandboxClient.health). 어떤 실패든 False를 돌려준다.
type Probe = Callable[[], Awaitable[bool]]


class ErrorWindow:
    """지난 5분의 NH 호출 결과와 도구 응답 TEMPORARILY_UNAVAILABLE. 한 이벤트 루프에서만 쓴다."""

    def __init__(self, clock: Clock, span: timedelta = WINDOW) -> None:
        self._clock = clock
        self._span = span
        self._nh: deque[tuple[datetime, bool]] = deque()
        self._unavailable: deque[datetime] = deque()

    def nh_call(self, ok: bool) -> None:
        """NH 호출 하나가 끝났다(nh.client.Observe)."""
        self._nh.append((self._clock(), ok))
        self._trim()

    def tool_unavailable(self) -> None:
        self._unavailable.append(self._clock())
        self._trim()

    def failing(self) -> frozenset[Check]:
        self._trim()
        calls = len(self._nh)
        failed = sum(1 for _, ok in self._nh if not ok)
        out: set[Check] = set()
        if calls >= NH_MIN_CALLS and failed * 100 >= NH_FAIL_PERCENT * calls:
            out.add(Check.NH)
        if len(self._unavailable) >= UNAVAILABLE_LIMIT:
            out.add(Check.ERRORS)
        return frozenset(out)

    def _trim(self) -> None:
        """창 밖으로 나간 것을 버린다. 기록할 때도 버려서 점검이 없어도 쌓이지 않는다."""
        since = self._clock() - self._span
        while self._nh and self._nh[0][0] <= since:
            self._nh.popleft()
        while self._unavailable and self._unavailable[0] <= since:
            self._unavailable.popleft()


def _db_answers(conn: sqlite3.Connection) -> bool:
    """DB 파일을 실제로 읽는다. `SELECT 1`만으로는 파일이 깨져도 답이 온다."""
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except sqlite3.Error:
        return False
    return True


class HealthCheck:
    """네 항목을 보고 결과를 30초 묶어 둔다. 동시에 두드려도 실행기는 한 번만 부른다."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        executor: Probe,
        window: ErrorWindow,
        clock: Clock,
        cache: timedelta = CACHE,
    ) -> None:
        self._conn = conn
        self._executor = executor
        self._window = window
        self._clock = clock
        self._cache = cache
        self._lock = asyncio.Lock()
        self._last: tuple[datetime, Health] | None = None

    async def health(self) -> Health:
        async with self._lock:
            now = self._clock()
            if self._last is None or now - self._last[0] >= self._cache:
                self._last = (now, await self._check())
            return self._last[1]

    async def _check(self) -> Health:
        failing = set(self._window.failing())
        if not _db_answers(self._conn):
            failing.add(Check.DB)
        if not await self._executor():
            failing.add(Check.EXECUTOR)
        return Health(frozenset(failing))


class ToolErrors(Middleware):
    """도구 응답이 TEMPORARILY_UNAVAILABLE이면 센다. NOT_TROUBLE(속도 제한, 켜는 중)은 빼고, 응답은
    그대로 돌려준다. 실행기 자리가 찬 것(sandbox_busy, server_full)은 서버 용량 신호라 센다.

    모든 도구의 응답이 지나가는 곳이라 도구마다 세는 코드를 두지 않는다.
    """

    def __init__(self, window: ErrorWindow) -> None:
        self._window = window

    async def on_call_tool(
        self,
        context: MiddlewareContext[mcp_types.CallToolRequestParams],
        call_next: CallNext[mcp_types.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        result = await call_next(context)
        error = _error(result.structured_content)
        if error.get("code") == UNAVAILABLE and error.get("rule") not in NOT_TROUBLE:
            self._window.tool_unavailable()
        return result


def _error(content: dict[str, Any] | None) -> dict[str, object]:
    """도구 응답(envelope.Response)의 error. 없으면 빈 dict."""
    error = (content or {}).get("error")
    return cast(dict[str, object], error) if isinstance(error, dict) else {}


def add_health(
    mcp: FastMCP, conn: sqlite3.Connection, executor: Probe, clock: Clock
) -> ErrorWindow:
    """`/healthz`를 붙이고 도구 응답의 TEMPORARILY_UNAVAILABLE를 세게 한다. NH 클라이언트가 호출
    판정을 넣을 창을 돌려준다."""
    errors = ErrorWindow(clock)
    check = HealthCheck(conn, executor, errors, clock)

    async def healthz(_: Request) -> Response:
        health = await check.health()
        if not health.failing:
            return JSONResponse({"ok": True})
        names = sorted(item.value for item in health.failing)
        return JSONResponse({"ok": False, "failing": names}, status_code=HTTP_FAILING)

    mcp.add_middleware(ToolErrors(errors))
    mcp.custom_route(HEALTH_PATH, methods=["GET"])(healthz)
    return errors
