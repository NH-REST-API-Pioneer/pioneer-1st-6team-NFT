"""서버 잠금. 한 DB에는 서버 하나만 뜬다(`operations.md` "서버는 한 대, 프로세스는 하나").

서버는 켤 때 DB 폴더의 `server.lock`에 배타 `flock`을 잡고 내려갈 때까지 쥔다. 둘을 띄우면 같은
전략이 두 번 돌기 때문이다. 복구와 키 전체 폐기 명령은 같은 잠금을 기다리지 않고 잡아 보고, 못
잡으면(서버가 떠 있음) 아무것도 바꾸지 않고 멈춘다. 명령이 쥔 동안에는 서버가 뜨지 않는다.

잠금은 파일을 연 프로세스가 죽으면 커널이 푼다. 남은 `server.lock` 파일은 다음 실행을 막지 않는다.
"""

import fcntl
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

LOCK_NAME = "server.lock"


class ServerRunning(Exception):
    """다른 프로세스(떠 있는 서버나 운영자 명령)가 이 DB 폴더의 잠금을 쥐고 있다."""


@contextmanager
def server_lock(data_dir: Path) -> Generator[None]:
    """`data_dir/server.lock`을 기다리지 않고 잡아 블록이 끝날 때까지 쥔다. 못 잡으면
    ServerRunning."""
    path = data_dir / LOCK_NAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ServerRunning(
                f"다른 프로세스가 {path}를 쥐고 있습니다(서버가 떠 있거나 운영자 명령이 도는 중)."
            ) from None
        yield
    finally:
        os.close(fd)
