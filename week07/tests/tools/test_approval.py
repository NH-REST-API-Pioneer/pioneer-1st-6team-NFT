"""승인 창. 실제 FastMCP 서버 + 클라이언트로 두 규격을, 가짜 ctx로 클라이언트가 막는 답을 본다."""

import asyncio
import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Literal, cast

import pytest
from conftest import Serve
from fastmcp import Client, Context, FastMCP
from fastmcp.client.elicitation import ElicitResult
from mcp_types import InputRequiredResult, InputResponse, ListRootsResult

from nh_mcp.services.approval import Approval
from nh_mcp.tools.approval import ask

type Content = dict[str, str | int | float | bool | list[str] | None]

MESSAGE = "A016C000 매수 1계약을 승인할까요?"
YES: Content = {"value": True}
# 진짜 True가 아닌 값. 느슨한 검사는 이것들을 True로 바꿔 버린다. 내용이 아예 없는 accept는
# 거절이 아니라 답이 없는 것(no_answer)이라 따로 본다.
NOT_TRUE: list[Content] = [
    {},
    {"value": False},
    {"value": "true"},
    {"value": "yes"},
    {"value": "on"},
    {"value": 1},
    {"x": True},
]


def gate_server() -> FastMCP:
    """승인만 묻는 시험 서버. 두 번째 라운드에 다른 state나 key를 쓰게 할 수 있다."""
    mcp = FastMCP("approval-test")

    @mcp.tool
    async def gate(
        ctx: Context, change_state: bool = False, change_key: bool = False
    ) -> str | InputRequiredResult:
        second_round = ctx.input_responses is not None
        state = "changed" if change_state and second_round else "first"
        key = "other" if change_key and second_round else "approve"
        return await ask(ctx, key, MESSAGE, state)

    return mcp


@dataclass
class Answer:
    """창에서 사용자가 한 일을 흉내 내고, 창이 어떤 문구로 떴는지 기록한다."""

    action: Literal["accept", "decline", "cancel"]
    content: Content | None = None
    messages: list[str] | None = None

    async def __call__(self, message: str, *_: object) -> ElicitResult:
        if self.messages is not None:
            self.messages.append(message)
        return ElicitResult(action=self.action, content=self.content)


async def no_window(*_: object) -> ElicitResult:
    """승인 창 기능을 알리고도 창을 띄우지 못하는 클라이언트."""
    raise RuntimeError("창을 띄우지 못했습니다")


async def run_gate(serve: Serve, answer: object, *, legacy: bool = False, **args: bool) -> str:
    async with (
        serve(gate_server()) as url,
        Client(url, elicitation_handler=answer, mode="legacy" if legacy else "auto") as client,
    ):
        result = await client.call_tool("gate", args)
    assert len(result.content) == 1
    block = result.content[0]
    assert block.type == "text"
    return block.text


def test_accept_true_is_approved_and_window_shows_the_message(serve: Serve) -> None:
    messages: list[str] = []

    assert asyncio.run(run_gate(serve, Answer("accept", YES, messages))) == "approved"
    assert messages == [MESSAGE]


def test_decline_is_declined(serve: Serve) -> None:
    assert asyncio.run(run_gate(serve, Answer("decline"))) == "declined"


def test_cancel_is_no_answer(serve: Serve) -> None:
    assert asyncio.run(run_gate(serve, Answer("cancel"))) == "no_answer"


# 실제 클라이언트는 스키마(value: boolean, 필수)에 안 맞는 답을 서버에 보내기 전에 막는다.
# 그래서 서버까지 닿는 것은 이 둘이다. 나머지는 아래 가짜 ctx 시험이 본다.
def test_accept_with_false_is_declined(serve: Serve) -> None:
    assert asyncio.run(run_gate(serve, Answer("accept", {"value": False}))) == "declined"


def test_accept_without_content_is_no_answer(serve: Serve) -> None:
    assert asyncio.run(run_gate(serve, Answer("accept", None))) == "no_answer"


# 이전 규격(핸드셰이크): 서버가 세션으로 바로 묻는다. 2026-12-02 Claude Desktop이 이 길일 수 있다.
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (Answer("accept", YES), "approved"),
        (Answer("decline"), "declined"),
        (Answer("cancel"), "no_answer"),
        (no_window, "no_answer"),
    ],
)
def test_legacy_client_answers(serve: Serve, answer: object, expected: str) -> None:
    assert asyncio.run(run_gate(serve, answer, legacy=True)) == expected


def test_client_without_elicitation_is_unsupported(serve: Serve) -> None:
    assert asyncio.run(run_gate(serve, None)) == "unsupported"


def test_changed_state_between_rounds_is_declined_even_if_the_user_said_yes(
    serve: Serve,
) -> None:
    assert asyncio.run(run_gate(serve, Answer("accept", YES), change_state=True)) == "declined"


def test_missing_key_in_the_second_round_is_no_answer(serve: Serve) -> None:
    assert asyncio.run(run_gate(serve, Answer("accept", YES), change_key=True)) == "no_answer"


def test_same_state_and_key_between_rounds_is_approved(serve: Serve) -> None:
    assert asyncio.run(run_gate(serve, Answer("accept", YES))) == "approved"


# --- 2026-07-28 규격, 가짜 ctx: 클라이언트가 막아 주지 않는 답을 서버가 스스로 거르는지 ---


class ModernContext:
    def __init__(self, responses: dict[str, InputResponse] | None, state: str | None) -> None:
        self.session = SimpleNamespace(
            protocol_version="2026-07-28",
            client_capabilities=SimpleNamespace(elicitation=SimpleNamespace()),
        )
        self.input_responses = responses
        self.request_state = state


def modern_ask(ctx: ModernContext) -> Approval | InputRequiredResult:
    return asyncio.run(ask(cast(Context, ctx), "approve", MESSAGE, "s"))


def test_modern_first_round_asks_with_the_state() -> None:
    result = modern_ask(ModernContext(None, None))

    assert isinstance(result, InputRequiredResult)
    assert result.request_state == "s"
    assert list(result.input_requests or {}) == ["approve"]


def test_modern_real_true_with_matching_state_is_approved() -> None:
    answer = ElicitResult(action="accept", content=YES)

    assert modern_ask(ModernContext({"approve": answer}, "s")) == "approved"


@pytest.mark.parametrize("content", NOT_TRUE)
def test_modern_accept_without_a_real_true_is_declined(content: Content) -> None:
    answer = ElicitResult(action="accept", content=content)

    assert modern_ask(ModernContext({"approve": answer}, "s")) == "declined"


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (ElicitResult(action="decline"), "declined"),
        (ElicitResult(action="cancel"), "no_answer"),
        (ElicitResult(action="accept", content=None), "no_answer"),
    ],
)
def test_modern_decline_cancel_and_empty_accept(answer: ElicitResult, expected: str) -> None:
    assert modern_ask(ModernContext({"approve": answer}, "s")) == expected


def test_modern_changed_state_is_declined_even_without_an_answer() -> None:
    assert modern_ask(ModernContext({}, "other")) == "declined"


def test_modern_matching_state_but_missing_key_is_no_answer() -> None:
    answer = ElicitResult(action="accept", content=YES)

    assert modern_ask(ModernContext({"other": answer}, "s")) == "no_answer"


def test_modern_answer_that_is_not_an_elicit_result_is_no_answer() -> None:
    assert modern_ask(ModernContext({"approve": ListRootsResult(roots=[])}, "s")) == "no_answer"


# --- 이전 규격(핸드셰이크 시대): 세션으로 직접 묻고 같은 엄격한 판정을 쓴다 -----------


class FakeSession:
    def __init__(self, answer: object, declares_elicitation: bool) -> None:
        self.protocol_version = "2025-06-18"
        self.client_capabilities = SimpleNamespace(
            elicitation=SimpleNamespace() if declares_elicitation else None
        )
        self._answer = answer
        self.asked: list[tuple[str, dict[str, object]]] = []

    async def elicit(
        self, message: str, requested_schema: dict[str, object], related_request_id: str
    ) -> object:
        assert related_request_id == "req-1"
        self.asked.append((message, requested_schema))
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


class FakeContext:
    """`ask`가 읽는 것만 가진 ctx. 이전 규격 연결이라고 친다."""

    def __init__(self, answer: object, declares_elicitation: bool = True) -> None:
        self.session = FakeSession(answer, declares_elicitation)
        self.request_id = "req-1"
        self.input_responses = None
        self.request_state = None


def legacy_ask(ctx: FakeContext) -> Approval | InputRequiredResult:
    return asyncio.run(ask(cast(Context, ctx), "approve", MESSAGE, "s"))


def test_legacy_true_is_approved_and_asks_the_form_with_the_message() -> None:
    ctx = FakeContext(ElicitResult(action="accept", content=YES))

    assert legacy_ask(ctx) == "approved"
    assert len(ctx.session.asked) == 1
    message, schema = ctx.session.asked[0]
    assert message == MESSAGE
    assert schema["required"] == ["value"]


@pytest.mark.parametrize("content", NOT_TRUE)
def test_legacy_accept_without_a_real_true_is_declined(content: Content) -> None:
    assert legacy_ask(FakeContext(ElicitResult(action="accept", content=content))) == "declined"


def test_legacy_decline_is_declined() -> None:
    assert legacy_ask(FakeContext(ElicitResult(action="decline"))) == "declined"


@pytest.mark.parametrize(
    "answer",
    [
        ElicitResult(action="cancel"),
        ElicitResult(action="accept", content=None),
        RuntimeError("연결 끊김"),
    ],
)
def test_legacy_cancel_empty_accept_and_exception_are_no_answer(answer: object) -> None:
    assert legacy_ask(FakeContext(answer)) == "no_answer"


def test_legacy_without_elicitation_is_unsupported_and_asks_nothing() -> None:
    ctx = FakeContext(ElicitResult(action="accept", content=YES), declares_elicitation=False)

    assert legacy_ask(ctx) == "unsupported"
    assert ctx.session.asked == []


# --- 답을 받지 못한 까닭은 로그 한 줄로 남긴다(배포본에서 예외인지 cancel인지 가리려고) ----------

SECRET = "app-key-0123456789"


def warnings_of(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def test_an_exception_is_logged_by_its_name_only(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        legacy_ask(FakeContext(ConnectionError(f"창을 못 띄움 {SECRET}")))

    (line,) = warnings_of(caplog)
    for part in ("approve", "2025-06-18", "no_answer", "ConnectionError"):
        assert part in line, part
    assert SECRET not in caplog.text and "창을 못 띄움" not in caplog.text


def test_a_cancel_is_logged_as_a_cancel(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        legacy_ask(FakeContext(ElicitResult(action="cancel")))

    (line,) = warnings_of(caplog)
    assert "no_answer" in line and "cancel" in line
    assert "Error" not in line


def test_a_client_without_a_window_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        legacy_ask(FakeContext(ElicitResult(action="accept", content=YES), False))

    (line,) = warnings_of(caplog)
    assert "unsupported" in line


def test_an_approval_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        legacy_ask(FakeContext(ElicitResult(action="accept", content=YES)))

    assert warnings_of(caplog) == []


# 창 없이 거절을 보내는 클라이언트를 사람의 거절과 가리려고 거절도 까닭을 남긴다(2026-12-03 배포본:
# 새 코드인데 declined만 오고 로그가 없었다).
@pytest.mark.parametrize(
    ("answer", "parts"),
    [
        (ElicitResult(action="decline"), ("declined", "cause=decline")),
        (ElicitResult(action="accept", content={"value": "true"}), ("declined", "not_true:str")),
        (ElicitResult(action="accept", content={}), ("declined", "not_true:NoneType")),
    ],
)
def test_a_decline_is_logged_with_its_cause(
    caplog: pytest.LogCaptureFixture, answer: ElicitResult, parts: tuple[str, str]
) -> None:
    with caplog.at_level(logging.WARNING):
        legacy_ask(FakeContext(answer))

    (line,) = warnings_of(caplog)
    for part in (*parts, "approve", "2025-06-18"):
        assert part in line, part


@pytest.mark.parametrize(("state", "cause"), [(None, "state_missing"), ("other", "state_changed")])
def test_a_changed_state_is_logged(
    caplog: pytest.LogCaptureFixture, state: str | None, cause: str
) -> None:
    answer = ElicitResult(action="accept", content=YES)
    with caplog.at_level(logging.WARNING):
        assert modern_ask(ModernContext({"approve": answer}, state)) == "declined"

    (line,) = warnings_of(caplog)
    for part in ("declined", cause, "2026-07-28"):
        assert part in line, part
