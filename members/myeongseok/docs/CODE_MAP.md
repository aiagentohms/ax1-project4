# 코드 지도와 읽는 순서

## 전체 흐름

```mermaid
flowchart TD
    A[Slack 또는 Drive 파일] --> B[회의정보·처리 승인]
    B --> C[Drive 원본 보관]
    C --> D{음성인가}
    D -->|예| E[로컬 전사·사람의 화자 확인]
    D -->|아니오| F[AI 업무 추출]
    E --> F
    F --> G[근거·형식·명단·날짜 검증]
    G --> H[사람의 항목 검토·최종 결정]
    H -->|승인| I[Notion·Calendar 등록]
    H -->|거절| J[업무 등록 없이 종료]
    I --> K[본인 DM·업무 후속 관리]
    I -->|부분 실패| L[역순 보상 또는 수동 확인]
```

## 읽는 순서

1. **실행**: `Start_Dispatch.cmd` → `tools/launch_dispatch.py`. 서비스 준비·중복 방지·공개 연결을 확인합니다. `Check_Dispatch.cmd` → `tools/check_dispatch.py`는 읽기 전용 진단입니다.
2. **입구**: `src/slack_server.py`. 서명 검증·화면 요청·입력/승인 업무 워커가 연결되는 지점입니다. 느린 입력 처리가 다른 승인 업무를 막지 않도록 분리했습니다.
3. **파일과 전사**: `slack_intake.py` → `drive_worker.py` → `audio_worker.py`. 승인·보관·음성 작업·화자 확인 후 전사본을 연결합니다.
4. **추출**: `live_extraction.py` → `evidence_sources.py`. AI는 근거 번호를 선택하고 코드는 원문을 복사합니다. 검증 전 결과를 외부 등록하지 않습니다.
5. **사람 결정과 등록**: `review_store.py` → `review_worker.py` → `registration_worker.py`. 승인·거절을 영속 저장하고 부분 실패를 보상합니다.
6. **후속**: `followup_store.py` → `followup_worker.py`와 `test_dm.py`. 확인·이의·승인자 변경 처리와 본인 전용 알림입니다.

## 파일 이름 규칙

| 접미사 | 의미 |
|---|---|
| `*_store.py` | SQLite 상태·승인·선점·재시도 장부 |
| `*_worker.py` | 승인된 작업 실행·실패 처리·알림 |
| `*_ui.py` | Slack 화면·입력 파싱 |
| `*_api.py` | 실제 외부 API 또는 로컬 전사 API |
| `*_setup.py` | 계정 연결·초기 설정 |

## 영역별 파일

| 영역 | 주요 파일 |
|---|---|
| 설정·공통 | `slack_config.py`, `service_config.py`, `control.py`, `worker_runtime.py` |
| Slack 접수 | `slack_api.py`, `slack_intake.py`, `slack_ui.py`, `slack_server.py` |
| Drive | `drive_api.py`, `archive_store.py`, `drive_worker.py`, `drive_watch.py` |
| 음성 | `audio_config.py`, `audio_transfer.py`, `speech_api.py`, `audio_store.py`, `audio_ui.py`, `audio_worker.py` |
| 추출 | `live_extraction.py`, `live_prompt.txt`, `evidence_sources.py`, `extraction_store.py`, `extraction_worker.py`, `extraction_ui.py` |
| 검토 | `review_store.py`, `review_ui.py`, `review_worker.py`, `review_operations.py`, `approval.py` |
| 등록 | `registration_store.py`, `registration_worker.py`, `notion_api.py`, `calendar_api.py` |
| 후속 | `followup_store.py`, `followup_ui.py`, `followup_worker.py`, `test_dm.py` |
| 연결·실행 | `slack_setup.py`, `drive_setup.py`, `service_setup.py`, `operations_setup.py`, `tunnel.py`, `tools/` |

`status_canvas.py`는 현재 무료 Slack에서 비활성화된 기능이지만 연결 코드·회귀 검사에서 참조하므로 삭제하지 않았습니다. `speech_service/voices.py`도 상류 엔진의 실제 import 대상입니다. 현재 프로그램은 목소리 임베딩을 요청하지 않지만 파일만 지우면 엔진이 시작되지 않습니다.

## 학습·평가 코드

`src/main.py`는 P1·P2 학습용 CLI이며 운영 서버의 시작점이 아닙니다. 운영 시작점은 위 실행 파일 또는 `src/slack_server.py`입니다.

`workflow.py`·`budget.py`·`final_eval.py`·`prompt.txt`는 평가 설정과 함께 동결되어 있습니다. 내용을 읽어 학습할 수 있지만, 최종 평가 결과를 본 뒤 정리 목적으로도 원본을 바꾸지 않습니다. 현재 운영 추출은 별도 `live_*` 파일을 사용합니다.

## 파일을 삭제하지 않은 이유

- `tests/`: 오류·승인 경계 재발 방지
- `examples/`: 무료 재현·학습 입력
- `speech_service/`: 실제 전사 엔진과 재현용 잠금 파일·출처
- `data/`: 토큰 외 설정·DB·체크포인트·모델·실행 환경. 보관·백업 정책 없이 정리하면 실행이나 이력 복구가 깨질 수 있음
- `docs/`: 현재 안내·개발 기록·평가 증빙. 이전 점검만 `history/`로 분리
