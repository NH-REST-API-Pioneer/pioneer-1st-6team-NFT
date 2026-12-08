# 장중 자동 주문 속도 측정

발표 "자동 주문 속도" 장의 추정값(NH 조회 0.24~0.42초, 주문 60~70ms)을 운영 서버 실측으로 바꾸기 위한 절차.
재는 것은 전략이 주문을 결정한 때부터 NH 주문 API가 응답할 때까지다.
서버(`week07`)는 결정(전략 출력), 검사 시작(감사 로그), NH 전송 시작·끝(주문 행)의 시각을 이미 µs로 남기므로 새 코드 없이 장중에 돌리고 기록만 뽑는다.

## 준비 (장 전)
- `/keys`에서 국내 키 등록, "자동 실행" 스위치 켜기
- Claude에서 국내 한도: 하루 손실 500000, 종목별 1, 1회 1 (승인 창에서 승인)

## 장중 (평일 09:00~15:00 사이 40분, Claude에 시킴)
1. 미니코스피200 근월물 종목코드를 `search_symbol`로 찾는다.
2. 아래 전략을 그 종목 1분봉(`streams: {종목코드: ["minute"]}`)으로 최근 3일 `backtest_strategy` 한다.
   매 1분봉마다 목표를 1과 0으로 번갈아 바꾼다(시장가). 속도만 재는 전략이고 손익은 보지 않는다.

   ```python
   def on_event(event, ctx):
       if event["type"] != "bar":
           return None
       symbol = str(event["symbol"])
       count = len(ctx.history(symbol, str(event["interval"])))
       return {symbol: {"position": count % 2}}
   ```
3. 같은 코드로 `preview_strategy` → 승인 → `start_strategy`.
   범위: quantity 1, max_position 1, daily_orders 40, daily_loss "300000", expires_at 지금+40분, on_loss "liquidate", mode "auto".
   결과의 `run_id`를 적어 둔다.
4. 30분쯤 뒤 `stop_strategy(run_id)` → `get_account`로 포지션이 0인지 확인(남았으면 정리).

## 장 뒤 (서버에서)
이 폴더를 커밋·push한 뒤 서버에서 `git pull`하고:
```
cd ~/pioneer-1st-6team-NFT/week07
docker compose -p nh-mcp --env-file .env -f deploy/compose.yaml exec -T mcp \
    python - <run_id> < ../week08/measure/measure_latency.py
```
출력(숫자만)을 Claude에 붙여 넣으면 발표 자료를 실측값으로 고친다.

## 출력 읽는 법
- 봉 마감 → 결정: 분 경계에서 전략이 목표를 돌려주기까지(실시간 봉 도착 + 격리 컨테이너 안 전략).
- 결정 → NH 응답: 아래 셋의 합. 전략 출력 바로 다음에 접수된 주문만 센다(멈출 때 정리 주문, 거부는 뺌).
  1. 실행기 준비: 그 종목의 걸린 주문을 정리하고 NH 계좌를 읽어 낼 수량을 정한다.
  2. 주문 전 검사: 잠금, 시세·계좌·주문 가능 수량 NH 조회, 위험 규칙과 승인 범위.
  3. NH 주문 API 왕복: 주문 행을 쓴 바로 뒤부터 NH 응답을 받기까지.
- 시각은 모두 같은 서버 시계다. 2와 1의 경계만 감사 로그의 ms 내림을 써서 1ms 안쪽 오차가 있다.
- 알 수 없다: 거래소 체결까지의 시간(시장에 달림), 서버 밖(NH 안) 처리와 네트워크의 나눔.
- 실행 기록은 실행마다 최근 500개, 감사 로그는 90일 남으므로 장이 끝난 뒤에 뽑아도 된다.
