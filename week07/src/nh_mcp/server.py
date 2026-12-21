"""FastMCP 서버: 도구를 등록하고 HTTP로 띄운다.

로그인 없이 서버를 만드는 길은 없다. build_server는 인증을 반드시 받고,
운영 서버를 만드는 create_server는 Google 로그인만 쓴다.
"""

import asyncio
import os
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TypedDict
from urllib.parse import urlsplit

import httpx2
from fastmcp import FastMCP
from fastmcp.server.auth import AuthProvider
from fastmcp.server.middleware import AuthMiddleware
from fastmcp.server.server import LifespanCallable
from fastmcp.utilities.authorization import AuthCheck

from nh_mcp import envelope
from nh_mcp.auth.access import AccessPolicy, make_gate
from nh_mcp.auth.google import google_provider
from nh_mcp.auth.web import KEYS_PATH, GoogleWebLogin, add_web_login_routes
from nh_mcp.config import ENV, Settings, load_settings
from nh_mcp.domain import DISCLAIMER, Clock
from nh_mcp.keys.page import AutoRunSwitch, KeysPage, OptionSwitches, add_keys_routes
from nh_mcp.keys.service import KeyStore, Verify, demo_server_verifier
from nh_mcp.keys.vault import Vault
from nh_mcp.markets.base import Markets
from nh_mcp.markets.domestic import DomesticMarket
from nh_mcp.markets.domestic_master import DomesticMaster
from nh_mcp.markets.domestic_products import DomesticProducts
from nh_mcp.markets.options import DomesticOptions
from nh_mcp.markets.overseas import OverseasMarket
from nh_mcp.markets.overseas_products import OverseasProducts
from nh_mcp.models.page import MODELS_PATH, ModelsPage, add_models_routes
from nh_mcp.models.store import ModelStore, remove_drafts
from nh_mcp.nh.clients import ClientPool
from nh_mcp.ops.health import add_health
from nh_mcp.ops.rate_limit import LIMITS, RateLimiter
from nh_mcp.ops.server_lock import server_lock
from nh_mcp.prompts import register_prompts, script_texts
from nh_mcp.realtime.recorder import Recorder, pool_login
from nh_mcp.realtime.session import Connect, Link, open_socket
from nh_mcp.runner.run import Deps
from nh_mcp.runner.runner import Runner
from nh_mcp.runner.timing import WallTimer
from nh_mcp.sandbox.client import SandboxClient
from nh_mcp.services.backtest import BacktestService, Sources
from nh_mcp.services.combos import ComboDeps, ComboService, combo_ids
from nh_mcp.services.connection import ConnectionService
from nh_mcp.services.holdings import HoldingService
from nh_mcp.services.housekeeping import Housekeeping
from nh_mcp.services.limits import APPROVE_PATH, LimitService
from nh_mcp.services.options import OptionService
from nh_mcp.services.orders import OrderService
from nh_mcp.services.queries import QueryService
from nh_mcp.services.recording import RecordingService
from nh_mcp.services.runs import LiveFeeds, RunMarket
from nh_mcp.services.strategy import StrategyService, StrategySources
from nh_mcp.services.symbols import SymbolService
from nh_mcp.store import db, features
from nh_mcp.tools.account import OrderSources, register_account_tools
from nh_mcp.tools.backtest import register_backtest_tools
from nh_mcp.tools.combo import register_combo_tools
from nh_mcp.tools.connection import register_connection_tools
from nh_mcp.tools.context import ToolContext
from nh_mcp.tools.features import FeatureGate
from nh_mcp.tools.limits import register_limit_tools
from nh_mcp.tools.limits_page import LimitsPage, add_limits_routes
from nh_mcp.tools.market import register_market_tools
from nh_mcp.tools.options import register_option_tools
from nh_mcp.tools.order import register_order_tools
from nh_mcp.tools.recording import register_recording_tools
from nh_mcp.tools.scripts import register_script_tool, script_note
from nh_mcp.tools.strategy import register_strategy_tools

PORT = 8000


def utc_now() -> datetime:
    return datetime.now(UTC)


async def wall_sleep(delta: timedelta) -> None:
    await asyncio.sleep(delta.total_seconds())


def build_server(
    auth: AuthProvider,
    gate: AuthCheck,
    clock: Clock = utc_now,
    lifespan: LifespanCallable[None] | None = None,
) -> FastMCP:
    scripts = script_texts()
    mcp = FastMCP(
        "nh-futures-mcp",
        instructions=(
            "NH선물 Open API 모의 서버로 시세·계좌 조회, 주문, 백테스트, 전략 자동 실행을 하는 "
            "도구입니다. 사용자가 등록 화면에 모의 계좌 키를 등록해야 씁니다. 주문·묶음·전략은 "
            "미리보기로 점검하고 사용자가 승인한 뒤 확인 토큰으로만 냅니다. "
            f"{script_note(scripts)} {DISCLAIMER}"
        ),
        auth=auth,
        middleware=[AuthMiddleware(auth=gate)],
        lifespan=lifespan,
    )

    @mcp.tool(annotations={"readOnlyHint": True})
    def ping() -> envelope.Response:
        """서버가 살아 있는지 확인한다. NH API는 부르지 않는다.

        쓸 때: 서버 연결을 처음 확인할 때.
        쓰지 않을 때: 시세나 계좌를 볼 때는 해당 조회 도구를 쓴다.
        """
        return envelope.ok({"pong": True}, envelope.meta(ENV, clock()))

    # 에이전트(MCP 프롬프트)는 글이라 조립 재료가 없다. attach가 붙이는 도구를 이 순서로 쓰라고 말할
    # 뿐이고 서버 검사는 그대로다.
    register_prompts(mcp)
    register_script_tool(mcp, scripts, lambda: envelope.meta(ENV, clock()))
    return mcp


@dataclass(frozen=True)
class Wiring:
    """서버에 붙는 기능을 조립하는 재료. 테스트는 Google·NH 자리에 가짜 전송을 끼운다."""

    settings: Settings
    conn: sqlite3.Connection
    clock: Clock
    verify: Verify
    google: httpx2.AsyncBaseTransport | None = None
    nh: httpx2.AsyncBaseTransport | None = None
    master: httpx2.AsyncBaseTransport | None = None
    sandbox: httpx2.AsyncBaseTransport | None = None
    # NH 실시간(웹소켓) 연결 함수. 테스트는 가짜 실시간 서버로 돌린다.
    stream: Connect = open_socket


@dataclass(frozen=True)
class Parts:
    login: GoogleWebLogin
    store: KeyStore
    pool: ClientPool
    models: ModelStore
    # 시세 수신기. 만들기만 하고 켜지는 않는다(서버 수명에 맞춰 create_server가 켠다).
    recorder: Recorder
    # 연결 끊기(키·전략·틱 저장·NH 클라이언트). 정리 작업이 30일 쓰지 않은 키를 이 길로 지운다.
    connection: ConnectionService
    # 전략 자동 실행기. 주문 스위치가 켜졌을 때만 있다. 서버 수명에 맞춰 수신기 다음에 켠다.
    runner: Runner | None = None
    # 실행 승인·자동 실행 서비스. 주문 스위치가 켜졌을 때만 있다.
    strategies: StrategyService | None = None


def attach(mcp: FastMCP, wiring: Wiring) -> Parts:
    """웹 로그인, 키·모델 파일 화면, 조회·한도·백테스트·틱 저장 도구와, 스위치가 켜졌으면 주문·승인
    도구를 붙인다."""
    vault = Vault(wiring.settings.key_encryption_key)
    login = GoogleWebLogin(wiring.settings, wiring.conn, wiring.clock, transport=wiring.google)
    store = KeyStore(wiring.conn, vault, wiring.verify, wiring.clock)
    sandbox = SandboxClient(
        wiring.settings.sandbox_url, wiring.settings.sandbox_token, transport=wiring.sandbox
    )
    # 로그인 없이 열린 유일한 길 `/healthz`(불변식 10, M10 사람 승인). 실행기 클라이언트는 주문
    # 스위치와 상관없이 있다(백테스트가 쓴다). NH 클라이언트는 호출 판정만 이 창에 넘긴다.
    errors = add_health(mcp, wiring.conn, sandbox.health, wiring.clock)
    pool = ClientPool(wiring.conn, vault, wiring.clock, transport=wiring.nh, observe=errors.nh_call)
    models = ModelStore(wiring.settings.models_dir, wiring.conn, wiring.clock)
    keys_url = wiring.settings.public_base_url + KEYS_PATH
    models_url = wiring.settings.public_base_url + MODELS_PATH
    ctx = ToolContext(wiring.conn, wiring.clock, keys_url)
    master = DomesticMaster(wiring.clock, transport=wiring.master)
    domestic = DomesticMarket(pool, master, wiring.clock)
    # 해외 종목 정보(마스터·틱·거래 시간·만기)는 하루에 한 번 받아 종목 찾기, 해외 시장 모듈, 주문
    # 규칙이 나눠 쓴다.
    abroad = OverseasProducts(pool, wiring.clock, wiring.master)
    # 조회·계좌·주문 서비스는 요청의 시장으로 모듈을 고른다. 옵션·묶음·전략은 국내 모듈을 쥔다.
    markets: Markets = {
        "domestic": domestic,
        "overseas": OverseasMarket(pool, abroad, wiring.clock),
    }
    queries = QueryService(markets)
    recorder = Recorder(
        wiring.conn,
        wiring.settings.ticks_db_path,
        Link(pool_login(pool), wiring.clock, wiring.stream),
    )
    recording = RecordingService(wiring.conn, recorder, queries, models, models_url)
    # 틱 표는 하루에 한 번 받아 백테스트와 주문이 나눠 쓴다.
    products = DomesticProducts(pool, wiring.clock)
    # "옵션"·"옵션 매도" 스위치와 월물 옵션 목록. 백테스트, 실행 승인, 실행기가 같은 것을 쓴다.
    options = OptionService(wiring.conn, wiring.clock, DomesticOptions(pool, master, wiring.clock))
    orders: OrderService | None = None
    combos: ComboService | None = None
    runner: Runner | None = None
    strategies: StrategyService | None = None
    if wiring.settings.orders_enabled:
        orders = OrderService(
            wiring.conn,
            wiring.clock,
            markets,
            {"domestic": products, "overseas": abroad},
            orders_enabled=True,
        )
        # 묶음 도구(place_combo)와 실행기의 자동 묶음(place_run)이 같은 묶음 서비스를 쓴다. 다리는
        # 둘 다 OrderService.place_leg로만 나간다(불변식 2).
        combos = ComboService(
            wiring.conn, wiring.clock, ComboDeps(domestic, products, orders), wall_sleep, True
        )
        runner = Runner(
            Deps(
                wiring.conn,
                WallTimer(wiring.clock),
                RunMarket(queries, domestic, products, options),
                LiveFeeds(recorder),
                orders,
                combos,
                sandbox,
            )
        )
        strategies = StrategyService(
            wiring.conn, wiring.clock, StrategySources(domestic, models, options), runner
        )
    # 도구의 disconnect_account와 키 화면의 지우기가 같은 끊기를 쓴다(전략·키·NH 클라이언트·틱).
    connection = (
        ConnectionService(store, pool, recording, keys_url)
        if runner is None
        else ConnectionService(store, pool, recording, keys_url, runner.key_removed)
    )
    add_web_login_routes(mcp, login)
    option_switches = OptionSwitches(options.switches, options.set_options, options.set_option_sell)
    switch = (
        None if strategies is None else AutoRunSwitch(strategies.auto_run, strategies.set_auto_run)
    )
    add_keys_routes(mcp, KeysPage(login, store, connection.disconnect, option_switches, switch))
    add_models_routes(mcp, ModelsPage(login, models))
    # 속도 제한은 프로세스 하나에 하나. 버킷은 사용자별로 나뉜다.
    limiter = RateLimiter(wiring.clock, LIMITS)
    # 켜지 않은 묶음("자동 실행", "옵션")의 도구를 그 사용자의 도구 목록에서 뺀다.
    mcp.add_middleware(FeatureGate(ctx, partial(features.enabled, wiring.conn)))
    register_connection_tools(mcp, ctx, connection)
    register_market_tools(mcp, ctx, SymbolService(master, abroad), queries, options)
    register_option_tools(mcp, ctx, options)
    # 틱 저장은 주문을 내지 않으므로 기본 묶음이다(주문 스위치와 상관없이 붙인다).
    register_recording_tools(mcp, ctx, recording, limiter)
    # 한도 금액은 그 시장 계좌의 통화다(국내 원, 해외 달러). 승인 문구가 그 단위로 쓴다.
    limit_service = LimitService(
        wiring.conn,
        wiring.clock,
        wiring.settings.public_base_url + APPROVE_PATH,
        {name: module.currency for name, module in markets.items()},
    )
    register_limit_tools(mcp, ctx, limit_service, limiter)
    add_limits_routes(mcp, LimitsPage(login, limit_service))
    # 백테스트는 주문을 내지 않으므로 주문 스위치와 상관없이 붙인다. 급히 멈추려면 실행기를 내린다.
    # 틱 실행은 수신기가 저장한 체결·호가를 읽는다(ticks.db는 수신기가 켜질 때 열린다).
    register_backtest_tools(
        mcp,
        ctx,
        BacktestService(
            wiring.conn,
            wiring.clock,
            Sources(
                queries,
                {"domestic": products, "overseas": abroad},
                models,
                lambda: recorder.store,
                options,
            ),
            sandbox,
        ),
        limiter,
        models_url,
    )
    if orders is not None and combos is not None and strategies is not None:
        register_order_tools(mcp, ctx, orders, limiter)
        # 자동 실행 도구도 주문 스위치를 따른다. 사용자가 "자동 실행" 묶음을 켰을 때만 보인다.
        register_strategy_tools(mcp, ctx, strategies, limiter)
        # 묶음 도구도 주문 스위치를 따르고 "옵션" 묶음을 켰을 때만 보인다.
        register_combo_tools(mcp, ctx, combos, limiter)
    # get_account가 계좌를 받을 때마다 옵션 보유 기록을 맞춘다. 주문 점검은 OrderService가 맞춘다.
    # 주문 스위치가 켜졌으면 get_orders가 응답을 못 받은 주문을 대조한다(UNKNOWN_STATE 안내가
    # get_orders를 가리킨다).
    register_account_tools(
        mcp,
        ctx,
        queries,
        HoldingService(wiring.conn, markets),
        OrderSources(partial(combo_ids, wiring.conn), None if orders is None else orders.reconcile),
    )
    return Parts(login, store, pool, models, recorder, connection, runner, strategies)


def create_server(settings: Settings, conn: sqlite3.Connection) -> FastMCP:
    policy = AccessPolicy(settings.open_signup, settings.admin_emails)

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncGenerator[None]:
        # 서버가 도는 동안 시세 수신기를 켜 둔다. 내려갈 때 열린 분까지 저장한다.
        # 자동 실행기는 수신기 다음에 켜고 먼저 내린다. 켤 때 돌던 전략은 일시정지가 되고,
        # 내릴 때는 작업만 멈춘다(다음에 켤 때 일시정지로 바뀐다).
        # 정리 작업은 끊기(전략 멈춤·틱 저장 멈춤)를 부르므로 둘 다 켠 뒤에 켜고 먼저 내린다.
        # 무엇보다 먼저 DB 폴더의 서버 잠금을 잡는다. 같은 DB에 서버가 둘이면 전략이 두 번 돌고,
        # 복구·키 전체 폐기 명령이 도는 중이면 그 명령이 바꾸는 DB를 쓰게 된다. 못 잡으면 켜지
        # 않는다.
        async with AsyncExitStack() as stack:
            stack.enter_context(server_lock(settings.db_path.parent))
            await stack.enter_async_context(parts.recorder.running())
            if parts.runner is not None:
                await stack.enter_async_context(parts.runner.running())
            await stack.enter_async_context(housekeeping.running(utc_now, wall_sleep))
            yield

    mcp = build_server(
        google_provider(settings), make_gate(policy, conn, utc_now), lifespan=lifespan
    )
    parts = attach(mcp, Wiring(settings, conn, utc_now, demo_server_verifier(utc_now)))
    housekeeping = Housekeeping(conn, parts.connection)
    return mcp


class UvicornOptions(TypedDict):
    access_log: bool


class RunOptions(TypedDict):
    host: str
    port: int
    host_origin_protection: bool
    allowed_hosts: list[str]
    allowed_origins: list[str]
    uvicorn_config: UvicornOptions


def run_options(settings: Settings) -> RunOptions:
    """HTTP로 띄울 때의 옵션. Host 머리말은 공개 주소만 받는다(DNS 리바인딩 막기).

    Tunnel이 HTTPS를 풀고 http로 넘기므로 서버는 자기 주소를 http로 안다. 그래서 브라우저가
    보내는 https Origin이 같은 사이트로 보이지 않는다. 공개 주소의 Origin을 따로 허용한다.

    uvicorn 접근 로그는 끈다. 요청 주소를 그대로 적어 한도 승인 링크(`/limits/approve/<토큰>`)가
    로그에 남기 때문이다(안전 불변식 7).
    """
    public = urlsplit(settings.public_base_url)
    return {
        "host": settings.bind_host,
        "port": PORT,
        "host_origin_protection": True,
        "allowed_hosts": [public.netloc],
        "allowed_origins": [f"{public.scheme}://{public.netloc}"],
        "uvicorn_config": {"access_log": False},
    }


def main() -> None:
    settings = load_settings(os.environ)
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    # 지난 실행이 모델 파일을 받다가 멈췄으면 임시 파일이 남는다. 받는 중인 것이 없을 때 치운다.
    remove_drafts(settings.models_dir)
    server = create_server(settings, db.connect(settings.db_path))
    server.run(transport="http", **run_options(settings))


if __name__ == "__main__":
    main()
