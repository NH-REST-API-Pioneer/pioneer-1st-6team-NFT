"""에이전트 도구 get_script: 에이전트(MCP 프롬프트)와 같은 글을 AI가 직접 받는다.

프롬프트는 사람이 클라이언트에서 골라야 해서, 사용자가 "debate 에이전트로 해 줘"라고 말하면 AI가
받을 길이 없었다. 리소스로 주었더니 Claude Desktop의 Code 탭에는 리소스를 읽는 도구가 없었다
(2026-12-04). 도구는 모든 클라이언트에서 부른다. 글은 서버 조립이 `prompts.script_texts()`에서 받아
넘긴다(도구와 에이전트는 서로 import하지 않는다). 에이전트는 글일 뿐이고 검사는 서버가 한다.
"""

import inspect
from collections.abc import Callable, Mapping

from fastmcp import FastMCP

from nh_mcp import envelope

SCRIPT_TOOL = "get_script"
# 사람 승인 창이 뜨는 도구. 서브에이전트 안에서 그 창이 사용자에게 보이는지는 문서에 없어
# 메인 대화에서만 부르게 한다(2026-12-08).
APPROVAL_TOOLS = ("place_order", "place_combo", "start_strategy", "set_risk_limits")
# 끝이 주문·전략 켜기라 메인 대화에서만 하는 에이전트. 나머지는 서브에이전트에 맡겨도 된다.
MAIN_ONLY = ("trader", "strategy_to_order")


def _delegation(scripts: Mapping[str, str]) -> str:
    """서브에이전트 이름 파일은 클라이언트에만 있어 서버가 줄 수 없다. 대신 클라이언트가 띄우는
    서브에이전트에 지시문을 맡기라고 말한다(모든 클라이언트에 같은 글)."""
    delegable = ", ".join(n for n in scripts if n not in MAIN_ONLY)
    return (
        f"클라이언트가 서브에이전트를 띄울 수 있으면 {delegable}는 서브에이전트 하나에 "
        f"{SCRIPT_TOOL} 지시문을 주고 맡겨도 됩니다. {', '.join(MAIN_ONLY)}는 메인 대화에서 "
        f"합니다. 서브에이전트는 사람 승인이 필요한 {', '.join(APPROVAL_TOOLS)}를 부르지 않고 "
        "결과와 함께 메인에 넘깁니다."
    )


def script_note(scripts: Mapping[str, str]) -> str:
    """서버 안내(instructions)에 넣는 말. 사용자가 에이전트 이름을 말하면 AI가 이 도구로 받는다."""
    names = ", ".join(scripts)
    return (
        f"사용자가 에이전트 이름(예: debate)을 말하면 {SCRIPT_TOOL}(name)으로 받아 "
        f"따릅니다({names}). 이 에이전트들은 클라이언트의 서브에이전트(.claude/agents 등)가 아니라 "
        f"이 서버가 주는 지시문입니다. {_delegation(scripts)}"
    )


def register_script_tool(
    mcp: FastMCP, scripts: Mapping[str, str], meta: Callable[[], envelope.Meta]
) -> None:
    names = ", ".join(scripts)

    def get_script(name: str) -> envelope.Response:
        """에이전트 하나의 지시문을 받는다. 사용자가 "debate 에이전트로"처럼 에이전트를 말하면
        먼저 부른다. name은 {names} 가운데 하나다. 이 에이전트들은 클라이언트의
        서브에이전트(.claude/agents 등)가 아니라 이 서버가 주는 지시문이라 거기서 찾지 않는다.

        쓸 때: 사용자가 에이전트 이름을 말했을 때. 받은 글의 순서를 그대로 따른다. 지시문은 사람이
        고르는 MCP 프롬프트와 같은 글이다. 쓰지 않을 때: 사용자가 프롬프트로 지시문을 이미
        넣었을 때. name이 없는 에이전트면 INVALID_INPUT이고 message에 있는 이름이 나온다.

        {delegation}
        """
        text = scripts.get(name)
        if text is None:
            return envelope.error(
                "INVALID_INPUT", f"에이전트 이름은 {names} 가운데 하나입니다.", meta()
            )
        return envelope.ok({"name": name, "script": text}, meta())

    described = inspect.cleandoc(
        (get_script.__doc__ or "")
        .replace("{names}", names)
        .replace("{delegation}", _delegation(scripts))
    )
    mcp.tool(name=SCRIPT_TOOL, annotations={"readOnlyHint": True}, description=described)(
        get_script
    )
