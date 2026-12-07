"""백업과 복구(M10). 운영자가 서버 컨테이너 안에서 돌린다.

    # 백업: 서버가 떠 있는 채로(하루 한 번 호스트 cron)
    docker compose ... exec -T mcp python -m nh_mcp.ops.backup --dest /backups
    # 복구: 서버를 멈춘 뒤
    docker compose ... stop mcp
    docker compose ... run --rm --no-deps mcp python -m nh_mcp.ops.backup restore \
        --from /backups/nh-mcp-20261130-031500

백업 하나는 `<dest>/nh-mcp-<KST YYYYmmdd-HHMMSS>/` 폴더이고 셋이 든다.
- `nh.db`: SQLite 온라인 백업 API로 뜬 일관된 사본. 서버를 멈추지 않는다. 사본에 `integrity_check`.
- `models/`: 사용자가 올린 모델 파일. 받는 중인 임시 파일(`.upload-…`)은 넣지 않는다.
- `fastmcp/`: FastMCP 집(`FASTMCP_HOME`, 배포는 /data/fastmcp). FastMCP 4.2.4는 여기에 Google 로그인
  상태(등록한 OAuth 클라이언트, 발급한 토큰)를 `oauth-proxy/<지문>/…/<키>.json` 파일로 둔다(SQLite
  아님). 값은 `GOOGLE_CLIENT_SECRET`에서 나온 열쇠로 암호화돼 있고 지문도 그 값에서 나온다. 그래서
  다른 비밀값으로 켜면 이 상태를 못 읽고 사용자가 다시 로그인한다. 쓰는 중인 임시 파일(`*.tmp`)은
  넣지 않는다.

같은 폴더의 `ticks.db`(틱·호가, 크고 30일만 남음)와 `server.lock`은 넣지 않는다. 환경 변수는 하나도
읽어 넣지 않는다. 키 암호문은 DB 안에 암호화된 그대로 가고, 푸는 열쇠(`KEY_ENCRYPTION_KEY`)는 백업과
다른 곳에 둔다.

백업은 dest 안의 임시 폴더(`.partial-…`)에 다 쓰고 검사한 뒤 이름을 바꾼다. 도중에 죽으면 임시
폴더만 남고 다음 백업이 지운다. 백업 모양 이름의 폴더가 KEEP개를 넘으면 오래된 것부터 지운다(다른
폴더는 건드리지 않는다). DB를 먼저 뜨고 모델 파일을 복사하므로, 그 사이(밀리초)에 지운 모델은
목록에만 남을 수 있다.

복구는 서버 잠금(`server.lock`)을 잡지 못하면(서버가 떠 있으면) 아무것도 바꾸지 않는다. 백업 DB의
무결성을 먼저 보고, 셋을 하나씩 바꾼다: 옆 임시 이름에 복사한 뒤 이름만 바꾸고, 바뀐 옛것은
`<이름>.before-restore-<KST 시각>`으로 비켜 둔다(잘못 복구했으면 이름을 되돌린다). DB 옆의 저널
(`nh.db-journal` 등)도 옛 DB와 같이 비켜 둔다. 남은 저널이 새 DB에 적용되면 DB가 깨진다.
`ticks.db`는 그대로 둔다. 두 번 돌려도 셋은 같은 백업 내용이 되고, 비켜 둔 사본만 하나 더 생긴다.

사용자를 가로질러 읽고 쓴다(불변식 8). 서버·도구·에이전트·실행기·서비스는 이 모듈을
import하지 못한다(`pyproject.toml` 금지 계약). 출력은 백업 이름과 크기뿐이다.
"""

import argparse
import os
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import fastmcp

from nh_mcp.domain import KST, Clock
from nh_mcp.models.store import DRAFT_PREFIX
from nh_mcp.ops.server_lock import ServerRunning, server_lock

KEEP = 14
NAME = re.compile(r"nh-mcp-\d{8}-\d{6}")
PARTIAL = ".partial-"
DB = "nh.db"
MODELS = "models"
FASTMCP = "fastmcp"
# SQLite가 DB 옆에 두는 파일. 복구할 때 옛 DB와 같이 비켜 둔다.
SIDECARS = ("-journal", "-wal", "-shm")
# FastMCP 파일 저장소가 쓰는 중인 임시 파일의 꼬리.
SCRATCH_SUFFIX = ".tmp"


class BackupFailed(Exception):
    """백업이나 복구를 하지 않았다(또는 만든 것을 지웠다). 메시지에 사용자 정보는 없다."""


@dataclass(frozen=True)
class DataPaths:
    """서버가 쓰는 곳 중 백업하는 셋."""

    db: Path
    fastmcp: Path

    @property
    def models(self) -> Path:
        """`Settings.models_dir`와 같은 곳(DB 옆 `models/`)."""
        return self.db.parent / MODELS


@dataclass(frozen=True)
class Made:
    name: str
    db_bytes: int
    models_bytes: int
    fastmcp_bytes: int
    pruned: int


def backup(paths: DataPaths, dest: Path, now: datetime) -> Made:
    """dest에 백업 하나를 만들고, 백업이 KEEP개를 넘으면 오래된 것을 지운다."""
    if not dest.is_dir():
        raise BackupFailed(f"백업 폴더가 없습니다: {dest}")
    name = f"nh-mcp-{_stamp(now)}"
    final = dest / name
    if final.exists():
        raise BackupFailed(f"{name}이(가) 이미 있습니다. 1초 뒤 다시 하세요.")
    for left in dest.iterdir():
        if left.is_dir() and left.name.startswith(PARTIAL):
            shutil.rmtree(left)
    work = Path(tempfile.mkdtemp(prefix=PARTIAL, dir=dest))
    try:
        _snapshot(paths.db, work / DB)
        _verify(work / DB)
        _copy_tree(paths.models, work / MODELS)
        _copy_tree(paths.fastmcp, work / FASTMCP)
        work.rename(final)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return Made(
        name,
        _size(final / DB),
        _size(final / MODELS),
        _size(final / FASTMCP),
        _prune(dest),
    )


def restore(paths: DataPaths, source: Path, now: datetime) -> str:
    """서버가 멈춘 동안 셋을 백업 source의 것으로 바꾸고, 비켜 둔 옛것의 꼬리 시각을 돌려준다."""
    paths.db.parent.mkdir(parents=True, exist_ok=True)
    with server_lock(paths.db.parent):
        if not (NAME.fullmatch(source.name) and source.is_dir()):
            raise BackupFailed(f"백업 폴더(nh-mcp-YYYYmmdd-HHMMSS)가 아닙니다: {source}")
        _verify(source / DB)
        for folder in (MODELS, FASTMCP):
            if not (source / folder).is_dir():
                raise BackupFailed(f"백업에 {folder}/가 없습니다: {source}")
        stamp = _stamp(now)
        sidecars = [paths.db.with_name(paths.db.name + tail) for tail in SIDECARS]
        live = [paths.db, *sidecars, paths.models, paths.fastmcp]
        if taken := [str(_aside(p, stamp)) for p in live if _aside(p, stamp).exists()]:
            raise BackupFailed(f"같은 시각의 복구 흔적이 있습니다. 1초 뒤 다시 하세요: {taken}")
        # 저널을 먼저 비켜 둔다. 새 DB를 넣은 뒤에 남으면 다음에 열 때 새 DB에 적용된다.
        for side in sidecars:
            if side.exists():
                side.rename(_aside(side, stamp))
        _swap(source / DB, paths.db, stamp)
        _swap(source / MODELS, paths.models, stamp)
        _swap(source / FASTMCP, paths.fastmcp, stamp)
    return stamp


# ---- 백업 ---------------------------------------------------------------------


def _stamp(now: datetime) -> str:
    return now.astimezone(KST).strftime("%Y%m%d-%H%M%S")


def _open_read_only(path: Path) -> sqlite3.Connection:
    """파일이 없으면 만들지 않고 `sqlite3.OperationalError`다."""
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def _snapshot(source: Path, target: Path) -> None:
    """한 걸음(pages=-1)에 모두 복사한다. 그동안 읽기 잠금을 쥐어 사본은 한 시점의 DB다. 서버의
    쓰기는 그동안 기다린다(서버 연결은 5초까지 기다린다). 여러 걸음으로 나누면 서버가 쓸 때마다
    처음부터 다시 복사한다."""
    try:
        src = _open_read_only(source)
    except sqlite3.OperationalError:
        raise BackupFailed(f"DB를 읽기 전용으로 열 수 없습니다: {source}") from None
    with closing(src), closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def _verify(path: Path) -> None:
    try:
        with closing(_open_read_only(path)) as conn:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.DatabaseError:
        raise BackupFailed(f"SQLite DB로 열 수 없습니다: {path}") from None
    if rows != [("ok",)]:
        raise BackupFailed(f"무결성 검사를 통과하지 못했습니다: {path}")


def _copy_tree(source: Path, target: Path) -> None:
    """source 아래 파일을 target에 같은 경로로 복사한다. source가 없으면 빈 폴더다.

    서버가 쓰는 중이라 도중에 사라진 파일은 건너뛰고, 쓰는 중인 임시 파일은 넣지 않는다. 두 저장소
    모두 임시 파일에 다 쓴 뒤 이름을 바꾸므로, 복사한 파일은 다 쓴 것이다.
    """
    target.mkdir(mode=0o700)
    for top, _, names in os.walk(source):
        for name in names:
            if name.startswith(DRAFT_PREFIX) or name.endswith(SCRATCH_SUFFIX):
                continue
            path = Path(top) / name
            copy = target / path.relative_to(source)
            copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with suppress(FileNotFoundError):
                shutil.copy2(path, copy, follow_symlinks=False)


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _prune(dest: Path) -> int:
    """백업 모양 이름의 폴더만 센다. 이름 순이 시각 순이라 앞에서부터 지운다."""
    names = sorted(p.name for p in dest.iterdir() if p.is_dir() and NAME.fullmatch(p.name))
    old = names[: max(len(names) - KEEP, 0)]
    for name in old:
        shutil.rmtree(dest / name)
    return len(old)


# ---- 복구 ---------------------------------------------------------------------


def _aside(path: Path, stamp: str) -> Path:
    return path.with_name(f"{path.name}.before-restore-{stamp}")


def _swap(copy_from: Path, live: Path, stamp: str) -> None:
    """live를 copy_from의 사본으로 바꾼다. 같은 폴더의 임시 이름에 다 복사한 뒤 이름만 바꾸므로
    live는 언제 멈춰도 옛것이거나 새것이거나 (옛것을 비켜 둔 뒤 멈췄으면) 없다. 다시 돌리면 남은
    임시 이름을 지우고 처음부터 한다."""
    staged = live.with_name(f".{live.name}.restoring")
    if staged.is_dir():
        shutil.rmtree(staged)
    staged.unlink(missing_ok=True)
    if copy_from.is_dir():
        shutil.copytree(copy_from, staged, symlinks=True)
    else:
        shutil.copy2(copy_from, staged)
    if live.exists():
        live.rename(_aside(live, stamp))
    staged.rename(live)


# ---- 명령 ---------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(UTC)


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] = os.environ,
    clock: Clock = _utc_now,
) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m nh_mcp.ops.backup",
        description="nh.db·models·fastmcp 백업(--dest)과 복구(restore --from). ticks.db는 빼고.",
    )
    parser.add_argument("--dest", type=Path, help="백업을 만들 폴더(배포는 /backups)")
    commands = parser.add_subparsers(dest="command")
    back = commands.add_parser("restore", help="서버를 멈춘 뒤 백업 하나로 되돌린다")
    back.add_argument("--from", dest="source", type=Path, required=True, help="백업 폴더")
    args = parser.parse_args(argv)
    db = environ.get("DB_PATH", "").strip()
    if not db:
        parser.error("DB_PATH가 비어 있습니다.")
    paths = DataPaths(Path(db), fastmcp.settings.home)
    try:
        if args.command == "restore":
            if args.dest is not None:
                parser.error("--dest는 백업을 만들 때만 씁니다.")
            stamp = restore(paths, args.source, clock())
            print(
                f"복구 {args.source.name}: nh.db·models·fastmcp를 바꿨습니다. 바꾸기 전 것은 "
                f"*.before-restore-{stamp}에 있고 ticks.db는 그대로입니다. 같은 "
                "KEY_ENCRYPTION_KEY와 GOOGLE_CLIENT_SECRET으로 서버를 켜세요."
            )
            return
        if args.dest is None:
            parser.error("--dest가 필요합니다(복구는 restore --from).")
        made = backup(paths, args.dest, clock())
    except ServerRunning as exc:
        parser.exit(1, f"서버가 떠 있어 복구하지 않았습니다. 서버를 멈춘 뒤 다시 하세요. {exc}\n")
    except BackupFailed as exc:
        parser.exit(1, f"{exc}\n")
    print(
        f"백업 {made.name}: nh.db {made.db_bytes}바이트, models {made.models_bytes}바이트, "
        f"fastmcp {made.fastmcp_bytes}바이트, 지운 옛 백업 {made.pruned}개"
    )


if __name__ == "__main__":
    main()
