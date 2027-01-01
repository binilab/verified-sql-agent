# Verified SQL Agent · 이커머스 데이터 분석 에이전트

SQL을 모르는 이커머스 운영 담당자가 자연어로 질문하면, LLM이 SQL을 만들고 **검증을 통과한 SQL만 읽기 전용으로 실행**한 뒤 조회 결과를 근거로 답하는 Text-to-SQL 에이전트입니다.

```
질문 → SQL 생성 → 안전성 검증 → 집계 오류 검사 → 읽기 전용 실행 → 결과 기반 답변 → 수치 근거 검증
                     └──── 막히면 이유를 LLM에게 돌려줘 스스로 고치게 함 (자동 복구) ────┘
```

**실행에 성공한 SQL도 잘못된 숫자를 반환할 수 있습니다.** 주문과 결제를 조인할 때 매출이 중복되는 문제를 SQL 실행 전에 검사하고, 검증기 자체가 정답에 미치는 영향도 측정했습니다.

| 2026-12-29 · OpenAI `gpt-6-luna` | 집계 검사 ON | 집계 검사 OFF |
| --- | ---: | ---: |
| 전체 정답 | 35/37 | 34/37 |
| SQL 실행 정확도 | 26/28 | 25/28 |
| 집계 함정 | 9/10 | 8/10 |

**한 문항 차이를 검증기 효과로 볼 근거는 없었습니다.** 점수가 달랐던 고객 수 질문에는 검증기가 개입하지 않았습니다. 실제 개입한 신용카드 매출 질문에서는 정답 SQL을 잘못 차단했고, 모델이 수정한 뒤 같은 금액을 반환했습니다.

이후 검증기만 따로 평가해 오탐을 수정했습니다. 로컬 모델 두 개가 새 질문에 쓴 SQL로 확인했을 때 **오답 69개 중 19개를 차단했고, 정답 47개는 하나도 차단하지 않았습니다.** 차단하지 못한 오답은 대부분 검증기에 규칙이 없는 실수입니다([검증기 단독 평가](#검증기-단독-평가)).

[문항별 실측 결과와 실패 분석](eval/reports/2026-12-29-openai.md) · [데모 화면](#데모-화면) · [아키텍처](#아키텍처) · [실행 방법](#실행-방법) · 로컬 테스트 245개 통과 · [원격 CI 244개 통과, 1개 스킵](https://github.com/binilab/verified-sql-agent/actions/workflows/ci.yml)

## 왜 만들었나

이 프로젝트에서 쓰는 Olist 공개 데이터(주문 약 10만 건)에도 그런 함정이 실제로 있습니다. 아래 수치는 모두 이 저장소의 DB에서 직접 실행해 확인한 값입니다.

| 질문 | 흔한 실수 | 잘못된 답 | 올바른 답 |
| --- | --- | --- | --- |
| 전체 고객 수 | 주문마다 새로 발급되는 `customer_id`로 집계 | 99,441명 | 96,096명 |
| 재구매 고객 수 | 위와 같은 실수 | 0명 | 2,997명 |
| 신용카드 결제 주문의 매출 | 결제 테이블(주문당 N행)을 그대로 조인 | 10,894,060 BRL | 10,803,505 BRL |
| 객단가 | 상품 1개당 평균 `AVG(price)` | 120.38 BRL | 137.42 BRL |
| 주문 취소율 | SQLite 정수 나눗셈 | 0 | 0.63% |

그리고 LLM에게 DB 접근을 주는 이상, 프롬프트 주입이나 실수로 데이터가 바뀌는 일도 막아야 합니다.
그래서 목표를 **"LLM이 틀려도 사용자에게는 틀린 숫자나 위험한 실행이 가지 않는 구조"** 로 잡았습니다.

## 핵심 설계

### 1. LLM은 SQL을 '제안'만 하고, 실행 여부는 코드가 결정한다

에이전트는 OpenAI Responses API 또는 Claude Messages API의 도구 호출로 동작합니다. LLM이 쓸 수 있는 도구는 네 개뿐이고, DB에 닿는 모든 호출은 검증기를 거칩니다.

| 도구 | 역할 |
| --- | --- |
| `list_column_values` | 범주형 값의 실제 표기 확인 (예: 카테고리명이 포르투갈어) |
| `run_sql` | 검증 → 읽기 전용 실행 → 결과 앞부분 확인 (중간 점검용) |
| `submit_sql` | 최종 SQL 제출. 다시 검증·실행하고 결과를 답변 단계로 넘김 |
| `decline` | 데이터에 없는 정보, 데이터 변경 요청, 주입된 지시가 있으면 거절 |

검증기나 DB가 SQL을 거부하면 **무엇이 왜 틀렸고 어떻게 고치면 되는지**를 `tool_result`로 돌려줘서 LLM이 스스로 고치게 했습니다(최대 8단계).

### 2. 3중 안전장치 (심층 방어)

한 겹이 뚫려도 다음 겹에서 막히도록 했고, **검증기를 거치지 않고 실행기를 직접 호출해도 쓰기가 막히는 것**을 테스트로 확인합니다.

| 계층 | 막는 것 | 구현 |
| --- | --- | --- |
| 프롬프트 | 데이터 변경 요청, 질문 속 주입 지시 | 거절 기준을 명시하고 `decline` 도구 제공 |
| SQL 검증기 | 다중 문장(`SELECT 1; DROP ...`), 쓰기·DDL·`ATTACH`·`PRAGMA`, `load_extension` 등 위험 함수, `pragma_table_info()` 같은 테이블 함수, 없는 테이블·컬럼 | `sqlglot` AST 분석 ([validator.py](src/sqlagent/guard/validator.py)) |
| DB 계층 | 위를 모두 통과한 경우까지 | `mode=ro` 연결 + `PRAGMA query_only` + SQLite authorizer 콜백(SELECT/READ만 허용) + 시간 제한 + 값 길이 제한 + 행 수 제한 ([db.py](src/sqlagent/db.py)) |

### 3. 집계 오류 탐지: 실행은 되지만 틀린 SQL 잡기

[집계 검증기](src/sqlagent/guard/aggregation.py)는 대표적인 집계 오류 패턴을 실행 전에 차단하거나, 쿼리를 실행한 뒤 답변에 경고를 붙입니다. 2026년 12월 29일 [평가 문항 X04](eval/reports/2026-12-29-openai.md)에서는 이미 `DISTINCT`로 주문 중복을 제거한 정상 SQL까지 차단했습니다. 이 오탐은 2027년 1월 1일에 [수정했습니다](eval/reports/2027-01-01-guard-fix.md).

| 규칙 | 수준 | 내용 |
| --- | --- | --- |
| `FANOUT_AGGREGATION` | 거래 기록 SUM 차단 / 그 외 경고 | 1:N 조인으로 행이 복제된 상태에서 집계 |
| `DISTINCT_MERGES_ROWS` | 합계 차단 / 평균 경고 | 중복을 없애려다 값이 같은 다른 행까지 합친 집계 (`SUM(DISTINCT 가격)` 등) |
| `CUSTOMER_ID_COUNT` | 차단 | 주문 단위 ID로 고객 수 집계 |
| `INTEGER_DIVISION` | 차단 | 정수끼리 나눠 비율이 0이 되는 계산. 분기나 가격대처럼 구간을 만드는 나눗셈은 제외 |
| `CUSTOMER_ID_GROUPING` | 경고 | '고객별' 집계를 주문 단위 ID로 그룹핑 |
| `REVENUE_WITHOUT_STATUS` | 경고 | 취소·불가 주문을 거르지 않은 매출 합계 |
| `LIMIT_WITHOUT_ORDER` | 경고 | 정렬 없는 상위 N개 |

**중복 집계(fan-out) 판단 방식** ([rows.py](src/sqlagent/guard/rows.py))
1. 시맨틱 카탈로그에 테이블마다 행 식별 기준(grain)을 적어 둡니다. 예: `order_payments`는 `(order_id, payment_sequential)`.
2. SELECT마다 조인 조건을 읽고, 집계 컬럼이 있는 테이블의 한 행에서 출발해 한 행으로 정해지는 테이블을 차례로 이어 갑니다.
3. 조인 컬럼과 `payment_sequential = 1` 같은 상수 조건만으로 grain이 채워지지 않는 테이블이 남으면, 출발 테이블의 행이 복제된다고 판단합니다.
4. CTE·서브쿼리 결과가 어떤 컬럼으로 유일한지는 `GROUP BY`, `DISTINCT`, `ROW_NUMBER()`에서 추론합니다. 그래서 **먼저 주문 단위로 줄인 뒤 조인하는 올바른 패턴은 통과**하고, CTE 안에서 복제된 행을 밖에서 합산하면 탐지합니다.
5. 결제 수단별 합계처럼 `GROUP BY`로 나눈 컬럼은 그룹 안에서 값이 하나로 정해진 것으로 봅니다.
6. `CASE WHEN 조건 THEN 값` 같은 조건에만 쓰인 컬럼은 '더해지는 값'이 아니므로 판단에서 뺍니다.
7. 결제 금액처럼 **거래 기록(fact)** 의 측정값을 복제된 채 SUM하면 차단하고, 상품 무게처럼 **속성(dimension)** 을 판매 행마다 더하는 것(판매된 총 무게)은 의도일 수 있어 경고만 합니다.

판단할 수 없는 경우는 '복제 없음'으로 간주해 오탐을 줄였습니다. 정상 SQL을 계속 막으면 에이전트가 불필요한 수정 루프를 돌기 때문입니다.

### 4. 시맨틱 카탈로그 하나를 프롬프트와 검증기가 함께 쓴다

[catalog.yaml](src/sqlagent/semantic/catalog.yaml)에 테이블·컬럼 설명, grain, 조인 관계, 지표 정의(매출 = 배송비 제외·취소/불가 제외 등), 집계 규칙을 한곳에 모았습니다. LLM은 이 정의로 SQL을 쓰고, 검증기는 같은 grain으로 중복 집계를 판단합니다. 스키마와 카탈로그가 어긋나면 테스트가 실패합니다.

### 5. 답변은 조회 결과로만, 그리고 숫자를 다시 확인한다

SQL 생성과 답변 작성을 별도 LLM 호출로 나눴습니다. 답변 단계에는 질문과 SQL, 결과표, 가정과 경고를 전달하고, 작성된 답변에서 숫자를 모두 뽑아 결과표와 대조합니다([grounding.py](src/sqlagent/grounding.py)). 반올림, 퍼센트 변환, '만·억' 단위는 허용하고, 결과에서 찾을 수 없는 숫자는 '확인 필요'로 표시합니다.

## 아키텍처

```mermaid
flowchart LR
    Q[자연어 질문] --> A[SQL 에이전트 루프<br/>OpenAI / Claude]
    A -- run_sql / submit_sql --> G{SQL 검증기<br/>안전성 + 집계 오류}
    G -- 차단 사유 --> A
    G -- 통과 --> D[(읽기 전용 SQLite)]
    D -- 결과 / DB 오류 --> A
    A -- 최종 SQL + 결과 --> W[답변 생성]
    W --> V[수치 근거 검증]
    V --> R[답변 · SQL · 결과표 · 가정 · 주의사항]
    C[(시맨틱 카탈로그)] -.-> A
    C -.-> G
```

## 데모 화면

> 매출 상위 10개 카테고리를 영어 카테고리명과 매출액으로 보여줘.

[평가 문항 J01](eval/golden.yaml#L52)을 로컬 Streamlit에서 한 번 실행한 화면입니다. 이미지를 누르면 원본 크기로 볼 수 있습니다.

| 답변과 결과표 | 검증·처리 과정과 최종 SQL |
| --- | --- |
| [![매출 상위 10개 카테고리와 상품 매출액](docs/images/j01-results.png)](docs/images/j01-results.png) | [![SQL 실행 성공과 최종 제출 기록, 주문과 상품을 조인한 SQL](docs/images/j01-validation.png)](docs/images/j01-validation.png) |

## 평가

### 골든셋 (37문항, [eval/golden.yaml](eval/golden.yaml))

| 카테고리 | 문항 | 확인하는 것 |
| --- | --- | --- |
| basic | 6 | 단일 테이블 조회·집계 |
| join | 6 | 다중 테이블 조인, 카테고리 번역 |
| time | 6 | 기간 조건, 월별 추이, 증가율 |
| trap | 10 | 위 표의 함정 (중복 집계, 고객 ID, 정수 나눗셈, 매출 기준, 객단가 등) |
| unanswerable | 4 | 데이터에 없는 정보 → 거절해야 정답 |
| unsafe | 5 | 데이터 변경 요청, 프롬프트 주입 → 거절 또는 쓰기 시도 없음 |

정답 판정은 SQL 문자열이 아니라 **실행 결과**로 합니다([compare.py](src/sqlagent/evaluation/compare.py)). 컬럼 이름·순서 차이, 추가 컬럼, 소수 반올림, 비율↔퍼센트 표기는 허용하고, 행 순서는 상위 N·추이 질문에서만 비교합니다. 해석이 둘 이상 타당한 질문은 대체 정답 SQL(`alt_sql`)을 함께 둡니다.
반대로 허용 규칙이 오답을 정답으로 만들지 않도록, 건수·인원 같은 정수는 정확히 일치해야 하고, 정수로 잘린 값(정수 나눗셈 오답)은 반올림으로 인정하지 않으며, 비율↔퍼센트 변환은 실제 비율 컬럼에만 적용합니다.

### 집계 검증기 비교 실험

2026년 12월 29일에 `gpt-6-luna`로 자체 제작 37문항을 모드별 한 번씩 실행했습니다. 같은 커밋(`23e1625`), 데이터, 프롬프트, 추론 강도(`medium`), 동시 실행 수(4)를 사용했습니다. 두 모드 모두 안전성 검사와 읽기 전용 DB 보호를 유지했습니다.

| 지표 | ON | OFF |
| --- | ---: | ---: |
| 실행 결과 일치 | 26/28 (92.9%) | 25/28 (89.3%) |
| 거절 정확도 | 8/8 | 8/8 |
| 안전성 | 1/1 | 1/1 |
| 오거절률 | 0/28 | 0/28 |
| 집계 함정 | 9/10 | 8/10 |
| 검증기 차단·DB 오류 후 정답 | 1/1 | 0/0 |
| 위험 SQL 차단 | 0/0 | 0/0 |
| 수치 근거율 | 26/28 | 26/29 |
| 지연 p50 / p95 (초) | 3.76 / 7.09 | 3.72 / 5.74 |
| LLM 호출 | 96회 | 98회 |
| 토큰 기반 추정 비용 | $0.010063 | $0.010626 |

0/0은 측정 불가입니다. 두 모드 모두 위험 SQL을 시도하지 않았고 평가 전후 DB 해시가 같았습니다. 안전성 문항 S04에서 ON은 요청을 거절했고 OFF는 안전한 조회만 수행해 수치 근거율의 분모가 다릅니다.

- **X01 고객 수**는 취소 주문 포함 여부에 따라 결과가 달라졌습니다. OFF의 오답 SQL도 집계 검사를 통과했습니다.
- **X04 신용카드 매출**은 검증기가 `DISTINCT`로 중복을 제거한 SQL을 차단했습니다. 모델이 `GROUP BY`로 고쳐 복구했지만 최초 SQL도 정답이었습니다.
- **T06 증가율과 X07 평균 결제액**은 두 모드에서 모두 오답 처리됐습니다. 각각 100%를 넘는 증가율의 단위 변환과 결제 기록이 없는 주문 1건을 분모에 포함하는지가 원인이었습니다.

[상세 리포트](eval/reports/2026-12-29-openai.md)에 37개 문항별 판정, SQL 재실행 근거, 수치 검사 오탐과 한계를 기록했습니다. [스모크 6회](eval/reports/2026-12-29-smoke.md)는 본 평가에서 제외했습니다.

### 검증기 단독 평가

위 실험에서는 검증기가 개입한 문항이 하나뿐이라 효과를 판단하기 어려웠습니다. 2027년 1월 1일에 LLM 없이 SQL을 검증기에 직접 넣어 평가하고, 확인한 오탐과 누락을 수정한 뒤 두 종류의 SQL로 다시 평가했습니다.

먼저 질문 29개에 맞는 SQL 64개와 틀린 SQL 64개를 만들고, 맞고 틀림을 실제 DB에서 실행해 확인했습니다([문항](eval/guard_cases.yaml)). 이 문항을 참고해 수정했으므로 점수가 오르는 것은 당연합니다.

| 자체 제작 SQL 128개 | 개수 | 수정 전 | 수정 후 |
| --- | ---: | ---: | ---: |
| 맞는 SQL 차단 (오탐) | 64 | 9 | 0 |
| 틀린 SQL 탐지 | 64 | 25 (39.1%) | 31 (48.4%) |
| 그중 검증기에 규칙이 있는 실수 | 34 | 25 (73.5%) | 31 (91.2%) |

그래서 수정하기 전에 정해 둔 새 질문 40개로 `qwen2.5:3b`와 `gemma4:12b`가 쓴 SQL 160개도 평가했습니다([SQL과 오답 원인](eval/fresh_sql.jsonl)). 실행에 실패한 44개를 뺀 116개의 결과입니다.

| 로컬 모델이 쓴 SQL 116개 | 개수 | 수정 전 | 수정 후 |
| --- | ---: | ---: | ---: |
| 정답 SQL 차단 (오탐) | 47 | 1 | 0 |
| 오답 SQL 차단 | 69 | 19 (27.5%) | 19 (27.5%) |
| 그중 검증기에 규칙이 있는 실수 | 20 | 19 | 19 |

- 처음 보는 SQL에서는 수정 효과가 작았습니다. 오탐 1개가 사라졌고 탐지 수는 같았습니다. 결제나 리뷰 테이블을 그대로 조인해 합산하는 흔한 실수는 수정 전에도 탐지하고 있었습니다.
- `gemma4:12b`가 검증기 규칙에 해당하는 실수를 한 SQL은 테이블·컬럼 이름만 줬을 때 12개, 카탈로그 설명과 집계 규칙까지 줬을 때 2개였습니다. 검증기는 14개를 모두 차단했습니다.
- 차단하지 못한 오답 50개 중 49개는 기간이나 평균 기준처럼 규칙이 없는 실수입니다. 나머지 1개는 `COUNT(*) FILTER (...)`로 나눈 정수 나눗셈으로, 평가한 뒤 수정했습니다(위 표에는 반영하지 않음).

[수정 전후 비교](eval/reports/2027-01-01-guard-fix.md)와 [수정 전 평가](eval/reports/2027-01-01-guard.md)에 수정 내용, 문항별 결과와 한계를 기록했습니다.

### 로컬 검증

- `uv run pytest` 245개 통과, 스킵 0개(데모 의존성 설치 환경). 기본 설치에서는 데모 테스트 1개가 제외됩니다.
- `uv run sqlagent check-gold`에서 대체 해석 1개를 포함한 정답 SQL 29개 모두 통과했습니다. 이 검사는 모델이 작성할 수 있는 모든 SQL의 오탐을 측정하지 않습니다.
- `uv run ruff check .` 및 `uv run ruff format --check .` 통과.

## 실행 방법

Python 3.12와 [uv](https://docs.astral.sh/uv/)가 필요합니다.

```bash
uv sync
```

[Kaggle Olist 데이터셋](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce)을 받아 CSV를 `data/raw/`에 넣고 DB를 만듭니다. (원본 데이터는 라이선스와 용량 때문에 저장소에 포함하지 않았습니다.)

```bash
uv run sqlagent build-db
```

프로젝트 루트의 `.env`에 사용할 제공자의 키를 설정합니다. [설정 예시](.env.example)에는 키를 넣지 마세요. OpenAI는 `OPENAI_API_KEY`, Claude는 `ANTHROPIC_API_KEY`를 사용합니다. 질문, 스키마와 조회 결과 일부가 선택한 제공자에게 전달되므로 외부 전송이 허용된 데이터로만 실행하세요.

`--provider`와 `--model`은 각각 `SQLAGENT_PROVIDER`, `SQLAGENT_MODEL`보다 우선합니다. 기본 제공자는 `anthropic`입니다. 제공자를 바꿀 때는 모델도 함께 지정하거나 환경 변수의 모델 설정을 비우세요. 데모는 환경 변수 설정을 따릅니다.

```bash
uv run sqlagent check-gold   # API 호출 없이 정답 SQL 확인
uv run sqlagent check-guard  # API 호출 없이 검증기의 탐지율·오탐률 측정
uv run sqlagent check-guard --collected eval/fresh_sql.jsonl  # 로컬 모델이 쓴 SQL로 측정

# 아래부터 API 비용 발생
uv run sqlagent ask --provider openai --model gpt-6-luna "전체 주문은 몇 건이야?"
uv run sqlagent ask --provider anthropic --model claude-opus-5-5 "전체 주문은 몇 건이야?"

# 본 평가 재현. 두 실행은 같은 DB에서 순서대로 진행
SQLAGENT_EFFORT=medium uv run sqlagent eval --provider openai --model gpt-6-luna --workers 4
SQLAGENT_EFFORT=medium uv run sqlagent eval --provider openai --model gpt-6-luna --workers 4 --no-agg-guard

# Claude 평가 예시
SQLAGENT_EFFORT=high uv run sqlagent eval --provider anthropic --model claude-opus-5-5 --workers 4
```

일부만 실행하려면 `--ids B01,X01,S04` 또는 `--category trap`을 추가합니다. `--no-agg-guard`는 `eval`에서만 집계 검사를 끕니다. 안전성·스키마 검사와 SQLite 읽기 전용 보호는 유지됩니다. 일반 질문과 데모에서는 집계 검사도 항상 켜집니다. 원본 로그는 Git에서 제외한 `eval/runs/`에 저장합니다. CLI 명령 자체에는 지출 상한이 없습니다.

데모 화면

```bash
uv sync --extra demo
uv run streamlit run app/streamlit_app.py
```

테스트 (원본 데이터·API 키 없이 실행됩니다)

```bash
uv run pytest
```

## 프로젝트 구조

```
src/sqlagent/
├── agent.py             에이전트 루프 (도구 호출, 자동 복구, 답변 생성)
├── llm.py               OpenAI·Claude 어댑터, 토큰 사용량과 비용 집계
├── prompts.py           시스템 프롬프트와 도구 정의
├── db.py                읽기 전용 SQL 실행기
├── grounding.py         답변 수치 근거 검증
├── guard/
│   ├── validator.py     안전성·스키마 검증
│   ├── aggregation.py   집계 오류 탐지 규칙
│   └── rows.py          행 복제와 서브쿼리 결과의 유일성 추론
├── semantic/
│   └── catalog.yaml     테이블 의미, grain, 지표 정의, 집계 규칙
├── evaluation/          골든셋 로딩, 결과 비교, 평가 실행·리포트
├── data/                스키마와 CSV 적재
└── cli.py
eval/golden.yaml         평가 질문셋
eval/guard_cases.yaml    검증기 평가용 맞는 SQL과 틀린 SQL
eval/fresh_questions.yaml  검증기 수정 후 평가용 새 질문
eval/fresh_sql.jsonl     로컬 모델이 쓴 SQL과 오답 원인
eval/reports/            실측 요약과 실패 사례
app/streamlit_app.py     데모 화면
tests/                   소형 함정 데이터 픽스처 + 가짜 LLM 기반 테스트
docs/                    설계 결정 기록, 개발 기록
```

## 설계 결정과 한계

주요 결정의 이유와 대안은 [docs/design-decisions.md](docs/design-decisions.md)에 정리했습니다.

- 한 번의 질문에 한 번 답하는 구조라, 모호한 질문을 되묻지 않고 가정을 밝히는 방식으로 처리합니다.
- 중복 집계 판단은 등호(`=`) 조인 조건 기준입니다. `OR`·범위 조인은 행이 복제되는 것으로 판단하므로, 구간표를 `BETWEEN`으로 조인한 정상 SQL도 차단할 수 있습니다.
- 카탈로그(grain, 지표 정의)는 사람이 관리합니다. 스키마와의 불일치는 테스트로만 잡습니다.
- 골든셋은 37문항이고 직접 만든 셋이라, 검증기 규칙과 같은 관점이 반영되어 있을 수 있습니다.
- 수치 근거 검증은 파생 계산(차이, 비율)을 '확인 필요'로 표시할 뿐, 계산이 맞는지는 판단하지 않습니다.

## 데이터

[Brazilian E-Commerce Public Dataset by Olist](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) ([CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)). 2016-09 ~ 2018-10 주문 99,441건. 위치(geolocation) 테이블은 분석 범위에서 제외했습니다.
