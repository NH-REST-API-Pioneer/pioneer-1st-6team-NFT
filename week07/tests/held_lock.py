"""다른 프로세스가 서버 잠금을 쥔 상태. 운영에서는 떠 있는 서버(다른 컨테이너)가 쥔다."""

import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path

_HOLD = """
import sys
from pathlib import Path
from nh_mcp.ops.server_lock import server_lock
with server_lock(Path(sys.argv[1])):
    print("held", flush=True)
    sys.stdin.read()
"""


@contextmanager
def held_by_another_process(data_dir: Path) -> Generator[subprocess.Popen[str]]:
    """data_dir의 잠금을 쥔 프로세스를 띄우고, 블록이 끝나면 놓게 한다."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(data_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        assert proc.stdout.readline() == "held\n"
        yield proc
    finally:
        with suppress(BrokenPipeError):
            proc.stdin.close()
        proc.wait(timeout=10)
