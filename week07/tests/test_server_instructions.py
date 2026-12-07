"""서버 안내(instructions): 연결한 AI 클라이언트가 처음 받는 글에 고지가 있다."""

import asyncio

from conftest import Serve
from fakes import World
from fastmcp import Client

from nh_mcp.domain import DISCLAIMER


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
    assert len(prompts) == 5
    assert [p for p in sorted(prompts) if p not in instructions] == []
