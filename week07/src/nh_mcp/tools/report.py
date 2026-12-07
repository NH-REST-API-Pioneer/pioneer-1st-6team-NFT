"""결과 화면 ui://nh-mcp/report.html(MCP Apps)과 화면이 쓰는 도구 get_backtest_chart·show_debate.

화면은 apps/report.html 하나다. backtest_strategy의 결과면 표와 차트를, show_debate의 결과면
토론 카드를 그린다. 공식 SDK(@modelcontextprotocol/ext-apps 1.7.5의 app-with-deps.js)를
apps/vendor에 그대로 두고, 끝의 export 문을 전역 대입으로 바꿔 화면에 인라인한다. 기본 CSP가
인라인 스크립트만 열어 두어 외부 주소를 부르지 않는다. SDK 파일이 고정한 sha256과 다르면 서버가
켜지지 않는다. 차트 숫자는 모델을 거치지 않는다. 화면이 get_backtest_chart로 직접 받는다.
"""

import hashlib
import inspect
from pathlib import Path
from typing import cast

from fastmcp import FastMCP
from fastmcp.apps import AppConfig

from nh_mcp import envelope
from nh_mcp.domain import JsonValue
from nh_mcp.services.backtest import BacktestService
from nh_mcp.tools.context import ToolContext
from nh_mcp.tools.debate import (
    MAX_CLAIM,
    MAX_EVIDENCE,
    MAX_IDEA,
    MAX_MISMATCH,
    MAX_MISMATCHES,
    DebateCard,
    card_problem,
)

REPORT_URI = "ui://nh-mcp/report.html"
APPS = Path(__file__).resolve().parents[1] / "apps"
SDK = APPS / "vendor" / "ext-apps-1.7.5.js"
SDK_SHA256 = "5bc0452b9994217df506cb505af20e97e766700513afb7d0b45d255785bb051f"
SDK_SLOT = "/* EXT_APPS_SDK */"
# 차트가 없을 때. 남의 것·없는 것·실패한 실행·M11 전 기록을 가르지 않는다(불변식 8).
NO_CHART = "그 백테스트의 차트가 없습니다. backtest_strategy 응답의 data.backtest_id를 쓰세요."


def report_page() -> str:
    raw = SDK.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != SDK_SHA256:
        raise RuntimeError(f"{SDK.name}의 sha256이 고정값과 다릅니다: {digest}")
    body, _, exports = raw.decode("utf-8").rpartition("export{")
    names = (e.partition(" as ") for e in exports.partition("}")[0].split(","))
    [app] = [local for local, _, name in names if name == "App"]
    sdk = body + f"globalThis.ExtApps={{App:{app}}};\n"
    page = (APPS / "report.html").read_text(encoding="utf-8")
    return page.replace(SDK_SLOT, sdk)


def register_report_app(mcp: FastMCP, ctx: ToolContext, backtests: BacktestService) -> None:
    page = report_page()

    @mcp.resource(REPORT_URI, name="report")
    def report() -> str:
        """결과 화면(MCP Apps). backtest_strategy·show_debate가 끝나면 대화 안에 뜬다."""
        return page

    @mcp.tool(annotations={"readOnlyHint": True}, app=AppConfig(visibility=["app"]))
    async def get_backtest_chart(backtest_id: int) -> envelope.Response:
        """결과 화면이 그리는 백테스트 차트. 화면 전용이다.

        backtest_id는 backtest_strategy 응답의 data.backtest_id. 내 성공한 실행만 있고, 남의 것·
        없는 것·실패한 실행은 error.code가 NOT_FOUND다. data: currency, span([첫, 마지막] 시각),
        totals(backtest_strategy와 같음), equity({"t": [...], "v": [...]}, 자본),
        prices(종목코드 → {"t", "v"}), marks([{t, symbol, side, price, kind: "entry"|"exit"}]).
        금액·가격은 문자열이다.
        """
        chart = backtests.chart(ctx.user_id(), backtest_id)
        if chart is None:
            return envelope.error("NOT_FOUND", NO_CHART, ctx.meta())
        return envelope.ok(chart, ctx.meta())

    async def show_debate(card: DebateCard) -> envelope.Response:
        """찬반 토론의 답과 검증 결과를 대화 안에 카드로 띄운다. debate 에이전트의 마지막에 부른다.

        쓸 때: 찬반 답과 검증 결과를 모두 보여 준 뒤. 쓰지 않을 때: 토론 전, 백테스트 결과만 볼 때.
        card의 글은 답을 고치지 않고 옮긴다. idea는 사용자 말 그대로 {max_idea}자까지, pro·con은
        1라운드 답(3개까지), pro_rebuttal·con_rebuttal은 2라운드 답(2개까지), 근거마다 claim
        {max_claim}자·evidence(자료의 어느 숫자에 기대는지) {max_evidence}자까지, mismatches는 검증
        담당이 짚은 숫자({max_mismatches}개까지, 하나에 {max_mismatch}자까지). 메인의 판정은
        넣지 않는다. 카드 위의 숫자는 넣지 않는다. backtest_id(backtest_strategy 결과의
        data.backtest_id, 백테스트가 없으면 null)가 있으면 화면이 서버가 저장한 결과에서 꺼낸다.
        저장하지 않고 주문하지 않는다.
        막히면 INVALID_INPUT(길이·개수·mode), NOT_FOUND(내 성공한 백테스트가 아닌 backtest_id).
        """
        problem = card_problem(card)
        if problem is not None:
            return ctx.invalid(problem)
        backtest_id = card["backtest_id"]
        if backtest_id is not None and backtests.chart(ctx.user_id(), backtest_id) is None:
            return envelope.error("NOT_FOUND", NO_CHART, ctx.meta())
        return envelope.ok({"card": cast(JsonValue, card)}, ctx.meta())

    described = (
        (show_debate.__doc__ or "")
        .replace("{max_idea}", str(MAX_IDEA))
        .replace("{max_claim}", str(MAX_CLAIM))
        .replace("{max_evidence}", str(MAX_EVIDENCE))
        .replace("{max_mismatches}", str(MAX_MISMATCHES))
        .replace("{max_mismatch}", str(MAX_MISMATCH))
    )
    mcp.tool(
        annotations={"readOnlyHint": True},
        description=inspect.cleandoc(described),
        app=AppConfig(resource_uri=REPORT_URI),
    )(show_debate)
