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


def test_the_server_instructions_point_to_every_script_resource(serve: Serve) -> None:
    """프롬프트는 사람이 골라야 하므로, 대본 이름을 들은 AI가 읽을 주소를 안내에 적는다."""

    async def scenario() -> tuple[str | None, set[str]]:
        async with serve(World().mcp) as url, Client(url, auth="admin-token") as client:
            listed = {str(r.uri) for r in await client.list_resources()}
            prompts = {p.name for p in await client.list_prompts()}
            return client.instructions, {u for u in listed if u.startswith("prompt://")} | {
                f"prompt://{p}" for p in prompts
            }

    instructions, scripts = asyncio.run(scenario())

    assert instructions is not None
    assert len(scripts) == 5
    assert [s for s in sorted(scripts) if s not in instructions] == []
