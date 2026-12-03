"""운영 지표는 서비스가 실제로 쓴 감사 로그·주문 행을 센다.

손으로 넣은 행(`test_metrics.py`)과 달리, 여기서는 서비스가 행을 쓴다.
- 주문·한도 도구를 가짜 NH에 붙은 서버(`World`, 주문 켬)로 부르고 같은 DB에서 센다.
- 실행기(`runner.rig.Rig`, 진짜 `Runner`·`OrderService.place_auto`)가 낸 자동 주문 하나를 센다.
- 서비스 코드가 쓰는 감사 행동 이름(AST)을 지표가 모두 안다. 세는 것(`AUDITED`)이거나 세지 않는
  것(`NOT_CHECKS`)이다. 새 행동을 지표에 알리지 않으면 차단율에서 조용히 빠지는 대신 여기서
  실패한다.
"""

import ast
import asyncio
import json
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
from conftest import Serve
from fakes import ADMIN, T0, FakeNH, World
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from runner.rig import Rig
from runner.scripts import after_minute, by_minute, publish_minutes, start

from nh_mcp.domain import KST, Target
from nh_mcp.markets.domestic import (
    DEPOSIT,
    OPEN_INTEREST,
    ORDER,
    ORDER_HISTORY,
    ORDERABLE_QTY,
    PRICE,
)
from nh_mcp.markets.domestic_products import PRODUCT_DETAIL
from nh_mcp.nh import limits as nh_limits
from nh_mcp.nh.client import Credentials
from nh_mcp.ops.metrics import AUDITED, NOT_CHECKS, FirstOrder, compute
from nh_mcp.store import audit, db, users

SRC = Path(__file__).resolve().parents[2] / "src" / "nh_mcp"
RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "nh" / "domestic"
SINCE = T0.astimezone(KST).replace(hour=0)
UNTIL = SINCE + timedelta(days=1)
SIGNED_UP_TO_ORDER = timedelta(minutes=3)
BUY: dict[str, Any] = {
    "symbol": "A016C000",
    "side": "buy",
    "type": "limit",
    "quantity": 1,
    "price": "784.55",
}
LIMITS: dict[str, Any] = {"daily_loss": "500000", "max_position": 3, "max_order_qty": 2}
ACK = {"ord_no": "0000000101", "msg_cd": "00000", "msg_cntn": "정상 처리"}


@dataclass
class Accept:
    """승인 창마다 승인한다(한도 정하기, 주문)."""

    async def __call__(self, *_: object) -> ElicitResult:
        return ElicitResult(action="accept", content={"value": True})


def recorded(name: str) -> dict[str, Any]:
    body: dict[str, Any] = json.loads((RECORDED / f"{name}.json").read_text("utf-8"))["body"]
    return body


def shop() -> World:
    """주문을 켠 서버, 가짜 NH(녹화 응답), 키는 등록했고 한도는 아직 없는 사용자(admin)."""
    nh = FakeNH()
    for path, name in (
        (PRODUCT_DETAIL, "product-detail"),
        (DEPOSIT, "deposit"),
        (OPEN_INTEREST, "open-interest"),
        (ORDER_HISTORY, "order-history"),
        (ORDERABLE_QTY, "orderable-quantity"),
        (PRICE, "price"),
    ):
        nh.reply(path, recorded(name))
    nh.reply(ORDER, ACK)
    world = World(nh=httpx2.MockTransport(nh), orders_enabled=True)
    user = users.get_or_create(world.conn, "g-admin", ADMIN, T0)
    asyncio.run(world.store.register(user, "domestic", Credentials("app-key-0", "secret-0")))
    return world


async def _session(serve: Serve, world: World) -> list[dict[str, Any]]:
    """한도 없이 미리보기 → 한도 정하기(승인) → 1회 수량 초과 → 통과 → 주문(승인)."""
    out: list[dict[str, Any]] = []
    async with (
        serve(world.mcp) as url,
        Client(url, auth="admin-token", elicitation_handler=Accept()) as client,
    ):

        async def call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            content = (await client.call_tool(tool, args)).structured_content
            assert content is not None
            out.append(content)
            return content

        await call("preview_order", {"order": BUY})
        await call("set_risk_limits", LIMITS)
        await call("preview_order", {"order": {**BUY, "quantity": 3}})
        issued = await call("preview_order", {"order": BUY})
        await call("place_order", {"confirm_token": issued["data"]["confirm_token"]})
    return out


def test_the_metrics_count_what_the_order_and_limit_tools_wrote(serve: Serve) -> None:
    world = shop()
    world.clock.now = T0 + SIGNED_UP_TO_ORDER

    unset, limited, too_many, issued, placed = asyncio.run(_session(serve, world))

    assert unset["error"]["code"] == "LIMITS_NOT_SET"
    assert limited["data"]["outcome"] == "applied", limited
    assert too_many["error"]["rule"] == "max_order_qty"
    assert issued["ok"] is True, issued
    assert placed["data"]["status"] == "ACCEPTED", placed
    metrics = compute(world.conn, SINCE, UNTIL)
    # 미리보기 셋이 검사다. 둘이 막혔다. 주문은 승인 뒤 다시 검사(분모 밖)이고 통과했다.
    assert (metrics.checks, metrics.blocked, metrics.undecided) == (3, 2, 0)
    assert metrics.blocked_by_rule == {"limits_not_set": 1, "max_order_qty": 1}
    assert metrics.block_rate == Decimal("0.6667")
    assert metrics.blocked_after_approval == 0
    assert (metrics.auto_sent, metrics.out_of_scope_sent, metrics.scope_blocked) == (0, 0, 0)
    seconds = int(SIGNED_UP_TO_ORDER.total_seconds())
    assert metrics.first_order == FirstOrder(
        users=1,
        ordered=1,
        median_seconds=seconds,
        p90_seconds=seconds,
        keyed=1,
        key_median_seconds=0,
    )


def test_the_metrics_count_an_auto_order_the_runner_sent_within_its_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # NH 호출 제한기는 실제 시계로 잠들어 멈춘 시계와 맞지 않는다(tests/runner/conftest.py).
    monkeypatch.setattr(nh_limits, "PER_SECOND", dict.fromkeys(nh_limits.PER_SECOND, 1_000_000))
    rig = Rig(tmp_path, by_minute({0: Target(1)}))
    rig.exchange.market_price = lambda _symbol, _side: Decimal("780.00")
    publish_minutes(rig, ["780.00"])

    async def scenario() -> None:
        await start(rig)
        await rig.timer.run_until(after_minute(0))
        await rig.runner.shutdown()

    asyncio.run(scenario())

    assert len(rig.exchange.placed) == 1
    metrics = compute(rig.conn, SINCE, UNTIL)
    # 보낸 자동 주문 하나가 검사 하나(통과)이고, 그 실행의 승인 범위 안이다.
    assert (metrics.checks, metrics.blocked, metrics.undecided) == (1, 0, 0)
    assert (metrics.auto_sent, metrics.out_of_scope_sent) == (1, 0)
    assert metrics.out_of_scope_by_reason == {}
    assert metrics.allowed_only_if_reducing == {}
    assert (metrics.first_order.users, metrics.first_order.ordered) == (2, 1)


# ---- 서비스가 쓰는 행동 이름 ----------------------------------------------------


def _is_audit_record(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    owner = node.func.value
    return node.func.attr == "record" and isinstance(owner, ast.Name) and owner.id == "audit"


def _action(call: ast.Call, index: int) -> ast.expr:
    for keyword in call.keywords:
        if keyword.arg == "action":
            return keyword.value
    return call.args[index]


def _written(path: Path) -> set[str]:
    """한 파일이 `audit.record`와 그것을 감싼 메서드(`self._audit`·`self._log` 등)로 쓰는 행동.

    행동 인자는 글자 그대로이거나 그 모듈의 문자열 상수여야 한다. 아니면 실패한다(놓치지 않게).
    """
    tree = ast.parse(path.read_text("utf-8"))
    constants = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    actions: list[ast.expr] = []
    wrappers: dict[str, int] = {}  # 메서드 이름 → 부를 때 행동 인자의 자리(self 뺌)
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        params = [arg.arg for arg in func.args.args]
        for call in filter(_is_audit_record, ast.walk(func)):
            assert isinstance(call, ast.Call)
            arg = _action(call, 2)
            if isinstance(arg, ast.Name) and arg.id in params:
                wrappers[func.name] = params.index(arg.id) - (params[:1] == ["self"])
            else:
                actions.append(arg)
    for call in ast.walk(tree):
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "self"
            and call.func.attr in wrappers
        ):
            actions.append(_action(call, wrappers[call.func.attr]))
    found: set[str] = set()
    for arg in actions:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            found.add(arg.value)
        elif isinstance(arg, ast.Name) and arg.id in constants:
            found.add(constants[arg.id])
        else:
            raise AssertionError(f"{path}:{arg.lineno} 감사 행동 이름을 읽지 못했습니다.")
    return found


def written_actions() -> set[str]:
    return set[str]().union(*(_written(path) for path in sorted(SRC.rglob("*.py"))))


def test_metrics_knows_every_audit_action_the_services_write() -> None:
    written = written_actions()

    assert set(AUDITED).isdisjoint(NOT_CHECKS)
    assert sorted(written - set(AUDITED) - NOT_CHECKS) == [], "지표가 모르는 행동"
    assert sorted((set(AUDITED) | NOT_CHECKS) - written) == [], "서비스가 쓰지 않는 행동"


@pytest.mark.parametrize("action", sorted(written_actions()))
def test_a_blocked_row_counts_once_exactly_when_its_action_is_a_check(action: str) -> None:
    conn = db.connect(":memory:")
    user = users.get_or_create(conn, "g-probe", "probe@example.com", T0)
    audit.record(conn, user, action, {"outcome": "blocked", "rule": "probe"}, T0)

    metrics = compute(conn, SINCE, UNTIL)

    counted = metrics.blocked + metrics.blocked_after_approval
    assert counted == (1 if action in AUDITED else 0)
