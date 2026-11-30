"""종목 찾기. 요청의 시장으로 국내 종목 마스터나 해외 종목 정보를 고른다."""

from dataclasses import dataclass

from nh_mcp.domain import Market, UserId
from nh_mcp.markets.domestic_master import DomesticMaster, MasterUnavailable, SearchResult
from nh_mcp.markets.overseas_products import OverseasProducts
from nh_mcp.services.queries import MarketUnsupported, Unavailable, call_nh


@dataclass(frozen=True)
class SymbolService:
    domestic: DomesticMaster
    # 연결하지 않았으면 해외 요청은 MarketUnsupported.
    overseas: OverseasProducts | None = None

    async def search(self, user_id: UserId, market: Market, query: str, limit: int) -> SearchResult:
        """그 시장의 선물. 해외는 그 사용자의 해외 키로 NH에 물어 만기를 채운다."""
        if market == "domestic":
            return await self._domestic(query, limit)
        if self.overseas is None:
            raise MarketUnsupported(market)
        try:
            return await call_nh(self.overseas.search(user_id, query, limit))
        except MasterUnavailable:
            raise Unavailable() from None

    async def _domestic(self, query: str, limit: int) -> SearchResult:
        try:
            return await self.domestic.search(query, "future", limit)
        except MasterUnavailable:
            raise Unavailable() from None
