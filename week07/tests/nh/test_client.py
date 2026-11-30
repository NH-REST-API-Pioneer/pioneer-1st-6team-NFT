import asyncio
import inspect
import json
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx2
import pytest

from nh_mcp.domain import JsonValue
from nh_mcp.nh.client import (
    TOKEN_PATH,
    Credentials,
    NHClient,
    NHError,
    NoResponse,
    Rejected,
)
from nh_mcp.nh.limits import RateLimiter, UnknownApi

# 실제 키가 아니다. 이 값이 메시지·repr·로그에 나오면 안 된다.
CANARY_KEY = "fake-app-key-0000"
CANARY_SECRET = "fake-app-secret-0000"
CANARY_TOKEN = "fake-token-0000"
PRICE_PATH = "/trade/v1/domestic/price"
T0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)

type Reply = tuple[int, JsonValue]


class FakeNH:
    """모의 서버 흉내. 토큰 발급과 API 응답을 순서대로 돌려주고 받은 요청을 기록한다."""

    def __init__(self, replies: list[Reply], token_replies: list[Reply] | None = None) -> None:
        self.replies = replies
        self.token_replies = token_replies or []
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.url.path == TOKEN_PATH:
            status, body = (
                self.token_replies.pop(0)
                if self.token_replies
                else (200, {"access_token": CANARY_TOKEN, "expires_in": "86400"})
            )
        else:
            status, body = self.replies.pop(0)
        return httpx2.Response(status, content=json.dumps(body).encode())

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def make(
    fake: Callable[[httpx2.Request], httpx2.Response]
    | Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]],
    clock: Clock,
) -> NHClient:
    return NHClient(
        Credentials(CANARY_KEY, CANARY_SECRET), clock, transport=httpx2.MockTransport(fake)
    )


def test_issues_token_once_and_sends_it() -> None:
    fake = FakeNH([(200, {"last_pric": "350.25"}), (200, {"last_pric": "350.30"})])

    async def scenario() -> None:
        client = make(fake, Clock())
        assert await client.post(PRICE_PATH, {"sym": "A0166000"}) == {"last_pric": "350.25"}
        await client.post(PRICE_PATH, {"sym": "A0166000"})
        await client.aclose()

    asyncio.run(scenario())
    assert fake.paths() == [TOKEN_PATH, PRICE_PATH, PRICE_PATH]
    token_request, api_request = fake.requests[0], fake.requests[1]
    assert token_request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert parse_qs(token_request.content.decode()) == {
        "grant_type": ["client_credentials"],
        "appkey": [CANARY_KEY],
        "appsecret": [CANARY_SECRET],
    }
    assert api_request.headers["authorization"] == f"Bearer {CANARY_TOKEN}"
    assert json.loads(api_request.content) == {"sym": "A0166000"}


def test_calls_only_the_demo_server() -> None:
    fake = FakeNH([(200, {})])

    async def scenario() -> None:
        client = make(fake, Clock())
        await client.post(PRICE_PATH, {})
        await client.aclose()

    asyncio.run(scenario())
    assert {str(r.url.host) for r in fake.requests} == {"apidemo.futures.co.kr"}
    assert "base_url" not in inspect.signature(NHClient).parameters


def test_token_is_renewed_before_it_expires() -> None:
    fake = FakeNH([(200, {}), (200, {})])
    clock = Clock()

    async def scenario() -> None:
        client = make(fake, clock)
        await client.post(PRICE_PATH, {})
        clock.now = T0 + timedelta(seconds=86400) - timedelta(minutes=4)
        await client.post(PRICE_PATH, {})
        await client.aclose()

    asyncio.run(scenario())
    assert fake.paths() == [TOKEN_PATH, PRICE_PATH, TOKEN_PATH, PRICE_PATH]


class SlowTokenNH:
    """토큰 발급이 늦게 끝나는 모의 서버. 발급 중에 또 발급을 받으러 오면 NH처럼 EAU046으로
    거부한다(2026-11-30 배포본에서 동시 호출로 받음). 토큰은 tok-1, tok-2, …로 새로 준다.
    API 응답은 온 순서대로 0.02초씩 더 늦게 돌려줘서, 늦게 온 거절은 재발급이 끝난 뒤에 닿는다."""

    def __init__(self, reject_token: str | None = None) -> None:
        self.reject_token = reject_token
        self.issued = 0
        self.issuing = False
        self.answered = 0
        self.requests: list[httpx2.Request] = []

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.url.path == TOKEN_PATH:
            if self.issuing:
                return self._reply({"errorCode": "EAU046", "errorMessage": "처리중"})
            self.issuing = True
            await asyncio.sleep(0.01)
            self.issuing = False
            self.issued += 1
            return self._reply({"access_token": f"tok-{self.issued}", "expires_in": "86400"})
        self.answered += 1
        await asyncio.sleep(0.02 * self.answered)
        if request.headers["Authorization"] == f"Bearer {self.reject_token}":
            return self._reply({"errorCode": "EGW052"})
        return self._reply({"ok": "yes"})

    def _reply(self, body: JsonValue) -> httpx2.Response:
        return httpx2.Response(200, content=json.dumps(body).encode())


def test_concurrent_calls_share_one_token_issue() -> None:
    fake = SlowTokenNH()

    async def scenario() -> list[dict[str, JsonValue]]:
        client = make(fake, Clock())
        bodies = await asyncio.gather(*(client.post(PRICE_PATH, {}) for _ in range(5)))
        await client.aclose()
        return bodies

    assert asyncio.run(scenario()) == [{"ok": "yes"}] * 5
    assert fake.issued == 1


def test_concurrent_rejections_of_one_token_renew_it_once() -> None:
    fake = SlowTokenNH(reject_token="tok-1")

    async def scenario() -> list[dict[str, JsonValue]]:
        client = make(fake, Clock())
        bodies = await asyncio.gather(*(client.post(PRICE_PATH, {}) for _ in range(3)))
        await client.aclose()
        return bodies

    assert asyncio.run(scenario()) == [{"ok": "yes"}] * 3
    assert fake.issued == 2


def test_http_200_with_error_code_is_a_failure() -> None:
    fake = FakeNH([(200, {"errorCode": "ETR029", "errorMessage": "종목 정보를 찾을 수 없습니다."})])

    async def scenario() -> None:
        client = make(fake, Clock())
        try:
            await client.post(PRICE_PATH, {"sym": "XXXX"})
        finally:
            await client.aclose()

    with pytest.raises(Rejected) as caught:
        asyncio.run(scenario())
    assert (caught.value.code, caught.value.http_status) == ("ETR029", 200)


def test_known_ok_code_is_not_a_failure() -> None:
    fake = FakeNH([(200, {"errorCode": "0", "last_pric": "1"})])

    async def scenario() -> dict[str, JsonValue]:
        client = make(fake, Clock())
        body = await client.post(PRICE_PATH, {})
        await client.aclose()
        return body

    assert asyncio.run(scenario())["last_pric"] == "1"


def test_http_error_status_is_a_failure() -> None:
    fake = FakeNH([(500, {"errorMessage": "서버 오류"})])

    async def scenario() -> None:
        client = make(fake, Clock())
        try:
            await client.post(PRICE_PATH, {})
        finally:
            await client.aclose()

    with pytest.raises(Rejected) as caught:
        asyncio.run(scenario())
    assert caught.value.http_status == 500


@pytest.mark.parametrize(
    "rejection", [(401, {"errorMessage": "만료"}), (200, {"errorCode": "EGW052"})]
)
def test_rejected_token_is_renewed_and_retried_once(rejection: Reply) -> None:
    fake = FakeNH([rejection, (200, {"ok": "yes"})])

    async def scenario() -> dict[str, JsonValue]:
        client = make(fake, Clock())
        body = await client.post(PRICE_PATH, {})
        await client.aclose()
        return body

    assert asyncio.run(scenario()) == {"ok": "yes"}
    assert fake.paths() == [TOKEN_PATH, PRICE_PATH, TOKEN_PATH, PRICE_PATH]


def test_token_rejected_twice_gives_up() -> None:
    fake = FakeNH([(401, {}), (401, {})])

    async def scenario() -> None:
        client = make(fake, Clock())
        try:
            await client.post(PRICE_PATH, {})
        finally:
            await client.aclose()

    with pytest.raises(Rejected):
        asyncio.run(scenario())
    assert fake.paths() == [TOKEN_PATH, PRICE_PATH, TOKEN_PATH, PRICE_PATH]


def test_no_response_is_not_resent() -> None:
    sent: list[str] = []

    def timing_out(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.path)
        if request.url.path == TOKEN_PATH:
            return httpx2.Response(
                200, content=json.dumps({"access_token": CANARY_TOKEN, "expires_in": "86400"})
            )
        raise httpx2.ReadTimeout("시간 초과", request=request)

    async def scenario() -> None:
        client = make(timing_out, Clock())
        try:
            await client.post("/trade/v1/domestic/order", {"sym": "A0166000"})
        finally:
            await client.aclose()

    with pytest.raises(NoResponse):
        asyncio.run(scenario())
    assert sent == [TOKEN_PATH, "/trade/v1/domestic/order"]


def test_invalid_key_on_token_issue_is_rejected_with_its_code() -> None:
    fake = FakeNH(
        [], token_replies=[(400, {"errorCode": "EAU025", "errorMessage": "잘못된 appkey"})]
    )

    async def scenario() -> None:
        client = make(fake, Clock())
        try:
            await client.post(PRICE_PATH, {})
        finally:
            await client.aclose()

    with pytest.raises(Rejected) as caught:
        asyncio.run(scenario())
    assert caught.value.code == "EAU025"


def test_floats_in_response_stay_strings() -> None:
    def raw(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == TOKEN_PATH:
            return httpx2.Response(
                200, content=json.dumps({"access_token": CANARY_TOKEN, "expires_in": 86400})
            )
        return httpx2.Response(200, content=b'{"last_pric": 350.25, "qty": 3}')

    async def scenario() -> dict[str, JsonValue]:
        client = make(raw, Clock())
        body = await client.post(PRICE_PATH, {})
        await client.aclose()
        return body

    assert asyncio.run(scenario()) == {"last_pric": "350.25", "qty": 3}


def test_secrets_never_appear_in_errors_reprs_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    # NH가 오류 메시지에 키와 토큰을 되돌려 보내는 최악의 경우까지 본다.
    echo = f"{CANARY_KEY} {CANARY_SECRET} {CANARY_TOKEN}"
    fake = FakeNH([(200, {"errorCode": "ETR001", "errorMessage": echo})])
    caught: list[BaseException] = []

    async def scenario() -> NHClient:
        client = make(fake, Clock())
        try:
            await client.post(PRICE_PATH, {})
        except Rejected as exc:
            caught.append(exc)
        await client.aclose()
        return client

    with caplog.at_level(logging.DEBUG):
        client = asyncio.run(scenario())

    shown = " ".join(
        [
            str(caught[0]),
            repr(caught[0]),
            repr(client),
            repr(Credentials(CANARY_KEY, CANARY_SECRET)),
        ]
        + [record.getMessage() for record in caplog.records]
    )
    for secret in (CANARY_KEY, CANARY_SECRET, CANARY_TOKEN):
        assert secret not in shown


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def make_limited(fake: FakeNH, time: FakeTime) -> NHClient:
    return NHClient(
        Credentials(CANARY_KEY, CANARY_SECRET),
        Clock(),
        transport=httpx2.MockTransport(fake),
        limiter=RateLimiter(monotonic=time.monotonic, sleep=time.sleep),
    )


@pytest.mark.parametrize(
    "limited", [(200, {"errorCode": "EGW036"}), (429, {"errorMessage": "too many"})]
)
def test_rate_limited_call_waits_and_retries(limited: Reply) -> None:
    fake = FakeNH([limited, (200, {"ok": "yes"})])
    time = FakeTime()

    async def scenario() -> dict[str, JsonValue]:
        client = make_limited(fake, time)
        body = await client.post(PRICE_PATH, {})
        await client.aclose()
        return body

    assert asyncio.run(scenario()) == {"ok": "yes"}
    assert time.slept == [1.0]
    assert fake.paths() == [TOKEN_PATH, PRICE_PATH, PRICE_PATH]


def test_rate_limit_retries_are_bounded() -> None:
    fake = FakeNH([(200, {"errorCode": "EGW020"})] * 3)
    time = FakeTime()

    async def scenario() -> None:
        client = make_limited(fake, time)
        try:
            await client.post(PRICE_PATH, {})
        finally:
            await client.aclose()

    with pytest.raises(Rejected) as caught:
        asyncio.run(scenario())
    assert caught.value.code == "EGW020"
    assert fake.paths().count(PRICE_PATH) == 3


def test_unknown_api_is_not_called() -> None:
    fake = FakeNH([])

    async def scenario() -> None:
        client = make(fake, Clock())
        try:
            await client.post("/trade/v1/domestic/not-in-spec", {})
        finally:
            await client.aclose()

    with pytest.raises(UnknownApi):
        asyncio.run(scenario())
    assert fake.requests == []


def observed(
    fake: FakeNH | Callable[[httpx2.Request], httpx2.Response], raised: list[NHError] | None = None
) -> list[bool]:
    """호출 하나를 하고 관찰 함수가 받은 판정을 돌려준다(토큰 발급 포함). 실패는 raised에 담는다."""
    seen: list[bool] = []
    time = FakeTime()

    async def scenario() -> None:
        client = NHClient(
            Credentials(CANARY_KEY, CANARY_SECRET),
            Clock(),
            transport=httpx2.MockTransport(fake),
            limiter=RateLimiter(monotonic=time.monotonic, sleep=time.sleep),
            observe=seen.append,
        )
        try:
            await client.post(PRICE_PATH, {})
        except NHError as exc:
            if raised is not None:
                raised.append(exc)
        finally:
            await client.aclose()

    asyncio.run(scenario())
    return seen


def test_observer_sees_each_finished_call() -> None:
    # 토큰 발급과 시세 조회, 둘 다 성공.
    assert observed(FakeNH([(200, {"last_pric": "1"})])) == [True, True]


@pytest.mark.parametrize(
    "reply",
    [
        (500, {"errorMessage": "서버 오류"}),
        (503, {"errorMessage": "점검 중"}),
    ],
)
def test_observer_sees_a_server_error_as_a_failure(reply: Reply) -> None:
    assert observed(FakeNH([reply])) == [True, False]


@pytest.mark.parametrize(
    "reply",
    [
        (200, {"errorCode": "ETR029", "errorMessage": "없음"}),  # 본문 오류 코드: 업무 거절
        (400, {"errorMessage": "잘못된 요청"}),
        (403, {"errorMessage": "권한 없음"}),
        (200, ["객체가 아님"]),  # 닿은 서버의 이상한 답
    ],
)
def test_observer_sees_a_refusal_from_a_working_nh_as_an_answer(reply: Reply) -> None:
    """NH가 답한 거절은 서버 문제가 아니다. 부른 쪽에는 지금처럼 오류로 간다."""
    raised: list[NHError] = []
    assert observed(FakeNH([reply]), raised) == [True, True]
    assert len(raised) == 1


def test_observer_sees_a_rejected_key_as_an_answer() -> None:
    """토큰 발급 거절(키가 틀림)은 사용자 문제다. 다시 받아 보지 않고 한 번만 센다."""
    fake = FakeNH([], token_replies=[(403, {"errorMessage": "키 오류"})])
    assert observed(fake) == [True]


def test_observer_sees_no_response_as_a_failure() -> None:
    def timing_out(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == TOKEN_PATH:
            body = {"access_token": CANARY_TOKEN, "expires_in": "86400"}
            return httpx2.Response(200, content=json.dumps(body))
        raise httpx2.ReadTimeout("시간 초과", request=request)

    assert observed(timing_out) == [True, False]


def test_observer_counts_a_retried_call_once() -> None:
    """호출 제한에 걸려 기다렸다가 다시 보낸 것은 호출 하나다. 문 앞의 거절은 실패로 세지 않는다."""
    assert observed(FakeNH([(429, {}), (200, {"ok": "yes"})])) == [True, True]
