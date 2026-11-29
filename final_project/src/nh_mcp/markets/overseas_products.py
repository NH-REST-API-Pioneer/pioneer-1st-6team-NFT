"""해외 선물 종목 정보: 허용 목록, 틱·승수·거래 시간, 만기.

M8은 CME 달러 선물 8품목만 다룬다(사람 결정 Q16, 2026-11-29). 목록 밖, 달러가 아닌 통화,
거래 시간을 못 읽음, 만기를 모름이면 종목 정보가 없다(불변식 4, 막힘).

- 월물: 개발자센터 마스터(`overseas_master`)의 허용 품목 선물 행.
- 틱·승수·통화: `product-detail`의 `occurs1_tick_unt`, `occurs1_ctr_unt`(계약 단위 = 승수),
  `occurs1_cur_cd`. 틱 가치 `occurs1_tick_val`이 틱 곱하기 승수와 같아야 승수로 읽는다.
- 거래 시간: `market-operations`의 `occurs1_trd_tm_inf`(KST)와 해외 모의 주문 시간의 겹침
  (`session`). `trd_tm_inf_2`·`nxd_trd_tm_inf`는 보지 않는다(8품목 모두 `00:00 ~ 00:00`).
  안 보면 허용 시간이 좁아질 뿐 넓어지지 않는다.
- 만기: `product-expiry`의 `occurs1_exp_dt`. 종목마다 처음 물을 때 받는다. 오늘(KST)보다
  앞이면 뺀다.

마스터와 품목 표는 하루(KST)에 한 번 받아 서버 전체가 나눠 쓴다. 해외 종목은 사용자와 무관한
공용 사실이고, NH에 물을 때만 그 사용자의 해외 키를 쓴다.
"""

import asyncio
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

import httpx2

from nh_mcp.domain import KST, Clock, Contract, InstrumentRules, Session, TickBand, UserId
from nh_mcp.markets.domestic import JsonObject
from nh_mcp.markets.domestic_master import MasterUnavailable, SearchResult
from nh_mcp.markets.overseas_master import MasterRow, download
from nh_mcp.nh.client import NHClient, NHError
from nh_mcp.nh.clients import ClientPool, KeyNotRegistered
from nh_mcp.nh.limits import UnknownApi

CME_PRODUCTS = ("ES", "MES", "NQ", "MNQ", "CL", "MCL", "GC", "MGC")
EXCHANGE = "CME"  # product-detail의 거래소 코드. 시세·차트에는 앞에 F를 붙인다.
CURRENCY = "USD"
FUTURE = "F"

API = "/trade/v1/overseas/"
PRODUCT_DETAIL = API + "product-detail"
MARKET_OPERATIONS = API + "market-operations"
PRODUCT_EXPIRY = API + "product-expiry"
# 거르는 칸을 모두 비우면 전체다. 2026-11-28 녹화와 같은 요청(한 쪽 100행, 둘 다 2쪽).
DETAIL_QUERY: JsonObject = {
    "fut_opt_div_cd": "",
    "prd_grp_cd": "",
    "exch_cd": "",
    "cur_cd": "",
    "prd_cd": "",
    "prd_nm": "",
    "sett_cd": "",
}
OPERATIONS_QUERY: JsonObject = {k: v for k, v in DETAIL_QUERY.items() if k != "sett_cd"}
MAX_PAGES = 10
# rem_dy는 남은 날이 이 값 이하인 월물만 돌려주는 거르개다. 999는 CLZ29(남은 1085일)를 뺐다
# (측정 2026-11-29). 명세 길이 5자의 최댓값을 쓴다.
REM_DAYS = "99999"

# 해외 모의 주문 시간: 평일 KST 07:00~24:00(사람 확인 2026-11-29, nh-api.md "모의 거래 시간").
# 분으로 [시작, 끝). 평일은 guard가 본다.
DAY = 24 * 60
MOCK_WINDOW = (7 * 60, DAY)
_HOURS = re.compile(r"(\d{2}):(\d{2})\s*~\s*(\d{2}):(\d{2})")


def _minute(hour: str, minute: str) -> int | None:
    try:
        at = time(int(hour), int(minute))
    except ValueError:
        return None
    return at.hour * 60 + at.minute


def _clock_time(minutes: int) -> time:
    return time.max if minutes == DAY else time(minutes // 60, minutes % 60)


def session(hours: str) -> Session | None:
    """거래소 시간(`HH:MM ~ HH:MM`, KST, 끝이 앞이면 자정을 넘음) ∩ 해외 모의 주문 시간.

    겹친 결과가 하루 안의 한 구간일 때만 거래 시간이다. 종가 단일가가 없어 closing_auction은
    closes와 같고, 24:00에 끝나면 closes는 time.max다. 시작과 끝이 같으면(`00:00 ~ 00:00`) 거래
    시간이 없다. 읽지 못하거나 겹침이 없거나 두 구간이면 None(모르면 막는다).
    """
    match = _HOURS.fullmatch(hours.strip())
    if match is None:
        return None
    h1, m1, h2, m2 = match.groups()
    start, end = _minute(h1, m1), _minute(h2, m2)
    if start is None or end is None or start == end:
        return None
    pieces = [(start, end)] if start < end else [(start, DAY), (0, end)]
    low, high = MOCK_WINDOW
    kept = [(max(a, low), min(b, high)) for a, b in pieces if max(a, low) < min(b, high)]
    if len(kept) != 1:
        return None
    opens, closes = kept[0]
    return Session(_clock_time(opens), _clock_time(closes), _clock_time(closes))


@dataclass(frozen=True)
class Product:
    """품목 하나(ES 등)의 주문 규칙."""

    tick: Decimal
    multiplier: Decimal
    session: Session


def _text(row: JsonObject, key: str) -> str:
    value = row.get(key)
    return value.strip() if isinstance(value, str) else ""


def _rows(body: JsonObject) -> list[JsonObject]:
    rows = body.get("Occurs1")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def trim(value: Decimal) -> Decimal:
    """앞뒤 0을 뺀다(`00…50.00000000` → 50, `…0.250000000` → 0.25, `-0…300.000` → -300).
    해외 응답은 소수 자리를 0으로 채워 오므로(가격은 9자리까지) 해외 숫자는 모두 이것을 거친다."""
    if value == 0:
        return Decimal(0)
    trimmed = value.normalize()
    return trimmed.quantize(Decimal(1)) if trimmed == trimmed.to_integral_value() else trimmed


def _positive(row: JsonObject, key: str) -> Decimal | None:
    """0보다 큰 유한한 값, 앞뒤 0을 뺀 것."""
    try:
        value = Decimal(_text(row, key))
    except InvalidOperation:
        return None
    if not value.is_finite() or value <= 0:
        return None
    return trim(value)


def _allowed(row: JsonObject) -> str | None:
    """허용 목록의 CME 선물 행이면 품목코드."""
    code = _text(row, "occurs1_prd_cd")
    if code not in CME_PRODUCTS or _text(row, "occurs1_fut_opt_div_cd") != FUTURE:
        return None
    return code if _text(row, "occurs1_exch_cd") == EXCHANGE else None


def parse_products(details: list[JsonObject], operations: list[JsonObject]) -> dict[str, Product]:
    """허용 품목 중 달러이고 틱·승수·거래 시간을 모두 읽은 것. 키는 품목코드."""
    sessions: dict[str, Session] = {}
    for row in operations:
        code = _allowed(row)
        found = session(_text(row, "occurs1_trd_tm_inf"))
        if code is not None and found is not None:
            sessions[code] = found
    products: dict[str, Product] = {}
    for row in details:
        code = _allowed(row)
        if code is None or code not in sessions or _text(row, "occurs1_cur_cd") != CURRENCY:
            continue
        tick = _positive(row, "occurs1_tick_unt")
        multiplier = _positive(row, "occurs1_ctr_unt")
        tick_value = _positive(row, "occurs1_tick_val")
        if tick is None or multiplier is None or tick_value != tick * multiplier:
            continue
        products[code] = Product(tick, multiplier, sessions[code])
    return products


def parse_expiry(body: JsonObject, symbol: str) -> date | None:
    """그 종목 행의 만기일. 행이 없거나 날짜를 읽지 못하면 None."""
    for row in _rows(body):
        if _text(row, "occurs1_sym") == symbol:
            try:
                return datetime.strptime(_text(row, "occurs1_exp_dt"), "%Y%m%d").date()
            except ValueError:
                return None
    return None


async def _every_row(client: NHClient, path: str, query: JsonObject) -> list[JsonObject]:
    """`nxt_key`를 따라 마지막 쪽(키가 빈 쪽)까지의 행. 끝까지 받지 못하면 MasterUnavailable."""
    rows: list[JsonObject] = []
    key = ""
    for _ in range(MAX_PAGES):
        body = await client.post(path, {**query, "nxt_key": key})
        rows.extend(_rows(body))
        key = _text(body, "nxt_key")
        if not key:
            return rows
    raise MasterUnavailable(f"{path}를 끝까지 받지 못했습니다.")


def _normalize(text: str) -> str:
    return "".join(text.split()).casefold()


def _matches(row: MasterRow, wanted: str) -> bool:
    names = (row.name, row.english, row.product)
    return _normalize(row.symbol) == wanted or any(wanted in _normalize(n) for n in names)


@dataclass(frozen=True)
class _Day:
    """하루치 종목 정보. expiries는 종목마다 처음 물을 때 채운다(행이 없으면 None)."""

    loaded_for: date
    months: dict[str, MasterRow]
    products: dict[str, Product]
    expiries: dict[str, date | None] = field(default_factory=dict[str, date | None])


class OverseasProducts:
    """contract·search는 받지 못하면 예외를 낸다: 마스터·품목 표는 MasterUnavailable, NH 호출은
    KeyNotRegistered·NHError·UnknownApi. 받지 못한 것은 저장하지 않는다. rules_for는 국내
    DomesticProducts처럼 받지 못하면 None이다."""

    def __init__(
        self, pool: ClientPool, clock: Clock, master: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        self._pool = pool
        self._clock = clock
        self._master = master
        self._day: _Day | None = None
        self._lock = asyncio.Lock()

    async def contract(self, user_id: UserId, symbol: str) -> Contract | None:
        """허용 목록의 만기 전 월물. 목록 밖이거나 규칙·만기를 모르면 None."""
        async with self._lock:
            day = await self._today(user_id)
            return await self._contract(user_id, day, symbol)

    async def rules_for(self, user_id: UserId, contract: Contract) -> InstrumentRules | None:
        try:
            async with self._lock:
                day = await self._today(user_id)
        except (MasterUnavailable, NHError, KeyNotRegistered, UnknownApi):
            return None
        product = day.products.get(contract.underlying)
        if product is None:
            return None
        return InstrumentRules(contract, (TickBand(Decimal(0), product.tick),), product.session)

    async def search(self, user_id: UserId, query: str, limit: int) -> SearchResult:
        """종목코드·종목명(한글·영문)·품목코드로 찾는다. 품목, 월물 순. 만기는 앞에서부터
        limit보다 하나 더 찾을 때까지만 묻는다."""
        wanted = _normalize(query)
        async with self._lock:
            day = await self._today(user_id)
            rows = sorted(
                (
                    r
                    for r in day.months.values()
                    if r.product in day.products and _matches(r, wanted)
                ),
                key=lambda r: (r.product, r.month, r.symbol),
            )
            found: list[Contract] = []
            for row in rows:
                contract = await self._contract(user_id, day, row.symbol)
                if contract is not None:
                    found.append(contract)
                if len(found) > limit:
                    break
        return SearchResult(found[:limit], len(found) > limit, day.loaded_for)

    async def _contract(self, user_id: UserId, day: _Day, symbol: str) -> Contract | None:
        row = day.months.get(symbol)
        product = None if row is None else day.products.get(row.product)
        if row is None or product is None:
            return None
        if symbol not in day.expiries:
            client = await self._pool.client_for(user_id, "overseas")
            query: JsonObject = {
                "nxt_key": "",
                "rem_dy": REM_DAYS,
                "sym": symbol,
                "fut_opt_div_cd": "",
            }
            body = await client.post(PRODUCT_EXPIRY, query)
            day.expiries[symbol] = parse_expiry(body, symbol)
        expiry = day.expiries[symbol]
        if expiry is None or expiry < day.loaded_for:
            return None
        return Contract(
            "overseas", symbol, row.name, row.product, "future", expiry, product.multiplier, None
        )

    async def _today(self, user_id: UserId) -> _Day:
        today = self._clock().astimezone(KST).date()
        if self._day is None or self._day.loaded_for != today:
            self._day = await self._load(user_id, today)
        return self._day

    async def _load(self, user_id: UserId, today: date) -> _Day:
        client = await self._pool.client_for(user_id, "overseas")
        try:
            months = await download(CME_PRODUCTS, self._master)
        except (httpx2.HTTPError, OSError, UnicodeDecodeError):
            raise MasterUnavailable("해외 종목 마스터를 받지 못했습니다.") from None
        details = await _every_row(client, PRODUCT_DETAIL, DETAIL_QUERY)
        operations = await _every_row(client, MARKET_OPERATIONS, OPERATIONS_QUERY)
        products = parse_products(details, operations)
        # 빈 표를 하루 동안 붙들지 않는다.
        if not months or not products:
            raise MasterUnavailable("해외 종목 정보가 비어 있습니다.")
        return _Day(today, {m.symbol: m for m in months}, products)
