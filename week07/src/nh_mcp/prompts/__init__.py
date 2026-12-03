"""MCP 프롬프트(에이전트 대본): 역할 넷과 그 넷을 잇는 흐름 strategy_to_order.

에이전트는 서버가 아니라 사용자의 AI 안에서 돈다. 서버는 "이 순서로 이 도구를 써라"는 글만 준다.
본문은 roles.py의 ROLES에만 있다. 프롬프트 목록은 기능 묶음으로 거르지 않는다(묶음 도구가 없을
때 할 말은 본문에 있다).

흐름은 인자를 받지 않는다. Claude Code는 명령 뒤 글을 띄어쓰기로 잘라 인자마다 한 낱말만 넣지만,
그 글 전체를 대본과 같은 메시지로 AI에게 보낸다(2.1.306 실측). 그래서 아이디어는 사용자의 말에서,
시장은 고른 종목에서 AI가 읽는다.
"""

from collections.abc import Callable

from fastmcp import FastMCP

from nh_mcp.domain import Market
from nh_mcp.prompts.roles import ROLES, Role

_MARKET_NAMES: dict[Market, str] = {"domestic": "국내", "overseas": "해외"}


def _market_line(market: Market) -> str:
    return (
        f"시장은 {_MARKET_NAMES[market]}이다. "
        f'market 인자를 받는 도구에는 이 값을 넣는다: market="{market}".'
    )


def _section(role: Role) -> str:
    return f"## {role.title}\n\n{role.body}"


def _role_text(role: Role, market: Market) -> str:
    return f"{_market_line(market)}\n\n{_section(role)}"


def _flow_text() -> str:
    order = ", ".join(role.title for role in ROLES)
    header = (
        "# 말로 들은 전략을 주문까지\n\n"
        "사용자의 아이디어는 사용자가 이 대본과 함께 보낸 말 전체다. 아이디어가 없으면 무엇을 "
        "언제 사고팔고 싶은지 먼저 묻는다.\n\n"
        "시장은 사용자가 고른 종목의 시장이다. search_symbol 결과의 market을 market 인자를 받는 "
        '도구에 넣는다. 사용자가 해외를 말하지 않으면 국내(market="domestic")에서 찾는다.\n\n'
        f"{order} 순서로 한다. 단계마다 결과를 사용자에게 보여 주고 다음으로 넘어가도 되는지 "
        "묻는다. 막히거나 경고가 나오면 언제든 리스크 코치 절차를 따른다.\n"
    )
    # 머리말과 본문은 줄바꿈으로 끝난다. 사이에 빈 줄 하나만 둔다.
    return "\n".join([header, *(_section(role) for role in ROLES)])


def _role_prompt(role: Role) -> Callable[[Market], str]:
    def prompt(market: Market = "domestic") -> str:
        """역할 하나의 대본. 설명은 등록할 때 본문 첫 줄로 준다.

        Args:
            market: "domestic"(국내) 또는 "overseas"(해외). 도구의 market 인자에 넣는다.
        """
        return _role_text(role, market)

    return prompt


def register_prompts(mcp: FastMCP) -> None:
    for role in ROLES:
        # 본문 첫 줄이 그 역할이 하는 일이다.
        summary = role.body.split("\n", 1)[0]
        mcp.prompt(_role_prompt(role), name=role.name, title=role.title, description=summary)

    @mcp.prompt(name="strategy_to_order", title="전략에서 주문까지")
    def strategy_to_order() -> str:
        """말로 들은 전략을 분석, 백테스트, 미리보기를 거쳐 사용자가 승인한 모의 주문까지 잇는다.

        역할 넷의 대본을 차례로 담는다. 아이디어는 이 대본과 함께 보낸 말로 준다.
        """
        return _flow_text()
