"""해외(CME) 선물 종목 마스터: 받기, 읽기.

월물 코드(`ESZ26`)의 목록은 개발자센터의 이 정적 파일에만 있다. `product-detail`·
`market-operations`는 품목(`ES`) 행이고 `product-expiry`는 종목코드를 넣어야 답한다.
국내 마스터와 같은 개발자센터 주소이고 실전 거래 서버가 아니다(gzip, UTF-8, 칸 구분 ';',
한 행 20칸).
칸의 뜻은 NH선물 헤더정보 문서를 옮긴 팀 앱 자료를 따랐고, 모든 행이 20칸인 것은
2026-11-28 파일(899행)로 확인했다. 만기일 칸은 없어 만기는 `product-expiry`로 받는다.
"""

import gzip
from collections.abc import Collection
from dataclasses import dataclass

import httpx2

from nh_mcp.markets.domestic_master import MASTER_URL, TIMEOUT_SECONDS

CME_FUTURES_URL = MASTER_URL.format(name="cme_fut")
COLUMNS = 20
CME = "FCME"
FUTURE = "F"  # 다른 값은 S(스프레드)

# 칸 위치(0부터).
SYMBOL, EXCHANGE, NAME_ENG, NAME_KOR, KIND, PRODUCT, MONTH = 0, 2, 3, 4, 6, 14, 15


@dataclass(frozen=True)
class MasterRow:
    """월물 하나. name은 한글 종목명, product는 품목코드(`ES`), month는 월물 `YYYYMM`."""

    symbol: str
    name: str
    english: str
    product: str
    month: str


def parse(text: str, products: Collection[str]) -> list[MasterRow]:
    """CME 선물 행 중 품목이 products에 있는 것. 스프레드와 20칸이 아닌 행은 뺀다."""
    rows: list[MasterRow] = []
    for line in text.split("\n"):
        cells = line.split(";")
        if len(cells) != COLUMNS or cells[EXCHANGE] != CME or cells[KIND] != FUTURE:
            continue
        if cells[PRODUCT] not in products or not cells[SYMBOL]:
            continue
        rows.append(
            MasterRow(
                cells[SYMBOL],
                " ".join(cells[NAME_KOR].split()),
                " ".join(cells[NAME_ENG].split()),
                cells[PRODUCT],
                cells[MONTH],
            )
        )
    return rows


async def download(
    products: Collection[str], transport: httpx2.AsyncBaseTransport | None = None
) -> list[MasterRow]:
    """받아서 읽는다. 받지 못하면 httpx2.HTTPError·OSError·UnicodeDecodeError가 난다."""
    async with httpx2.AsyncClient(transport=transport, timeout=TIMEOUT_SECONDS) as http:
        response = await http.get(CME_FUTURES_URL)
        response.raise_for_status()
    return parse(gzip.decompress(response.content).decode("utf-8"), products)
