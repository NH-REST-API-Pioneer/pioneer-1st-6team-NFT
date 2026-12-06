# 7주차 최종 프로젝트 1: NH선물 MCP 서버

제출일: 2026/12/04(금) 23:59

NFT 팀 7주차 보고서입니다. NH선물 Open API의 모의 서버를 AI 클라이언트에서 쓰게 하는 원격 MCP 서버를 만들었습니다. AI와 대화하며 시세를 보고, 전략을 백테스트하고, 모의 계좌에 주문합니다.

- 서버 주소: `https://mcp.silverstn.com/mcp`
- 키 등록 화면: `https://mcp.silverstn.com/keys`

주문은 모두 NH선물 모의 서버로 나갑니다. 이 서버는 투자 권유나 자문이 아니라 도구입니다. 전략과 주문의 결과는 사용자 책임입니다.

## ① 주제와 선정 배경

**주제.** NH선물 Open API를 AI가 대신 불러 주는 원격 MCP(Model Context Protocol) 서버입니다. 사용자는 Google로 로그인하고, 자기 모의 계좌 키를 등록한 뒤, Claude 같은 AI에게 말로 시킵니다. 서버는 그 사용자의 키로 NH API를 부릅니다.

**선정 배경.**

- 1~5주차에는 주마다 전략 하나를 정했습니다. 그리고 토큰 발급, 호출 제한, 응답 판정, 주문 코드를 그 주의 전략에 맞춰 직접 짰습니다. 달러 선물 볼린저+RSI, SGX 원달러(MKU), CME 금·은 스프레드, 코스피200 투자자 흐름이 그 예입니다.
- 이 반복을 서버 하나로 묶으면 아이디어에서 모의 주문까지 가는 길이 짧아집니다. 말로 전략을 설명하면 AI가 코드로 짜고 백테스트하고, 사람이 승인하면 모의 주문까지 냅니다.
- 다만 AI에게 주문 권한을 주는 순간 새로운 위험이 생깁니다. AI는 정해 둔 순서를 건너뛰고 주문 도구를 바로 부를 수 있습니다. AI가 짠 전략 코드도 믿을 수 없는 코드입니다. 그래서 이 프로젝트의 핵심 과제는 기능보다 **안전장치를 프롬프트가 아닌 서버 코드로 강제하는 것**입니다.
- 팀원이나 다른 Pioneer 참가자도 자기 모의 키만 등록하면 같은 서버를 쓸 수 있게 했습니다. 그래서 모든 상태를 사용자마다 나눴습니다.

## ② 대상 상품과 기능

### 대상 상품

| 시장 | 상품 | 되는 일 |
|---|---|---|
| 국내 | 종목 마스터의 국내 선물(코스피200, 미니코스피200, 국채, 통화 선물 등) | 조회, 주문, 백테스트, 체결·호가 저장, 자동 실행 |
| 국내 | 코스피200 월물 옵션 | 옵션 체인, 주문, 두 종목 묶음 주문(수직 스프레드, 스트래들, 스트랭글), 옵션 백테스트와 자동 실행 |
| 해외 | CME 달러 선물 8품목: ES, MES, NQ, MNQ, CL, MCL, GC, MGC | 조회, 시장가·지정가 주문, 취소 |

### 할 수 있는 일

- 종목 찾기, 현재가와 호가, 1분봉과 일봉 조회.
- 모의 계좌의 잔고, 포지션, 주문 내역 조회.
- 미리보기와 사람 승인을 거친 주문과 취소. 옵션 두 종목을 묶은 주문.
- AI가 짠 전략 코드를 격리 컨테이너에서 과거 데이터로 돌리는 백테스트.
- 사용자가 승인한 범위 안에서 서버가 전략을 계속 돌리는 자동 실행. 대화를 닫아도 돕니다.

### 도구 26개

보이는 조건 칸의 "주문"은 서버가 `ORDERS_ENABLED=true`로 떠 있어야 한다는 뜻입니다. "옵션"과 "자동 실행"은 등록 화면에서 그 묶음을 켜야 한다는 뜻입니다. 조건을 모두 갖추면 도구는 `ping`을 넣어 26개, 아무 조건도 없으면 16개입니다.

| 도구 | 하는 일 | 보이는 조건 |
|---|---|---|
| `ping` | 서버가 살아 있는지 봅니다. NH API는 부르지 않습니다 | 항상 |
| `get_connection_status` | 시장별 키 등록 여부와 등록 화면 주소. 키 값은 돌려주지 않습니다 | 항상 |
| `get_script` | 대본(아래) 하나의 글. 사용자가 대본 이름을 말하면 AI가 받아 따릅니다 | 항상 |
| `disconnect_account` | 내 키를 모두 지우고 연결을 끊습니다. 확인 없이 바로 실행합니다 | 항상 |
| `search_symbol` | 종목명, 품목명, 종목코드로 선물 종목을 찾습니다 | 항상 |
| `get_quote` | 현재가, 등락, 시가·고가·저가, 거래량, 호가. 옵션 종목이면 내재변동성과 델타도 줍니다 | 항상 |
| `get_candles` | 1분봉 또는 일봉. 긴 기간은 서버가 나눠 받아 합칩니다 | 항상 |
| `get_option_chain` | 코스피200 월물 옵션의 행사가별 콜·풋 종목코드와 시세 | 옵션 |
| `get_account` | 예수금, 주문가능금액, 손익, 보유 포지션, 미체결 주문 | 항상 |
| `get_orders` | 주문 내역(체결, 미체결, 거부)과 주문 오류 내역 | 항상 |
| `get_risk_limits` | 내가 정한 위험 한도. 국내와 해외는 따로입니다 | 항상 |
| `set_risk_limits` | 한도를 정하거나 바꿉니다. 처음 정하기와 올리기는 사람이 승인합니다 | 항상 |
| `preview_order` | 한도와 거래 시간을 점검하고 확인 토큰을 줍니다. 주문은 나가지 않습니다 | 주문 |
| `place_order` | 확인 토큰만 받아 모의 주문을 보냅니다 | 주문 |
| `cancel_order` | 미체결 주문의 남은 수량을 모두 취소합니다. 확인 없이 바로 보냅니다 | 주문 |
| `preview_combo` | 옵션 두 종목 묶음을 구조 전체로 점검합니다 | 주문, 옵션 |
| `place_combo` | 확인 토큰만 받아 묶음을 사는 다리부터 한 다리씩 보냅니다 | 주문, 옵션 |
| `backtest_strategy` | AI가 짠 전략 코드를 격리 컨테이너에서 과거 봉·틱으로 돌려 성과를 잽니다. claude.ai·Claude Desktop에서는 결과 화면(차트)이 뜹니다 | 항상 |
| `get_backtest_chart` | 결과 화면이 그리는 차트 데이터(자산 곡선, 가격선, 매수·매도 표시). 화면 전용입니다 | 항상 |
| `show_debate` | 찬반 토론의 답과 검증 결과를 대화 안에 카드로 띄웁니다. 카드 위 숫자는 서버가 저장한 백테스트 결과에서 꺼냅니다 | 항상 |
| `set_tick_recording` | 종목별 체결·호가 저장을 켜고 끕니다. 틱 백테스트에 씁니다 | 항상 |
| `get_strategy_data` | 저장한 체결·호가의 기간과 빈 구간, 올린 모델 파일 | 항상 |
| `preview_strategy` | 백테스트한 전략과 실행 범위를 내 한도와 비교하고 확인 토큰을 줍니다 | 주문, 자동 실행 |
| `start_strategy` | 확인 토큰만 받아 전략을 서버에서 켭니다 | 주문, 자동 실행 |
| `stop_strategy` | 전략 하나를 바로 끕니다. 걸린 주문은 취소하고 포지션은 둡니다 | 주문, 자동 실행 |
| `get_strategy_status` | 내 전략의 상태, 오늘 주문 수와 손익, 최근 기록, 제안 | 주문, 자동 실행 |

시장을 고르는 도구는 `market` 인자로 `domestic`(국내, 기본) 또는 `overseas`(해외)를 받습니다. 종목코드는 `search_symbol`이나 `get_option_chain`의 결과에서만 씁니다.

결과 화면은 MCP Apps(대화 안에 서버가 내려준 화면을 띄우는 확장)로 리소스 `ui://nh-mcp/report.html` 하나입니다. 차트 데이터는 AI를 거치지 않고 화면이 `get_backtest_chart`로 직접 받습니다. Claude Code(터미널)에는 화면이 뜨지 않고 결과는 글로만 옵니다.

AI는 전략을 짜기 전에 리소스 `strategy://contract`에서 전략 코드의 계약과 제약을 읽습니다. 예제 전략은 `strategy://examples/` 아래의 `mean-reversion`, `pair-spread`, `scale-in-limit`, `tick-momentum`, `option-directional`, `option-vertical`입니다.

### 대본 5개

대본은 AI에게 어떤 도구를 어떤 순서로 쓸지 알려 주는 MCP 프롬프트입니다. 안전 검사는 대본과 상관없이 서버가 합니다. 역할 대본의 인자 `market`은 `domestic`(기본) 또는 `overseas`입니다.

| 대본 | 이름 | 하는 일 | 인자 |
|---|---|---|---|
| `analyst` | 분석가 | 종목을 찾고 시장 상황을 정리합니다. 주문은 하지 않습니다 | `market` |
| `debate` | 찬반 토론 | 말로 들은 전략을 코드로 쓰고 백테스트합니다. 찬성과 반대가 따로 근거를 대고 한 번 반박하며, 검증 담당이 숫자를 대조합니다(서브에이전트를 못 띄우는 클라이언트에서는 찬성과 반대를 한 번씩). 끝에 `show_debate`로 카드를 띄웁니다 | `market` |
| `trader` | 트레이더 | 계좌와 한도를 보고 주문안을 미리보기합니다. 사용자가 승인한 뒤에만 실행합니다 | `market` |
| `risk_coach` | 리스크 코치 | 통과, 차단, 경고의 사유를 사용자 말로 설명합니다 | `market` |
| `strategy_to_order` | 전략에서 주문까지 | 위 넷을 차례로 잇습니다. 말로 들은 전략을 분석, 백테스트, 미리보기를 거쳐 사용자가 승인한 모의 주문까지 가져갑니다 | 없음 |

Claude Code에서는 서버를 등록하면 대본이 명령으로 생깁니다. 아래 "연결하기"처럼 `nh`라는 이름으로 등록했다면 메뉴에 `/nh:<대본>`으로 보이고, `/mcp__nh__<대본>`으로 쳐도 됩니다. `strategy_to_order`는 명령 뒤에 적은 말 전체를 아이디어로 씁니다.

대본 글은 도구 `get_script`로도 받습니다. 어느 클라이언트에서든 "debate 대본대로 해 줘"처럼 말하면 AI가 그 도구로 대본을 받아 따릅니다. 프롬프트를 고르는 창을 찾을 필요가 없습니다.

```
/mcp__nh__analyst
/mcp__nh__trader overseas
/mcp__nh__strategy_to_order 코스피200 선물이 20일 평균보다 2% 떨어지면 1계약 산다
```

claude.ai에서는 입력창의 **+** 메뉴에서 nh-mcp 커넥터의 대본을 고릅니다. `strategy_to_order`는 인자 칸이 없으니 고른 뒤 아이디어를 메시지로 적어 보냅니다.

## ③ 설계

### 설계의 출발점

- **AI는 믿을 수 없는 호출자입니다.** 한도 검사와 사람 승인은 프롬프트가 아니라 서버 코드가 강제합니다. 대본은 왜 막혔는지 설명하는 역할만 맡습니다.
- **AI가 짠 코드는 믿을 수 없는 코드입니다.** 서버에는 모든 사용자의 암호화된 키가 있습니다. 그래서 전략 코드는 서버 프로세스가 아니라 네트워크 없는 별도 컨테이너에서 돌고, 목표 포지션만 돌려줍니다.
- **모르면 막습니다.** 계좌를 다 읽지 못했거나, 종목 정보가 없거나, 한도를 정하지 않았으면 주문을 막습니다. 응답을 받지 못한 주문은 다시 보내지 않습니다.

### 아키텍처

서버는 한 대, MCP 서버 프로세스는 하나입니다. 밖에서 들어오는 길은 Cloudflare Tunnel 하나뿐입니다. 전략 코드를 돌리는 Docker 소켓은 실행기 컨테이너만 쥡니다.

```mermaid
flowchart LR
	subgraph USER["사용자 쪽"]
		AI["AI 클라이언트<br/>Claude Code · claude.ai"]
		WEB["브라우저<br/>/keys · /models · 승인 링크"]
	end
	GOOGLE["Google OAuth"]
	subgraph HOST["호스트 서버 · docker compose 프로젝트 nh-mcp"]
		CF["cloudflared<br/>유일한 들어오는 길"]
		MCP["mcp (MCP 서버)<br/>도구 26 · 대본 5 · 리소스<br/>주문 경로 · 전략 실행기 · 시세 수신기"]
		DATA[("mcpdata 볼륨 /data<br/>nh.db · ticks.db · models/")]
		EX["executor (실행기)<br/>Docker 소켓을 쥐는 유일한 곳"]
		SB["전략 컨테이너<br/>네트워크 없음 · 읽기 전용<br/>메모리 512MB"]
	end
	NH["NH선물 모의 서버<br/>apidemo.futures.co.kr"]
	AI -- "HTTPS /mcp" --> CF
	WEB -- "HTTPS" --> CF
	CF --> MCP
	MCP -. "로그인 검증" .-> GOOGLE
	MCP --> DATA
	MCP -- "POST /run · /sessions<br/>공유 비밀 머리말" --> EX
	EX -- "고정 인자 docker run" --> SB
	MCP -- "REST · WebSocket" --> NH
```

| 서비스 | 하는 일 |
|---|---|
| `mcp` | MCP 서버. Streamable HTTP로 `/mcp`를 받습니다. 밖으로 여는 포트가 없고 DB는 `mcpdata` 볼륨의 `/data`에 둡니다 |
| `executor` | 전략 실행기. Docker 소켓을 쥐는 유일한 컨테이너입니다. 바깥으로 나가지 못하는 `sandbox` 망에만 있습니다 |
| `cloudflared` | Cloudflare Tunnel. 공개 호스트 이름을 `http://mcp:8000`으로 보냅니다 |
| `sandbox-image` | 서비스로 뜨지 않습니다. 전략 이미지 `nh-mcp-sandbox:latest`를 빌드할 때만 씁니다 |

MCP 서버가 하나여야 하는 이유가 있습니다. 사용자별 호출 제한기, NH 토큰 캐시, 전략 실행기가 모두 서버 프로세스 안에 있습니다. 서버를 둘 띄우면 같은 전략이 두 번 돌고 주문도 두 번 나갑니다. 그래서 서버는 켤 때 `/data/server.lock`에 배타 잠금을 잡고, 같은 DB로 둘째 서버를 띄우면 뜨지 않습니다.

### 코드 계층

코드는 `src/nh_mcp/` 아래에 있습니다. 화살표 방향으로만 import합니다. 이 방향은 `pyproject.toml`의 import-linter 계약 10개가 강제합니다.

```
tools · prompts · runner → services → markets → nh
                              │
                              └→ guard (입출력 없는 순수 로직)
```

| 계층 | 패키지 | 책임 |
|---|---|---|
| 인터페이스 | `tools/`, `prompts/` | MCP 도구, 대본, 리소스. 입력 검증과 응답 포장만 합니다 |
| 전략 실행기 | `runner/` | 사용자가 켠 전략을 계속 돌립니다. 주문은 도구와 똑같이 `services`로 냅니다 |
| 도메인 서비스 | `services/` | 조회, 주문, 묶음 주문, 백테스트. **주문을 NH로 보내는 함수는 여기 한 곳뿐입니다** |
| 안전 | `guard/` | 리스크 규칙, 묶음 구조와 최대 손실 판정, 확인 토큰 검증 |
| 시장 모듈 | `markets/` | 시장마다 다른 것: API 경로, 거래 시간, 종목 규칙, 손익 통화 |
| NH 클라이언트 | `nh/`, `realtime/` | REST 호출(토큰, 호출 제한, 본문 기준 성공 판정), WebSocket 시세 수신 |

계층 옆에 서는 패키지도 있습니다. `sandbox/`는 전략 코드를 컨테이너에서 돌립니다. `store/`는 SQLite 저장소입니다. `keys/`는 키 등록 화면과 암호화 보관함이고, `auth/`는 Google 로그인입니다. `ops/`는 속도 제한, 상태 점검, 운영자 명령입니다.

### 주문 한 건의 흐름

```mermaid
sequenceDiagram
	participant U as 사용자
	participant A as AI
	participant S as MCP 서버
	participant N as NH 모의 서버
	A->>S: preview_order(주문 내용)
	S->>S: guard 검사(한도, 거래 시간, 계좌)
	S-->>A: 주문 요약 + confirm_token(2분, 한 번)
	A->>U: 주문 요약을 그대로 보여 줌
	A->>S: place_order(confirm_token)
	S->>U: 승인 창(서버가 저장된 주문으로 문구를 만듦)
	U-->>S: 승인
	S->>S: 계좌를 다시 읽고 한도 재검사
	S->>N: 주문
	N-->>S: 접수, 거부, 또는 무응답(UNKNOWN, 다시 보내지 않음)
```

자동 실행도 같은 길을 씁니다. 사람은 전략을 켤 때 실행 범위(1회 수량, 최대 보유, 하루 주문 수, 하루 손실, 만료 시각)를 한 번 승인합니다. 그 뒤 서버는 전략 컨테이너가 돌려준 목표 포지션을 같은 검사에 넣고, 범위 안의 주문만 냅니다.

### 사용 API

모두 모의 서버(`apidemo.futures.co.kr`)입니다. 실전 주소는 코드, 설정, 테스트 어디에도 없고 테스트가 이를 검사합니다.

| 묶음 | 경로 | 쓰는 곳 |
|---|---|---|
| 인증 | `/auth-service/v1/token` | 접근토큰 발급. 키 등록 때 토큰이 발급되는지 시험합니다 |
| 실시간 키 | `/permission/v1/web-socket-key` | WebSocket 연결 한 번에 쓰는 키 |
| 국내 시세 | `/trade/v1/domestic/price`, `price-bid`, `chart-minute`, `chart-daily`, `price-all-option`, `product-detail` | `get_quote`, `get_candles`, `get_option_chain`, 틱 크기 |
| 국내 계좌 | `deposit`, `open-interest`, `orderable-quantity`, `order-history`, `order-error` | `get_account`, `get_orders`, 주문 전 증거금 검사 |
| 국내 주문 | `order`, `cancel` | `place_order`, `cancel_order`, 묶음 다리, 자동 실행 |
| 해외 시세·계좌 | `/trade/v1/overseas/price`, `chart-minute`, `chart-daily`, `deposit`, `open-interest`, `orderable-quantity`, `order-history`, `order-error`, `cumulative-pl` | 해외 조회와 확정손익 |
| 해외 종목 | `product-detail`, `product-expiry`, `market-operations` | 해외 종목 정보와 거래 시간 |
| 해외 주문 | `order`(신규와 취소가 같은 경로) | 해외 `place_order`, `cancel_order` |
| 실시간 | `wss://apidemo.futures.co.kr`, 국내 `KA`(체결)·`KB`(호가) | 체결·호가 저장, 틱 백테스트 재료 |
| 종목 마스터 | NH 가이드의 `*.mst.gz` 파일 | 국내 종목 찾기, 옵션의 행사가와 만기 |

응답은 HTTP 200이어도 본문의 오류 코드로 성공을 판정합니다.

### 안전장치

- **모의 서버로만 나갑니다.** NH 주소는 코드에 모의 서버로 고정돼 있습니다. 실전 주소로 바꾸는 설정이나 인자는 없습니다.
- **실행 도구는 확인 토큰만 받습니다.** `place_order`, `place_combo`, `start_strategy`는 미리보기가 준 토큰 하나만 받고 주문 내용을 인자로 받지 않습니다. 토큰은 2분 동안 한 번만 쓸 수 있고, 미리보기를 요청한 사용자에게 묶입니다.
- **서버가 사람에게 직접 묻습니다.** 클라이언트가 지원하면 서버가 사용자 화면에 승인 창을 띄웁니다. 거절하면 주문하지 않습니다. 승인 뒤 보내기 직전에 한도를 다시 검사합니다.
- **한도는 사용자가 정합니다.** 기본값이 없습니다. 한도를 정하기 전에는 그 시장의 주문과 전략 켜기가 `LIMITS_NOT_SET`으로 막힙니다. 낮추기는 바로 적용됩니다. 처음 정하기와 올리기는 사람이 승인 창이나 웹 승인 링크에서 승인해야 합니다.
- **응답을 받지 못한 주문은 다시 보내지 않습니다.** `UNKNOWN_STATE`가 오면 `get_orders`로 실제 접수 여부를 확인합니다.
- **전략 코드는 격리 컨테이너에서만 돕니다.** 컨테이너에는 네트워크가 없고 파일 시스템은 읽기 전용입니다. 서버의 환경 변수, DB, 키, 주문 경로에 닿지 못합니다.
- **자동 실행은 승인한 범위를 넘지 않습니다.** 한 사람이 동시에 켜 둘 수 있는 전략은 5개이고, 한 종목에는 전략 하나만 돕니다. 서버를 다시 띄우면 돌던 전략은 일시정지가 되고 저절로 다시 켜지지 않습니다.
- **위험을 줄이는 도구는 확인 없이 실행합니다.** `cancel_order`, `stop_strategy`, `disconnect_account`가 그렇습니다.
- **키는 밖으로 나오지 않습니다.** 키와 NH 토큰은 도구 응답, 로그, 오류 메시지에 나오지 않습니다. 키를 인자로 받는 도구는 없습니다.
- **상태는 사용자마다 나뉩니다.** 키, 확인 토큰, 한도, 주문 내역, 저장한 틱, 모델 파일이 모두 사용자별입니다.
- **주문 차단 스위치가 있습니다.** `ORDERS_ENABLED=false`(기본)면 주문, 묶음 주문, 자동 실행 도구가 서버에 없습니다.

이 규칙들은 안전 불변식 12개로 정리돼 있습니다. 불변식마다 그것을 검사하는 테스트나 import 계약이 있고, `make check`가 매번 돌립니다.

## ④ 진행 상황

### 된 것

마일스톤 하나가 끝날 때마다 `make check`를 통과시키고 커밋했습니다.

| 마일스톤 | 내용 | 커밋 |
|---|---|---|
| M0, M1 | 저장소 준비, NH 클라이언트, 호출 제한, Google 로그인, 키 등록, 조회 도구, 첫 배포 | `4428836` ~ `3b56e91` (11/24) |
| M2 | 국내 선물 주문: 리스크 규칙, 확인 토큰과 승인 창, 주문과 취소, 한도 승인 | `1fe3f95` (11/24) |
| M3 | 전략과 백테스트: 격리 실행기, `backtest_strategy` | `97b4812` (11/25) |
| M4a | 실시간 수신과 틱 저장, 모델 파일, 2만 5천 봉 백테스트 | `f671e20` (11/25) |
| M4b | 자동 실행: 승인 범위 규칙, 띄워 두는 컨테이너, 전략 실행기 | `4aa6265` (11/26) |
| M5 | 옵션 조회와 주문: 옵션 체인, 옵션 한도, 옵션 리스크 규칙 | `a865fd2` (11/27) |
| M6 | 옵션 묶음 주문: 사는 다리 먼저, 묶음 최대 손실 한도 | `9fb7330` (11/28) |
| M7a, M7b | 옵션 백테스트, 옵션 자동 실행과 자동 묶음 | `747c7cc`, `d104ac2` (11/28) |
| M8 | 해외 확장: CME 8품목 조회, 해외 주문과 취소, 해외 달러 한도 | `34f0960` (11/29) |
| M9 | 대본 5개, 운영 지표 명령 | `db79701` (11/29) |
| M10 | 운영 준비: 정리 작업, `/healthz`, 백업과 복구, 키 전체 폐기 | `6e2da48` (11/30) |
| 고침 | 동시 호출 때 NH 토큰을 두 번 받으러 가던 문제(`EAU046`) | `ffa84a2` (11/30) |
| 대본 | 찬반 토론을 서브에이전트 두 라운드와 숫자 검증으로 | `2570829` (12/1) |
| 고침 | 국내 일봉에서 기간 끝 날짜의 봉이 빠지던 문제. NH 일봉 조회가 끝 날짜를 빼고 주는 것을 재고, 일봉 요청만 끝 날짜에 하루를 더함 | 12/1 |
| M11 | 결과 화면(MCP Apps): 백테스트 표와 차트(가격선, 매수·매도 표시, 자산 곡선), 토론 카드 | `bada45a`, `d17754b` 외 (12/4) |

배포된 서버에서 확인한 것(2026-11-30, 평일 장중):

- `/healthz`가 `{"ok":true}`를 돌려줍니다. 밖에서 하는 배포 점검 5개가 모두 통과했습니다. 로그인 없는 요청은 401, 키 화면은 로그인으로 넘깁니다.
- 국내와 해외 조회 도구, 백테스트, `preview_order`가 기대대로 답합니다. 한도를 넘는 주문은 `RISK_BLOCKED`로, 한도가 없는 해외 주문은 `LIMITS_NOT_SET`으로 막힙니다.
- 토큰 경합을 고친 뒤 새로 켠 서버에 도구 8개를 동시에 불러 모두 성공했습니다. 고치기 전에는 5개 중 1개가 실패했습니다.

### 남은 것

- **장중의 오늘 일봉.** 국내 일봉을 고친 뒤로는 장중에 끝 날짜를 오늘로 주면 진행 중인 오늘 일봉이 올 수 있습니다(해외와 같음). NH가 장중에 오늘 봉을 주는지는 아직 확인하지 않았습니다.
- **장중에 사람이 확인할 것.** 옵션 묶음 주문의 실제 체결 방식, 옵션 자동 실행의 만료 정리, 해외 지정가 주문과 취소, 대본으로 말에서 주문까지 가는 시연, `debate` 대본이 서브에이전트를 실제로 띄우는지.
- **정할 것.** 해외 옵션을 지원할지는 모의 서버가 해외 옵션 주문을 받는지 확인한 뒤 정합니다.
- **결과 화면.** claude.ai에서 표와 오류 화면이 뜨는 것은 확인했습니다(12/4). 처음 연결한 대화에서는 약 15분 늦게 떴고 원인은 모릅니다. Claude Desktop, 차트, 토론 카드는 아직 사람이 보지 않았습니다.
- **운영.** 밖의 감시 서비스에 `/healthz` 등록, 백업을 다른 기계로 복사.

## ⑤ 다음 주 계획 (8주차, 12/11 최종 발표)

1. 평일 장중에 남은 확인을 합니다. 옵션 묶음 주문, 옵션 자동 실행, 해외 주문과 취소, 장중의 오늘 일봉 순서로 합니다.
2. `strategy_to_order`와 `debate` 대본으로 "말로 전략을 만들어 모의 주문까지" 가는 과정을 처음부터 끝까지 돌리고, 그 대화를 발표 시연 자료로 남깁니다.
3. 운영 지표 명령으로 차단율과 범위를 벗어난 자동 주문 수를 뽑아 결과로 정리합니다.
4. 최종 발표 자료를 만듭니다. 설계의 출발점, 안전장치가 실제로 막은 사례, 시연을 중심으로 합니다.

## 현재까지의 코드

`src/nh_mcp/`에 파이썬 파일 126개, 26,865줄이 있습니다. `tests/`에는 파일 148개, 40,516줄, 테스트 함수 1,729개가 있습니다. `make check`에서 pytest 2,987건(매개변수별 포함)이 통과합니다.

```
week07/
	src/nh_mcp/
		server.py        서버 시작, 로그인, 도구·대본 등록 (366줄)
		config.py        환경 변수 (135줄)
		domain.py        공용 타입: 주문, 계좌 상태, 종목 정보, 한도 (860줄)
		envelope.py      도구 응답 형식 (72줄)
		tools/           MCP 도구 26개 (3,380줄)
		apps/            결과 화면 HTML과 고정한 MCP Apps SDK (화면 393줄)
		prompts/         대본 5개 (318줄)
		runner/          자동 실행 전략 실행기 (2,101줄)
		services/        조회, 주문, 묶음, 백테스트와 차트, 정리 작업 (6,046줄)
		guard/           리스크 규칙, 확인 토큰 검증 (872줄)
		markets/         국내·해외 시장 모듈, 종목 마스터 (2,401줄)
		nh/              NH REST 클라이언트, 호출 제한, 응답 녹화 (736줄)
		realtime/        WebSocket 시세 수신과 틱 저장 (1,053줄)
		sandbox/         격리 실행기와 컨테이너 하네스 (2,273줄)
		strategies/      예제 전략과 전략 계약 (1,345줄)
		models/          사용자가 올린 모델 파일 (451줄)
		store/           SQLite 저장소 (2,487줄)
		keys/            키 등록 화면과 암호화 보관함 (451줄)
		auth/            Google 로그인 (411줄)
		ops/             속도 제한, 상태 점검, 운영자 명령 (1,103줄)
	tests/             pytest, 녹화한 NH 응답(tests/fixtures/nh/)으로 도는 테스트 포함
	deploy/            Dockerfile 셋, compose.yaml
	pyproject.toml     의존성, ruff, pyright strict, import-linter 계약
	Makefile           make check
```

숫자를 다시 세려면 `week07`에서 아래를 실행합니다.

```
git ls-files 'src/*.py' | wc -l
git ls-files 'src/*.py' | xargs cat | wc -l
git ls-files 'tests/*.py' | xargs cat | wc -l
```

## 사용법

### 연결하기

로그인은 Google 계정으로만 합니다. 배포 서버는 Google 계정이 있으면 누구나 들어오게 열려 있습니다(`OPEN_SIGNUP=true`). 직접 띄운 서버는 기본값이 `false`라 `ADMIN_EMAILS`의 계정만 들어옵니다.

Claude Code에서는 서버를 추가한 뒤 인증합니다.

1. 터미널에서 서버를 추가합니다.

	```
	claude mcp add --transport http nh https://mcp.silverstn.com/mcp
	```

2. Claude Code 안에서 `/mcp`를 열고 `nh`를 고릅니다. 등록 이름(`nh`)이 대본 명령의 앞부분이 됩니다.
3. 브라우저에 뜬 Google 로그인을 마칩니다.

claude.ai에서는 사용자 지정 커넥터로 추가합니다.

1. **Customize > Connectors**에서 **Add custom connector**를 고릅니다.
2. 위 서버 주소를 넣고 추가합니다.
3. Google 로그인을 마칩니다.

### 키 등록과 기능 묶음

NH 모의 키는 대화창에 적지 않습니다. 대화 기록에 남기 때문입니다. 키는 브라우저의 등록 화면 `https://mcp.silverstn.com/keys`에서만 넣습니다. 키 없이 도구를 부르면 서버가 `KEY_NOT_REGISTERED`와 이 주소를 돌려줍니다.

1. NH선물에서 모의 계좌의 APP Key와 APP Secret을 발급받습니다.
2. 등록 화면을 열고 MCP 연결과 같은 Google 계정으로 로그인합니다.
3. 시장(국내 또는 해외)을 고르고 APP Key와 APP Secret을 넣습니다. 한 시장만 등록해도 됩니다.

서버는 그 키로 모의 서버에서 토큰이 발급되는지 시험합니다. 통과한 키만 암호화해 저장하고, 화면에는 끝 4자리만 보여 줍니다. 키는 등록 화면의 **등록한 키를 모두 지우기**나 `disconnect_account` 도구로 지웁니다. 지우면 돌던 전략과 체결·호가 저장도 멈춥니다.

전략에 쓸 학습 모델 파일은 `/models` 화면에 올립니다. 파일당 50MB, 5개까지입니다.

주문하기 전에 시장마다 한도를 정합니다. 하루 손실, 종목별 최대 계약 수, 1회 최대 계약 수를 AI에게 말하면 AI가 `set_risk_limits`를 부릅니다. 처음 정할 때는 승인 창이나 웹 승인 링크에서 직접 승인합니다.

기능 묶음은 등록 화면의 스위치로 켭니다. 켜지 않은 묶음의 도구는 도구 목록에 나오지 않습니다.

| 묶음 | 켜면 쓸 수 있는 것 | 기본 |
|---|---|---|
| 옵션 | `get_option_chain`, `preview_combo`, `place_combo`, 옵션 종목의 시세·차트·주문·백테스트 | 꺼짐 |
| 옵션 매도 | 보유하지 않은 옵션을 파는 새 매도 주문. 도구는 따로 없습니다 | 꺼짐 |
| 자동 실행 | `preview_strategy`, `start_strategy`, `stop_strategy`, `get_strategy_status` | 꺼짐 |

- 스위치는 등록 화면에만 있습니다. AI가 묶음을 켜는 도구는 없습니다.
- 목록에서 숨기기만 하지 않습니다. 꺼진 묶음의 일은 서버가 `options_off`, `option_sell_off`, `auto_run_off`로 거절합니다.
- "옵션 매도"는 "옵션"을 켜야 켤 수 있습니다. "옵션"을 끄면 같이 꺼집니다. 보유 옵션을 정리하는 주문은 꺼도 낼 수 있습니다.
- "자동 실행"을 끄면 그 계정의 전략이 모두 멈춥니다. 걸린 주문은 취소하고 보유 포지션은 그대로 둡니다.
- 묶음을 바꾼 뒤에는 AI 앱에서 연결을 새로 고칩니다. claude.ai는 도구 목록을 늦게 새로 받으므로 새 대화에서 씁니다.

## 개발

Python 3.12, [uv](https://docs.astral.sh/uv/), Docker가 필요합니다. Docker는 전략 실행기와 격리 테스트가 씁니다.

```
uv sync
cp .env.example .env
```

`.env`에 값을 채웁니다. 필수 값이 비었거나 형식이 틀리면 서버가 뜨지 않습니다.

| 변수 | 뜻 |
|---|---|
| `PUBLIC_BASE_URL` | 서버의 공개 주소. 배포는 https, 로컬 개발은 `http://localhost:8000` |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google OAuth 클라이언트 |
| `OPEN_SIGNUP` | `true`면 누구나 로그인합니다. `false`(기본)면 `ADMIN_EMAILS`만 로그인합니다 |
| `ADMIN_EMAILS` | 로그인을 허용할 이메일. 여러 개면 쉼표로 나눕니다. `OPEN_SIGNUP=false`면 필수입니다 |
| `ORDERS_ENABLED` | 주문 차단 스위치. 기본 `false` |
| `DB_PATH` | SQLite 파일 경로. 모델 파일과 틱 DB도 같은 폴더에 생깁니다 |
| `KEY_ENCRYPTION_KEY` | NH 키 암호화 열쇠. 32바이트를 base64로 적습니다. DB 파일과 다른 곳에 둡니다 |
| `SANDBOX_URL` | 전략 실행기 주소. 로컬 개발은 `http://127.0.0.1:8100` |
| `SANDBOX_TOKEN` | 서버와 실행기가 같이 쓰는 토큰. 32자 이상 |
| `SANDBOX_IMAGE` | 실행기 전용. 전략을 돌리는 컨테이너 이미지 이름 |
| `BIND_HOST` | 서버가 받는 주소. `127.0.0.1`(기본) 또는 `0.0.0.0` |
| `BACKUP_DIR` | 배포 전용. 백업을 둘 호스트 폴더 |
| `DOCKER_GID`, `MCP_TUNNEL_TOKEN` | 배포 전용. 호스트의 docker 그룹 번호와 Cloudflare Tunnel 토큰 |
| `NH_DEV_DOMESTIC_APP_KEY` 등 `NH_DEV_*` | 녹화와 개발 명령이 쓰는 운영자 본인의 모의 키 |

열쇠와 토큰은 이렇게 만듭니다.

```
python3 -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
python3 -c "import secrets;print(secrets.token_urlsafe(32))"
```

Google OAuth 클라이언트에는 리디렉션 URI 두 개를 넣습니다. `PUBLIC_BASE_URL` 뒤에 `/auth/callback`(MCP 로그인)과 `/keys/callback`(등록 화면 로그인)을 붙인 주소입니다.

로컬에서 띄우려면 전략 이미지를 빌드하고 실행기와 서버를 따로 띄웁니다.

```
docker build -f deploy/sandbox.Dockerfile -t nh-mcp-sandbox:latest .
uv run --env-file .env python -m nh_mcp.sandbox.executor
uv run --env-file .env python -m nh_mcp.server
```

검사는 `make check` 하나로 돕니다. ruff 형식과 lint, pyright strict, pytest, import-linter 계약을 차례로 봅니다. 격리 테스트는 실제 Docker로 전략 이미지를 빌드하므로 Docker를 켜 두고 돌립니다. Docker가 없으면 건너뛰지 않고 실패합니다.

## 배포

`week07` 폴더에서 실행합니다. 전략 이미지는 처음 한 번, 그리고 `src/nh_mcp/sandbox/harness.py`나 라이브러리 버전이 바뀔 때 빌드합니다.

```
docker compose -p nh-mcp --env-file .env -f deploy/compose.yaml --profile build build sandbox-image
docker compose -p nh-mcp --env-file .env -f deploy/compose.yaml up -d --build
curl -s https://mcp.silverstn.com/healthz
```

- 프로젝트 이름은 늘 `-p nh-mcp`로 줍니다. 빠뜨리면 빈 볼륨이 새로 생겨 DB가 없는 서버가 뜹니다.
- 서버가 막 켜졌을 때는 `/healthz`가 잠깐 502를 돌려줄 수 있습니다. 몇 초 뒤 다시 확인합니다.
- 컨테이너를 다시 만들면 돌던 전략은 일시정지됩니다. 사용자가 다시 켜야 합니다.
- 주문을 급히 막으려면 `ORDERS_ENABLED=false`로 다시 띄웁니다. 전략 코드 실행을 급히 멈추려면 `executor`를 내립니다.
- 운영 지표(차단율, 승인 범위를 벗어난 자동 주문 수, 첫 주문까지 걸린 시간)는 `python -m nh_mcp.ops.metrics --since YYYY-MM-DD`로 봅니다. DB를 읽기 전용으로 열고 사용자별 값 없이 합계만 JSON으로 찍습니다.
- 백업은 `python -m nh_mcp.ops.backup --dest /backups`로 만듭니다. 키 암호화 열쇠는 백업과 다른 곳에 따로 보관합니다.
