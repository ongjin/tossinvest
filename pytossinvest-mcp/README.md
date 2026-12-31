# pytossinvest-mcp

**LLM(Claude Desktop·Cursor 등)에게 토스증권 계좌를 *안전하게* 쥐여주는 비공식 MCP 서버.** [`pytossinvest`](../pytossinvest/) SDK 위에, **"AI 가 멋대로 내 계좌를 질러버리면?"** 을 클라이언트 신뢰가 아니라 **서버단 가드레일**로 막는 안전모델을 얹었습니다.

![python](https://img.shields.io/badge/python-3.12+-3776ab)
![license](https://img.shields.io/badge/license-Apache--2.0-d22128)
[![CI](https://github.com/ongjin/tossinvest/actions/workflows/ci.yml/badge.svg)](https://github.com/ongjin/tossinvest/actions/workflows/ci.yml)
![status](https://img.shields.io/badge/Toss%20API-available-2ea44f)
![unofficial](https://img.shields.io/badge/unofficial-%E2%9A%A0-9e9e9e)

> ⚠️ **비공식 MCP 서버** — 토스증권과 무관하며 상표/엔도르스먼트와도 무관합니다. **transport 는 기본 stdio**(Claude Desktop·Cursor 등 로컬 MCP 클라이언트용) — 원격 **http** 도 선택 가능(아래 [HTTP 원격 모드](#http-원격-모드-docker--redis)).
>
> 토스 Open API 는 WTS `설정 > Open API` 에서 키 발급 가능(한도·정책 변동 가능). **기본 모드 `paper`** 는 주문을 로컬 시뮬로 체결(실주문 0)하되 **시세는 실제로 읽으므로 API 키가 필요**합니다. 테스트 스위트는 완전 오프라인.

---

## 🔒 핵심 — 안전모델

이게 이 패키지의 존재 이유입니다. LLM 이 한 방에 YOLO 매매를 못 하도록 **3중 방어**:

### 1. 모드 게이트 — 기본값이 안전 (fail-closed)

| 모드 | 주문 | 동작 | 켜는 법 |
|---|:---:|---|---|
| `read_only` | ✗ | 읽기만, **주문 툴 아예 미등록** | `TOSSINVEST_MODE=read_only` |
| **`paper`** *(기본)* | ○ | 로컬 시뮬 포트폴리오 체결, **실주문 0** | (기본값) |
| `live` | ○ | 실주문 | `MODE=live` **+** `ALLOW_LIVE=1` |

`live` 는 `TOSSINVEST_MODE=live` **와** `TOSSINVEST_ALLOW_LIVE=1` 이 *둘 다* 있어야 켜집니다(이중 게이트). 모드만 바꿔선 아무 일도 안 일어납니다 — `allow_live` 없이 `mode=live` 면 서버가 시작 시 `ValueError` 로 거부.

### 2. 2단계 주문 — human-in-the-loop

`preview_order` 가 가드레일을 검사하고 예상 비용과 함께 **짧게 유효한 confirmation token**(기본 120초)을 발급. `place_order` 는 그 토큰 없이는 **거부**합니다. LLM 이 미리보기 없이 한 번에 체결할 수 없습니다. **정정(modify)도 같은 2단계** — `preview_modify`→`modify_order(confirmation_token)` 로, 정정 *후* notional 에 가드레일을 적용합니다(소액 주문을 낸 뒤 거액으로 정정하는 우회 차단).

> ⚠️ **live + 자동승인(auto-approve) 클라이언트 금지** — 2단계는 *사람이 각 호출을 승인*한다는 전제입니다. MCP 클라이언트가 툴 호출을 자동 승인하면 LLM 이 한 턴에 preview→place(또는 preview_modify→modify)를 연달아 호출해 사람이 못 낍니다. live 에선 각 툴 승인을 **수동**으로 두고, 추가 방어로 `LIVE_CONFIRM_MIN_DELAY_SEC`(아래 설정)로 미리보기→실행 사이 최소 간격을 강제하세요.

### 3. 가드레일 — paper·live 모두 적용

주문당/일일 누적 금액 상한(**통화별** — KRW/USD 분리) · 종목 allow/deny · **고액 확인 필수**(KRW 1억 / USD $100k↑) · **절대 상한 도달 시 거부**(KRW 30억 / USD $3M↑) · 장운영시간(live 전용).

> **불변식:** 체결·정정 경로(`paper.place` / `client.place_order` / `client.modify_order`)는 **반드시** `check_guardrails` 를 통과합니다. 일반·조건 주문과 정정 모두 미리보기에서 가드레일 통과 후에만 토큰을 발급합니다. 우회 경로가 없습니다.

---

## 설치 & 실행

```bash
uv sync --package pytossinvest-mcp --extra dev
```

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "tossinvest": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/toss",
               "--package", "pytossinvest-mcp", "pytossinvest-mcp"],
      "env": {
        "TOSSINVEST_MODE": "paper",
        "TOSSINVEST_CLIENT_ID": "...",
        "TOSSINVEST_CLIENT_SECRET": "..."
      }
    }
  }
}
```

직접 실행:

```bash
TOSSINVEST_MODE=paper TOSSINVEST_CLIENT_ID=... TOSSINVEST_CLIENT_SECRET=... \
  uv run --package pytossinvest-mcp pytossinvest-mcp
```

기본 `paper` 라 실주문은 0건 — 안심하고 *"삼성전자 10주 미리보기 해줘"* 부터 시켜보세요. 실거래로 가려면 `TOSSINVEST_MODE=live` **+** `TOSSINVEST_ALLOW_LIVE=1`.

---

## HTTP 원격 모드 (Docker + Redis)

로컬 stdio 대신 **Streamable-HTTP** 로 띄울 수 있습니다. `deploy/` 아래 Docker Compose 스택을 제공합니다 — 앱 인스턴스 1개 + Redis(AOF 활성화).

> **기본값은 stdio 그대로.** `TOSSINVEST_TRANSPORT` 를 설정하지 않으면 종전과 동일하게 stdio 로 동작합니다 — 기존 Claude Desktop 사용자는 아무 것도 바꿀 필요 없습니다.

### 빠른 시작

```bash
# remote http mode (single command, app + Redis)
cd deploy
cp .env.example .env   # then edit .env (set TOSSINVEST_AUTH_TOKEN, keys)
docker compose up --build
# → MCP Streamable-HTTP at http://localhost:8000/mcp  (Authorization: Bearer <token>)
```

> 서버에 저장소 소스를 두지 않고 **PyPI 배포본으로 이미지를 만들어 올리는 방법**도 있습니다. `deploy/remote.sh` 한 줄이 백업·빌드·사전 검사·교체·검증을 하고, 새 컨테이너가 검증을 통과하지 못하면 이전 것으로 되돌립니다. 절차는 [`docs/wiki/deploy.md`](../docs/wiki/deploy.md).

### 필수 사항

- **`TOSSINVEST_AUTH_TOKEN` 필수** — 이 값 없이는 http 모드로 서버가 부팅을 거부합니다. `.env.example` 을 `.env` 로 복사하고 충분히 긴 랜덤 값으로 설정하세요. **실제 `.env` 는 절대 커밋하지 마세요.**
- **MCP 엔드포인트**는 기본 `http://127.0.0.1:8000/mcp`입니다. 소스 Compose에서 호스트 바인딩을 바꾸려면 `TOSSINVEST_PUBLISH_HOST`를 지정하세요. 원격 접속에는 TLS 프록시를 권장합니다.
- **인증**: 모든 MCP 클라이언트 요청에 `Authorization: Bearer <token>` 헤더 필요. 헤더가 없거나 토큰이 틀리면 `401` 으로 거부합니다.

### 설정 변수 (HTTP 관련)

| 변수 | 기본값 | 의미 |
|---|---|---|
| `TRANSPORT` | `stdio` | `stdio` · `http` |
| `HTTP_HOST` | `127.0.0.1` | 바인드 주소 (컨테이너 내부에선 `0.0.0.0`) |
| `HTTP_PORT` | `8000` | 리슨 포트 |
| `AUTH_TOKEN` | 없음 | HTTP 필수. 공백 없는 출력 가능한 ASCII 문자열을 사용하세요. 중복 Authorization 헤더도 401로 거절합니다. |
| `STATE_BACKEND` | `memory` | `memory` · `redis` (http 모드에선 `redis` 권장) |
| `REDIS_URL` | — | `redis://...` (STATE_BACKEND=redis 시 필요). 같은 redis 를 쓰는 인스턴스끼리는 토스 액세스 토큰도 공유합니다(client secret 으로 암호화해 저장) |
| `HTTP_ALLOWED_HOSTS` | `[]` | JSON 리스트. 선택적 Host 핀닝(심화 방어). 비면 DNS-rebinding 보호 off(인증은 bearer). 예 `["mcp.example.com","mcp.example.com:*"]` |

> **Host 핀닝(`HTTP_ALLOWED_HOSTS`)은 선택입니다.** 기본은 DNS-rebinding 보호를 끄고 **bearer 토큰을 유일한 인증면**으로 둡니다(배포 호스트는 보통 리버스 프록시 뒤라 빌드 시점에 알 수 없음). 운영자가 자기 호스트를 알면 JSON 리스트로 핀닝해 심화 방어를 켤 수 있습니다 — 그 경우 목록에 없는 `Host` 헤더는 `421` 로 거부됩니다(`:*` 로 포트 와일드카드).

> **원격 자가호스팅 & 약관.** 이 스택은 **단일 테넌트** 전용입니다 — 본인 토스 자격증명(`CLIENT_ID`/`CLIENT_SECRET`)으로 본인 인프라에서만 돌리세요. `AUTH_TOKEN` 은 **MCP 엔드포인트 인증일 뿐**, 토스 자격증명이 아니며 Redis 에도 저장되지 않습니다(자격증명은 서버 env 로만 보관 — 브라우저/클라이언트 노출 금지). 토스 [오픈 API 서비스 이용 약관](https://home.tossinvest.com/ko/terms/v2?id=752)이 client_credentials 자격증명의 제3자 제공·공유를 제한하므로, 토큰을 남에게 넘기거나 다중 사용자에게 공유하지 마세요. 원격 노출에 따른 책임은 운영자에게 있으니 배포 전 최신 약관을 직접 확인하시기 바랍니다.

---

## 설정 (env, prefix `TOSSINVEST_`)

| 변수 | 기본값 | 의미 |
|---|---|---|
| `MODE` | `paper` | `read_only` · `paper` · `live` |
| `ALLOW_LIVE` | `0` | `live` 시작에 필수(이중 게이트). `1` 이어야 함 |
| `CLIENT_ID` / `CLIENT_SECRET` | — | 토스 Open API 자격증명 |
| `BASE_URL` | `https://openapi.tossinvest.com` | API 엔드포인트 |
| `ACCOUNT_SEQ` | (없음) | 계좌가 둘 이상일 때 조회·주문에 쓸 계좌. `get_accounts` 가 보여 주는 `accountSeq` 값. 비워 두면 첫 계좌 |
| `MAX_ORDER_AMOUNT` | `1000000` | 원화 주문당 상한 |
| `DAILY_ORDER_LIMIT` | `5000000` | 일일 누적 상한 (**KRW 심볼**) |
| `MAX_ORDER_AMOUNT_USD` | `1000` | 달러 주문당 상한 |
| `DAILY_ORDER_LIMIT_USD` | `5000` | 일일 누적 상한 (**USD 심볼**) |
| `ALLOW_SYMBOLS` | `[]` | JSON 리스트. 비면 전체 허용. 예 `["005930"]` |
| `DENY_SYMBOLS` | `[]` | JSON 리스트. allow 보다 먼저 검사 |
| `ENFORCE_MARKET_HOURS` | `1` | **live 전용** 장운영시간 게이트 |
| `LIVE_CONFIRM_MIN_DELAY_SEC` | `0` | **live 전용** preview→실행 최소 간격(초). `0`=off. 자동승인 클라이언트 방어로 `5` 권장 |
| `PAPER_STARTING_CASH` | `{"KRW":"10000000"}` | paper 시작 현금 (**통화별 JSON dict**). 예 `{"KRW":"10000000","USD":"7000"}`. 스칼라(`10000000`)는 `{"KRW": …}` 로 래핑 |
| `CONFIRMATION_TTL_SEC` | `120` | 확인 토큰 유효시간은 1~300초입니다. live에서는 최소 확인 지연보다 길어야 합니다. |
| `AUDIT_LOG_PATH` | `pytossinvest-mcp-audit.log` | 감사 로그(JSONL) 경로 |

> 돈 관련 필드(`MAX_ORDER_AMOUNT`·`DAILY_ORDER_LIMIT`·`MAX_ORDER_AMOUNT_USD`·`DAILY_ORDER_LIMIT_USD`)는 float 으로 주면 `TypeError` — 문자열/정수만(JSON/Decimal 안전). `PAPER_STARTING_CASH` 는 **통화별 JSON dict** 문자열(`{"KRW":"10000000","USD":"7000"}`) 또는 스칼라 정수/문자열(`10000000`, `{"KRW": …}` 로 자동 래핑). float·bool 은 거부.
>
> **통화 판정**: 시세 응답의 통화를 대문자로 정규화합니다. KRW·USD에 한도가 있으며, 다른 통화의 주문은 `unsupported-currency`로 거부합니다. 시세 조회가 실패하면 심볼 모양으로 판정 — 숫자로 시작하면 KRW(예 `005930`·`0101N0`), 그 외는 USD(예 `AAPL`·`BRK.B`)라 모르는 심볼은 작은 USD 한도에 걸립니다(FX 환산 없음 — 안전 한도가 환율/네트워크에 의존하지 않게).

---

## 24개 툴

입출력의 돈·수량은 **전부 문자열**(JSON/Decimal 안전). 툴 설명(description)에도 string-money / 2단계 주문 / live-only 제약이 명시돼 있어 LLM 이 올바르게 호출합니다.

### 읽기 (모든 모드에서 항상)

| 툴 | 시그니처 | 설명 |
|---|---|---|
| `get_accounts` | `()` | 계좌 목록. paper 면 합성 `PAPER` 계좌 반환 |
| `get_holdings` | `(symbol=None)` | `symbol`을 지정하면 해당 종목의 포지션만 반환합니다. paper 면 현금·실현손익·종목. **paper `cash`/`realizedPnl` 은 `{통화: 문자열}` dict(KRW/USD 분리), 종목 항목엔 `currency` 포함** |
| `get_buying_power` | `(currency=None)` | 현금 매수가능금액(미수 제외). 통화 생략 시 KRW·USD 둘 다. `read_only` 에서도 현금을 보는 경로. 총 예수금은 토스 API 에 없음 |
| `get_quote` | `(symbols: list)` | 최신가(최대 200종목). **단일 종목이면 호가+체결도 동봉** |
| `get_candles` | `(symbol, interval, count=100, before=None)` | OHLC 캔들. `interval` 은 `'1m'` 또는 `'1d'` |
| `get_stock_info` | `(symbols: list)` | 종목 기본정보(최대 200) |
| `get_market_info` | `(country='KR', base_currency=None, quote_currency=None)` | 시장 캘린더. 통화쌍 주면 환율 동봉 |
| `get_stock_trends` | `(symbol, kind, count=10, until=None)` | 국내 종목 일별 수급, 최신순. `kind`=investor(투자자별 순매수)·program(프로그램매매)·short_selling(공매도)·credit(신용)·lending(대차). 과거는 `until=nextUntil` |
| `get_rankings` | `(type, market_country, duration='1d', exclude_investment_caution=False, count=20)` | 거래대금·거래량·상승·하락·토스 거래 순위. 기본 20개(API 기본 100은 컨텍스트가 커서) |
| `get_market_indicators` | `(symbols)` | 코스피·코스닥(포인트)과 국채 2·3·5·10·20·30년 금리(%) 현재값 |
| `get_indicator_history` | `(symbol, view, interval, count=None, before=None, until=None)` | `view=candles` 지표 캔들(1m·1d, `before`), `view=investor_trading` 코스피·코스닥 투자자별 매매대금(1d·1w·1mo·1y, `until`). 다른 view 의 커서를 넣으면 거부 |
| `list_orders` | `(status='OPEN', symbol=None, cursor=None)` | `OPEN`(미체결, 한 번에 전부) 또는 `CLOSED`(체결·취소, 페이지 단위 — 응답의 `nextCursor` 를 `cursor` 로 넘김). paper는 즉시체결이므로 `OPEN`은 빈 목록, `CLOSED`는 해당하는 체결 전체를 한 번에 반환합니다. |
| `get_order` | `(order_id)` | 주문 상세 |
| `list_conditional_orders` | `(status='OPEN', symbol=None, cursor=None)` | 조건주문 목록(`OPEN`=감시·주문중, `CLOSED`=완료·만료, 페이지 단위). 앱에서 만든 것도 포함. paper 는 빈 목록 |
| `get_conditional_order` | `(conditional_order_id)` | 조건주문 상세(조건별 상태, 발동돼 생긴 주문 id) |

> **시세 툴(`get_quote`·`get_candles`·`get_stock_info`·`get_market_info`)은 모드와 무관하게 항상 실제 client 를 씁니다** — 시세는 계좌와 무관하니까요. 계좌 읽기(`get_accounts`·`get_holdings`·`get_buying_power`·`list_orders`·`get_order`)만 paper 모드에서 시뮬로 라우팅됩니다.

### 쓰기 (`read_only` 외 = paper · live)

| 툴 | 시그니처 | 설명 |
|---|---|---|
| `get_order_readiness` | `(symbol, side='BUY', currency=None)` | 주문 전 매수여력·매도가능수량·수수료. 통화를 지정하면 그 통화를 쓰고, 생략하면 시세의 통화를 씁니다. 시세가 없거나 키 없는 paper에서는 종목 코드로 판정합니다. |
| `preview_order` | `(symbol, side, order_type, quantity=None, price=None, order_amount=None, time_in_force='DAY', confirm_high_value_order=False)` | **STEP 1/2.** 가드레일 검사 + 비용 추정 → `confirmationToken`. 주문 안 함 |
| `place_order` | `(confirmation_token)` | **STEP 2/2.** 토큰으로 체결. consume 직후·실행 전 일일 한도 재검사. 멱등(실패하면 같은 토큰 재시도 가능) |
| `preview_modify` | `(order_id, order_type, price=None, quantity=None, confirm_high_value_order=False)` | **정정 STEP 1/2** (**live 전용**). 원주문 조회 → 정정 후 notional 로 가드레일 검사 → `confirmationToken`. 정정 안 함 |
| `modify_order` | `(confirmation_token)` | **정정 2단계**. 새 주문 ID가 반환됩니다. 정정에는 브로커 멱등 키가 없으므로 타임아웃 후 주문 상태를 먼저 확인하세요. |
| `cancel_order` | `(order_id)` | 취소 (**live 전용**, 새 orderId 반환). 종목 거부·허용 목록 적용. 취소 전 원주문 상태를 감사 로그에 기록 |
| `preview_conditional_order` | `(symbol, type, quantity, order_type, expire_date, first_side, first_trigger_price, first_order_price=None, second_side=None, second_trigger_price=None, second_order_price=None, confirm_high_value_order=False)` | **조건주문 STEP 1/2** (**live 전용**). `type`=SINGLE/OCO/OTO. 가드레일 검사 후 토큰 발급 → `place_order` 로 등록. 금액은 SINGLE 한 조건·OCO 큰 쪽·OTO 합, **등록일 한도에서 전액 차감** |
| `preview_conditional_modify` | `(conditional_order_id, <위와 같음, symbol 없음>)` | **조건주문 정정 STEP 1/2** (**live 전용**). 전체 재설정 → `modify_order` 로 실행, 새 id 반환. 한도는 증감분만 |
| `cancel_conditional_order` | `(conditional_order_id)` | 조건주문 취소 (**live 전용**). 종목 거부·허용 목록 적용(앱에서 건 손절 보호). 한도 환급 없음 |

---

## 2단계 주문 흐름

```
preview_order(...) ──guardrails 통과──▶ confirmationToken (TTL 120s)
                                            │
place_order(confirmation_token) ────────────┘
   │  토큰 실행권 확보  ← 같은 토큰의 호출이 겹치면 confirmation-in-progress 로 거부
   │  consume(token)   ← 존재·만료 검증 (pop 안 함)
   │  가드레일 검사 → 일일 한도 예약 → 감사로그에 reserved 기록
   │  확인 토큰 만료 재검사 후 실행 (paper 체결 / 실주문)
   │  성공 시 commit → 토큰 소비
   └─ 실패 시 토큰 유지. 첫 시도의 확정 거절만 예약 해제
```

**신규 주문 재시도**에는 같은 토큰을 써야 같은 `clientOrderId`가 전달됩니다. 성공하면 토큰을 소비합니다. 체결 결과를 확인하지 못한 상태에서 새로 미리보기를 하면 별도 주문이 될 수 있습니다.

응답이 끊긴 뒤 `invalid-confirmation`이 나오면 이전 요청이 성공해 토큰이 이미 소진됐을 수 있습니다. 주문 ID가 빠진 응답도 접수 여부를 알 수 없습니다. 새 미리보기를 만들기 전에 `list_orders` 또는 `list_conditional_orders`에서 확인하세요.

**시장가 수량 주문**은 확인 시 다시 시세를 조회해 한도를 검사합니다. 예를 들어 미리보기 때 한 주에 7만 원이었더라도 실행 시 8만 원이면 8만 원을 예약합니다. 실제 체결가는 달라질 수 있습니다. 결과가 불명확한 시도의 예약보다 새 추정액이 높으면 `market-price-changed`로 중단합니다. 먼저 주문 목록을 확인하세요.

**정정**에서 미국 주식은 가격만 바꿀 수 있습니다. 수량은 생략하세요. 기존 수량은 한도 계산에 사용합니다. 국내 주식의 시장가 정정은 기존 지정가를 보내지 않습니다.

**실패했을 때 일일 한도 예약**은 체결이 확실히 안 된 경우에만 풀립니다(paper 의 실패, live 첫 시도의 4xx 거부). 타임아웃·5xx·`409 request-in-progress` 처럼 결과를 모르면 예약을 남겨 두고, 그 뒤의 재시도가 거부돼도 풀지 않습니다. 재시도가 성공하면 한 번만 셉니다. 정정은 늘어난 금액만 한도에 더합니다. 주문을 줄이거나 취소해도 그날 한도는 돌려받지 않습니다.

신규 주문의 같은 토큰 재시도는 preview 후 **9분 30초 안에만 전송**됩니다. 토스가 `clientOrderId` 를 10분만 기억하므로, 레이트리밋 대기로 그보다 늦어진 재전송은 새 주문이 되기 때문입니다. 시한을 넘기면 보내지 않고 `send-deadline-exceeded` 로 끝나며, 다시 주문하기 전에 주문 목록을 확인하라고 안내합니다.

같은 토큰으로 두 요청을 동시에 보내면 하나만 실행됩니다. 일일 한도 예약과 모의 체결은 메모리에서는 락으로, Redis에서는 `WATCH/MULTI` 트랜잭션으로 보호합니다.

예약은 주문을 보내기 **전에** 감사로그에 먼저 남깁니다. 그래서 결과를 받지 못했거나 서버가 호출 도중 죽은 주문도 재시작 뒤 한도에 그대로 잡힙니다. 반대로 주문이 나간 뒤 기록에 실패하면 오류로 끝내지 않고 결과에 `warning` 을 붙여 돌려줍니다(오류로 보이면 같은 주문을 한 번 더 내게 되므로).

> **일일 한도 재검사.** `place_order`는 실행 전에 금액을 예약하면서 일일 누적을 원자적으로 검사합니다. 동시에 여러 토큰을 실행해도 먼저 잡힌 예약이 한도에 반영됩니다.
>
> **정정(modify)도 같은 토큰 게이트**: `preview_modify` 가 원주문을 조회해 정정 후 주문을 만들고 가드레일을 통과한 뒤 토큰을 발급, `modify_order(confirmation_token)` 가 실행합니다. 정정은 *기존 주문 금액의 변경*이라 일일 누적엔 증가분(`max(0, new−old)`)만 가산하고, 주문당·고액·하드실링 게이트는 정정 후 notional 전액에 적용됩니다.

> notional(주문금액) 계산 우선순위: `order_amount` → `price × quantity` → `ref_price × quantity`(MARKET 추정가). 셋 다 불가능하면 `insufficient-order-params`, `order_amount` 를 `price`/`quantity` 와 **함께** 주면 `invalid-order-params` 로 거부합니다. `quantity`·`price`·`order_amount` 가 **0 이하면** `invalid-order-value`(음수 notional 이 상한을 통과하던 구멍 차단).

---

## 가드레일 (검사 순서)

`build_spec` 이 먼저 **비양수 값**(`quantity`·`price`·`order_amount` ≤ 0)을 `invalid-order-value` 로 거부합니다. 그다음 `check_guardrails` 가 아래 **순서대로** 검사합니다(순서가 동작의 일부 — 상한은 크게 두고 고액/한도가 먼저 터지게):

1. **deny 심볼** → `symbol-denied`
2. **allow 심볼**(allow 리스트가 있는데 없으면) → `symbol-not-allowed`
3. **절대 상한 이상**이면 확인 여부와 무관하게 `max-order-exceeded`로 거절합니다. 원화 30억 원, 달러 300만 달러가 기준입니다.
4. **고액 + 미확인** → `confirm-high-value-required` *(KRW `>= 1억` / USD `>= $100k`, `confirm_high_value_order=true` 필요)*
5. **주문당 상한 초과** → `order-amount-cap` *(통화별: `MAX_ORDER_AMOUNT` / `MAX_ORDER_AMOUNT_USD`)*
6. **일일 누적 상한 초과** → `daily-limit` *(통화별 버킷: `DAILY_ORDER_LIMIT` / `DAILY_ORDER_LIMIT_USD`)*
7. **장 마감**(live + `enforce_market_hours` 일 때만) → `market-closed`

> **심볼 정규화**: deny/allow 비교 전 심볼을 **NFKC 정규화 + 공백·제어문자 제거 + 대문자화**합니다 — `Ａ Ａ Ｐ Ｌ` 같은 전각/구분자 트릭으로 deny 리스트를 빠져나가지 못하게.

> 주문 한도는 시세 통화를 우선 적용하고 원화와 달러를 별도로 셉니다. 시세 통화가 없으면 숫자로 시작하는 종목은 KRW, 나머지는 USD로 봅니다. 일일 누계는 한국 날짜 기준입니다.

---

## 동작 메모 (이미 겪었거나 설계로 막은 것)

- **paper 현금은 통화별 버킷(KRW/USD 분리, FX 환산 없음)** — `place` 는 `spec.currency` 로 해당 버킷만 차감/입금합니다. 없는 통화로 BUY 시 `PaperError`. `PAPER_STARTING_CASH` 는 통화별 JSON dict(`{"KRW":"10000000","USD":"7000"}`)로 각 버킷을 초기화하며, 스칼라(`10000000`)는 KRW 버킷으로 자동 래핑됩니다. `get_holdings`(paper)의 `cash`·`realizedPnl` 은 `{"KRW": "...", "USD": "..."}` 형태의 통화별 dict 로 반환됩니다.
- **paper modify/cancel 은 live 전용** — paper 는 즉시체결 모델이라 정정/취소할 미체결 주문이 없습니다. paper 에선 `preview_modify`·`cancel_order` 가 `PaperError` 로 명확히 거부(실제 `409 already-filled` 미러링).
- **paper MARKET 무가격 체결 금지** — 체결 시점에 참조가(ref price)가 비면 가격 0 으로 조용히 체결되던 버그를 막았습니다. ref price 없으면 `PaperError`(토큰 살려둠 → 재시도 가능). US 금액주문은 `qty = order_amount / fill_price`(Decimal 나눗셈).
- **정규장**은 일반 live 주문·정정의 미리보기와 확인 시점에 모두 확인합니다. 미국은 한국 시각으로 자정이 지난 뒤에도 전 영업일 정규장이 열려 있을 수 있어 날짜와 시간대를 함께 비교합니다.
- **감사로그**에는 확인 토큰을 기록하지 않습니다. 메모리 모드는 소유자만 읽고 쓸 수 있는 JSONL 파일을 만들며, 재시작할 때 예약일 기준으로 오늘의 미해제 예약과 체결을 복원합니다. 파일을 삭제하면 누계가 복원되지 않습니다. Redis 모드는 감사 스트림과 별개로 일일 카운터를 유지합니다.
- **Redis 버전 전환** 시 기존 확인 토큰은 만료 처리됩니다. 진행하던 주문의 상태를 먼저 확인하세요. 새 토큰을 공유하려면 모드·API 주소·클라이언트 ID·계좌 설정이 일치해야 합니다. 계좌별로 Redis DB를 분리하세요. 같은 Redis를 쓰는 서버는 함께 교체해야 합니다. 모의 잔고의 기존 JSON은 첫 신규 체결 때 Redis 해시로 변환됩니다. 구버전으로 돌아가려면 먼저 [JSON 복구 절차](https://github.com/ongjin/tossinvest/blob/main/docs/wiki/deploy.md#redis-모의-거래-저장-형식)를 따르세요.

---

## 테스트

```bash
uv run --package pytossinvest-mcp --extra dev pytest pytossinvest-mcp/tests
```

`FakeClient` + paper 엔진으로 검증 — **라이브 키 불필요, 네트워크 0**. 무거운 로직(가드레일·토큰·paper·market_hours·audit)은 pure 모듈로 분리해 직접 단위테스트하고, `server.py` 는 모드별 **툴 등록 여부**만 검증합니다(MCP 트랜스포트 내부에 의존 안 함).

---

## 라이선스

**Apache-2.0** — 패키지 디렉터리의 [`LICENSE`](LICENSE) · [`NOTICE`](NOTICE) 참고. (의존하는 SDK [`pytossinvest`](../pytossinvest/) 는 MIT.)
