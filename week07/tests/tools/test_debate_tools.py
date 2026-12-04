"""토론 카드 도구 show_debate(M11): 길이·개수·모드를 검사해 그대로 돌려주고, 내 성공한 백테스트가
아닌 backtest_id는 NOT_FOUND다. 결과 화면을 가리킨다. MCP 클라이언트로 실제 HTTP 서버를 부른다."""

import asyncio
from datetime import date
from typing import Any

import pytest
from conftest import Serve
from fakes import ADMIN, T0, World
from fastmcp import Client

from nh_mcp.store import backtests, users
from nh_mcp.store.backtests import NewRun, RunKey
from nh_mcp.tools.debate import (
    MAX_CLAIM,
    MAX_EVIDENCE,
    MAX_IDEA,
    MAX_MISMATCH,
    MAX_MISMATCHES,
    MAX_POINTS,
)
from nh_mcp.tools.report import REPORT_URI

POINT = {"claim": "거래 6번 가운데 2번만 이겼다", "evidence": "totals.trades 6, win_rate 0.3333"}
CARD: dict[str, Any] = {
    "backtest_id": None,
    "idea": "코스피200 선물이 20일 평균보다 2% 넘게 떨어지면 1계약 산다",
    "pro": [POINT],
    "con": [POINT, POINT],
    "pro_rebuttal": [POINT],
    "con_rebuttal": [],
    "mismatches": ["찬성 2번의 '수익 3%'는 자료에 없음"],
    "mode": "subagents",
}
KEY = RunKey("domestic", '{"A016C000":["day"]}', "ab" * 32, "{}", None, None)


def own_run(world: World, chart: str | None = "{}") -> int:
    """admin 사용자의 성공한 백테스트 기록 하나. chart가 None이면 M11 전 기록처럼 차트가 없다."""
    user = users.get_or_create(world.conn, "g-admin", ADMIN, T0)
    run = NewRun(
        user,
        KEY,
        "code",
        "{}",
        (date(2026, 11, 2), date(2026, 11, 30)),
        None,
        None,
        5,
        "ok",
        "{}",
        chart,
    )
    return backtests.record(world.conn, run, T0)


def show(
    serve: Serve, world: World, cards: list[dict[str, Any]], token: str = "admin-token"
) -> list[dict[str, Any]]:
    async def scenario() -> list[dict[str, Any]]:
        answers: list[dict[str, Any]] = []
        async with serve(world.mcp) as url, Client(url, auth=token) as client:
            for card in cards:
                content = (await client.call_tool("show_debate", {"card": card})).structured_content
                assert content is not None
                answers.append(content)
        return answers

    return asyncio.run(scenario())


def test_card_comes_back_unchanged_and_points_to_the_screen(serve: Serve) -> None:
    world = World()
    backtest_id = own_run(world)
    card = CARD | {"backtest_id": backtest_id}

    [answer] = show(serve, world, [card])

    assert answer["ok"] is True, answer
    assert answer["data"] == {"card": card}

    async def listed() -> list[Any]:
        async with serve(world.mcp) as url, Client(url, auth="admin-token") as client:
            return await client.list_tools()

    [tool] = [t for t in asyncio.run(listed()) if t.name == "show_debate"]
    assert tool.meta is not None and tool.meta["ui"]["resourceUri"] == REPORT_URI
    assert tool.annotations is not None and tool.annotations.read_only_hint is True


def test_card_without_a_backtest_is_shown(serve: Serve) -> None:
    [answer] = show(serve, World(), [CARD | {"mode": "main_only"}])

    assert answer["ok"] is True, answer


def test_backtest_that_is_not_my_charted_success_is_not_found(serve: Serve) -> None:
    world = World()
    mine = own_run(world)
    before_charts = own_run(world, chart=None)

    mine_to_other = show(serve, world, [CARD | {"backtest_id": mine}], token="second-admin-token")
    unknown_and_old = show(
        serve, world, [CARD | {"backtest_id": mine + 100}, CARD | {"backtest_id": before_charts}]
    )

    codes = [a["error"]["code"] for a in [*mine_to_other, *unknown_and_old]]
    assert codes == ["NOT_FOUND"] * 3


@pytest.mark.parametrize(
    "change",
    [
        {"pro": [POINT] * 4},
        {"pro_rebuttal": [POINT] * 3},
        {"mode": "judge"},
        {"idea": ""},
        {"idea": "가" * (MAX_IDEA + 1)},
        {"con": [{"claim": "가" * (MAX_CLAIM + 1), "evidence": ""}]},
        {"con": [{"claim": "", "evidence": "totals"}]},
        {"mismatches": ["x"] * (MAX_MISMATCHES + 1)},
    ],
)
def test_card_outside_the_limits_is_invalid(serve: Serve, change: dict[str, Any]) -> None:
    [answer] = show(serve, World(), [CARD | change])

    assert answer["ok"] is False and answer["error"]["code"] == "INVALID_INPUT", answer
    assert answer["error"]["message"].startswith("card.")


def test_description_names_every_limit_the_check_enforces(serve: Serve) -> None:
    """설명에 없는 한도에 걸리면 AI는 고칠 길을 모른다(검증 문장 길이가 빠져 한 번 막혔다)."""

    async def described() -> str:
        async with serve(World().mcp) as url, Client(url, auth="admin-token") as client:
            [tool] = [t for t in await client.list_tools() if t.name == "show_debate"]
            return tool.description or ""

    flat = " ".join(asyncio.run(described()).split())

    expected = [
        f"idea는 사용자 말 그대로 {MAX_IDEA}자까지",
        f"pro·con은 1라운드 답({MAX_POINTS['pro']}개까지)",
        f"2라운드 답({MAX_POINTS['pro_rebuttal']}개까지)",
        f"claim {MAX_CLAIM}자",
        f"{MAX_EVIDENCE}자까지, mismatches",
        f"({MAX_MISMATCHES}개까지, 하나에 {MAX_MISMATCH}자까지)",
    ]
    assert [e for e in expected if e not in flat] == []
