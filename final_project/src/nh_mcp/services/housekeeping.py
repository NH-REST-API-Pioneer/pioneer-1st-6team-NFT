"""정리 작업(M10): 만료 토큰, 90일 지난 감사 로그·백테스트 기록, 30일 동안 쓰지 않은 키.

`sweep`은 지금 DB 상태에서 지울 것을 다시 계산하고 그 차이만 지운다. 두 번 돌리면 두 번째는 모두
0이고, 중간에 죽으면 다음 차례가 마저 지운다. 서버가 도는 동안 켤 때 한 번, 그 뒤 1시간마다 돈다
(`running`). 나이는 모두 "기준 시각보다 이르면 지움"이라 딱 보관 기간만큼 지난 것은 남는다.

- 백테스트 기록: 멈추지 않은 전략 실행(`starting`·`running`·`paused`)과 사용자·키(`RunKey`:
  시장·흐름·옵션 범위·코드·파라미터·모델)가 같은 성공 기록은 나이와 상관없이 남긴다. 그 실행이
  돌리는 코드 원문은 그 기록에만 있고, 같은 전략을 다시 켜는 `preview_strategy`(`has_success`)와
  `start_strategy`(`code_for`)가 바로 그 키의 성공 기록을 찾는다. 실패한 기록과 다른 키는 아무도
  읽지 않는다.
- 키: 등록한 모든 시장의 키를 30일 넘게 쓰지 않은 사용자를 `ConnectionService.disconnect`로
  지운다. 사용자가 지울 때와 같은 길이라 전략·틱 저장·NH 클라이언트가 함께 정리되고, 감사
  `keys.deleted`에 `{"reason": "unused"}`가 남는다. 끊기가 사용자 단위라 시장마다가 아니라
  사용자마다 센다. 멈추지 않은 전략이 있거나 틱을 저장 중인 사용자는 남긴다(웹소켓은 처음 한 번만
  키를 써서 `last_used_at`이 낡아도 키를 쓰는 중이다).
- 사용자를 가로질러 지우기만 하고 값을 밖으로 내보내지 않는다(불변식 8, M10 사람 승인). 로그는
  합계만.
"""

import asyncio
import logging
import sqlite3
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from nh_mcp.domain import Clock, UserId
from nh_mcp.services.connection import ConnectionService
from nh_mcp.store import audit, backtests, confirm_tokens, nh_keys, recordings, strategy_runs

log = logging.getLogger(__name__)

type Sleep = Callable[[timedelta], Awaitable[None]]

SWEEP_EVERY = timedelta(hours=1)


@dataclass(frozen=True)
class Retention:
    audit: timedelta = timedelta(days=90)
    backtests: timedelta = timedelta(days=90)
    unused_key: timedelta = timedelta(days=30)
    # 만료 뒤 하루는 남겨 CONFIRM_EXPIRED("만료됨")를 "없는 토큰"과 가려 알려 준다.
    token_grace: timedelta = timedelta(days=1)


@dataclass(frozen=True)
class SweepResult:
    tokens: int
    audit: int
    backtests: int
    # 키를 지운 사용자 수.
    keys: int


class Housekeeping:
    def __init__(
        self,
        conn: sqlite3.Connection,
        connection: ConnectionService,
        retention: Retention = Retention(),
    ) -> None:
        self._conn = conn
        self._connection = connection
        self._retention = retention

    async def sweep(self, now: datetime) -> SweepResult:
        keep = self._retention
        tokens = confirm_tokens.delete_expired(self._conn, now - keep.token_grace)
        logged = audit.delete_before(self._conn, now - keep.audit)
        runs = backtests.delete_stale(self._conn, now - keep.backtests)
        cutoff = now - keep.unused_key
        deleted = 0
        for user in self._unused(cutoff):
            # 앞 사용자를 끊는 동안 이 사용자가 키를 쓰거나 저장·전략을 켰으면 남긴다.
            if user in self._unused(cutoff):
                await self._connection.disconnect(user, "unused")
                deleted += 1
        return SweepResult(tokens, logged, runs, deleted)

    def _unused(self, cutoff: datetime) -> list[UserId]:
        held = strategy_runs.unstopped_users(self._conn) | recordings.load_all(self._conn).keys()
        return [user for user in nh_keys.unused_users(self._conn, cutoff) if user not in held]

    @asynccontextmanager
    async def running(self, clock: Clock, sleep: Sleep) -> AsyncGenerator[None]:
        """켤 때 한 번, 그 뒤 SWEEP_EVERY마다 정리한다. 나갈 때 돌던 정리를 멈춘다."""
        task = asyncio.create_task(self._loop(clock, sleep))
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _loop(self, clock: Clock, sleep: Sleep) -> None:
        while True:
            try:
                done = await self.sweep(clock())
            except Exception as exc:
                # 예외 문구에는 무엇이 들었을지 모른다(키·이메일). 종류만 남긴다.
                log.warning(
                    "정리 작업이 실패했습니다(%s). 다음 차례에 다시 합니다.", type(exc).__name__
                )
            else:
                log.info(
                    "정리 작업: 확인 토큰 %d, 감사 로그 %d, 백테스트 기록 %d, 키를 지운 사용자 %d",
                    done.tokens,
                    done.audit,
                    done.backtests,
                    done.keys,
                )
            await sleep(SWEEP_EVERY)
