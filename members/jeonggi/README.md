# 정기 — 회의 접수와 승인된 업무 배정

## 실행 방법

Python 3.11 이상이 필요합니다. 저장소 루트에서 가상환경을 만들고 의존성을 설치합니다(Windows Git Bash, `uv` 기준).

```bash
cd members/jeonggi
uv venv .venv
uv pip install --python .venv/Scripts/python.exe -r pyproject.toml
PYTHONPATH=src .venv/Scripts/python.exe -m jeonggi_workflow.server --port 8000
```

다른 터미널에서 `curl --fail http://127.0.0.1:8000/health`로 `{"status":"ok"}` 응답을 확인합니다. 기본 모드는 `.env`를 읽거나 DB를 만들지 않습니다. 서버는 루프백 주소에서만 수신하며 `Ctrl+C`로 종료합니다.

로컬 시험은 `members/jeonggi/`에서 `PYTHONPATH=src .venv/Scripts/python.exe -m unittest discover -s tests -v`로 실행합니다. 테스트는 합성 서명과 대체 Slack 클라이언트, 별도 임시 SQLite만 사용하며 실제 `.env`, Slack API, HTTPS 터널은 사용하지 않습니다.

### Slack 테스트 접수 모드

실제 Slack 연동은 별도 승인된 테스트 공간에서만 수행합니다. 기존 `.env`의 두 키는 그대로 두고 `.env.example`의 `SLACK_TEAM_ID`, `SLACK_APP_ID`, `SLACK_APPROVER_USER_ID`를 테스트 대상으로 지정합니다. 그 후에만 서버 명령에 `--slack-intake`를 붙입니다. 바로가기 Callback ID는 `meeting_intake`, 콜백 경로는 `/slack/interactions`입니다. [Slack 콜백 공식 안내](https://docs.slack.dev/interactivity/handling-user-interaction/)

`회의 접수`를 누르면 SQLite에 `WAITING_APPROVAL`을 기록한 뒤 모달을 엽니다. 합성 파일과 회의 날짜를 제출하거나, `접수 거절`을 선택해 파일 없이 제출할 수 있습니다. 모달 닫기는 거절이 아닙니다. `APPROVED`는 이번 로컬 접수 정책에 대한 결정일 뿐 Drive 복사를 승인하거나 작업을 예약하지 않습니다.

SQLite는 `.runtime/state.sqlite3`에 접수 참조와 감사 기록만 남깁니다. `.runtime/logs/`에는 아직 파일 로그를 생성하지 않습니다. 평가 결과는 저장소 루트의 `results/jeonggi/`에 둡니다. 공유할 DB·로그에는 합성 또는 마스킹한 테스트 기록만 두고, 실제 회의 원문·개인정보·비밀값은 담지 않습니다. 실제 `.env`는 루트 `.gitignore`로 제외됩니다.

## 도구와 기술

- 현재: Python(`http.server`, `sqlite3`, `unittest`), Slack 공식 Python SDK, `python-dotenv`.
- 설계: LangGraph로 승인·재개, SQLite로 감사 이력, Slack·Google Drive·Notion·Google Calendar는 공식 API·SDK, Langfuse는 허용된 지표 전송에 사용합니다. 전사·화자 분리 및 추출 모델은 아직 선택하지 않았습니다.

## 워크플로우

1. Slack 접수 요청을 검증하고 승인 대기 상태를 기록한 뒤 모달을 엽니다.
2. 승인된 제출만 Drive에 복사하고, 변경 목록에서 원본을 확인한 뒤 전사·추출합니다.
3. 팀장 검토 후 최신 초안이 승인된 경우에만 Notion·Calendar에 반영하고, 최종 담당자에게 Slack으로 알립니다.

[문제 정의](docs/problem.md) · [아키텍처](docs/architecture.md) · [요구사항](docs/requirements.md) · [산출물](docs/deliverables.md) · [완료 기준](docs/completion-criteria.md)

## 아직 안 되는 것

실제 Slack 워크스페이스에서 모달 왕복을 검증하지 않았습니다. 파일 검사는 Slack 메타데이터까지만 수행하며 다운로드와 음성 본문 검사는 하지 않습니다. Drive 연동, LangGraph 실행·재개, 게시·모델 호출 및 평가 CLI는 아직 구현하지 않았습니다.
