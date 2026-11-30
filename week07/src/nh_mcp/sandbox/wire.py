"""MCP 서버·실행기·하네스가 주고받는 JSON 모양. 가격은 소수 문자열, 시각은 KST ISO 초 단위다.

MCP 서버(클라이언트)와 실행기가 같이 쓰는 상수·타입·변환은 여기 둔다. 클라이언트가 docker를
띄우는 container.py나 실행기 앱(executor.py)을 import하지 않게 하려는 것이다.
"""

import base64
import json
import re
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from itertools import pairwise
from typing import Literal, Protocol, cast

from nh_mcp.domain import (
    COMBO_LEGS,
    KST,
    MAX_MODEL_BYTES,
    OPTION_KINDS,
    BarEvent,
    BookEvent,
    Candle,
    ContractInfo,
    ContractKind,
    FillEvent,
    JsonValue,
    MarketEvent,
    Output,
    SandboxFailure,
    SandboxJob,
    SandboxResult,
    SessionFailed,
    SessionJob,
    StrategyEvent,
    Stream,
    Streams,
    SymbolTerms,
    Target,
    TickBand,
    TickEvent,
    tick_at,
)

TOKEN_HEADER = "x-sandbox-token"
MAX_DETAIL = 500
# 호가는 최대 10단계다(KB).
MAX_LEVELS = 10
# 모델 파일을 base64로 쓴 글자 수의 상한(50MiB → 69,905,068자). 실행기 본문 상한이 이만큼 크다.
MAX_MODEL_TEXT = 4 * -(-MAX_MODEL_BYTES // 3)

# 부호·지수·NaN·공백·전각 숫자를 받지 않는 소수 문자열. 길이를 묶어 Decimal 계산이 커지지 않게 한다.
_DECIMAL = re.compile(r"-?[0-9]{1,15}(\.[0-9]{1,10})?")
_EVENT_KEYS = {
    "bar": frozenset(
        {"type", "symbol", "interval", "at", "open", "high", "low", "close", "volume"}
    ),
    "tick": frozenset({"type", "symbol", "at", "price", "qty", "bid", "ask"}),
    "book": frozenset({"type", "symbol", "at", "bids", "asks"}),
}
_FILL_KEYS = frozenset({"type", "symbol", "at", "side", "qty", "price"})
# model은 늘 있다(없으면 null). 키가 정확히 맞는지만 보면 되게 한다.
_JOB_KEYS = frozenset(
    {"code", "params", "streams", "max_position", "terms", "contracts", "events", "model"}
)
# 세션을 여는 본문은 일에서 이벤트를 빼고 만료 시각을 더했다.
_SESSION_KEYS = (_JOB_KEYS - {"events"}) | {"expires_at"}
_TERMS_KEYS = frozenset({"ticks", "multiplier", "fee_per_fill"})
_CONTRACT_KEYS = frozenset({"kind", "expiry", "strike", "multiplier", "underlying"})
# 만기일은 YYYY-MM-DD만. fromisoformat은 "20261210" 같은 다른 ISO 모양도 받아서 먼저 거른다.
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# 마스터의 기초자산 이름("KOSPI", "KOSDAQ150" 등)은 몇 글자다. 본문이 커지지 않게만 묶는다.
MAX_UNDERLYING = 64
_REPLY_KEYS = frozenset({"status", "outputs", "index", "detail"})
_FAILED_KEYS = frozenset({"status", "detail"})
_OPENED_KEYS = frozenset({"status", "session_id"})
_FED_KEYS = frozenset({"status", "output"})
# 목표의 키. position은 꼭 있고 price·combo는 선택이다.
_TARGET_KEYS = frozenset({"position", "price", "combo"})
# 묶음 표시(M7a). 짧은 영문·숫자 이름만 받는다(출력 한 줄과 기록이 커지지 않게).
_COMBO = re.compile(r"[A-Za-z0-9_-]{1,32}")


# 세션 식별자. 실행기가 secrets.token_urlsafe(32)로 만든다(추측할 수 없는 43자).
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{43}")


class BadOutput(Exception):
    """전략 출력(또는 그것을 실은 실행기 응답)이 계약과 다르다."""


class OutputContract(Protocol):
    """출력 검사에 쓰는 것. SandboxJob과 SessionJob이 둘 다 이 모양이다."""

    @property
    def streams(self) -> Streams: ...

    @property
    def max_position(self) -> int: ...

    @property
    def terms(self) -> Mapping[str, SymbolTerms]: ...

    @property
    def contracts(self) -> Mapping[str, ContractInfo]: ...


def _price(value: Decimal) -> str:
    return format(value, "f")


def _stamp(at: datetime) -> str:
    return at.astimezone(KST).isoformat(timespec="seconds")


def _levels(levels: tuple[tuple[Decimal, int], ...]) -> list[JsonValue]:
    return [[_price(price), qty] for price, qty in levels]


def event_to_wire(event: StrategyEvent) -> dict[str, JsonValue]:
    """이벤트를 하네스가 받는 모양으로 바꾼다. 가격을 float로 거치지 않는다."""
    match event:
        case BarEvent(symbol=symbol, interval=interval, bar=bar):
            return {
                "type": "bar",
                "symbol": symbol,
                "interval": interval,
                "at": _stamp(bar.at),
                "open": _price(bar.open),
                "high": _price(bar.high),
                "low": _price(bar.low),
                "close": _price(bar.close),
                "volume": bar.volume,
            }
        case TickEvent(symbol=symbol, at=at, price=price, qty=qty, bid=bid, ask=ask):
            return {
                "type": "tick",
                "symbol": symbol,
                "at": _stamp(at),
                "price": _price(price),
                "qty": qty,
                "bid": None if bid is None else _price(bid),
                "ask": None if ask is None else _price(ask),
            }
        case BookEvent(symbol=symbol, at=at, bids=bids, asks=asks):
            return {
                "type": "book",
                "symbol": symbol,
                "at": _stamp(at),
                "bids": _levels(bids),
                "asks": _levels(asks),
            }
        case FillEvent(symbol=symbol, at=at, side=side, qty=qty, price=price):
            return {
                "type": "fill",
                "symbol": symbol,
                "at": _stamp(at),
                "side": side,
                "qty": qty,
                "price": _price(price),
            }


def _target_to_wire(target: Target) -> dict[str, JsonValue]:
    """combo는 묶음 다리에만 쓴다. 선물 출력의 모양은 M7a 전과 같다."""
    wire: dict[str, JsonValue] = {
        "position": target.position,
        "price": None if target.price is None else _price(target.price),
    }
    if target.combo is not None:
        wire["combo"] = target.combo
    return wire


def output_to_wire(output: Output) -> JsonValue:
    if output is None:
        return None
    return {symbol: _target_to_wire(target) for symbol, target in output.items()}


def contracts_to_wire(contracts: Mapping[str, ContractInfo]) -> dict[str, JsonValue]:
    """종목 정보를 전략이 `ctx.contracts`로 받는 모양으로. 값은 모두 문자열(strike는 옵션만)이다.

    행사가는 정규화한다(마스터의 "760.00"은 "760", "752.50"은 "752.5").
    """
    return {
        symbol: {
            "kind": c.kind,
            "expiry": c.expiry.isoformat(),
            "strike": None if c.strike is None else _price(c.strike.normalize()),
            "multiplier": _price(c.multiplier),
            "underlying": c.underlying,
        }
        for symbol, c in sorted(contracts.items())
    }


def job_to_json(job: SandboxJob) -> dict[str, JsonValue]:
    """실행기에 보내는 본문. 종목과 흐름은 정렬해서 같은 일이면 같은 본문이 되게 한다."""
    streams: dict[str, JsonValue] = {
        symbol: [*sorted(names)] for symbol, names in sorted(job.streams.items())
    }
    terms: dict[str, JsonValue] = {
        symbol: {
            "ticks": [[_price(b.from_price), _price(b.tick)] for b in t.ticks],
            "multiplier": _price(t.multiplier),
            "fee_per_fill": _price(t.fee_per_fill),
        }
        for symbol, t in sorted(job.terms.items())
    }
    return {
        "code": job.code,
        "params": job.params,
        "streams": streams,
        "max_position": job.max_position,
        "terms": terms,
        "contracts": contracts_to_wire(job.contracts),
        "events": [event_to_wire(e) for e in job.events],
        "model": None if job.model is None else base64.b64encode(job.model).decode("ascii"),
    }


def session_to_json(job: SessionJob) -> dict[str, JsonValue]:
    """세션을 여는 본문. 일 본문에서 이벤트를 빼고 만료 시각을 더한 것이다."""
    body = job_to_json(
        SandboxJob(
            job.code,
            job.params,
            job.streams,
            job.max_position,
            job.terms,
            job.contracts,
            [],
            job.model,
        )
    )
    del body["events"]
    return {**body, "expires_at": _stamp(job.expires_at)}


def failed_to_json(failed: SessionFailed) -> dict[str, JsonValue]:
    return {"status": failed.reason, "detail": failed.detail}


def fed_to_json(outcome: Output | SessionFailed) -> dict[str, JsonValue]:
    """이벤트 하나를 넣은 결과. 출력이거나, 세션이 끝난 사유다."""
    if isinstance(outcome, SessionFailed):
        return failed_to_json(outcome)
    return {"status": "ok", "output": output_to_wire(outcome)}


def result_to_json(r: SandboxResult) -> dict[str, JsonValue]:
    return {
        "status": r.status,
        "outputs": [output_to_wire(o) for o in r.outputs],
        "index": r.index,
        "detail": r.detail,
    }


def _int(raw: object) -> int | None:
    # JSON의 true·false는 bool이고, bool은 int의 하위형이라 따로 막는다.
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def _decimal(raw: object) -> Decimal | None:
    if not isinstance(raw, str) or _DECIMAL.fullmatch(raw) is None:
        return None
    return Decimal(raw)


def _optional_decimal(raw: object) -> tuple[Decimal | None] | None:
    """null이면 (None,), 소수 문자열이면 (값,), 아니면 None."""
    if raw is None:
        return (None,)
    value = _decimal(raw)
    return None if value is None else (value,)


def _at(raw: object) -> datetime | None:
    """KST ISO 초 단위 시각만 받는다. 다른 모양은 같은 시각이어도 받지 않는다."""
    if not isinstance(raw, str):
        return None
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if at.tzinfo is None or _stamp(at) != raw:
        return None
    return at


def _book_levels(raw: object) -> tuple[tuple[Decimal, int], ...] | None:
    if not isinstance(raw, list):
        return None
    items = cast(list[object], raw)
    if len(items) > MAX_LEVELS:
        return None
    levels: list[tuple[Decimal, int]] = []
    for item in items:
        if not isinstance(item, list):
            return None
        match cast(list[object], item):
            case [price, qty]:
                checked_price, checked_qty = _decimal(price), _int(qty)
            case _:
                return None
        if checked_price is None or checked_qty is None:
            return None
        levels.append((checked_price, checked_qty))
    return tuple(levels)


def _bar(item: dict[str, object], symbol: str, at: datetime) -> BarEvent | None:
    raw_interval = item["interval"]
    if not isinstance(raw_interval, str):
        return None
    match raw_interval:
        case "minute" | "day" as interval:
            pass
        case _:
            return None
    o, h, low, c = (_decimal(item[key]) for key in ("open", "high", "low", "close"))
    volume = item["volume"]
    checked_volume = None if volume is None else _int(volume)
    if o is None or h is None or low is None or c is None:
        return None
    if volume is not None and checked_volume is None:
        return None
    return BarEvent(symbol, interval, Candle(at, o, h, low, c, checked_volume))


def _tick(item: dict[str, object], symbol: str, at: datetime) -> TickEvent | None:
    price, qty = _decimal(item["price"]), _int(item["qty"])
    bid, ask = _optional_decimal(item["bid"]), _optional_decimal(item["ask"])
    if price is None or qty is None or bid is None or ask is None:
        return None
    return TickEvent(symbol, at, price, qty, bid[0], ask[0])


def _book(item: dict[str, object], symbol: str, at: datetime) -> BookEvent | None:
    bids, asks = _book_levels(item["bids"]), _book_levels(item["asks"])
    if bids is None or asks is None:
        return None
    return BookEvent(symbol, at, bids, asks)


def _fill(item: dict[str, object], symbol: str, at: datetime) -> FillEvent | None:
    side, qty, price = item["side"], _int(item["qty"]), _decimal(item["price"])
    if side not in ("buy", "sell") or qty is None or qty <= 0 or price is None or price <= 0:
        return None
    return FillEvent(symbol, at, "buy" if side == "buy" else "sell", qty, price)


def market_event_from_wire(raw: object) -> MarketEvent | None:
    """시장 이벤트 하나를 검사하고 바꾼다. 종류마다 키가 정확히 맞아야 한다. 틀리면 None."""
    if not isinstance(raw, dict):
        return None
    item = cast(dict[str, object], raw)
    kind = item.get("type")
    if not isinstance(kind, str) or kind not in _EVENT_KEYS or frozenset(item) != _EVENT_KEYS[kind]:
        return None
    symbol, at = item["symbol"], _at(item["at"])
    if not isinstance(symbol, str) or at is None:
        return None
    match kind:
        case "bar":
            return _bar(item, symbol, at)
        case "tick":
            return _tick(item, symbol, at)
        case _:
            return _book(item, symbol, at)


def event_from_wire(raw: object, streams: Streams) -> StrategyEvent | None:
    """세션에 넣을 이벤트 하나. 선언한 종목·흐름의 시장 이벤트, 또는 선언한 종목의 체결 이벤트.

    체결 이벤트는 키가 정확히 여섯 개, 매수·매도, 수량은 양의 정수, 가격은 0보다 큰 소수 문자열이다.
    """
    if not isinstance(raw, dict):
        return None
    item = cast(dict[str, object], raw)
    if item.get("type") == "fill":
        symbol, at = item.get("symbol"), _at(item.get("at"))
        if frozenset(item) != _FILL_KEYS or not isinstance(symbol, str) or symbol not in streams:
            return None
        return None if at is None else _fill(item, symbol, at)
    event = market_event_from_wire(item)
    if event is None or stream_of(event) not in streams.get(event.symbol, frozenset()):
        return None
    return event


def stream_of(event: MarketEvent) -> Stream:
    """이 이벤트가 속한 흐름."""
    match event:
        case BarEvent(interval=interval):
            return interval
        case TickEvent():
            return "tick"
        case BookEvent():
            return "book"


def _stream_names(raw: object) -> frozenset[Stream] | None:
    if not isinstance(raw, list) or not raw:
        return None
    names = cast(list[object], raw)
    checked: set[Stream] = set()
    for name in names:
        if not isinstance(name, str):
            return None
        match name:
            case "tick" | "book" | "minute" | "day" as stream:
                checked.add(stream)
            case _:
                return None
    return frozenset(checked) if len(checked) == len(names) else None


def _streams(raw: object) -> dict[str, frozenset[Stream]] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    streams: dict[str, frozenset[Stream]] = {}
    for symbol, names in cast(dict[str, object], raw).items():
        checked = _stream_names(names)
        if checked is None:
            return None
        streams[symbol] = checked
    return streams


def _ticks(raw: object) -> tuple[TickBand, ...] | None:
    """[[시작 가격, 호가 단위], ...]. 첫 칸은 0에서 시작하고 시작 가격은 오름차순이다.

    단위는 0보다 크다. 하나라도 어기면 None.
    """
    if not isinstance(raw, list) or not raw:
        return None
    bands: list[TickBand] = []
    for item in cast(list[object], raw):
        if not isinstance(item, list):
            return None
        match cast(list[object], item):
            case [from_price, tick]:
                checked_from, checked_tick = _decimal(from_price), _decimal(tick)
            case _:
                return None
        if checked_from is None or checked_tick is None or checked_tick <= 0:
            return None
        bands.append(TickBand(checked_from, checked_tick))
    starts = [b.from_price for b in bands]
    if starts[0] != 0 or any(low >= high for low, high in pairwise(starts)):
        return None
    return tuple(bands)


def _symbol_terms(raw: object) -> SymbolTerms | None:
    if not isinstance(raw, dict) or frozenset(cast(dict[str, object], raw)) != _TERMS_KEYS:
        return None
    item = cast(dict[str, object], raw)
    ticks, multiplier = _ticks(item["ticks"]), _decimal(item["multiplier"])
    fee = _decimal(item["fee_per_fill"])
    if ticks is None or multiplier is None or fee is None:
        return None
    if multiplier <= 0 or fee < 0:
        return None
    return SymbolTerms(ticks, multiplier, fee)


def _terms(raw: object, symbols: frozenset[str]) -> dict[str, SymbolTerms] | None:
    """흐름을 선언한 종목마다 정확히 하나씩."""
    if not isinstance(raw, dict) or frozenset(cast(dict[str, object], raw)) != symbols:
        return None
    terms: dict[str, SymbolTerms] = {}
    for symbol, item in cast(dict[str, object], raw).items():
        checked = _symbol_terms(item)
        if checked is None:
            return None
        terms[symbol] = checked
    return terms


def _day(raw: object) -> date | None:
    if not isinstance(raw, str) or _DAY.fullmatch(raw) is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _kind(raw: object) -> ContractKind | None:
    if not isinstance(raw, str):
        return None
    match raw:
        case "future" | "spread" | "call" | "put" as kind:
            return kind
        case _:
            return None


def _strike(raw: object, kind: ContractKind) -> tuple[Decimal | None] | None:
    """콜·풋은 0보다 큰 소수 문자열, 선물·스프레드는 null. 맞으면 (값,), 아니면 None."""
    if kind not in OPTION_KINDS:
        return (None,) if raw is None else None
    strike = _decimal(raw)
    return None if strike is None or strike <= 0 else (strike,)


def _contract_info(raw: object) -> ContractInfo | None:
    """{"kind", "expiry": YYYY-MM-DD, "strike", "multiplier", "underlying"}. 틀리면 None."""
    if not isinstance(raw, dict) or frozenset(cast(dict[str, object], raw)) != _CONTRACT_KEYS:
        return None
    item = cast(dict[str, object], raw)
    kind, expiry, multiplier = (
        _kind(item["kind"]),
        _day(item["expiry"]),
        _decimal(item["multiplier"]),
    )
    strike = None if kind is None else _strike(item["strike"], kind)
    underlying = item["underlying"]
    if kind is None or strike is None or expiry is None or multiplier is None or multiplier <= 0:
        return None
    if not isinstance(underlying, str) or not 0 < len(underlying) <= MAX_UNDERLYING:
        return None
    return ContractInfo(kind, expiry, strike[0], multiplier, underlying)


def _contracts(raw: object, symbols: frozenset[str]) -> dict[str, ContractInfo] | None:
    """흐름을 선언한 종목마다 정확히 하나씩."""
    if not isinstance(raw, dict) or frozenset(cast(dict[str, object], raw)) != symbols:
        return None
    contracts: dict[str, ContractInfo] = {}
    for symbol, item in cast(dict[str, object], raw).items():
        checked = _contract_info(item)
        if checked is None:
            return None
        contracts[symbol] = checked
    return contracts


def _events(raw: object, streams: Mapping[str, frozenset[Stream]]) -> list[MarketEvent] | None:
    """이벤트마다 선언한 종목의 선언한 흐름이어야 한다."""
    if not isinstance(raw, list):
        return None
    events: list[MarketEvent] = []
    for item in cast(list[object], raw):
        event = market_event_from_wire(item)
        if event is None or stream_of(event) not in streams.get(event.symbol, frozenset()):
            return None
        events.append(event)
    return events


def _model(raw: object) -> tuple[bytes | None] | None:
    """null이면 (None,), 1바이트~MAX_MODEL_BYTES의 base64면 (내용,), 아니면 None."""
    if raw is None:
        return (None,)
    if not isinstance(raw, str) or len(raw) > MAX_MODEL_TEXT:
        return None
    try:
        model = base64.b64decode(raw, validate=True)
    except ValueError:
        # base64 글자가 아니거나(binascii.Error) ASCII가 아닌 글자가 있다.
        return None
    return (model,) if 0 < len(model) <= MAX_MODEL_BYTES else None


def job_from_json(raw: object) -> SandboxJob | None:
    """실행기가 받은 본문을 일로 바꾼다. 키가 정확히 여덟 개이고 모양이 모두 맞아야 한다."""
    if not isinstance(raw, dict) or frozenset(cast(dict[str, object], raw)) != _JOB_KEYS:
        return None
    body = cast(dict[str, object], raw)
    code, params, max_position = body["code"], body["params"], _int(body["max_position"])
    streams = _streams(body["streams"])
    if not isinstance(code, str) or not isinstance(params, dict) or streams is None:
        return None
    if max_position is None or max_position < 0:
        return None
    symbols = frozenset(streams)
    terms, contracts = _terms(body["terms"], symbols), _contracts(body["contracts"], symbols)
    events, model = _events(body["events"], streams), _model(body["model"])
    if terms is None or contracts is None or events is None or model is None:
        return None
    return SandboxJob(
        code,
        cast(dict[str, JsonValue], params),
        streams,
        max_position,
        terms,
        contracts,
        events,
        model[0],
    )


def session_from_json(raw: object) -> SessionJob | None:
    """세션을 여는 본문을 일로 바꾼다. 키가 정확히 여덟 개, 만료는 KST ISO 초 단위 시각이다.

    만료 시각이 지났는지, 7일을 넘는지는 실행기가 본다(지금 시각이 필요하다).
    """
    if not isinstance(raw, dict) or frozenset(cast(dict[str, object], raw)) != _SESSION_KEYS:
        return None
    body = cast(dict[str, object], raw)
    expires_at = _at(body["expires_at"])
    # 나머지는 이벤트가 없는 일과 똑같이 검사한다.
    rest = {key: value for key, value in body.items() if key != "expires_at"}
    job = job_from_json({**rest, "events": []})
    if expires_at is None or job is None:
        return None
    return SessionJob(
        job.code,
        job.params,
        job.streams,
        job.max_position,
        job.terms,
        job.contracts,
        expires_at,
        job.model,
    )


def _combo(raw: object) -> tuple[str | None] | None:
    """null이면 (None,), 짧은 이름이면 (이름,), 아니면 None."""
    if raw is None:
        return (None,)
    if isinstance(raw, str) and _COMBO.fullmatch(raw) is not None:
        return (raw,)
    return None


def _target(raw: object) -> Target:
    if not isinstance(raw, dict):
        raise BadOutput
    item = cast(dict[str, object], raw)
    if "position" not in item or not frozenset(item) <= _TARGET_KEYS:
        raise BadOutput
    position = _int(item["position"])
    if position is None:
        raise BadOutput
    price = _optional_decimal(item.get("price"))
    if price is None or (price[0] is not None and price[0] <= 0):
        raise BadOutput
    combo = _combo(item.get("combo"))
    if combo is None:
        raise BadOutput
    return Target(position, price[0], combo[0])


def _check_combos(output: Mapping[str, Target], job: OutputContract) -> None:
    """같은 combo 표시는 꼭 두 목표에, 둘 다 옵션 종목의 지정가에만. 어기면 BadOutput.

    다리가 묶음 구조인지는 지금 포지션을 알아야 해서 체결 계산(`strategies/backtest.py`)이 본다.
    """
    legs: dict[str, int] = {}
    for symbol, target in output.items():
        if target.combo is None:
            continue
        contract = job.contracts.get(symbol)
        if contract is None or contract.kind not in OPTION_KINDS or target.price is None:
            raise BadOutput
        legs[target.combo] = legs.get(target.combo, 0) + 1
    if any(count != COMBO_LEGS for count in legs.values()):
        raise BadOutput


def output_from_wire(raw: object, job: OutputContract) -> Output:
    """전략 출력 하나를 검사하고 바꾼다. 어기면 BadOutput.

    null 또는 {종목: {"position": 정수, "price": 소수 문자열(생략·null이면 시장가), "combo": 묶음
    표시(선택)}}. 종목은 선언한 흐름의 종목만, |position| ≤ max_position, 가격은 0보다 크고 그 종목
    그 가격대 틱의 배수. 같은 combo 표시는 옵션 종목의 지정가 목표 둘에만.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise BadOutput
    output: dict[str, Target] = {}
    for symbol, item in cast(dict[str, object], raw).items():
        terms = job.terms.get(symbol)
        if terms is None or symbol not in job.streams:
            raise BadOutput
        target = _target(item)
        if abs(target.position) > job.max_position:
            raise BadOutput
        if target.price is not None and target.price % tick_at(terms.ticks, target.price) != 0:
            raise BadOutput
        output[symbol] = target
    _check_combos(output, job)
    return output


def preview(raw: object) -> str:
    """잘못된 출력을 실패 사유에 담을 짧은 글. 전략 코드가 낸 값이다."""
    try:
        return json.dumps(raw, ensure_ascii=False)[:100]
    except (TypeError, ValueError, RecursionError):
        return ""


def _status(raw: object) -> Literal["ok"] | SandboxFailure | None:
    if not isinstance(raw, str):
        return None
    match raw:
        case (
            "ok"
            | "invalid_code"
            | "invalid_output"
            | "exception"
            | "cpu"
            | "memory"
            | "processes"
            | "output"
            | "timeout" as status
        ):
            return status
        case _:
            return None


def _failed(body: dict[str, object]) -> SessionFailed | None:
    """{"status": 실패 사유, "detail": 글(MAX_DETAIL자까지)}. 아니면 None."""
    status, detail = _status(body.get("status")), body.get("detail")
    if frozenset(body) != _FAILED_KEYS or status in (None, "ok"):
        return None
    if not isinstance(detail, str) or len(detail) > MAX_DETAIL:
        return None
    return SessionFailed(status, detail)


def opened_from_json(raw: object) -> str | SessionFailed | None:
    """세션을 연 응답. 세션 식별자, 또는 열지 못한 사유. 모양이 틀리면 None."""
    if not isinstance(raw, dict):
        return None
    body = cast(dict[str, object], raw)
    if body.get("status") != "ok":
        return _failed(body)
    session_id = body.get("session_id")
    if frozenset(body) != _OPENED_KEYS or not isinstance(session_id, str):
        return None
    return session_id if _SESSION_ID.fullmatch(session_id) else None


def fed_from_json(raw: object, job: OutputContract) -> Output | SessionFailed:
    """이벤트를 넣은 응답. 출력도 이 세션의 계약대로 다시 검사한다. 모양이 틀리면 BadOutput."""
    if not isinstance(raw, dict):
        raise BadOutput
    body = cast(dict[str, object], raw)
    if body.get("status") == "ok":
        if frozenset(body) != _FED_KEYS:
            raise BadOutput
        return output_from_wire(body["output"], job)
    failed = _failed(body)
    if failed is None:
        raise BadOutput
    return failed


def result_from_json(raw: object, job: SandboxJob) -> SandboxResult | None:
    """실행기 응답 본문을 결과로 바꾼다. 출력도 이 일의 계약대로 다시 검사한다. 틀리면 None."""
    if not isinstance(raw, dict):
        return None
    body = cast(dict[str, object], raw)
    if frozenset(body) != _REPLY_KEYS:
        return None
    status, raw_outputs = _status(body["status"]), body["outputs"]
    index, detail = body["index"], body["detail"]
    if status is None or not isinstance(raw_outputs, list) or not isinstance(detail, str):
        return None
    if index is not None and _int(index) is None:
        return None
    try:
        outputs = [output_from_wire(o, job) for o in cast(list[object], raw_outputs)]
    except BadOutput:
        return None
    return SandboxResult(status, outputs, cast(int | None, index), detail)
