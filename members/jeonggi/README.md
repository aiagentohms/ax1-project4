# 정기 — 회의 접수와 승인된 업무 배정

## 실행 방법

Python 3.11 이상이 필요합니다. 현재 로컬 서버와 테스트는 표준 라이브러리만 사용하므로 별도 설치가 필요 없습니다. 저장소 루트에서 다음 명령을 실행합니다(Git Bash 기준).

```bash
cd members/jeonggi
PYTHONPATH=src python -m jeonggi_workflow.server --port 8000
```

다른 터미널에서 `curl --fail http://127.0.0.1:8000/health`로 `{"status":"ok"}` 응답을 확인합니다. 서버는 루프백 주소에서만 수신하며 `Ctrl+C`로 종료합니다. 테스트는 `members/jeonggi/`에서 `PYTHONPATH=src python -m unittest discover -s tests -v`로 실행합니다.

개인 실행 자료 경로는 `.runtime/state.sqlite3`와 `.runtime/logs/`입니다. 현재 서버는 DB와 로그 파일을 생성하지 않습니다. 평가 결과는 개인 폴더가 아닌 저장소 루트의 `results/jeonggi/`에 둡니다. 공유할 DB·로그에는 합성 또는 마스킹한 테스트 기록만 두고, 실제 회의 원문·개인정보·비밀값은 담지 않습니다. `.env.example`은 변수 이름만 안내하며 실제 `.env`는 루트 `.gitignore`로 제외됩니다.

## 도구와 기술

- 현재: Python 표준 라이브러리(`http.server`, `unittest`).
- 설계: LangGraph로 승인·재개, SQLite로 감사 이력, Slack·Google Drive·Notion·Google Calendar는 공식 API·SDK, Langfuse는 허용된 지표 전송에 사용합니다. 전사·화자 분리 및 추출 모델은 아직 선택하지 않았습니다.

## 워크플로우

1. Slack 접수 요청을 검증하고 승인 대기 상태를 기록한 뒤 모달을 엽니다.
2. 승인된 제출만 Drive에 복사하고, 변경 목록에서 원본을 확인한 뒤 전사·추출합니다.
3. 팀장 검토 후 최신 초안이 승인된 경우에만 Notion·Calendar에 반영하고, 최종 담당자에게 Slack으로 알립니다.

[문제 정의](docs/problem.md) · [아키텍처](docs/architecture.md) · [요구사항](docs/requirements.md) · [산출물](docs/deliverables.md) · [완료 기준](docs/completion-criteria.md)

## 아직 안 되는 것

현재는 개인 구현 구조와 로컬 `/health`만 제공됩니다. Slack 접수 콜백, LangGraph·SQLite 연결, 외부 서비스·모델 호출 및 Slack 없이 실행하는 평가 CLI는 아직 구현하지 않았습니다.
