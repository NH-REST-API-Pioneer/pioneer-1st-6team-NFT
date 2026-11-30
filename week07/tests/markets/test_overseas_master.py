"""해외(CME) 선물 마스터 읽기. 견본은 2026-11-28 실제 파일에서 뽑은 행이다."""

import asyncio
from collections import Counter

import httpx2
import pytest
from fakes import MASTER_SAMPLES, FakeMaster

from nh_mcp.markets.overseas_master import CME_FUTURES_URL, MasterRow, download, parse

ALLOWED = ("ES", "MES", "NQ", "MNQ", "CL", "MCL", "GC", "MGC")


def sample() -> str:
    return (MASTER_SAMPLES / "cme_fut.mst").read_text(encoding="utf-8")


def es_line() -> str:
    return next(line for line in sample().split("\n") if line.startswith("ESZ26;"))


def test_parse_keeps_the_allowed_products_months() -> None:
    rows = parse(sample(), ALLOWED)

    assert Counter(r.product for r in rows) == {
        "CL": 36,
        "GC": 14,
        "ES": 12,
        "MCL": 12,
        "MGC": 11,
        "MES": 5,
        "MNQ": 5,
        "NQ": 5,
    }
    es = next(r for r in rows if r.symbol == "ESZ26")
    assert es == MasterRow(
        "ESZ26", "미니 S&P 500 (202612)", "E-mini S&P 500 (202612)", "ES", "202612"
    )


def test_products_outside_the_list_and_spreads_are_dropped() -> None:
    dropped = {"NIYZ26", "6EZ26", "S_6EH27-Z26"}  # 엔화 품목, 목록 밖 달러 품목, 스프레드
    in_sample = {line.split(";")[0] for line in sample().split("\n")}

    assert dropped <= in_sample
    assert dropped.isdisjoint(r.symbol for r in parse(sample(), ALLOWED))


@pytest.mark.parametrize(
    "broken",
    [
        es_line().replace(";F;", ";S;"),  # 같은 품목의 스프레드
        es_line().replace(";FCME;", ";FERX;"),
        es_line().rsplit(";", 1)[0],  # 19칸
        es_line() + ";",  # 21칸
        ";" + es_line().split(";", 1)[1],  # 종목코드 없음
    ],
)
def test_rows_that_are_not_cme_futures_months_are_dropped(broken: str) -> None:
    assert parse(broken, ALLOWED) == []
    assert len(parse(es_line(), ALLOWED)) == 1


def test_download_reads_the_gzip_file_from_the_developer_center() -> None:
    fake = FakeMaster()

    rows = asyncio.run(download(ALLOWED, httpx2.MockTransport(fake)))

    assert fake.requested == [CME_FUTURES_URL]
    assert len(rows) == 100
    assert CME_FUTURES_URL == "https://apidev.futures.co.kr/guide/master/cme_fut.mst.gz"
