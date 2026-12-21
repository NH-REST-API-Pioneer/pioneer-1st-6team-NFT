"""해외(CME 달러 선물) 시장 모듈: NH 해외 응답을 공용 타입으로 바꾼다. NH 원본 필드명은 이 밖으로
나가지 않는다.

필드는 명세(`docs/reference/md/overseas_*.md`의 OUTPUT 표)와 2026-11-28·29 모의 녹화를 따른다.
숫자는 0을 채운 문자열로 오므로 Decimal로 읽고 앞뒤 0을 뺀다(`trim`). 비었거나 읽지 못하면 None으로
둔다(지어내지 않는다).

- 시세·차트는 거래소 코드(`FCME`)와 종목코드를 같이 보낸다. 계좌·주문 내역에는 거래소 칸이 없다.
- 없는 종목은 HTTP 400 `ETR029`, 거래소가 틀리면 HTTP 200에 빈 칸이다. 둘 다 `NoSuchSymbol`이다.
- 계좌는 달러 개별(`cur_cd=USD`, `cvs_div=1`)만 본다. M8은 달러 품목만 다룬다.
- 주문 내역 시각은 `YYYYMMDDHHMMSS`(KST)다. 날짜 입력이 없어 다른 날 행이 섞일 수 있다.
- 신규·취소는 TR 하나(`order`)이고 `qt_div_cd`로 나뉜다. 주문 유형 번호는 국내와 반대다.
- 주문 응답은 클라이언트가 HTTP 상태와 `errorCode`로 먼저 거르고, 여기서 `err_cd`까지 본다(`_ack`).
"""

import re
from collections.abc import Mapping
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from nh_mcp.domain import (
    KST,
    AccountState,
    BookLevel,
    Candle,
    Clock,
    Contract,
    JsonValue,
    Market,
    Order,
    OrderError,
    OrderRequest,
    OrderType,
    Position,
    Quote,
    Side,
    UserId,
)
from nh_mcp.markets.domestic import (
    DIVISIONS,
    HTTP_OK,
    SIDE_CODES,
    SIDES,
    STATES,
    Ack,
    CandleSeries,
    Fill,
    Interval,
    JsonObject,
    NoSuchSymbol,
    OrderRow,
    Pages,
    parse_candles,
)
from nh_mcp.markets.overseas_products import CURRENCY, EXCHANGE, FUTURE, OverseasProducts, trim
from nh_mcp.nh.client import NHClient, NHError, NoResponse, Rejected
from nh_mcp.nh.clients import ClientPool
from nh_mcp.nh.limits import UnknownApi

API = "/trade/v1/overseas/"
PRICE = API + "price"
CHART_MINUTE, CHART_DAILY = API + "chart-minute", API + "chart-daily"
DEPOSIT, OPEN_INTEREST = API + "deposit", API + "open-interest"
ORDER_HISTORY, ORDER_ERROR = API + "order-history", API + "order-error"
ORDERABLE_QTY = API + "orderable-quantity"
CUMULATIVE_PL = API + "cumulative-pl"
# 신규·정정·취소가 이 경로 하나다. 읽는 곳은 send_order·send_cancel뿐이다
# (tests/test_single_order_path.py).
ORDER = API + "order"

QUOTE_EXCHANGE = FUTURE + EXCHANGE  # FCME
NO_SUCH_SYMBOL = "ETR029"
# 한 번에 받는 최대 봉 수(명세 최대). 모의는 더 적게 달라고 해도 기간 전체를 이만큼씩 준다
# (측정 2026-11-29, req_qty 3에 5행).
CHART_PAGE_ROWS: dict[Interval, str] = {"minute": "495", "day": "554"}
# nxt_key를 따라가는 횟수 상한. 백테스트 흐름 하나(MAX_BARS 25,000봉)가 들어가게 52쪽 = 1분봉
# 25,740개다. NH는 월물의 첫 거래까지 주고 한 쪽에 약 0.15초다(측정 2026-12-10).
CHART_MAX_PAGES = 52
CHART_FIRST_KEY = "99999999"
# 달러, 개별(환산 아님). biz_dt는 빈 값이면 ETR018이라 키를 넣지 않는다(측정 2026-11-28).
USD_DEPOSIT: JsonObject = {"cur_cd": CURRENCY, "cvs_div": "1"}
# inq_div 0 전체, 3 미체결. trd_div_cd 0 매수·매도 모두. prd_cd 공백은 모든 품목.
ALL_HISTORY: JsonObject = {"nxt_key": "", "inq_div": "0", "prd_cd": "", "trd_div_cd": "0"}
OPEN_HISTORY: JsonObject = ALL_HISTORY | {"inq_div": "3"}
# glb_ord_tp_cd. 국내 ord_tp_cd와 번호가 반대다(nh-api.md "해외 선물 주문 입력값").
ORDER_TYPES: dict[OrderType, str] = {"market": "1", "limit": "2"}
MARKET_PRICE = "0"
# qt_div_cd: 1 신규, 2 정정, 3 취소. M8은 정정을 쓰지 않는다. 신규의 원주문번호는 "0"이다.
NEW_ORDER, CANCEL_ORDER = "1", "3"
NO_ORIGINAL = "0"
# 주문 응답 err_cd의 정상 처리 값(사용자의 week04 모의 시장가 주문 응답).
ACCEPTED = "00000"
# 주문가능수량은 한 응답에 두 방향이 온다. 국내 ord_psb_qty처럼 신규 주문 가능 수량을 본다.
NEW_ORDERABLE: dict[Side, str] = {"buy": "new_buy_ord_psb_qty", "sell": "new_sel_ord_psb_qty"}
# occurs1_ord_sts 이름(명세 overseas_order-history.md). 해외 주문 내역에는 이름 칸이 없다.
STATUS_NAMES = {
    "1": "접수",
    "3": "확인",
    "4": "부분체결",
    "6": "전체체결",
    "8": "자동취소",
    "9": "거부",
}
_STAMP = re.compile(r"\d{14}")
_DAY = re.compile(r"\d{8}")


def _text(obj: Mapping[str, JsonValue], key: str) -> str:
    value = obj.get(key)
    return value.strip() if isinstance(value, str) else ""


def _dec(obj: JsonObject, key: str) -> Decimal | None:
    try:
        value = Decimal(_text(obj, key))
    except InvalidOperation:
        return None
    return trim(value) if value.is_finite() else None


def _int(obj: JsonObject, key: str) -> int | None:
    value = _dec(obj, key)
    return int(value) if value is not None and value == value.to_integral_value() else None


def _rows(body: JsonObject) -> list[JsonObject]:
    rows = body.get("Occurs1")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _blank(row: JsonObject) -> bool:
    return not _text(row, "occurs1_sym")


def _plain(value: Decimal) -> str:
    """지수 표기(1E+3) 없이 쓴다."""
    return format(value, "f")


def parse_quote(symbol: str, row: JsonObject) -> Quote:
    """`price`의 행 하나. 해외 시세에는 상하한가와 옵션 칸이 없고 호가는 최우선 하나다."""
    best = BookLevel(
        bid=_dec(row, "occurs1_bid_pric"),
        bid_qty=_int(row, "occurs1_bid_qty"),
        ask=_dec(row, "occurs1_ask_pric"),
        ask_qty=_int(row, "occurs1_ask_qty"),
    )
    return Quote(
        symbol=symbol,
        name=_text(row, "occurs1_sym_nm"),
        last=_dec(row, "occurs1_last_pric"),
        change=_dec(row, "occurs1_diff_rt"),
        change_rate=_dec(row, "occurs1_rt"),
        open=_dec(row, "occurs1_open_pric"),
        high=_dec(row, "occurs1_high_pric"),
        low=_dec(row, "occurs1_low_pric"),
        volume=_int(row, "occurs1_cum_trd_qty"),
        upper_limit=None,
        lower_limit=None,
        book=[best],
        iv=None,
        delta=None,
        theoretical=None,
    )


def _candles(body: JsonObject, interval: Interval) -> list[Candle]:
    """국내와 같은 칸 이름이다(`occurs1_ref_dt`·`occurs1_exch_tm`, KST). 가격만 앞뒤 0을 뺀다."""
    return [
        Candle(c.at, trim(c.open), trim(c.high), trim(c.low), trim(c.close), c.volume)
        for c in parse_candles(body, interval)
    ]


def _chart_request(
    symbol: str, interval: Interval, period: tuple[date, date], key: str
) -> JsonObject:
    start, end = period
    payload: JsonObject = {
        "exch_cd": QUOTE_EXCHANGE,
        "sym": symbol,
        "inq_strt_dt": start.strftime("%Y%m%d"),
        "inq_ed_dt": end.strftime("%Y%m%d"),
        "req_qty": CHART_PAGE_ROWS[interval],
        "cidx_yn": "0",
        "nxt_key": key,
    }
    if interval == "minute":
        payload |= {"strt_tm": "000000", "ed_tm": "235959", "dcnt": "1"}
    return payload


async def _post_for(client: NHClient, path: str, payload: JsonObject, symbol: str) -> JsonObject:
    """종목 하나를 묻는다. NH가 모르는 종목(ETR029)이면 NoSuchSymbol."""
    try:
        return await client.post(path, payload)
    except Rejected as exc:
        if exc.code == NO_SUCH_SYMBOL:
            raise NoSuchSymbol(symbol) from None
        raise


async def fetch_candles(
    client: NHClient, symbol: str, interval: Interval, period: tuple[date, date], limit: int
) -> CandleSeries:
    """nxt_key를 따라 과거로 받는다. 최근 것부터 오고, 다음 쪽은 앞 쪽의 바로 앞 봉부터 겹치지
    않게 온다. 시작일은 NH가 지킨다(측정 2026-11-29, 1분봉 495·495·151행, 일봉 554·198행).

    끝까지 받음(complete): limit개를 채움, 행이 없음, 키가 비거나 9로만 됨(마지막 쪽), 시작일 전
    봉이 옴. 키가 되풀이되거나 CHART_MAX_PAGES에 닿으면 complete는 False다.
    """
    start, end = period
    path = CHART_MINUTE if interval == "minute" else CHART_DAILY
    merged: dict[datetime, Candle] = {}
    key, seen = CHART_FIRST_KEY, set[str]()
    complete = False
    for _ in range(CHART_MAX_PAGES):
        seen.add(key)
        body = await _post_for(client, path, _chart_request(symbol, interval, period, key), symbol)
        got = _candles(body, interval)
        merged.update((c.at, c) for c in got if start <= c.at.date() <= end)
        key = _text(body, "nxt_key")
        earliest = min((c.at.date() for c in got), default=end)
        if len(merged) >= limit or not _rows(body) or not key.strip("9") or earliest < start:
            complete = True
            break
        if key in seen:
            break
    return CandleSeries(sorted(merged.values(), key=lambda c: c.at)[-limit:], complete)


def _position(row: JsonObject) -> Position | None:
    side = SIDES.get(_text(row, "occurs1_trd_tp"))
    quantity = _int(row, "occurs1_opint_qty")
    if side is None or quantity is None:
        return None
    return Position(
        symbol=_text(row, "occurs1_sym"),
        name="",
        side=side,
        quantity=quantity,
        closable=_int(row, "occurs1_cls_psb_qty") or 0,
        avg_price=_dec(row, "occurs1_avg_pric"),
        close_price=_dec(row, "occurs1_last_pric"),
        unrealized_pnl=_dec(row, "occurs1_pl_amt"),
    )


def _positions(body: JsonObject) -> list[Position]:
    return [position for row in _rows(body) if (position := _position(row)) is not None]


def _positions_complete(body: JsonObject) -> bool:
    """빈 행이 아닌 보유 행의 방향·수량·청산가능수량을 모두 읽었는가."""
    return all(
        SIDES.get(_text(row, "occurs1_trd_tp")) is not None
        and _int(row, "occurs1_opint_qty") is not None
        and _int(row, "occurs1_cls_psb_qty") is not None
        for row in _rows(body)
        if not _blank(row)
    )


def _order(row: JsonObject) -> Order | None:
    side = SIDES.get(_text(row, "occurs1_trd_tp"))
    if side is None:
        return None
    status = _text(row, "occurs1_ord_sts")
    return Order(
        order_no=_text(row, "occurs1_ord_no"),
        original_order_no=_text(row, "occurs1_org_ord_no"),
        symbol=_text(row, "occurs1_sym"),
        name="",
        side=side,
        status=STATUS_NAMES.get(status, status),
        quantity=_int(row, "occurs1_ord_qty") or 0,
        price=_dec(row, "occurs1_ord_pric"),
        filled_quantity=_int(row, "occurs1_exec_qty") or 0,
        # 주문평균가격: 체결된 수량의 평균 체결가(week04 모의 시장가 주문에서 체결가와 같았다).
        filled_price=_dec(row, "occurs1_ord_avg_pric"),
        remaining_quantity=_int(row, "occurs1_ord_rem_qty") or 0,
        reject_reason=_text(row, "occurs1_rejt_rsn"),
    )


def _orders(body: JsonObject) -> list[Order]:
    return [order for row in _rows(body) if (order := _order(row)) is not None]


def _open_orders_complete(body: JsonObject) -> bool:
    """빈 행이 아닌 미체결 행의 방향·잔량을 모두 읽었는가."""
    return all(
        SIDES.get(_text(row, "occurs1_trd_tp")) is not None
        and _int(row, "occurs1_ord_rem_qty") is not None
        for row in _rows(body)
        if not _blank(row)
    )


def _received(text: str, today: date) -> time | None:
    """주문접수시간(`YYYYMMDDHHMMSS`, KST)의 시각. 오늘(KST) 것이 아니거나 읽지 못하면 None.

    `OrderRow.received`는 그날 시각이라, 다른 날 행이 오늘 보낸 주문과 맞춰지지 않게 뺀다.
    """
    if _STAMP.fullmatch(text) is None:
        return None
    try:
        at = datetime.strptime(text, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return at.time() if at.date() == today else None


def _order_rows(body: JsonObject, today: date) -> list[OrderRow]:
    rows: list[OrderRow] = []
    for row in _rows(body):
        order = _order(row)
        if order is None:
            continue
        rows.append(
            OrderRow(
                order=order,
                # occurs1_qt_tp: 1 신규, 2 정정, 3 취소(국내 ord_div_cd와 같은 번호)
                division=DIVISIONS.get(_text(row, "occurs1_qt_tp")),
                received=_received(_text(row, "occurs1_ord_rcv_tm"), today),
                state=STATES.get(_text(row, "occurs1_ord_sts"), "accepted"),
                quantities_read=_int(row, "occurs1_ord_rem_qty") is not None
                and _int(row, "occurs1_exec_qty") is not None,
            )
        )
    return rows


def _fills(body: JsonObject) -> list[Fill] | None:
    """체결 수량이 있는 주문 행. 빈 행이 아닌데 방향·체결 수량, 체결이 있는 행의 평균 체결가 중
    하나라도 읽지 못하면 None(모름)."""
    fills: list[Fill] = []
    for row in _rows(body):
        if _blank(row):
            continue
        side = SIDES.get(_text(row, "occurs1_trd_tp"))
        quantity = _int(row, "occurs1_exec_qty")
        price = _dec(row, "occurs1_ord_avg_pric")
        if side is None or quantity is None or quantity < 0:
            return None
        if quantity == 0:
            continue
        if price is None:
            return None
        fills.append(Fill(_text(row, "occurs1_sym"), side, quantity, price))
    return fills


def _order_errors(body: JsonObject) -> list[OrderError]:
    return [
        OrderError(
            # 국내일자·국내시간(KST)
            received_at=_text(row, "occurs1_dom_dt") + _text(row, "occurs1_dom_tm"),
            symbol=_text(row, "occurs1_sym"),
            name="",
            # 해외 주문 오류에는 매수매도 코드가 없고 이름(`occurs1_trd_div_nm`)만 있다. 이름의 값
            # 목록을 확인하지 못해 방향은 모름으로 둔다.
            side=None,
            code=_text(row, "occurs1_msg_cd"),
            message=_text(row, "occurs1_err_msg"),
            quantity=_int(row, "occurs1_ord_qty"),
            price=_dec(row, "occurs1_ord_pric"),
        )
        for row in _rows(body)
    ]


def _day(text: str) -> date | None:
    if _DAY.fullmatch(text) is None:
        return None
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None


def _closed_pnl(bodies: list[JsonObject]) -> Decimal | None:
    """품목 행의 실현손익(`occurs1_cls_pl_amt`) 합. 수수료(`occurs1_fee`)는 넣지 않는다(국내
    확정손익과 같다). 마지막 합계 행(품목코드가 `-`뿐, 녹화는 `-----`)은 뺀다. 행이 없으면 0이다.

    쪽마다 `nrec`가 행 수와 다르거나, 달러가 아닌 행이나 읽지 못한 손익이 있으면 None(모름).
    """
    total = Decimal(0)
    for body in bodies:
        rows = _rows(body)
        if _int(body, "nrec") != len(rows):
            return None
        for row in rows:
            if not _text(row, "occurs1_prd_cd").strip("-"):
                continue
            amount = _dec(row, "occurs1_cls_pl_amt")
            if amount is None or _text(row, "occurs1_cur_cd") != CURRENCY:
                return None
            total += amount
    return total


async def _realized_today(client: NHClient, today: date, deposit: JsonObject) -> Decimal | None:
    """오늘 확정손익(달러). `cumulative-pl`을 오늘(KST)과 예수금 biz_dt 중 이른 날부터
    늦은 날까지 묻는다.

    예수금의 `cls_pl_amt`는 지난 날 손익이 남아 있어 쓰지 않는다(2026-11-13 구리 -300이 11-27~29
    예수금에도 있었다). biz_dt는 CME 거래일이다(week04 기록: KST 11-11 00:00 주문의 biz_dt가 11-10).
    평일 KST 08:00~24:00에는 두 날이 같다. KST 00:00~08:00에는 biz_dt가 전날이라 그 거래일 체결
    (걸어 둔 지정가가 자정 뒤 체결된 것)도 담는다. 주말에는 biz_dt가 다음 영업일이다. biz_dt를
    읽지 못하거나 조회가 실패하거나 행을 읽지 못하면 None이고, 그러면 일일 손실 규칙이 늘리는
    주문을 막는다.
    """
    business = _day(_text(deposit, "biz_dt"))
    if business is None:
        return None
    query: JsonObject = {
        "nxt_key": "",
        "inq_strt_dt": min(today, business).strftime("%Y%m%d"),
        "inq_ed_dt": max(today, business).strftime("%Y%m%d"),
        "prd_cd": "",
        "cvs_cur_cd": CURRENCY,
        "cur_cd": CURRENCY,
    }
    pages = Pages(client, CUMULATIVE_PL, query)
    try:
        bodies = [body async for body in pages]
    except (NHError, UnknownApi):
        return None
    return _closed_pnl(bodies) if pages.complete else None


def _priced(kind: OrderType, price: Decimal | None) -> dict[str, str]:
    """주문 유형과 가격 칸. 시장가는 가격 "0", STOP 가격은 늘 공백이다."""
    if kind == "market":
        return {"glb_ord_tp_cd": ORDER_TYPES[kind], "ord_pric": MARKET_PRICE, "stop_pric": ""}
    if price is None:
        raise ValueError("지정가 주문에 가격이 없습니다.")
    return {"glb_ord_tp_cd": ORDER_TYPES[kind], "ord_pric": _plain(price), "stop_pric": ""}


def _order_payload(order: OrderRequest) -> dict[str, str]:
    """신규 주문 입력값(nh-api.md "해외 선물 주문 입력값"). 계좌·거래소·체결 조건 칸은 없다."""
    return {
        "qt_div_cd": NEW_ORDER,
        "sym": order.symbol,
        "trd_div_cd": SIDE_CODES[order.side],
        "ord_qty": str(order.quantity),
        "org_ord_no": NO_ORIGINAL,
        **_priced(order.type, order.price),
    }


def _cancel_payload(order: Order) -> dict[str, str]:
    """원주문(주문 내역 행)의 남은 수량 전부를 취소한다. 종목·방향·남은 수량·주문 유형·가격은
    원주문 그대로다. 주문 내역에서 시장가 주문의 가격은 0이다."""
    kind: OrderType = "market" if order.price is None or order.price <= 0 else "limit"
    return {
        "qt_div_cd": CANCEL_ORDER,
        "sym": order.symbol,
        "trd_div_cd": SIDE_CODES[order.side],
        "ord_qty": str(order.remaining_quantity),
        "org_ord_no": order.order_no,
        **_priced(kind, order.price),
    }


def _ack(body: JsonObject) -> Ack:
    """주문·취소 응답 판정(사람 결정 2026-11-29, 설계 12절 A).

    `err_cd`가 "00000"이고 주문번호가 있으면 접수, 다른 `err_cd`면 거부(`err_msg`). `err_cd`가
    없거나 "00000"인데 주문번호가 없으면(0만 있어도) 접수됐는지 모른다. 그때는 응답을 받지 못한
    주문과 같은 `NoResponse`를 내서 주문 서비스가 `UNKNOWN`으로 두게 한다(다시 보내지 않고 주문
    내역으로 대조).
    """
    code, number = _text(body, "err_cd"), _text(body, "ord_no")
    if code == ACCEPTED and number.strip("0"):
        return Ack(number, code, _text(body, "err_msg"))
    if code and code != ACCEPTED:
        raise Rejected(code, _text(body, "err_msg"), HTTP_OK)
    raise NoResponse("주문 응답으로 접수 여부를 알 수 없습니다. 처리됐는지 알 수 없습니다.")


class OverseasMarket:
    name: Market = "overseas"
    currency = CURRENCY

    def __init__(self, pool: ClientPool, products: OverseasProducts, clock: Clock) -> None:
        self._pool = pool
        self._products = products
        self._clock = clock

    async def contract(self, user_id: UserId, symbol: str) -> Contract | None:
        return await self._products.contract(user_id, symbol)

    async def quote(self, user_id: UserId, symbol: str) -> Quote:
        """`price`는 한 번에 한 종목만 된다(목록을 주면 빈 본문, 측정 2026-11-28)."""
        client = await self._client(user_id)
        payload: JsonObject = {
            "Iccurs1": {"iccurs1_exch_cd": QUOTE_EXCHANGE, "iccurs1_sym": symbol}
        }
        row = next(iter(_rows(await _post_for(client, PRICE, payload, symbol))), None)
        # 빈 시세를 성공으로 내보내지 않는다(모르면 막는다).
        if row is None or _text(row, "occurs1_sym") != symbol:
            raise NoSuchSymbol(symbol)
        return parse_quote(symbol, row)

    async def candles(
        self,
        user_id: UserId,
        symbol: str,
        interval: Interval,
        period: tuple[date, date],
        limit: int,
    ) -> CandleSeries:
        return await fetch_candles(await self._client(user_id), symbol, interval, period, limit)

    async def account(self, user_id: UserId) -> AccountState:
        """달러 예수금, 보유, 미체결. 확정손익은 오늘의 `cumulative-pl`(`_realized_today`),
        평가손익은 예수금의 `pl_amt`다."""
        client = await self._client(user_id)
        now = self._clock()
        deposit = await client.post(DEPOSIT, USD_DEPOSIT)
        usd = _text(deposit, "cur_cd") == CURRENCY
        today = now.astimezone(KST).date()
        realized = await _realized_today(client, today, deposit) if usd else None
        interest = Pages(client, OPEN_INTEREST, {"nxt_key": ""})
        held = [body async for body in interest]
        resting = Pages(client, ORDER_HISTORY, OPEN_HISTORY)
        waiting = [body async for body in resting]
        return AccountState(
            market="overseas",
            currency=self.currency,
            deposit=_dec(deposit, "dps_aset_amt") if usd else None,
            orderable_amount=_dec(deposit, "ord_psb_amt") if usd else None,
            realized_pnl=realized,
            unrealized_pnl=_dec(deposit, "pl_amt") if usd else None,
            positions=[p for body in held for p in _positions(body)],
            open_orders=[o for body in waiting for o in _orders(body)],
            as_of=now,
            complete=interest.complete
            and resting.complete
            and all(_positions_complete(body) for body in held)
            and all(_open_orders_complete(body) for body in waiting),
        )

    async def orders(self, user_id: UserId, day: date) -> tuple[list[Order], list[OrderError]]:
        """NH가 주는 주문 내역 전체와 그날(day)의 주문 오류 내역."""
        client = await self._client(user_id)
        orders = [
            o async for body in Pages(client, ORDER_HISTORY, ALL_HISTORY) for o in _orders(body)
        ]
        errors_payload: JsonObject = {"nxt_key": "", "inq_dt": day.strftime("%Y%m%d")}
        errors = [
            e
            async for body in Pages(client, ORDER_ERROR, errors_payload)
            for e in _order_errors(body)
        ]
        return orders, errors

    async def todays_orders(self, user_id: UserId) -> list[OrderRow]:
        """주문 내역 전체(신규·정정·취소). 접수 시각은 오늘(KST) 행에만 있다."""
        client = await self._client(user_id)
        today = self._clock().astimezone(KST).date()
        return [
            row
            async for body in Pages(client, ORDER_HISTORY, ALL_HISTORY)
            for row in _order_rows(body, today)
        ]

    async def todays_fills(self, user_id: UserId) -> list[Fill] | None:
        """체결 수량이 있는 주문 행 전체. 읽지 못한 행이 있거나 끝 쪽까지 받지 못하면 None."""
        client = await self._client(user_id)
        pages = Pages(client, ORDER_HISTORY, ALL_HISTORY)
        parsed = [_fills(body) async for body in pages]
        if not pages.complete:
            return None
        fills: list[Fill] = []
        for page in parsed:
            if page is None:
                return None
            fills += page
        return fills

    async def orderable_qty(
        self, user_id: UserId, order: OrderRequest, upper_limit: Decimal | None
    ) -> int | None:
        """신규 주문 가능 수량. 해외에는 상한가가 없어 upper_limit은 쓰지 않는다. 시장가는 가격
        "0"으로 묻는다(측정 2026-11-29). 지정가에 가격이 없거나 읽지 못하면 None."""
        if order.type == "market":
            price = MARKET_PRICE
        elif order.price is None:
            return None
        else:
            price = _plain(order.price)
        payload: JsonObject = {
            "sym": order.symbol,
            "glb_ord_tp_cd": ORDER_TYPES[order.type],
            "ord_pric": price,
            "stop_pric": "",
        }
        client = await self._client(user_id)
        return _int(await client.post(ORDERABLE_QTY, payload), NEW_ORDERABLE[order.side])

    async def send_order(self, user_id: UserId, order: OrderRequest) -> Ack:
        """신규 주문을 보낸다. 부르는 곳은 `services/orders.OrderService._submit` 하나다."""
        client = await self._client(user_id)
        return _ack(await client.post(ORDER, _order_payload(order)))

    async def send_cancel(self, user_id: UserId, order: Order) -> Ack:
        """미체결 잔량 전부를 취소한다. 부르는 곳은 `services/orders.OrderService.cancel` 하나다."""
        client = await self._client(user_id)
        return _ack(await client.post(ORDER, _cancel_payload(order)))

    async def _client(self, user_id: UserId) -> NHClient:
        return await self._pool.client_for(user_id, "overseas")
