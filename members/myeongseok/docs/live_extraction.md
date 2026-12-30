# Drive 전사본 AI 추출과 Slack 결과 확인

## 현재 동작

Slack 업로드 → 회의정보 입력·보관 및 분석 시작 승인 → Drive 보관 → AI 추출 → 검증 → Slack 결과 안내 → 결과 상세 열람.

기존 OpenAI·Slack·Google 설정으로 서버를 시작하면 보관 완료한 접수를 자동 처리합니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.slack_server --port 8000
```

접수 메시지 스레드의 `추출 결과 보기`를 누르면 담당자·기한·확정 여부와 근거를 확인합니다.
내용이 많으면 페이지로 나눠 보여줍니다. 회의정보의 참석자·결정권자·연결된 수행 후보·승인자, 업로더 또는 관리자만 상세를 열 수 있습니다.
명단 밖 수행 후보는 연결된 담당자로 자동 배정하지 않습니다. 동명이인이 있으면 이름을 구분하기 전 분석을 중단합니다.

이 단계의 `WAITING_REVIEW`는 검증된 초안의 검토 대기 상태입니다. [항목별 검토·최종 승인](human_review.md) 화면을 연결했으며, Notion·Calendar 등록은 아직 연결하지 않았습니다.

## 코드와 저장

| 파일 | 역할 |
|---|---|
| `src/extraction_store.py` | 추출 선점·호출 시작·응답·검토 대기 및 안내 상태를 SQLite에 보존 |
| `src/live_extraction.py` | Drive 원본 읽기 → 비용 예약 → LLM → 검증 → 결과 저장 LangGraph |
| `src/live_prompt.txt` | 운영 입력의 참석자·불참 수행 후보·결정권자를 구분하는 프롬프트 |
| `src/extraction_worker.py` | 실제 추출 실행과 Slack 안내를 별도 처리 |
| `src/extraction_ui.py` | 요약·상세·근거·페이지 UI. 업무 등록 버튼 없음 |

`data/control.sqlite3`와 `data/live_checkpoints.sqlite3`에 결과·실행 상태·체크포인트를 저장합니다. 체크포인트에는 분석 입력도 포함되므로 Git·로그에 올리지 않습니다.
평가용 P1·P2 코드·프롬프트·결과 파일과는 분리하며, 운영 결과를 평가 결과로 제출하지 않습니다.

## 호출·검증·재시작 규칙

- `gpt-6-luna`, Responses 구조화 출력, medium, 출력 최대 8,000토큰, timeout 90초, SDK 재시도 0, store=false.
- 프로젝트별 한국 날짜 기준 기본 하루 $1, 호출 전 최대 예상액 $0.216 예약. 응답 사용량으로 정산하며 미확인 비용은 예약 유지.
- 보관 단계는 UTF-8 .txt/.md 최대 5MB지만, 현재 AI 입력은 회의정보 포함 JSON 600KB 이하입니다. 초과 시 호출·자동 분할 없이 중단합니다.
- Drive 원본의 폴더·접수 ID·체크섬과 다운로드한 바이트를 확인합니다. 보관 후 변경된 파일은 분석하지 않습니다.
- 스키마·연결된 담당자·회의 기준 날짜·근거의 원문 일치·응답 완료·사용량을 검증합니다. 검증 실패 결과는 Slack 정상 결과 화면에 노출하지 않습니다.
- 접수별 LLM 호출은 최대 1회. 호출 시작을 DB에 기록한 뒤 요청합니다. 호출 중 종료·네트워크 오류 등 결과 불명확 시 `MANUAL_REQUIRED`로 남기며 자동 재호출하지 않습니다.
- 응답을 DB에 저장한 뒤 종료됐다면 저장된 응답과 영속 체크포인트로 검증·저장을 재개하며 LLM은 다시 호출하지 않습니다.
- 호출 전 Drive 일시 오류는 최초 포함 최대 4회. 결과 안내 실패도 최초 포함 최대 4회이며 추출은 반복하지 않습니다.
- 단일 PC·서버 워커 범위입니다. 메시지 전송 후 DB 기록 전에 종료되면 안내가 중복될 수 있습니다.
- 결과 상세에서 지정된 승인자가 항목별 검토와 최종 승인을 진행합니다. 자동 승인이나 업무 등록은 없습니다.

## 실제 확인 (2026-12-23)

- 앞서 승인·보관한 가상 전사본으로 실제 요청 1회 성공.
- 할 일 1개 / 결정 0개 / 미결 0개, 검증 통과 및 Slack 결과 안내 전송 확인.
- 입력 1,199토큰 / 출력 165토큰 / 기록 비용 $0.0002024.
- 자동 검사 99개 통과. Slack 결과창의 실제 버튼 클릭·페이지 이동은 사용자 화면 확인 단계입니다.

공식 문서:

- https://developers.openai.com/api/docs/guides/structured-outputs
- https://developers.openai.com/api/docs/models/gpt-6-luna
- https://developers.openai.com/api/docs/pricing
- https://docs.langchain.com/oss/python/langgraph/persistence
- https://developers.google.com/workspace/drive/api/guides/manage-downloads
- https://docs.slack.dev/reference/methods/views.update/
