"""만기 분봉 떠 두기(조회만). 차트만 아는 가짜 NH와 개발자센터 견본 마스터로 돌린다.

견본 마스터(`fut_opt`)에서 2026-12-10 만기 대상은 선물 A016C000, 콜 B016C180, 풋 C016C180이다.
같은 날 만기인 스프레드·미니·주식선물·위클리 옵션과 다른 만기 선물은 대상이 아니다.
"""

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx2
import pytest
from fakes import MASTER_SAMPLES, FakeMaster

from nh_mcp.domain import JsonValue
from nh_mcp.markets.domestic_master import DomesticMaster
from nh_mcp.markets.option_archive import NoTargets, QueryOnly, Summary, archive, report
from nh_mcp.nh.client import TOKEN_PATH, Credentials, NHClient
from nh_mcp.nh.limits import GRADES

EXPIRY = date(2026, 12, 10)
NOW = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)  # 16:00 KST, 장 마감 뒤
MINUTE = "/trade/v1/domestic/chart-minute"
DAILY = "/trade/v1/domestic/chart-daily"
ORDER_PATHS = sorted(path for path, grade in GRADES.items() if grade == "order")
TARGET_FILES = ["A016C000.json", "B016C180.json", "C016C180.json"]


def bar(day: str, prices: tuple[str, str, str, str], qty: str, tm: str = "") -> JsonValue:
    o, h, low, c = prices
    return {
        "occurs1_ref_dt": day,
        "occurs1_exch_tm": tm,
        "occurs1_open_pric": o,
        "occurs1_high_pric": h,
        "occurs1_low_pric": low,
        "occurs1_close_pric": c,
        "occurs1_cum_trd_qty": qty,
    }


# 최근 것부터 온다(녹화와 같은 순서). 빈 차트는 0행이다.
CHARTS: dict[tuple[str, str], JsonValue] = {
    (MINUTE, "A016C000"): {
        "nrec": "2",
        "Occurs1": [
            bar("20261210", ("757.10", "757.10", "757.10", "757.10"), "812", "154500"),
            bar("20261210", ("756.95", "757.20", "756.90", "757.05"), "164", "153400"),
        ],
    },
    (DAILY, "A016C000"): {
        "nrec": "1",
        "Occurs1": [bar("20261210", ("752.00", "758.40", "751.15", "757.10"), "104109")],
    },
    (MINUTE, "B016C180"): {
        "nrec": "1",
        "Occurs1": [bar("20261209", ("577.05", "578.10", "576.50", "577.50"), "3", "101500")],
    },
    (DAILY, "B016C180"): {
        "nrec": "1",
        "Occurs1": [bar("20261209", ("577.05", "578.10", "576.50", "577.50"), "3")],
    },
}
EMPTY: JsonValue = {"nrec": "0"}


class ChartNH(httpx2.AsyncBaseTransport):
    """차트만 아는 가짜 NH. 보낸 요청을 남긴다.

    `silent`의 (경로, 종목)은 그 횟수만큼 응답하지 않는다(시간 초과).
    """

    def __init__(self, silent: dict[tuple[str, str], int] | None = None) -> None:
        self.silent = dict(silent or {})
        self.sent: list[tuple[str, str]] = []
        self.payloads: list[dict[str, str]] = []
        self.tokens = 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == TOKEN_PATH:
            self.tokens += 1
            token = {"access_token": "fake-token-0000", "expires_in": "86400"}
            return httpx2.Response(200, content=json.dumps(token).encode())
        payload: dict[str, str] = json.loads(request.content)
        key = (request.url.path, payload.get("sym", ""))
        self.sent.append(key)
        self.payloads.append(payload)
        if self.silent.get(key, 0) > 0:
            self.silent[key] -= 1
            raise httpx2.ReadTimeout("응답 없음", request=request)
        body = CHARTS.get(key, EMPTY)
        return httpx2.Response(200, content=json.dumps(body).encode())

    def asked(self, path: str, symbol: str) -> int:
        return self.sent.count((path, symbol))


def weekly_row() -> str:
    """견본 콜 행을 같은 만기의 목요 위클리(WKI)로 바꾼 행."""
    sample = (MASTER_SAMPLES / "fut_opt.mst").read_text(encoding="utf-8")
    cells = next(line for line in sample.splitlines() if ";B016C180;" in line).split(";")
    cells[3], cells[8], cells[9] = "WKI", "BAFC6180", "BAFC6180"
    return ";".join(cells) + "\n"


def client(nh: ChartNH) -> NHClient:
    return NHClient(Credentials("fake-key-0000", "fake-secret-0000"), lambda: NOW, transport=nh)


def run(nh: ChartNH, root: Path, expiry: date = EXPIRY) -> Summary:
    developer_center = FakeMaster()
    developer_center.extra["fut_opt"] = weekly_row()

    async def scenario() -> Summary:
        nh_client = client(nh)
        master = DomesticMaster(lambda: NOW, httpx2.MockTransport(developer_center))
        try:
            return await archive(nh_client, master, expiry, root)
        finally:
            await nh_client.aclose()

    return asyncio.run(scenario())


def files(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted((root / "2026-12-10").iterdir())}


def saved(root: Path, symbol: str) -> JsonValue:
    return json.loads((root / "2026-12-10" / f"{symbol}.json").read_text(encoding="utf-8"))


CALL_MINUTE = [
    {
        "at": "2026-12-09T10:15:00+09:00",
        "open": "577.05",
        "high": "578.10",
        "low": "576.50",
        "close": "577.50",
        "volume": 3,
    }
]


def test_writes_one_file_per_target_with_contract_info_and_decimal_strings(
    tmp_path: Path,
) -> None:
    nh = ChartNH()

    summary = run(nh, tmp_path)

    assert summary == Summary(symbols=3, no_minute_bars=["C016C180"], failed=[], incomplete=[])
    assert list(files(tmp_path)) == TARGET_FILES
    assert saved(tmp_path, "B016C180") == {
        "symbol": "B016C180",
        "name": "코스피200 C 202612 180.0",
        "kind": "call",
        "underlying": "KOSPI",
        "expiry": "2026-12-10",
        "strike": "180.00",
        "multiplier": "250000",
        "complete": {"minute": True, "day": True},
        "minute": CALL_MINUTE,
        "day": [CALL_MINUTE[0] | {"at": "2026-12-09T00:00:00+09:00"}],
    }
    future = saved(tmp_path, "A016C000")
    assert isinstance(future, dict)
    assert (future["kind"], future["strike"]) == ("future", None)
    # 오래된 봉부터. 가격은 NH가 보낸 자리수 그대로의 문자열이다.
    assert future["minute"] == [
        {
            "at": "2026-12-10T15:34:00+09:00",
            "open": "756.95",
            "high": "757.20",
            "low": "756.90",
            "close": "757.05",
            "volume": 164,
        },
        {
            "at": "2026-12-10T15:45:00+09:00",
            "open": "757.10",
            "high": "757.10",
            "low": "757.10",
            "close": "757.10",
            "volume": 812,
        },
    ]
    put = saved(tmp_path, "C016C180")
    assert isinstance(put, dict) and (put["minute"], put["day"]) == ([], [])
    # 기간은 만기 120일 전부터 만기일까지. 일봉은 NH가 끝 날짜를 빼고 주므로 하루를 더해 보낸다.
    assert {(p["inq_strt_dt"], p["inq_ed_dt"]) for p in nh.payloads} == {
        ("20260812", "20261210"),
        ("20260812", "20261211"),
    }


def test_only_chart_queries_are_sent(tmp_path: Path) -> None:
    nh = ChartNH(silent={(MINUTE, "B016C180"): 2})

    run(nh, tmp_path)

    assert {path for path, _ in nh.sent} == {MINUTE, DAILY}
    assert {symbol for _, symbol in nh.sent} == {"A016C000", "B016C180", "C016C180"}


@pytest.mark.parametrize("path", ORDER_PATHS)
def test_query_only_refuses_order_apis_without_sending_anything(path: str) -> None:
    nh = ChartNH()

    async def scenario() -> None:
        nh_client = client(nh)
        try:
            await QueryOnly(nh_client).post(path, {"sym": "B016C180"})
        finally:
            await nh_client.aclose()

    with pytest.raises(ValueError):
        asyncio.run(scenario())
    assert (nh.sent, nh.tokens) == ([], 0)


def test_rerun_overwrites_to_the_same_end_state(tmp_path: Path) -> None:
    run(ChartNH(), tmp_path)
    first = files(tmp_path)
    folder = tmp_path / "2026-12-10"
    # 앞 실행이 쓰다 멈춘 흔적.
    (folder / "B016C180.json").write_text('{"symbol": "B016', encoding="utf-8")
    (folder / "B016C180.json.tmp").write_text("반쯤 쓴 임시 파일", encoding="utf-8")

    run(ChartNH(), tmp_path)

    assert files(tmp_path) == first


def test_a_query_without_response_is_asked_again_up_to_three_times(tmp_path: Path) -> None:
    nh = ChartNH(silent={(MINUTE, "B016C180"): 3})

    summary = run(nh, tmp_path)

    assert summary.failed == []
    assert nh.asked(MINUTE, "B016C180") == 4
    call = saved(tmp_path, "B016C180")
    assert isinstance(call, dict) and call["minute"] == CALL_MINUTE


def test_giving_up_marks_the_symbol_failed_and_keeps_going(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    nh = ChartNH(silent={(MINUTE, "B016C180"): 99})

    summary = run(nh, tmp_path)

    assert summary.failed == ["B016C180"]
    assert nh.asked(MINUTE, "B016C180") == 4
    assert list(files(tmp_path)) == ["A016C000.json", "C016C180.json"]
    assert summary.symbols == 3
    # 왜 실패했는지 그때 바로 보인다. 키·토큰은 나오지 않는다.
    out = capsys.readouterr().out
    assert f"B016C180 실패: {MINUTE} 응답을 받지 못했습니다" in out
    assert not any(secret in out for secret in ("fake-key-0000", "fake-secret-0000"))


def test_a_failed_rerun_keeps_the_file_from_the_earlier_run(tmp_path: Path) -> None:
    run(ChartNH(), tmp_path)
    first = files(tmp_path)

    summary = run(ChartNH(silent={(MINUTE, "B016C180"): 99}), tmp_path)

    assert summary.failed == ["B016C180"]
    assert files(tmp_path) == first


def test_an_expiry_without_monthly_options_is_refused(tmp_path: Path) -> None:
    nh = ChartNH()

    # 2027-03-11은 견본 마스터에 선물만 있다.
    with pytest.raises(NoTargets):
        run(nh, tmp_path, date(2027, 3, 11))

    assert (nh.sent, nh.tokens) == ([], 0)
    assert not (tmp_path / "2027-03-11").exists()


def test_report_names_the_symbols_to_look_at() -> None:
    summary = Summary(symbols=3, no_minute_bars=["C016C180"], failed=["B016C180"], incomplete=[])

    lines = report(summary, 12, Path("data/option-archive/2026-12-10")).splitlines()

    assert lines == [
        "종목 3개, 걸린 시간 12초, 저장한 곳 data/option-archive/2026-12-10",
        "분봉이 0개인 종목 1개: C016C180",
        "실패한 종목 1개: B016C180",
        "기간 앞쪽까지 다 받지 못한 종목 0개",
    ]
