# MCP 서버

LakePilot 에이전트가 쓰는 도구를 [MCP(Model Context Protocol)](https://modelcontextprotocol.io) 서버로 연다.
Claude Desktop, IDE 같은 MCP 클라이언트의 모델이 **같은 가드레일을 거쳐** Gold 계층을 조회할 수 있다.

```
MCP 클라이언트의 모델 ──(MCP, stdio)──> lakepilot.mcp_server ──> 가드레일 ──> DuckDB (읽기 전용)
                                              │
                                              └─> 감사 로그 (JSONL)
```

## 실행

```bash
make data    # 샘플 레이크하우스 만들기 (data/lakehouse.duckdb)
make mcp     # stdio 로 서버 실행, 감사 로그는 traces/mcp.jsonl
```

### Claude Desktop 설정 예시

`claude_desktop_config.json`에 추가한다 (경로는 자기 환경에 맞게 절대 경로로).

```json
{
  "mcpServers": {
    "lakepilot": {
      "command": "/path/to/python",
      "args": ["-m", "lakepilot.mcp_server",
               "--data", "/path/to/lakepilot/data/lakehouse.duckdb",
               "--audit", "/path/to/lakepilot/traces/mcp.jsonl"],
      "cwd": "/path/to/lakepilot"
    }
  }
}
```

## 도구

모두 읽기 전용이다 (`readOnlyHint: true`, `destructiveHint: false`).

| 도구 | 하는 일 |
|---|---|
| `list_tables` | Gold 테이블 목록(설명, grain)과 **데이터가 반영된 마지막 날짜** |
| `describe_table` | 테이블 하나의 컬럼별 의미와 타입 |
| `list_metrics` | 지표 정의서의 지표 목록과 신뢰도 |
| `get_metric` | 지표 하나의 계산 SQL, 신뢰도, 주의사항 |
| `run_sql` | 가드레일을 거친 읽기 전용 SQL 실행. 해당하면 **주의사항(caveats)**을 함께 돌려줌 |

에이전트에 있는 `final_answer`는 없다. MCP에서는 클라이언트의 모델이 답을 쓰기 때문이다.

## 설계에서 정한 것

**1. 가드레일은 서버에 있다.** 클라이언트가 어떤 모델이든, 어떤 프롬프트를 쓰든 SQL은 같은 검사를 거친다
(읽기 전용, Gold만, 개인정보 컬럼 금지, 파일·환경 함수 금지, 행 수 제한). DuckDB도 읽기 전용으로 열려 있어 이중 방어가 된다.

**2. 주의사항은 결과와 함께 간다.** 에이전트에서는 출력 검사가 답변에 주의사항을 붙였다. MCP에서는 답변을 서버가 쓰지 않으므로,
`run_sql`이 결과와 함께 주의사항을 돌려준다. 판단 규칙은 에이전트의 출력 검사와 같다 (SQL의 구조로 판단).

```json
{
  "columns": ["n"],
  "rows": [[2418]],
  "row_count": 1,
  "caveats": ["원천 시스템은 CANCELLED 주문을 나중에 DELETE 하고 ... (과소 추정) ..."]
}
```

비교 실험에서 출력 검사를 끄면 함정 질문 정확도가 76% → 67%로 떨어졌다. 이 프로젝트의 프롬프트를 본 적 없는 외부 클라이언트의 모델은
더 모를 것이므로, 주의사항을 결과에 붙이는 것이 가장 확실한 전달 방법이다.

**3. 막히면 이유를 돌려준다.** 에러를 던지지 않고 `{"error": ..., "violations": ...}`를 돌려준다. 에이전트 평가에서 모델이 이 메시지를
읽고 SQL을 스스로 고치는 것을 확인했다.

```json
{"error": "가드레일에 막혔습니다", "violations": "[pii_column] 개인정보 컬럼은 조회할 수 없습니다: email"}
```

**4. 모든 호출을 남긴다.** 감사 로그에 시간, 도구, 인자, 성공 여부, 막힌 이유, 행 수, 붙은 주의사항을 한 줄씩 쓴다.

```json
{"ts": "2026-12-04T10:12:03", "tool": "run_sql", "args": {"sql": "SELECT phone FROM ..."}, "ok": false,
 "elapsed_ms": 1.2, "blocked": ["pii_column"]}
```

## 테스트

`tests/test_mcp_server.py` (모델 호출 없음)

- 도구 목록과 읽기 전용 표시, 서버 안내문
- 카탈로그·지표 도구
- `run_sql`의 가드레일 (개인정보, 쓰기, Silver 접근, 파일 읽기 함수)
- 주의사항 전달 (모든 상태의 주문 수, 빌드되지 않은 날짜) 과 불필요한 주의사항이 붙지 않는 경우
- 감사 로그
- 실제 클라이언트가 실행하는 명령(`python -m lakepilot.mcp_server`)을 하위 프로세스로 띄워 stdio로 호출
