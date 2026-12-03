"""사람 승인 결과. 승인 창을 띄우는 프로토콜은 도구 계층(`tools/approval.py`)이 맡는다."""

from typing import Literal

# approved: accept이고 값이 진짜 True
# declined: 사람이 거절(decline), accept인데 값이 진짜 True가 아님, 그 사이 내용이 바뀜
# unsupported: 클라이언트가 승인 창 기능(elicitation)을 알리지 않음
# no_answer: 기능을 알렸는데 창을 띄우지 못했거나(예외) 답 없이 닫힘(cancel, 내용 없는 accept,
#   두 번째 라운드에 그 답이 없음). 사람이 거절한 것이 아니라 토큰을 소진하지 않는다.
type Approval = Literal["approved", "declined", "unsupported", "no_answer"]


class ApprovalUnavailable(Exception):
    """승인 창에서 답을 받지 못했다(`no_answer`). 확인 토큰은 소진하지 않았다."""
