"""서버 안내(instructions): 연결한 AI 클라이언트가 처음 받는 글에 고지가 있다."""

import asyncio

from conftest import Serve
from fakes import ADMIN, T0, World, auto_run_on, options_on
from fastmcp import Client

from nh_mcp.domain import DISCLAIMER
from nh_mcp.prompts.roles import ROLES
from nh_mcp.store import users
from nh_mcp.tools.scripts import APPROVAL_TOOLS, MAIN_ONLY


def test_the_server_instructions_carry_the_disclaimer(serve: Serve) -> None:
    world = World()

    async def scenario() -> str | None:
        async with serve(world.mcp) as url, Client(url, auth="admin-token") as client:
            return client.instructions

    instructions = asyncio.run(scenario())

    assert instructions is not None
    assert DISCLAIMER in instructions


def test_the_server_instructions_name_the_script_tool_and_every_script(serve: Serve) -> None:
    """프롬프트는 사람이 골라야 하므로, 에이전트 이름을 들은 AI가 부를 도구와 이름을 안내에
    적는다."""

    async def scenario() -> tuple[str | None, set[str], set[str]]:
        async with serve(World().mcp) as url, Client(url, auth="admin-token") as client:
            tools = {t.name for t in await client.list_tools()}
            prompts = {p.name for p in await client.list_prompts()}
            return client.instructions, tools, prompts

    instructions, tools, prompts = asyncio.run(scenario())

    assert instructions is not None
    assert "get_script" in tools and "get_script(name)" in instructions
    # Claude Code에서 "에이전트"는 서브에이전트(.claude/agents)를 뜻해 그쪽을 찾다 get_script를
    # 부르지 않았다(2026-12-08). 서버의 지시문이라고 적는다.
    assert ".claude/agents" in instructions
    assert len(prompts) == 5
    assert [p for p in sorted(prompts) if p not in instructions] == []


def test_instructions_send_read_only_agents_to_subagents_and_keep_approvals_in_main(
    serve: Serve,
) -> None:
    """서브에이전트 파일은 서버가 줄 수 없어, 띄울 수 있는 클라이언트에 맡기라고 안내한다. 승인 창이
    뜨는 도구와 그 도구로 끝나는 에이전트는 메인에 남긴다. 이름은 모두 서버에 실제로 있어야 한다."""
    world = World(orders_enabled=True)
    user = users.get_or_create(world.conn, "g-admin", ADMIN, T0)
    auto_run_on(world.conn, user)
    options_on(world.conn, user)

    async def scenario() -> tuple[str | None, set[str], set[str]]:
        async with serve(world.mcp) as url, Client(url, auth="admin-token") as client:
            tools = {t.name for t in await client.list_tools()}
            prompts = {p.name for p in await client.list_prompts()}
            return client.instructions, tools, prompts

    instructions, tools, prompts = asyncio.run(scenario())

    assert instructions is not None
    assert set(APPROVAL_TOOLS) <= tools
    # 주문을 내거나 전략을 켜는 에이전트, 그리고 역할 넷을 모두 품은 흐름은 메인에서만 한다.
    ordering = {r.name for r in ROLES if {"place_order", "start_strategy"} & set(r.tools)}
    assert ordering and set(MAIN_ONLY) == ordering | {"strategy_to_order"}
    assert set(MAIN_ONLY) <= prompts
    flat = " ".join(instructions.split())
    rest = flat.partition("서브에이전트를 띄울 수 있으면 ")[2]
    delegable, _, _ = rest.partition(
        "는 서브에이전트 하나에 get_script 지시문을 주고 맡겨도 됩니다"
    )
    assert set(delegable.split(", ")) == prompts - set(MAIN_ONLY)
    assert f"{', '.join(MAIN_ONLY)}는 메인 대화에서 합니다" in flat
    assert f"{', '.join(APPROVAL_TOOLS)}를 부르지 않고" in flat
