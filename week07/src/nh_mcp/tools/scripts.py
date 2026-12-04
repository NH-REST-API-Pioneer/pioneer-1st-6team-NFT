"""대본 도구 get_script: 대본(MCP 프롬프트)과 같은 글을 AI가 직접 받는다.

프롬프트는 사람이 클라이언트에서 골라야 해서, 사용자가 "debate 대본대로 해 줘"라고 말하면 AI가 받을
길이 없었다. 리소스로 주었더니 Claude Desktop의 Code 탭에는 리소스를 읽는 도구가 없었다
(2026-12-04). 도구는 모든 클라이언트에서 부른다. 글은 서버 조립이 `prompts.script_texts()`에서 받아
넘긴다(도구와 대본은 서로 import하지 않는다). 대본은 글일 뿐이고 검사는 서버가 한다.
"""

from collections.abc import Callable, Mapping

from fastmcp import FastMCP

from nh_mcp import envelope

SCRIPT_TOOL = "get_script"


def script_note(scripts: Mapping[str, str]) -> str:
    """서버 안내(instructions)에 넣는 말. 사용자가 대본 이름을 말하면 AI가 이 도구로 받는다."""
    names = ", ".join(scripts)
    return (
        f"사용자가 대본 이름(예: debate)을 말하면 {SCRIPT_TOOL}(name)으로 받아 따릅니다({names})."
    )


def register_script_tool(
    mcp: FastMCP, scripts: Mapping[str, str], meta: Callable[[], envelope.Meta]
) -> None:
    names = ", ".join(scripts)

    @mcp.tool(name=SCRIPT_TOOL, annotations={"readOnlyHint": True})
    def get_script(name: str) -> envelope.Response:
        """대본 하나의 글을 받는다. 사용자가 "debate 대본대로" 같이 대본을 말하면 먼저 부른다.

        쓸 때: 사용자가 대본 이름을 말했을 때. 받은 글의 순서를 그대로 따른다. 대본은 사람이 고르는
        MCP 프롬프트와 같은 글이다. 쓰지 않을 때: 사용자가 프롬프트로 대본을 이미 넣었을 때.
        name이 없는 대본이면 INVALID_INPUT이고 message에 있는 이름이 나온다.
        """
        text = scripts.get(name)
        if text is None:
            return envelope.error(
                "INVALID_INPUT", f"대본 이름은 {names} 가운데 하나입니다.", meta()
            )
        return envelope.ok({"name": name, "script": text}, meta())
