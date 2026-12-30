# Langfuse 운영 추출 지표

Langfuse는 운영 추출의 AI 호출·토큰·예상 비용·시간·오류를 확인하는 대시보드다. 기존 LangGraph 체크포인트·SQLite 장부를 대체하지 않는다.

## 처음 연결하기

1. [Langfuse Cloud](https://cloud.langfuse.com)에 가입하고 `Dispatch` 전용 프로젝트를 만든다. 프로젝트 리전을 기억한다.
2. 프로젝트 `Settings → API Keys`에서 API 키를 발급한다.
3. `members/myeongseok/.env`에 아래 값을 저장한다. 키는 채팅·코드·Git에 넣지 않는다.

```dotenv
LANGFUSE_ENABLED=true
LANGFUSE_PUBLIC_KEY=발급받은 Public Key
LANGFUSE_SECRET_KEY=발급받은 Secret Key
LANGFUSE_BASE_URL=https://cloud.langfuse.com
LANGFUSE_ENVIRONMENT=dispatch-local
```

`LANGFUSE_BASE_URL`은 해당 프로젝트 리전의 URL을 사용한다. EU는 `https://cloud.langfuse.com`, US는 `https://us.cloud.langfuse.com`, 일본은 `https://jp.cloud.langfuse.com`이다. 자체 호스팅은 호환되는 Langfuse v4.59 이상 URL을 사용한다. 로컬 호스트만 HTTP를 허용한다. 새 Cloud의 키 안내에서 Public Key 자리에 프로젝트 ID가 표시되면 그 값을 그대로 사용한다. 축약된 Secret Key의 가림 표시가 아닌 생성 직후의 전체 값을 복사한다.

저장소 루트 PowerShell에서 설치·인증을 확인한다.

```powershell
.\.venv\Scripts\python.exe -m pip install -r members/myeongseok/requirements-lock.txt
.\.venv\Scripts\python.exe -X utf8 -m members.myeongseok.tools.langfuse_check
```

회의 없는 연결 시험은 아래 명령으로 실행한다. `dispatch.connection_test`라는 가상 span 1건을 전송한 뒤 최대 3회 재조회한다. LLM·STT 호출이나 업무 등록은 하지 않는다. 인증 성공과 지표 저장 성공을 구분해서 출력하며, 지표가 아직 보이지 않으면 성공이라고 표시하지 않는다. 송신과 조회 반영 사이에 지연이 있을 수 있다. 이 경우 `--smoke`를 다시 실행해 기록을 늘리지 않고, `--verify`로 같은 지표를 다시 조회한다. 마지막 시험 식별자·시각만 Git 제외 `data/runtime/langfuse_smoke.json`에 보관한다.

```powershell
.\.venv\Scripts\python.exe -X utf8 -m members.myeongseok.tools.langfuse_check --smoke
.\.venv\Scripts\python.exe -X utf8 -m members.myeongseok.tools.langfuse_check --verify
```

이미 켜진 Slack 서버는 이전 설정을 사용한다. 처리 중 작업이 없는 것을 확인한 뒤 서버를 재시작해야 새 설정을 읽는다. `Start_Dispatch.cmd`는 정상 실행 중인 서버를 재사용하므로 버튼만 다시 누르면 설정이 바뀌지는 않는다. 재시작 이후 승인한 새 분석부터 관측한다.

## 대시보드에서 볼 지표

프로젝트의 Tracing/Observations에서 `environment=dispatch-local`, 이름 `dispatch.extraction`을 확인한다. 날짜 범위는 새 분석을 실행한 시각에 맞춘다.

| 이름 | 측정 범위 |
|---|---|
| `dispatch.extraction` | 운영 추출 그래프 1회 실행의 시간·오류 |
| `step.load` | Drive 원본 읽기·입력 확인 |
| `step.extract` | 예산 예약·기존 응답 확인·AI 호출·응답 보존 |
| `openai.extract` | 실제 추출 호출 시간, 모델, 입력/출력 토큰, 예상 비용 |
| `step.validate` | 형식·원문 근거·담당자·날짜 검사, 검증 통과한 항목 개수 |
| `step.save` | 검증 결과 저장·사람 검토 대기 전환 |

`openai.extract`의 Usage/Cost에서 입력·출력 토큰과 비용을 보고, Latency에서 호출 시간을 비교한다. 캐시 토큰은 metadata의 `cached_input_tokens`로 별도 확인한다. 총 입력 토큰에 포함된 값이므로 추가 합산하지 않는다. 비용은 기존 코드의 고정 요율로 계산한 **추정 USD**이며 청구서가 아니다. 모델 호출 응답을 받지 못한 경우 토큰·비용을 알 수 없으므로 0원으로 단정하지 않는다.

ERROR와 오류 종류로 호출 실패·검증 실패를 구분한다. `step.validate`의 항목 개수는 형식·근거 검사를 통과한 개수이며 정답률·사람 승인률이 아니다. 루트 성공은 추출 그래프 완료이지 Notion·Calendar 등록 완료가 아니다.

## 전송 범위와 실패 처리

- 이름·파일명·회의 제목·전사본·프롬프트·추출 본문·API 키·Slack 사용자 ID·예외 메시지·스택은 보내지 않는다. 접수 식별자는 해시로 바꾼다.
- OpenAI 자동 래퍼나 LangChain 콜백을 사용하지 않고 전용 OTel provider에 수동 지표만 기록한다.
- 새 운영 추출만 관측한다. 과거 실행·동결 평가 결과를 소급 전송하거나 다시 실행하지 않는다.
- 저장된 AI 응답을 재사용할 때 새 generation이나 중복 토큰·비용을 만들지 않는다. 재개 실행의 루트 span은 별도 생길 수 있다.
- 설정 누락·SDK 초기화·지표 기록·종료 실패는 안전한 경고만 남긴다. 관측 장애 때문에 업무를 실패시키거나 LLM을 재호출하지 않는다. SDK는 지표를 백그라운드로 전송하므로 전송 실패 시 일부 기록이 유실될 수 있다.
- `LANGFUSE_ENABLED=false`이면 클라이언트를 만들지 않고 전송하지 않는다. 키는 `.env`에서만 읽고 환경 변수의 키를 대신 쓰지 않는다.
- 음성 전사·사람 검토 대기·Notion/Calendar 등록·DM까지의 전체 처리 시간과 승인률, 평가 정답률은 이번 관측에 포함하지 않는다. 로컬 GPU 비용도 LLM 비용에 합치지 않는다.

SDK는 `langfuse==5.4.0`을 사용한다. Langfuse 사용량·보관 한도는 가입한 요금제를 확인한다. 지표 확인을 위해 추가 LLM 평가를 자동 실행하지 않는다.

공식 자료: [시작하기](https://langfuse.com/docs/observability/get-started), [수동 계측](https://langfuse.com/docs/observability/sdk/instrumentation), [Python SDK](https://python.reference.langfuse.com/langfuse), [Observations API v2 조회](https://langfuse.com/docs/api-and-data-platform/features/query-via-sdk), [SDK 호환성](https://langfuse.com/self-hosting/upgrade/versioning).
