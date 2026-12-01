# NH선물 MCP 서버

NH선물 Open API의 모의 서버를 AI 클라이언트에서 쓰게 하는 원격 MCP 서버다. AI와 대화하며 시세를 보고, 전략을 백테스트하고, 모의 계좌에 주문한다.

주문은 모두 NH선물 모의 서버로 나간다. 이 서버는 투자 권유나 자문이 아니라 도구다. 전략과 주문의 결과는 사용자 책임이다.

## 할 수 있는 일

- 국내 선물, 코스피200 월물 옵션, 해외 CME 달러 선물 8품목(ES, MES, NQ, MNQ, CL, MCL, GC, MGC)의 종목 찾기, 시세, 1분봉과 일봉 조회.
- 모의 계좌의 잔고, 포지션, 주문 내역 조회.
- 미리보기와 사람 승인을 거친 주문과 취소. 옵션 두 종목을 묶은 주문.
- AI가 짠 전략 코드를 격리 컨테이너에서 과거 데이터로 돌리는 백테스트.
- 사용자가 승인한 범위 안에서 서버가 전략을 계속 돌리는 자동 실행.

해외는 조회, 시장가와 지정가 주문, 취소만 된다. 백테스트, 체결·호가 저장, 자동 실행, 옵션은 국내만 된다.

## 연결하기

서버 주소는 `https://mcp.silverstn.com/mcp`다. 로그인은 Google 계정으로만 한다. 서버가 가입을 열지 않았으면(`OPEN_SIGNUP=false`) 운영자가 허용한 계정만 들어온다.

Claude Code에서는 서버를 추가한 뒤 인증한다.

1. 터미널에서 서버를 추가한다.

	```
	claude mcp add --transport http nh-mcp https://mcp.silverstn.com/mcp
	```

2. Claude Code 안에서 `/mcp`를 열고 `nh-mcp`를 고른다.
3. 브라우저에 뜬 Google 로그인을 마친다.

claude.ai에서는 사용자 지정 커넥터로 추가한다.

1. **Customize > Connectors**에서 **Add custom connector**를 고른다.
2. 위 서버 주소를 넣고 추가한다.
3. Google 로그인을 마친다.

## 키 등록과 기능 묶음

NH 모의 키는 대화창에 적지 않는다. 대화 기록에 남는다. 키는 브라우저의 등록 화면 `https://mcp.silverstn.com/keys`에서만 넣는다. 키 없이 도구를 부르면 서버가 `KEY_NOT_REGISTERED`와 이 주소를 돌려준다.

1. NH선물에서 모의 계좌의 APP Key와 APP Secret을 발급받는다.
2. 등록 화면을 열고 MCP 연결과 같은 Google 계정으로 로그인한다.
3. 시장(국내 또는 해외)을 고르고 APP Key와 APP Secret을 넣는다. 한 시장만 등록해도 된다.

서버는 그 키로 모의 서버에서 토큰이 발급되는지 시험한다. 통과한 키만 암호화해 저장하고, 화면에는 끝 4자리만 보여 준다. 키는 등록 화면의 **등록한 키를 모두 지우기**나 `disconnect_account` 도구로 지운다. 지우면 돌던 전략과 체결·호가 저장도 멈춘다.

전략에 쓸 학습 모델 파일은 `/models` 화면에 올린다. 파일당 50MB, 5개까지다.

주문하기 전에 시장마다 한도를 정한다. 하루 손실, 종목별 최대 계약 수, 1회 최대 계약 수를 AI에게 말하면 AI가 `set_risk_limits`를 부른다. 처음 정할 때는 승인 창이나 웹 승인 링크에서 직접 승인한다.

기능 묶음은 등록 화면의 스위치로 켠다. 켜지 않은 묶음의 도구는 도구 목록에 나오지 않는다.

| 묶음 | 켜면 쓸 수 있는 것 | 기본 |
|---|---|---|
| 옵션 | `get_option_chain`, `preview_combo`, `place_combo`, 옵션 종목의 시세·차트·주문·백테스트 | 꺼짐 |
| 옵션 매도 | 보유하지 않은 옵션을 파는 새 매도 주문. 도구는 따로 없다 | 꺼짐 |
| 자동 실행 | `preview_strategy`, `start_strategy`, `stop_strategy`, `get_strategy_status` | 꺼짐 |

- 스위치는 등록 화면에만 있다. AI가 묶음을 켜는 도구는 없다.
- 목록에서 숨기기만 하지 않는다. 꺼진 묶음의 일은 서버가 `options_off`, `option_sell_off`, `auto_run_off`로 거절한다.
- "옵션 매도"는 "옵션"을 켜야 켤 수 있다. "옵션"을 끄면 같이 꺼진다. 보유 옵션을 정리하는 주문은 꺼도 낼 수 있다.
- "자동 실행"을 끄면 그 계정의 전략이 모두 멈춘다. 걸린 주문은 취소하고 보유 포지션은 그대로 둔다.
- "자동 실행" 스위치는 서버가 주문을 받을 때(`ORDERS_ENABLED=true`)만 화면에 나온다.
- 묶음을 바꾼 뒤에는 AI 앱에서 연결을 새로 고친다. claude.ai는 도구 목록을 늦게 새로 받으므로 새 대화에서 쓴다. 그래도 안 보이면 Claude Code로 연결한다. Claude Code는 연결할 때 목록을 새로 받는다.

## 도구

보이는 조건 칸의 "주문"은 서버가 `ORDERS_ENABLED=true`로 떠 있어야 한다는 뜻이다. "옵션"과 "자동 실행"은 등록 화면에서 그 묶음을 켜야 한다는 뜻이다. 조건을 모두 갖추면 도구는 `ping`을 넣어 23개, 아무 조건도 없으면 13개다.

| 도구 | 하는 일 | 보이는 조건 |
|---|---|---|
| `ping` | 서버가 살아 있는지 본다. NH API는 부르지 않는다 | 항상 |
| `get_connection_status` | 시장별 키 등록 여부와 등록 화면 주소. 키 값은 돌려주지 않는다 | 항상 |
| `disconnect_account` | 내 키를 모두 지우고 연결을 끊는다. 확인 없이 바로 실행한다 | 항상 |
| `search_symbol` | 종목명, 품목명, 종목코드로 선물 종목을 찾는다 | 항상 |
| `get_quote` | 현재가, 등락, 시가·고가·저가, 거래량, 호가. 옵션 종목이면 내재변동성과 델타도 준다 | 항상 |
| `get_candles` | 1분봉 또는 일봉. 긴 기간은 서버가 나눠 받아 합친다 | 항상 |
| `get_option_chain` | 코스피200 월물 옵션의 행사가별 콜·풋 종목코드와 시세 | 옵션 |
| `get_account` | 예수금, 주문가능금액, 손익, 보유 포지션, 미체결 주문 | 항상 |
| `get_orders` | 주문 내역(체결, 미체결, 거부)과 주문 오류 내역 | 항상 |
| `get_risk_limits` | 내가 정한 위험 한도. 국내와 해외는 따로다 | 항상 |
| `set_risk_limits` | 한도를 정하거나 바꾼다. 처음 정하기와 올리기는 사람이 승인한다 | 항상 |
| `preview_order` | 한도와 거래 시간을 점검하고 확인 토큰을 준다. 주문은 나가지 않는다 | 주문 |
| `place_order` | 확인 토큰만 받아 모의 주문을 보낸다 | 주문 |
| `cancel_order` | 미체결 주문의 남은 수량을 모두 취소한다. 확인 없이 바로 보낸다 | 주문 |
| `preview_combo` | 옵션 두 종목 묶음(수직 스프레드, 스트래들, 스트랭글)을 구조 전체로 점검한다 | 주문, 옵션 |
| `place_combo` | 확인 토큰만 받아 묶음을 사는 다리부터 한 다리씩 보낸다 | 주문, 옵션 |
| `backtest_strategy` | AI가 짠 전략 코드를 격리 컨테이너에서 과거 봉·틱으로 돌려 성과를 잰다 | 항상 |
| `set_tick_recording` | 종목별 체결·호가 저장을 켜고 끈다. 틱 백테스트에 쓴다 | 항상 |
| `get_strategy_data` | 저장한 체결·호가의 기간과 빈 구간, 올린 모델 파일 | 항상 |
| `preview_strategy` | 백테스트한 전략과 실행 범위를 내 한도와 비교하고 확인 토큰을 준다 | 주문, 자동 실행 |
| `start_strategy` | 확인 토큰만 받아 전략을 서버에서 켠다. 대화를 닫아도 돈다 | 주문, 자동 실행 |
| `stop_strategy` | 전략 하나를 바로 끈다. 걸린 주문은 취소하고 포지션은 둔다 | 주문, 자동 실행 |
| `get_strategy_status` | 내 전략의 상태, 오늘 주문 수와 손익, 최근 기록, 제안 | 주문, 자동 실행 |

시장을 고르는 도구는 `market` 인자로 `domestic`(국내, 기본) 또는 `overseas`(해외)를 받는다. 종목코드는 `search_symbol`이나 `get_option_chain`의 결과에서만 쓴다.

AI는 전략을 짜기 전에 리소스 `strategy://contract`에서 전략 코드의 계약과 제약을 읽는다. 예제 전략은 `strategy://examples/` 아래의 `mean-reversion`, `pair-spread`, `scale-in-limit`, `tick-momentum`, `option-directional`, `option-vertical`이다.

## 대본

대본은 AI에게 어떤 도구를 어떤 순서로 쓸지 알려 주는 MCP 프롬프트다. 안전 검사는 대본과 상관없이 서버가 한다. 역할 대본의 인자 `market`은 `domestic`(기본) 또는 `overseas`다.

| 대본 | 이름 | 하는 일 | 인자 |
|---|---|---|---|
| `analyst` | 분석가 | 종목을 찾고 시장 상황을 정리한다. 주문은 하지 않는다 | `market` |
| `debate` | 찬반 토론 | 말로 들은 전략을 코드로 쓰고 백테스트한다. 찬성과 반대가 따로 근거를 대고 한 번 반박하며, 검증 담당이 숫자를 대조한다(서브에이전트를 못 띄우는 클라이언트에서는 찬성과 반대를 한 번씩) | `market` |
| `trader` | 트레이더 | 계좌와 한도를 보고 주문안을 미리보기한다. 사용자가 승인한 뒤에만 실행한다 | `market` |
| `risk_coach` | 리스크 코치 | 통과, 차단, 경고의 사유를 사용자 말로 설명한다 | `market` |
| `strategy_to_order` | 전략에서 주문까지 | 위 넷을 차례로 잇는다. 말로 들은 전략을 분석, 백테스트, 미리보기를 거쳐 사용자가 승인한 모의 주문까지 가져간다 | 없음 |

Claude Code에서는 `/mcp__nh-mcp__<대본>` 명령으로 부른다.

```
/mcp__nh-mcp__analyst
/mcp__nh-mcp__trader overseas
/mcp__nh-mcp__strategy_to_order 코스피200 선물이 20일 평균보다 2% 떨어지면 1계약 산다
```

`strategy_to_order`는 명령 뒤에 적은 말 전체를 아이디어로 쓴다. 띄어쓰기는 그대로 둔다. 아이디어 없이 부르면 AI가 먼저 묻는다. 시장은 AI가 찾은 종목에 따라 정하고, 해외 종목을 원하면 아이디어에 그렇게 적는다.

claude.ai에서는 입력창의 **+** 메뉴에서 nh-mcp 커넥터의 대본을 고른다. 역할 대본은 `market` 칸을 채운다. `strategy_to_order`는 인자 칸이 없으니 고른 뒤 아이디어를 메시지로 적어 보낸다.

## 안전장치

- **모의 서버로만 나간다.** NH 주소는 코드에 모의 서버로 고정돼 있다. 실전 주소로 바꾸는 설정이나 인자는 없다.
- **실행 도구는 확인 토큰만 받는다.** `place_order`, `place_combo`, `start_strategy`는 미리보기가 준 토큰 하나만 받고 주문 내용을 인자로 받지 않는다. 토큰은 2분 동안 한 번만 쓸 수 있고, 미리보기를 요청한 사용자에게 묶인다.
- **서버가 사람에게 직접 묻는다.** 클라이언트가 지원하면 서버가 사용자 화면에 승인 창을 띄운다. 창의 문구는 저장된 주문 내용으로 서버가 만든다. 거절하면 주문하지 않는다. 승인 뒤 보내기 직전에 한도를 다시 검사한다.
- **한도는 사용자가 정한다.** 기본값이 없다. 한도를 정하기 전에는 그 시장의 주문과 전략 켜기가 `LIMITS_NOT_SET`으로 막힌다. 낮추기는 바로 적용된다. 처음 정하기와 올리기는 사람이 승인 창이나 웹 승인 링크(10분, 한 번)에서 승인해야 한다. AI는 승인을 대신할 수 없다.
- **모르면 막는다.** 계좌를 다 읽지 못했거나 종목 정보가 없으면 주문을 막는다.
- **응답을 받지 못한 주문은 다시 보내지 않는다.** `UNKNOWN_STATE`가 오면 `get_orders`로 실제 접수 여부를 확인한다. 확인되지 않은 종목은 포지션을 늘리는 주문만 막는다.
- **전략 코드는 격리 컨테이너에서만 돈다.** 컨테이너에는 네트워크가 없고 파일 시스템은 읽기 전용이다. 서버의 환경 변수, DB, 키, 주문 경로에 닿지 못한다. 코드는 목표 포지션만 돌려주고, 주문은 다른 주문과 같은 검사를 지난다.
- **자동 실행은 승인한 범위를 넘지 않는다.** 범위는 1회 수량, 최대 보유, 하루 주문 수, 하루 손실, 만료 시각(7일 안)이다. 한 사람이 동시에 켜 둘 수 있는 전략은 5개이고, 한 종목에는 전략 하나만 돈다. 서버를 다시 띄우면 돌던 전략은 일시정지가 되고 저절로 다시 켜지지 않는다.
- **위험을 줄이는 도구는 확인 없이 실행한다.** `cancel_order`, `stop_strategy`, `disconnect_account`가 그렇다.
- **키는 밖으로 나오지 않는다.** 키와 NH 토큰은 도구 응답, 로그, 오류 메시지에 나오지 않는다. 키를 인자로 받는 도구는 없다.
- **상태는 사용자마다 나뉜다.** 키, 확인 토큰, 한도, 주문 내역, 저장한 틱, 모델 파일이 모두 사용자별이다.
- **주문 차단 스위치가 있다.** `ORDERS_ENABLED=false`(기본)면 주문, 묶음 주문, 자동 실행 도구가 서버에 없다. 조회, 한도, 백테스트는 남는다.

## 개발

Python 3.12, [uv](https://docs.astral.sh/uv/), Docker가 필요하다. Docker는 전략 실행기와 격리 테스트가 쓴다.

```
uv sync
cp .env.example .env
```

`.env`에 값을 채운다. 필수 값이 비었거나 형식이 틀리면 서버가 뜨지 않는다.

| 변수 | 뜻 |
|---|---|
| `PUBLIC_BASE_URL` | 서버의 공개 주소. 배포는 https, 로컬 개발은 `http://localhost:8000` |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google OAuth 클라이언트 |
| `OPEN_SIGNUP` | `true`면 누구나 로그인한다. `false`(기본)면 `ADMIN_EMAILS`만 로그인한다 |
| `ADMIN_EMAILS` | 로그인을 허용할 이메일. 여러 개면 쉼표로 나눈다. `OPEN_SIGNUP=false`면 필수다 |
| `ORDERS_ENABLED` | 주문 차단 스위치. 기본 `false` |
| `DB_PATH` | SQLite 파일 경로. 모델 파일과 틱 DB도 같은 폴더에 생긴다 |
| `KEY_ENCRYPTION_KEY` | NH 키 암호화 열쇠. 32바이트를 base64로 적는다. DB 파일과 다른 곳에 둔다 |
| `SANDBOX_URL` | 전략 실행기 주소. `http://`로 시작한다. 로컬 개발은 `http://127.0.0.1:8100` |
| `SANDBOX_TOKEN` | 서버와 실행기가 같이 쓰는 토큰. 32자 이상 |
| `SANDBOX_IMAGE` | 실행기 전용. 전략을 돌리는 컨테이너 이미지 이름 |
| `BIND_HOST` | 서버가 받는 주소. `127.0.0.1`(기본) 또는 `0.0.0.0` |
| `DOCKER_GID`, `MCP_TUNNEL_TOKEN` | 배포 전용. 호스트의 docker 그룹 번호와 Cloudflare Tunnel 토큰 |
| `NH_DEV_DOMESTIC_APP_KEY` 등 `NH_DEV_*` | 녹화와 개발 명령이 쓰는 운영자 본인의 모의 키 |

열쇠와 토큰은 이렇게 만든다.

```
python3 -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
python3 -c "import secrets;print(secrets.token_urlsafe(32))"
```

Google OAuth 클라이언트에는 리디렉션 URI 두 개를 넣는다. `PUBLIC_BASE_URL` 뒤에 `/auth/callback`(MCP 로그인)과 `/keys/callback`(등록 화면 로그인)을 붙인 주소다.

로컬에서 띄우려면 전략 이미지를 빌드하고 실행기와 서버를 따로 띄운다. 실행기는 `0.0.0.0:8100`에서, 서버는 `BIND_HOST`의 8000번에서 받는다.

```
docker build -f deploy/sandbox.Dockerfile -t nh-mcp-sandbox:latest .
uv run --env-file .env python -m nh_mcp.sandbox.executor
uv run --env-file .env python -m nh_mcp.server
```

검사는 `make check` 하나로 돈다. ruff 형식과 lint, pyright, pytest, import-linter 계약을 차례로 본다. 격리 테스트는 실제 Docker로 전략 이미지를 빌드하므로 Docker를 켜 두고 돌린다. Docker가 없으면 건너뛰지 않고 실패한다.

## 배포 개요

`deploy/compose.yaml`이 서비스를 정의한다. `mcp`와 `executor`는 root가 아닌 계정으로, 읽기 전용 파일 시스템에서 Linux 권한을 모두 뺀 채 돈다.

| 서비스 | 하는 일 |
|---|---|
| `mcp` | MCP 서버. 밖으로 여는 포트가 없다. DB는 `mcpdata` 볼륨의 `/data`에 둔다 |
| `executor` | 전략 실행기. docker 소켓을 쥐는 유일한 컨테이너다. 바깥으로 나가지 못하는 `sandbox` 망에만 있다 |
| `cloudflared` | Cloudflare Tunnel. 밖에서 들어오는 길은 이것뿐이다. 공개 호스트 이름을 `http://mcp:8000`으로 보낸다 |
| `sandbox-image` | 서비스로 뜨지 않는다. 전략 이미지 `nh-mcp-sandbox:latest`를 빌드할 때만 쓴다 |

전략 이미지는 처음 한 번, 그리고 `src/nh_mcp/sandbox/harness.py`나 라이브러리 버전이 바뀔 때 빌드한다. 그다음 서비스를 올린다. `week07` 폴더에서 실행한다.

```
docker compose -p nh-mcp --env-file .env -f deploy/compose.yaml --profile build build sandbox-image
docker compose -p nh-mcp --env-file .env -f deploy/compose.yaml up -d --build
```

- 프로젝트 이름은 늘 `-p nh-mcp`로 준다. 빠뜨리면 빈 볼륨이 새로 생겨 DB가 없는 서버가 뜬다.
- MCP 서버는 한 대에 프로세스 하나로 띄운다. 호출 제한과 자동 실행이 서버 프로세스 안에서 돌아, 둘을 띄우면 같은 전략이 두 번 돈다.
- 주문을 급히 막으려면 `ORDERS_ENABLED=false`로 다시 띄운다. 전략 코드 실행을 급히 멈추려면 `executor`를 내린다.
- 운영 지표(차단율, 승인 범위를 벗어난 자동 주문 수, 첫 주문까지 걸린 시간)는 `python -m nh_mcp.ops.metrics --since YYYY-MM-DD`로 본다. DB를 읽기 전용으로 열고 사용자별 값 없이 합계만 JSON으로 찍는다.
