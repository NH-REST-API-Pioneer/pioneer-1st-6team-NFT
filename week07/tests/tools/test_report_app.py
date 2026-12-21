"""화면 리소스 ui://nh-mcp/report.html(MCP Apps): backtest_strategy가 가리키고, 로그인한 사용자만
읽고, 고정한 SDK만 인라인하고 외부 주소를 부르지 않는다. MCP 클라이언트로 실제 HTTP 서버를
부른다."""

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest
from conftest import Serve
from fakes import World
from fastmcp import Client
from mcp.types import TextResourceContents

from nh_mcp.tools import report
from nh_mcp.tools.report import APPS, REPORT_URI, SDK, report_page

# 화면 HTML에서 AI가 쓴 글을 마크업으로 넣거나 코드로 돌리는 길, 밖으로 나가는 주소.
FORBIDDEN = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "Function(")
EXTERNAL = re.compile(r"https?://|\bsrc=|\bhref=")
# SVG 요소를 만들 때 쓰는 이름표. 주소처럼 생겼지만 부르지 않는다.
SVG_NAMESPACE = '"http://www.w3.org/2000/svg"'


def look(serve: Serve, token: str) -> tuple[list[Any], list[Any], str | None]:
    async def scenario() -> tuple[list[Any], list[Any], str | None]:
        async with serve(World().mcp) as url, Client(url, auth=token) as client:
            tools, listed = await client.list_tools(), await client.list_resources()
            try:
                [content] = await client.read_resource(REPORT_URI)
            except Exception:
                return tools, listed, None
            assert isinstance(content, TextResourceContents)
            return tools, listed, content.text

    return asyncio.run(scenario())


def test_backtest_tool_points_to_the_report_screen(serve: Serve) -> None:
    tools, _, _ = look(serve, "admin-token")

    [backtest] = [t for t in tools if t.name == "backtest_strategy"]
    assert backtest.meta is not None
    assert backtest.meta["ui"]["resourceUri"] == REPORT_URI


def test_report_is_an_app_resource_readable_with_login(serve: Serve) -> None:
    _, listed, page = look(serve, "admin-token")

    [resource] = [r for r in listed if str(r.uri) == REPORT_URI]
    assert resource.mime_type == "text/html;profile=mcp-app"
    assert page == report_page()


def test_report_needs_an_allowed_login(serve: Serve) -> None:
    tools, listed, page = look(serve, "outsider-token")

    assert tools == [] and listed == []
    assert page is None


def test_report_inlines_the_sdk_as_a_global_without_its_export() -> None:
    page = report_page()

    assert "globalThis.ExtApps={App:" in page
    assert "export{" not in page
    # SDK가 스크립트 태그를 닫지 않는다. 화면의 스크립트는 SDK 하나와 화면 코드 하나뿐이다.
    assert "</script" not in SDK.read_text(encoding="utf-8")
    assert page.count("<script") == 2


def test_screen_code_never_writes_markup_or_calls_out() -> None:
    screen = (APPS / "report.html").read_text(encoding="utf-8")

    assert [f for f in FORBIDDEN if f in screen] == []
    assert screen.count(SVG_NAMESPACE) == 1
    assert EXTERNAL.findall(screen.replace(SVG_NAMESPACE, "")) == []
    assert "textContent" in screen


def test_server_refuses_a_changed_sdk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    changed = tmp_path / SDK.name
    changed.write_bytes(SDK.read_bytes().replace(b"var ", b"let ", 1))
    monkeypatch.setattr(report, "SDK", changed)

    with pytest.raises(RuntimeError, match="sha256"):
        report_page()


def test_screen_calls_only_tools_the_server_lists_for_the_screen(serve: Serve) -> None:
    screen = (APPS / "report.html").read_text(encoding="utf-8")
    called = set(re.findall(r'callServerTool\(\{ name: "([a-z_]+)"', screen))
    tools, _, _ = look(serve, "admin-token")

    for_screen = {
        t.name for t in tools if t.meta and "app" in t.meta.get("ui", {}).get("visibility", [])
    }
    assert called == {"get_backtest_chart"}
    assert called <= for_screen


def test_screen_shows_amounts_in_the_currency_the_result_names() -> None:
    """금액 단위는 결과(answer.data.currency)나 차트(chart.currency)의 통화다. 해외(USD)는 "$"로,
    통화가 없는 옛 결과는 원으로 쓴다(M12a)."""
    screen = (APPS / "report.html").read_text(encoding="utf-8")

    for needed in ("answer.data.currency", "chart.currency", '"USD"', '"KRW"'):
        assert needed in screen, needed
