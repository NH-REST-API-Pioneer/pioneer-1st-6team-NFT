"""화면 리소스 ui://nh-mcp/report.html(MCP Apps). backtest_strategy의 결과를 대화 안에 그린다.

화면은 apps/report.html 하나다. 공식 SDK(@modelcontextprotocol/ext-apps 1.7.5의
app-with-deps.js)를 apps/vendor에 그대로 두고, 끝의 export 문을 전역 대입으로 바꿔 화면에
인라인한다. 기본 CSP가 인라인 스크립트만 열어 두어 외부 주소를 부르지 않는다. SDK 파일이
고정한 sha256과 다르면 서버가 켜지지 않는다.
"""

import hashlib
from pathlib import Path

from fastmcp import FastMCP

REPORT_URI = "ui://nh-mcp/report.html"
APPS = Path(__file__).resolve().parents[1] / "apps"
SDK = APPS / "vendor" / "ext-apps-1.7.5.js"
SDK_SHA256 = "5bc0452b9994217df506cb505af20e97e766700513afb7d0b45d255785bb051f"
SDK_SLOT = "/* EXT_APPS_SDK */"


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


def register_report_app(mcp: FastMCP) -> None:
    page = report_page()

    @mcp.resource(REPORT_URI, name="report")
    def report() -> str:
        """백테스트 결과 화면(MCP Apps). backtest_strategy가 끝나면 대화 안에 뜬다."""
        return page
