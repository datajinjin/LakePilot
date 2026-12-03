# LakePilot

데이터 플랫폼에 자연어로 질문하면 SQL을 만들어 실행하고, 근거와 주의사항을 함께 답하는 AI 에이전트입니다.
정확도·안전성·비용을 숫자로 측정하는 평가를 기능보다 먼저 만듭니다.

> 🚧 1단계 구현 중입니다. 설계: [docs/design.md](docs/design.md)

## 지금 동작하는 것

| 구성 요소 | 상태 |
|---|---|
| 샘플 레이크하우스 (DuckDB 파일 하나) | ✅ |
| 지표 정의서 (commercelake에서 복사, 원본 커밋 고정) | ✅ |
| 실행 백엔드 (DuckDB, 읽기 전용, 시간 제한) | ✅ |
| 가드레일 | ⬜ |
| 평가 세트와 채점기 | ⬜ |
| 에이전트 루프, 실행 기록 | ⬜ |
| MCP 서버 | ⬜ |

## 실행

```bash
make install   # 의존성 설치
make data      # data/lakehouse.duckdb, data/truth.json 생성 (1초 이내)
make test
```

다른 저장소나 Docker 없이 실행됩니다.

## 샘플 데이터

2026-10-01 ~ 2026-11-30 두 달 동안의 이커머스 주문 약 5,000건을 시드 고정으로 생성합니다.

- 테이블 구조는 [commercelake](https://github.com/datajinjin/commercelake) Gold 계층과 **컬럼 이름과 순서까지 같습니다.**
  테스트가 `semantic/tables.yaml`과 대조해 확인합니다.
- Gold를 만드는 SQL은 commercelake `spark/gold/build_gold.py`를 DuckDB로 옮긴 것입니다.
  그래서 같은 SQL(`lakehouse.gold.fact_orders` 형식)이 DuckDB와 Trino 양쪽에서 돕니다.
- 분석할 때 실제로 문제가 되는 원천 동작을 일부러 넣었습니다: 취소 주문의 사후 삭제, 환불, 결제 실패,
  상품 가격 변경.
- Gold로는 알 수 없는 참값(삭제 전 실제 취소 건수와 환불 금액)은 `data/truth.json`에 따로 저장합니다.
  평가에서 "취소율이 과소 추정"이라는 함정을 채점할 때 씁니다.

## 지표 정의서

`semantic/`은 commercelake의 지표 정의서 복사본입니다. 원본 커밋은 `semantic/SOURCE.yaml`에 있습니다.
지표 10개의 SQL이 샘플 레이크하우스에서 모두 실행되는지 테스트로 확인합니다.
