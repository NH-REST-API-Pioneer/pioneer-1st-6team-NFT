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
