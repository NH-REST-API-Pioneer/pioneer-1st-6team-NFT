"""에이전트(MCP 프롬프트): 목록은 역할 넷과 흐름 하나, 흐름은 인자 없이 역할 본문 넷을 차례로 담고,
에이전트에 나온 도구·리소스는 모두 서버에 있고, 지킬 문장이 있고, 역할의 market은 두 값만 받는다.

에이전트가 고르는 도구가 다 보이도록 주문 스위치를 켠 서버에서 "자동 실행"과 "옵션"을 켠
사용자로 본다.
"""

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from conftest import Serve
from fakes import ADMIN, T0, World, auto_run_on, options_on
from fastmcp import Client
from mcp.shared.exceptions import MCPError
from mcp_types import PromptMessage, TextContent

from nh_mcp.prompts.roles import ROLES
from nh_mcp.store import users

FLOW = "strategy_to_order"
IDEA = "코스피200 선물이 20일 평균보다 2% 넘게 떨어지면 1계약 사고 평균에 오면 판다"

# 흐름 머리말이 담는 문장: 아이디어는 사용자의 말에서, 시장은 고른 종목에서 읽는다.
IDEA_FROM_MESSAGE = "사용자의 아이디어는 사용자가 이 에이전트를 부르며 보낸 말 전체다"
ASK_FOR_IDEA = "아이디어가 없으면 무엇을 언제 사고팔고 싶은지 먼저 묻는다"
MARKET_FROM_SYMBOL = "search_symbol 결과의 market을 market 인자를 받는 도구에 넣는다"

# 에이전트가 반드시 담는 문장. 흐름에는 모두, 역할을 따로 부를 때는 그 역할에 닿는 것이 있어야 한다.
SHOW_AS_IS = "미리보기 결과를 그대로 보여 준다"
APPROVE_FIRST = (
    "사용자가 승인한 뒤에만 실행 도구(place_order, start_strategy, place_combo)를 부른다"
)
NO_DETOUR = "다른 종목이나 수량으로 우회하지 않는다"
ASK_AFTER_BLOCK = "사유를 설명하고 사용자에게 어떻게 할지 묻는다"
UNKNOWN = "UNKNOWN_STATE"
NO_RESEND = "같은 주문을 다시 보내지 않고 get_orders로 확인한다"
NOT_ADVICE = "투자 권유가 아니다"
MOCK_SERVER = "주문은 NH 모의 서버로 나간다"
TURN_ON_AT_KEYS = "등록 화면(/keys)에서 그 묶음을 켜고"
HUMAN_APPROVES_LIMITS = "처음 정하기와 올리기는 사람이 승인해야 한다"
# 찬반 토론: 서브에이전트는 도구 없이 자료만 보고, 메인은 판정하지 않는다(2026-12-01).
DEBATERS_DO_NOT_SEE_EACH_OTHER = "둘은 서로의 답을 보지 못한다"
DEBATERS_USE_NO_TOOLS = "도구를 부르지 않는다. 주문, 미리보기, 한도, 전략 켜기는 하지 않는다"
DEBATERS_INVENT_NO_NUMBERS = "자료에 없는 숫자를 지어내지 않는다"
ROUNDS_END_AT_TWO = "라운드는 여기서 끝낸다"
NO_MAIN_VERDICT = "메인이 어느 쪽이 맞다고 정하지 않는다"
SAY_WHEN_SOLO = "그렇게 했다고 사용자에게 알린다"
NO_SECRET_TWEAKS = "사용자 몰래 조건을 바꾸지 않는다"
SHOW_DEBATE_CARD = "show_debate(card)로 같은 답을 카드로 띄운다"
DEBATE_MUST_SAY = (
    DEBATERS_DO_NOT_SEE_EACH_OTHER,
    DEBATERS_USE_NO_TOOLS,
    DEBATERS_INVENT_NO_NUMBERS,
    ROUNDS_END_AT_TWO,
    NO_MAIN_VERDICT,
    SAY_WHEN_SOLO,
    NO_SECRET_TWEAKS,
    SHOW_DEBATE_CARD,
)

FLOW_MUST_SAY = (
    SHOW_AS_IS,
    APPROVE_FIRST,
    NO_DETOUR,
    ASK_AFTER_BLOCK,
    UNKNOWN,
    NO_RESEND,
    NOT_ADVICE,
    MOCK_SERVER,
    TURN_ON_AT_KEYS,
    HUMAN_APPROVES_LIMITS,
    *DEBATE_MUST_SAY,
)
ROLE_MUST_SAY: Mapping[str, tuple[str, ...]] = {
    "analyst": (NOT_ADVICE, TURN_ON_AT_KEYS),
    "debate": (NOT_ADVICE, *DEBATE_MUST_SAY),
    "trader": (
        SHOW_AS_IS,
        APPROVE_FIRST,
        NO_DETOUR,
        UNKNOWN,
        NO_RESEND,
        MOCK_SERVER,
        TURN_ON_AT_KEYS,
    ),
    "risk_coach": (NO_DETOUR, HUMAN_APPROVES_LIMITS),
}

# 소문자 밑줄 이름(예: get_orders). 뒤에 한국어 조사가 붙어도 잡는다. 점 뒤의 이름은 칸
# (예: card.backtest_id)이라 빼고 본다. 도구 이름은 점 뒤에 오지 않는다.
SNAKE = re.compile(r"(?<![A-Za-z0-9_.])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![A-Za-z0-9_])")
URI = re.compile(r"[a-z]+://[A-Za-z0-9/_-]+")


@dataclass(frozen=True)
class Seen:
    tools: frozenset[str]
    resources: frozenset[str]
    # 프롬프트 이름 → (필수 인자, 선택 인자)
    prompts: Mapping[str, tuple[frozenset[str], frozenset[str]]]
    flow: str
    # (역할 이름, 시장) → 받은 글
    texts: Mapping[tuple[str, str], str]


def text_of(messages: Sequence[PromptMessage]) -> str:
    parts: list[str] = []
    for message in messages:
        assert isinstance(message.content, TextContent), message
        parts.append(message.content.text)
    return "\n".join(parts)


async def look(serve: Serve) -> Seen:
    world = World(orders_enabled=True)
    user = users.get_or_create(world.conn, "g-admin", ADMIN, T0)
    auto_run_on(world.conn, user)
    options_on(world.conn, user)
    async with serve(world.mcp) as url, Client(url, auth="admin-token") as client:
        tools = frozenset(t.name for t in await client.list_tools())
        resources = frozenset(str(r.uri) for r in await client.list_resources())
        prompts: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        for prompt in await client.list_prompts():
            arguments = prompt.arguments or []
            prompts[prompt.name] = (
                frozenset(a.name for a in arguments if a.required),
                frozenset(a.name for a in arguments if not a.required),
            )
        flow = text_of((await client.get_prompt(FLOW)).messages)
        texts: dict[tuple[str, str], str] = {}
        for role in ROLES:
            for market in ("domestic", "overseas"):
                result = await client.get_prompt(role.name, {"market": market})
                texts[(role.name, market)] = text_of(result.messages)
    return Seen(tools, resources, prompts, flow, texts)


def tool_like(text: str, tools: frozenset[str]) -> set[str]:
    """글에 나온 이름 가운데 도구 이름처럼 생긴 것: 등록된 도구의 동사(get, preview, place …)로
    시작하는 밑줄 이름. 도구 이름이 바뀌면 옛 이름이 여기 남아 등록된 도구가 아니게 된다."""
    verbs = {name.split("_", 1)[0] for name in tools if "_" in name}
    return {word for word in SNAKE.findall(text) if word.split("_", 1)[0] in verbs}


@pytest.fixture
def seen(serve: Serve) -> Seen:
    return asyncio.run(look(serve))


def test_lists_the_four_roles_and_the_flow(seen: Seen) -> None:
    assert seen.prompts == {
        "analyst": (frozenset(), frozenset({"market"})),
        "debate": (frozenset(), frozenset({"market"})),
        "trader": (frozenset(), frozenset({"market"})),
        "risk_coach": (frozenset(), frozenset({"market"})),
        # 흐름은 인자가 없다. Claude Code는 명령 뒤 글을 띄어쓰기로 잘라 인자마다 한 낱말만
        # 넣는다(2.1.306 실측). 인자가 있으면 아이디어가 잘리거나 둘째 낱말이 market에 들어간다.
        FLOW: (frozenset(), frozenset()),
    }


def claude_code_arguments(declared: Sequence[str], typed: str) -> dict[str, str]:
    """Claude Code 2.1.306이 `/mcp__<서버>__<에이전트> <글>`에서 서버로 보내는 인자(실측).

    글이 없으면 없음, 있으면 띄어쓰기로 잘라 선언된 인자에 차례로 넣고 남는 낱말은 버린다.
    따옴표로 묶어도 그대로 잘린다.
    """
    return dict(zip(declared, typed.split(" "), strict=False)) if typed else {}


@pytest.mark.parametrize(
    ("name", "typed", "market"),
    [
        (FLOW, IDEA, None),
        (FLOW, "", None),
        ("analyst", "", "domestic"),
        ("trader", "overseas", "overseas"),
    ],
)
def test_claude_code_command_renders_whatever_follows_the_name(
    serve: Serve, name: str, typed: str, market: str | None
) -> None:
    async def scenario() -> str:
        async with serve(World().mcp) as url, Client(url, auth="admin-token") as client:
            listed = {p.name: p for p in await client.list_prompts()}
            declared = [a.name for a in listed[name].arguments or []]
            result = await client.get_prompt(name, claude_code_arguments(declared, typed))
            return text_of(result.messages)

    text = asyncio.run(scenario())
    if market is None:
        assert missing(text, (IDEA_FROM_MESSAGE, ASK_FOR_IDEA)) == []
    else:
        assert f'market="{market}"' in text


def test_flow_carries_the_role_bodies_in_order_after_where_idea_and_market_come_from(
    seen: Seen,
) -> None:
    header = seen.flow[: seen.flow.index(ROLES[0].body)]
    assert missing(header, (IDEA_FROM_MESSAGE, ASK_FOR_IDEA, MARKET_FROM_SYMBOL)) == []
    starts = [seen.flow.index(role.body) for role in ROLES]
    assert starts == sorted(starts)
    # 역할을 따로 부르면 같은 본문이 온다.
    for market in ("domestic", "overseas"):
        for role in ROLES:
            assert role.body in seen.texts[(role.name, market)]
            assert f'market="{market}"' in seen.texts[(role.name, market)]


def test_every_tool_and_resource_named_in_a_prompt_is_on_the_server(seen: Seen) -> None:
    for key, text in [*seen.texts.items(), (FLOW, seen.flow)]:
        assert tool_like(text, seen.tools) <= seen.tools, key
        assert set(URI.findall(text)) <= seen.resources, key
    for role in ROLES:
        assert set(role.tools) <= seen.tools, role.name


def test_each_role_declares_exactly_the_tools_its_body_names(seen: Seen) -> None:
    for role in ROLES:
        assert tool_like(role.body, seen.tools) == set(role.tools), role.name


def missing(text: str, sentences: tuple[str, ...]) -> list[str]:
    """글에 없는 문장. 줄바꿈과 들여쓰기는 띄어쓰기 하나로 본다(AI가 읽는 뜻은 같다)."""
    flat = " ".join(text.split())
    return [s for s in sentences if s not in flat]


def test_flow_holds_the_sentences_the_script_must_keep(seen: Seen) -> None:
    assert missing(seen.flow, FLOW_MUST_SAY) == []
    for market in ("domestic", "overseas"):
        for name, sentences in ROLE_MUST_SAY.items():
            assert missing(seen.texts[(name, market)], sentences) == [], (name, market)


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("analyst", {"market": "korea"}),
        ("debate", {"market": "Domestic"}),
        ("trader", {"market": ""}),
        ("risk_coach", {"market": "overseas "}),
    ],
)
def test_market_outside_domestic_and_overseas_is_refused(
    serve: Serve, name: str, args: dict[str, str]
) -> None:
    async def scenario() -> None:
        async with serve(World().mcp) as url, Client(url, auth="admin-token") as client:
            with pytest.raises(MCPError):
                await client.get_prompt(name, args)

    asyncio.run(scenario())


def test_user_not_on_the_allow_list_gets_no_prompts(serve: Serve) -> None:
    async def scenario() -> list[str]:
        async with serve(World().mcp) as url, Client(url, auth="outsider-token") as client:
            names = [p.name for p in await client.list_prompts()]
            with pytest.raises(MCPError):
                await client.get_prompt(FLOW)
            return names

    assert asyncio.run(scenario()) == []


async def get_scripts(serve: Serve, token: str) -> dict[str, dict[str, Any]]:
    """에이전트마다 도구 get_script의 응답. 도구를 부르지 못하면 {}."""
    answers: dict[str, dict[str, Any]] = {}
    async with serve(World().mcp) as url, Client(url, auth=token) as client:
        for name in [*(role.name for role in ROLES), FLOW, "judge"]:
            try:
                called = await client.call_tool("get_script", {"name": name})
            except Exception:
                answers[name] = {}
                continue
            assert called.structured_content is not None
            answers[name] = called.structured_content
    return answers


def test_every_script_comes_from_a_tool_the_ai_can_call(serve: Serve, seen: Seen) -> None:
    """프롬프트는 사람이 골라야 하고, 리소스는 못 읽는 클라이언트가 있다(Desktop Code 탭)."""
    answers = asyncio.run(get_scripts(serve, "admin-token"))

    assert answers[FLOW]["data"] == {"name": FLOW, "script": seen.flow}
    for role in ROLES:
        text = answers[role.name]["data"]["script"]
        assert role.body in text, role.name
        assert missing(text, ROLE_MUST_SAY[role.name]) == [], role.name
        assert MARKET_FROM_SYMBOL in text, role.name
    unknown = answers["judge"]
    assert unknown["ok"] is False and unknown["error"]["code"] == "INVALID_INPUT"
    assert all(name in unknown["error"]["message"] for name in seen.prompts)


def test_user_not_on_the_allow_list_gets_no_script(serve: Serve) -> None:
    answers = asyncio.run(get_scripts(serve, "outsider-token"))

    assert [a for a in answers.values() if a.get("ok")] == []


def test_script_tool_description_names_every_agent(serve: Serve, seen: Seen) -> None:
    """설명에 이름이 있어야 AI가 "trader 에이전트로"를 이 도구와 잇는다."""

    async def described() -> str:
        async with serve(World().mcp) as url, Client(url, auth="admin-token") as client:
            [tool] = [t for t in await client.list_tools() if t.name == "get_script"]
            return tool.description or ""

    text = asyncio.run(described())

    assert [name for name in seen.prompts if name not in text] == []
    assert ".claude/agents" in text


def test_debate_backtests_overseas_too(seen: Seen) -> None:
    """M12a: 해외도 백테스트한다. 해외는 한 실행에 "minute" 또는 "day" 하나, 금액은 currency다."""
    text = seen.texts[("debate", "overseas")]

    assert "백테스트를 하지 않는다" not in text
    assert missing(text, ("해외(overseas)도 backtest_strategy로 백테스트한다",)) == []
