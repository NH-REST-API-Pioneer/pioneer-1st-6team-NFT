"""MCP elicitation으로 사람에게 승인을 묻는다. 규격에 따라 두 가지 길이 있다.

판별은 협상한 규격(`ctx.session.protocol_version`)과 클라이언트가 선언한
`elicitation` 기능(`ctx.session.client_capabilities`)으로 한다.

- 2026-07-28 규격(`MODERN_PROTOCOL_VERSIONS`): 서버가 먼저 보내는 요청이 없다. 도구가
  `InputRequiredResult`를 돌려주면 클라이언트가 사용자 답을 담아 같은 도구를 다시 부르고,
  그때 `ctx.input_responses`와 `ctx.request_state`로 읽는다.
- 이전 규격: `ctx.elicit()`으로 바로 묻는다.

승인이 아닌 것(`unsupported`, `no_answer`, `declined`)은 까닭과 함께 경고 로그 한 줄을 남긴다.
"""

import logging
from typing import Literal

import mcp_types
from fastmcp import Context
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from nh_mcp.services.approval import Approval

log = logging.getLogger(__name__)

_SCHEMA = {
    "type": "object",
    "properties": {"value": {"type": "boolean", "title": "승인"}},
    "required": ["value"],
}


async def ask(
    ctx: Context, key: str, message: str, state: str
) -> Approval | mcp_types.InputRequiredResult:
    """사람에게 승인을 묻는다.

    `state`는 부르는 쪽이 정한다. 사용자가 답한 뒤 다시 불렸을 때 `state`가 처음과 다르면
    (그 사이 내용이 바뀐 것) 승인으로 치지 않고 `declined`를 돌려준다.
    """
    capabilities = ctx.session.client_capabilities
    if capabilities is None or capabilities.elicitation is None:
        return _logged(ctx, key, "unsupported", "no_elicitation")
    if ctx.session.protocol_version in MODERN_PROTOCOL_VERSIONS:
        return _ask_in_two_rounds(ctx, key, message, state)
    return await _ask_now(ctx, key, message)


def _ask_in_two_rounds(
    ctx: Context, key: str, message: str, state: str
) -> Approval | mcp_types.InputRequiredResult:
    responses = ctx.input_responses
    if responses is None:
        request = mcp_types.ElicitRequest(
            params=mcp_types.ElicitRequestFormParams(message=message, requested_schema=_SCHEMA)
        )
        return mcp_types.InputRequiredResult(input_requests={key: request}, request_state=state)
    if ctx.request_state != state:
        cause = "state_missing" if ctx.request_state is None else "state_changed"
        return _logged(ctx, key, "declined", cause)
    answer = responses.get(key)
    if not isinstance(answer, mcp_types.ElicitResult):
        return _logged(ctx, key, "no_answer", "missing_answer")
    return _verdict(ctx, key, answer)


async def _ask_now(ctx: Context, key: str, message: str) -> Approval:
    # ctx.elicit(message, bool)은 pydantic 느슨 검사라 "true", "yes", 1도 True로 바꾼다.
    # 승인은 원본 응답에서 엄격하게 읽어야 해서 세션으로 직접 묻는다.
    try:
        answer = await ctx.session.elicit(
            message=message, requested_schema=_SCHEMA, related_request_id=ctx.request_id
        )
    except Exception as exc:  # 창을 띄우지 못했다. 문구에 무엇이 들었을지 몰라 이름만 남긴다.
        return _logged(ctx, key, "no_answer", type(exc).__name__)
    return _verdict(ctx, key, answer)


def _verdict(ctx: Context, key: str, answer: mcp_types.ElicitResult) -> Approval:
    """두 규격이 함께 쓰는 판정. accept이고 value가 진짜 True일 때만 승인이다.

    cancel과 내용 없는 accept는 사람이 무엇을 골랐는지 모르는 것이라 거절이 아니라 `no_answer`다.
    """
    if answer.action == "decline":
        return _logged(ctx, key, "declined", "decline")
    if answer.action == "cancel":
        return _logged(ctx, key, "no_answer", "cancel")
    if answer.content is None:
        return _logged(ctx, key, "no_answer", "accept_without_content")
    value = answer.content.get("value")
    if value is True:
        return "approved"
    return _logged(ctx, key, "declined", f"not_true:{type(value).__name__}")


def _logged(
    ctx: Context, key: str, outcome: Literal["unsupported", "no_answer", "declined"], cause: str
) -> Approval:
    """승인이 아닌 결과를 까닭과 함께 로그 한 줄로 남기고 그대로 돌려준다.

    배포본에서 클라이언트가 창 대신 오류·cancel·거절을 보냈는지 가리려는 것이다. 경고로 남겨야
    운영 로그에 찍힌다(서버가 `nh_mcp` 로거를 따로 설정하지 않는다). 예외와 값은 형 이름만 남긴다
    (불변식 7).
    """
    log.warning(
        "승인 창에서 승인을 받지 못했습니다: key=%s outcome=%s protocol=%s cause=%s",
        key,
        outcome,
        ctx.session.protocol_version,
        cause,
    )
    return outcome
