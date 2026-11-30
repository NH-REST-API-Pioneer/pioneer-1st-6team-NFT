"""NH선물 REST 호출. 주소는 모의 서버로 고정돼 있고 바꾸는 인자가 없다.

여기서 지키는 것:
1. 접근토큰을 붙이고, 만료 전에 다시 받는다. 한 번에 한 호출만 받으러 간다(NH는 발급 중에 온
   발급 요청을 EAU046으로 거부한다).
2. HTTP 200이어도 본문의 errorCode로 실패를 판정한다.
3. 응답을 받지 못한 요청은 다시 보내지 않는다. 처리됐는지 알 수 없기 때문이다.
   문 앞에서 막힌 요청만 다시 보낸다: 토큰이 거절되면 토큰을 다시 받아 한 번,
   호출 제한에 걸리면 잠깐 기다렸다가 두 번까지.
4. APP Key, Secret, 접근토큰은 예외 메시지와 repr에 넣지 않는다.
"""

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import cast

import httpx2

from nh_mcp.config import NH_BASE_URL
from nh_mcp.domain import Clock, JsonValue
from nh_mcp.nh.limits import RateLimiter, grade_of

TOKEN_PATH = "/auth-service/v1/token"
WEBSOCKET_KEY_PATH = "/permission/v1/web-socket-key"
TIMEOUT_SECONDS = 10.0
# 만료 직전에 보낸 요청이 거절되지 않게 미리 다시 받는다.
TOKEN_MARGIN = timedelta(minutes=5)
HTTP_UNAUTHORIZED = 401
HTTP_TOO_MANY_REQUESTS = 429
HTTP_ERROR_FROM = 400
HTTP_SERVER_ERROR_FROM = 500
# 토큰을 다시 받으라는 errorCode.
REISSUE_CODES = frozenset({"EGW018", "EGW052"})
# 호출 제한에 걸렸다는 errorCode. 게이트웨이에서 막혀 처리되지 않은 요청이다.
RATE_CODES = frozenset({"EGW020", "EGW036", "EGW037"})
RATE_RETRIES = 2
RATE_BACKOFF_SECONDS = 1.0
# 정상 처리인데 errorCode가 실려 오는 값. 팀 앱이 실제 응답에서 본 것이고 명세 근거는 없다.
OK_CODES = frozenset({"EGW002", "EGW013", "0"})
HIDDEN = "***"

type JsonObject = dict[str, JsonValue]
# NH 호출 하나가 끝날 때 NH가 제대로 답했는지 받는 함수. 무응답과 HTTP 5xx만 False다. 4xx와
# 본문 오류 코드는 살아 있는 NH의 거절이라 True다. 상태 점검은 사용자 행동이 아니라 서버 문제를
# 센다.
# 서버 조립이 상태 점검의 셈을 넣는다. 판정 말고는 넘기지 않는다(키·토큰·경로·본문 없음).
type Observe = Callable[[bool], None]


def _unobserved(_ok: bool) -> None:
    return None


class NHError(Exception):
    """NH 호출 실패. 메시지에 키, 시크릿, 토큰을 넣지 않는다."""


class NoResponse(NHError):
    """응답을 받지 못했다. 처리됐는지 알 수 없으므로 다시 보내지 않는다."""


class Rejected(NHError):
    """NH가 요청을 거부했다(HTTP 오류 또는 본문의 errorCode)."""

    def __init__(self, code: str, message: str, http_status: int) -> None:
        super().__init__(f"NH가 거부했습니다: {code} {message}".rstrip())
        self.code = code
        self.message = message
        self.http_status = http_status


@dataclass(frozen=True)
class Credentials:
    app_key: str = field(repr=False)
    app_secret: str = field(repr=False)


@dataclass(frozen=True)
class StreamLogin:
    """실시간 연결 한 번에 쓰는 비밀값. 웹소켓 키는 연결 주소에, 접근토큰은 session_init에 들어간다.
    둘 다 로그·예외·repr에 나오면 안 된다(안전 불변식 7)."""

    access_key: str = field(repr=False)
    session_token: str = field(repr=False)


def parse_body(text: str) -> JsonValue:
    # 실수는 문자열로 둔다. 가격과 금액을 float로 만들지 않는다.
    return _as_json(json.loads(text, parse_float=str))


def _as_json(value: object) -> JsonValue:
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, list):
        return [_as_json(item) for item in cast(list[object], value)]
    if isinstance(value, dict):
        return {str(k): _as_json(v) for k, v in cast(dict[object, object], value).items()}
    raise NHError("응답을 해석할 수 없습니다.")


class NHClient:
    def __init__(
        self,
        credentials: Credentials,
        clock: Clock,
        transport: httpx2.AsyncBaseTransport | None = None,
        limiter: RateLimiter | None = None,
        observe: Observe | None = None,
    ) -> None:
        self._credentials = credentials
        self._limiter = limiter or RateLimiter()
        self._clock = clock
        self._observe = observe or _unobserved
        self._http = httpx2.AsyncClient(
            base_url=NH_BASE_URL, transport=transport, timeout=TIMEOUT_SECONDS
        )
        self._token: str | None = None
        self._token_until: datetime | None = None
        self._token_lock = asyncio.Lock()

    def __repr__(self) -> str:
        return "NHClient(<hidden>)"

    async def aclose(self) -> None:
        await self._http.aclose()

    async def check_credentials(self) -> None:
        """이 키로 모의 서버에서 접근토큰이 발급되는지 시험한다. 안 되면 Rejected."""
        await self._ensure_token()

    async def post(self, path: str, payload: Mapping[str, JsonValue]) -> JsonObject:
        body, _ = await self._call("POST", path, dict(payload))
        return body

    async def stream_login(self, renew_token: bool = False) -> StreamLogin:
        """실시간 연결 하나에 쓸 웹소켓 키와 접근토큰. 키는 연결 한 번에 한 번만 쓴다.

        renew_token이면 들고 있던 토큰을 버리고 새로 받는다(session_init이 거절됐을 때).
        """
        if renew_token:
            self._token = None
        body, token = await self._call("GET", WEBSOCKET_KEY_PATH, None)
        key = body.get("access_key")
        if not isinstance(key, str) or not key:
            raise NHError("웹소켓 키 응답에 키가 없습니다.")
        return StreamLogin(key, token)

    async def _call(
        self, method: str, path: str, payload: JsonObject | None
    ) -> tuple[JsonObject, str]:
        """토큰을 붙여 부르고 (본문, 쓴 토큰)을 돌려준다. 문 앞에서 막힌 요청만 다시 보낸다."""
        grade = grade_of(path)
        reissued, rate_retries = False, 0
        while True:
            token = await self._ensure_token()
            await self._limiter.acquire(grade)
            status, body = await self._request(method, path, json_body=payload, token=token)
            code = _error_code(body)
            if (status == HTTP_UNAUTHORIZED or code in REISSUE_CODES) and not reissued:
                reissued = True
                # 동시에 거절된 다른 호출이 이미 새로 받았으면 그 토큰을 버리지 않는다.
                if self._token == token:
                    self._token = None
                continue
            limited = status == HTTP_TOO_MANY_REQUESTS or code in RATE_CODES
            if limited and rate_retries < RATE_RETRIES:
                rate_retries += 1
                await self._limiter.sleep(RATE_BACKOFF_SECONDS)
                continue
            return self._accept(status, body), token

    async def _ensure_token(self) -> str:
        async with self._token_lock:
            now = self._clock()
            if self._token and self._token_until and now < self._token_until - TOKEN_MARGIN:
                return self._token
            form = {
                "grant_type": "client_credentials",
                "appkey": self._credentials.app_key,
                "appsecret": self._credentials.app_secret,
            }
            await self._limiter.acquire(grade_of(TOKEN_PATH))
            status, body = await self._request("POST", TOKEN_PATH, form=form)
            issued = self._accept(status, body)
            token, expires_in = issued.get("access_token"), issued.get("expires_in")
            if not isinstance(token, str) or not token or not isinstance(expires_in, str | int):
                raise NHError("접근토큰 응답에 토큰이나 만료 시간이 없습니다.")
            self._token = token
            self._token_until = now + timedelta(seconds=int(expires_in))
            return token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: JsonObject | None = None,
        form: dict[str, str] | None = None,
        token: str | None = None,
    ) -> tuple[int, JsonValue]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            response = await self._http.request(
                method, path, json=json_body, data=form, headers=headers
            )
        except httpx2.HTTPError:
            self._observe(False)
            # 원래 예외에는 요청 머리말(토큰)이 달려 있을 수 있어 잇지 않는다.
            raise NoResponse(f"{path} 응답을 받지 못했습니다. 처리됐는지 알 수 없습니다.") from None
        try:
            body = parse_body(response.text)
        except ValueError:
            body = response.text
        return response.status_code, body

    def _accept(self, status: int, body: JsonValue) -> JsonObject:
        code = _error_code(body)
        failed_code = code if code and code not in OK_CODES else ""
        rejected = status >= HTTP_ERROR_FROM or bool(failed_code)
        # 다시 보내는 요청(토큰 재발급, 호출 제한)은 _call이 여기 오기 전에 걸러서 끝난 호출만 센다.
        # 5xx가 아닌데 객체가 아닌 본문은 닿은 서버의 이상한 답이라 True다. 부른 쪽에는 오류로 간다.
        self._observe(status < HTTP_SERVER_ERROR_FROM)
        if rejected:
            message = body.get("errorMessage") if isinstance(body, dict) else body
            raise Rejected(failed_code or str(status), self._hide(str(message or "")), status)
        if not isinstance(body, dict):
            raise NHError("응답이 객체가 아닙니다.")
        return body

    def _hide(self, text: str) -> str:
        for secret in (self._credentials.app_key, self._credentials.app_secret, self._token):
            if secret:
                text = text.replace(secret, HIDDEN)
        return text


def _error_code(body: JsonValue) -> str:
    if isinstance(body, dict):
        code = body.get("errorCode")
        if isinstance(code, str | int):
            return str(code).strip()
    return ""
