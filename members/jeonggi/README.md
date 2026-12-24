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

전체 로컬 시험은 저장소 루트에서 `PYTHONPATH=members/jeonggi/src members/jeonggi/.venv/Scripts/python.exe -m jeonggi_workflow.qa_cli unit`으로 실행합니다. 합성 서명·임시 SQLite·대체 API 전송을 사용하므로 실제 `.env`, 계정, HTTPS 터널은 사용하지 않습니다. 로그는 성공·실패 모두 시험 목적이 표시된 폴더에 남고, 원본 프로젝트의 `members/jeonggi/.runtime/test-history/README.md`에서 바로 열 수 있습니다. 이름과 목록 갱신 방식은 [테스트 이력](docs/test-history.md)을 참고하세요.

**LLM 추출:** 공통 프롬프트 `ko-extract-v5`는 할 일과 배정 상태를 분리하고, 실행에 필요한 대상과 범위를 업무 본문에 보존하도록 지시합니다. 로컬 Basalt의 Gemma 4 31B(추론 OFF)는 P2 할 일 5/5, P1 2/2를 유지하면서 P2 견적의 두 안을 본문에 넣었습니다. [전체 추출 시험과 모델 선정 기록](docs/llm-extraction.md#로컬-파이프라인-모델-선정)을 참고하세요. 운영 모델은 아직 확정하지 않았으며 일반 `extract_cli`의 Ollama 경로나 Slack·Drive·게시 흐름에 Basalt를 연결하지 않았습니다.

`extract_cli`에 `--source-review`를 붙이면 초안 생성 뒤 원문을 한 번 더 대조합니다. 제안은 별도의 `source-review.json`에 저장하며 초안과 배정 값은 바꾸지 않습니다. [실행·검증 범위](docs/llm-extraction.md#선택-원문-대조)를 참고하세요.

### Slack 테스트 접수 모드

실제 Slack 연동은 별도 승인된 테스트 공간에서만 수행합니다. 기존 `.env`의 두 키는 그대로 두고 `.env.example`의 `SLACK_TEAM_ID`, `SLACK_APP_ID`, `SLACK_APPROVER_USER_ID`를 테스트 대상으로 지정합니다. 그 후에만 서버 명령에 `--slack-intake`를 붙입니다. 바로가기 Callback ID는 `meeting_intake`, 콜백 경로는 `/slack/interactions`입니다. [Slack 콜백 공식 안내](https://docs.slack.dev/interactivity/handling-user-interaction/)

`회의 접수`를 누르면 SQLite에 `WAITING_APPROVAL`을 기록한 뒤 모달을 엽니다. 합성 파일과 회의 날짜를 제출하거나, `접수 거절`을 선택해 파일 없이 제출할 수 있습니다. 모달 닫기는 거절이 아닙니다. **`--slack-intake`만 켰을 때의 `APPROVED`**는 접수 결정 기록용이며 Drive 복사를 승인하거나 예약하지 않습니다.

SQLite는 `.runtime/state.sqlite3`에 접수 참조와 감사 기록만 남깁니다. `.runtime/logs/`에는 아직 파일 로그를 생성하지 않습니다. 평가 결과는 저장소 루트의 `results/jeonggi/`에 둡니다. 공유할 DB·로그에는 합성 또는 마스킹한 테스트 기록만 두고, 실제 회의 원문·개인정보·비밀값은 담지 않습니다. 실제 `.env`는 루트 `.gitignore`로 제외됩니다.

### Google Drive 테스트 접수 모드

합성 녹음으로 승인된 테스트 계정·폴더에서만 사용합니다. Google Cloud에서 **Drive API가 활성화된 테스트 프로젝트**의 **Desktop OAuth 클라이언트 JSON**을 사용합니다. External/Testing 앱이면 Google 동의 화면의 Test users에 해당 계정을 먼저 추가합니다. Drive 전체 권한 대신 `drive.file`을 요청하므로 테스트 폴더는 이 앱으로 생성합니다. 이미 있는 폴더의 ID만 입력해도 앱에 접근 권한이 생기는 것은 아닙니다. [Google Drive Python 안내](https://developers.google.com/workspace/drive/api/quickstart/python) · [권한 범위](https://developers.google.com/workspace/drive/api/guides/api-specific-auth)

1. `members/jeonggi/`에서 위 의존성 설치 명령을 다시 실행합니다. 아래 예시 경로를 자신의 로컬 경로로 바꾸고, 저장소 밖 개인 폴더를 먼저 만든 뒤 실행합니다.

   ```bash
   PYTHONPATH=src .venv/Scripts/python.exe -m jeonggi_workflow.drive_setup authorize --client-json "C:/path/to/desktop-client.json" --out-env "C:/path/to/private-drive/.env"
   PYTHONPATH=src .venv/Scripts/python.exe -m jeonggi_workflow.drive_setup create-folder --auth-env "C:/path/to/private-drive/.env"
   ```

   `authorize`는 브라우저에서 테스트 계정의 동의를 받고, 읽기 호출을 확인한 뒤 새 인증 `.env`를 만듭니다. 기존 파일은 덮어쓰지 않습니다. OAuth JSON과 생성된 `.env`를 공유하거나 커밋하지 않습니다. `create-folder`는 비공개 테스트 폴더 한 개를 실제로 생성·재조회하고 폴더 ID만 출력합니다. 두 명령은 운영자가 직접 실행합니다.

2. `members/jeonggi/.env`에 `DRIVE_OAUTH_ENV`(저장소 밖 인증 `.env` 절대 경로)와 `DRIVE_SANDBOX_FOLDER_ID`(방금 생성한 폴더 ID)를 추가합니다. 기존 Slack 설정은 그대로 두고 서버에 두 옵션을 모두 붙입니다.

   ```bash
   PYTHONPATH=src .venv/Scripts/python.exe -m jeonggi_workflow.server --port 8000 --slack-intake --drive-intake
   ```

3. 테스트용 ngrok이 같은 로컬 포트로 연결되어 있고 공개 `/health`가 정상인지 확인합니다. Slack과 Drive는 HTTPS 호스트를 공유하되 Slack Request URL은 `/slack/interactions`, Drive는 `/drive/notifications`입니다. ngrok 주소를 Google OAuth 리디렉션 URI에 넣지 않습니다. 아래 구독 명령은 서버가 시작된 뒤 별도 터미널에서 같은 프로젝트 폴더를 기준으로 실행합니다.

   ```bash
   PYTHONPATH=src .venv/Scripts/python.exe -m jeonggi_workflow.drive_setup watch --callback "https://YOUR_NGROK_HOST/drive/notifications"
   ```

4. **새** Slack 모달에서 합성 녹음과 날짜를 넣고 `Drive에 저장 승인`을 선택해 제출합니다. 해당 폴더의 파일이 한 개 늘고 `.runtime/state.sqlite3`의 `drive_copy_jobs`에서 `drive_file_id`가 실제 파일과 일치하고 상태가 `CONFIRMED`인지 확인합니다. 같은 `run_id`의 `slack_intake_events`에는 `DRIVE_STORED`와 `DRIVE_CHANGE_CONFIRMED`가 각 한 번 남아야 합니다. `sync`나 업로드 성공만으로는 변경 검증이 아닙니다. 다른 실행은 `접수 거절`로 제출하여 `REJECTED`, 복사 작업 없음, 실제 폴더 변화 없음을 확인합니다.

   멱등성은 승인 재전송과 **별도 실행의 동일 Slack 파일 ID**를 구분해 확인합니다. 전자는 같은 실행의 예약이 한 건, 후자는 `drive_duplicate_submissions`에 원래 `run_id`가 연결되고 추가 복사 작업이 없어야 합니다. 재업로드로 새 Slack 파일 ID가 발급된 경우나 합성 콜백만 사용한 경우는 실제 동일 이벤트 재수신 증빙과 구분합니다.

5. 시험이 끝나면 `PYTHONPATH=src .venv/Scripts/python.exe -m jeonggi_workflow.drive_setup stop-watch`로 구독을 중지합니다. 채널은 최대 1시간 요청하며 마지막 처리 위치는 보존합니다. 만료되거나 URL이 바뀌면 새 구독을 등록합니다. 쓰기 응답이 불확실하면 같은 ID를 재조회하며, 확인할 수 없는 경우 `MANUAL_REQUIRED`로 남깁니다. 서버 재시작 뒤 자동 복사 재전송과 알림 누락의 주기적 회수는 없습니다.

Git Bash가 필수는 아닙니다. PowerShell에서는 `members/jeonggi/`로 이동하고 `$env:PYTHONPATH = "src"`를 한 번 설정한 뒤 각 명령의 `PYTHONPATH=src` 부분 없이 실행합니다.

### 로컬 전사·화자 분리

`members/jeonggi/`에서 로컬 음성 파일 한 건을 처리합니다. Slack·Drive 서버나 인증 설정은 필요하지 않습니다. FFmpeg, CUDA GPU, [Cohere Transcribe 2.0](https://huggingface.co/CohereLabs/cohere-transcribe-2.0)의 워드 타임스탬프 API를 지원하는 별도 Python 환경과 로컬 가중치, GPU가 연결된 Docker Linux 엔진 및 호환 [DiariZen](https://github.com/BUTSpeechFIT/DiariZen) 이미지가 필요합니다. DiariZen 자산 루트에는 `src/diarizen`, `src/pyannote-audio/pyannote`, `model/config.toml`, `model/pytorch_model.bin`, `embedding/pytorch_model.bin`이 있어야 합니다. `--cohere-python`에 프로젝트의 `.venv`가 아닌 모델 환경의 Python을 지정합니다.

설치한 위치로 예시 인수를 바꾸고, 아직 존재하지 않는 결과 디렉터리를 지정합니다(상위 폴더는 있어야 합니다).

```bash
PYTHONPATH=src .venv/Scripts/python.exe -m jeonggi_workflow.speech_cli \
  "D:/test-audio/practice.wav" --output "D:/test-output/practice-local" \
  --cohere-python "D:/models/cohere/.venv/Scripts/python.exe" \
  --cohere-model "D:/models/cohere/model" \
  --diarizen-root "D:/models/diarizen" --diarizen-image "local/diarizen-test:s80" \
  --language auto
```

- `--language`는 기본값 `auto` 또는 `ko` 같은 두 글자 코드입니다. `--ffmpeg`와 `--docker`는 PATH에 없을 때 지정합니다. WAV·MP3·M4A·FLAC, 512 MiB 및 2시간 이내를 지원합니다. 기본 모델 제한 시간은 각각 900초이며 실패 시 API로 전환하거나 자동 재시도하지 않습니다.
- `transcript.json`에는 밀리초 구간, 익명 화자, 텍스트와 타임스탬프 근거를, `transcript.txt`에는 `[시작 시각] 화자: 내용`을 기록합니다. 정렬되지 않은 텍스트는 버리지 않고 발화 시각을 미확인으로 남깁니다. `Speaker 1` 같은 라벨은 사람 이름이나 계정이 아닙니다. 이 결과는 공용 평가 결과 JSON이 아닙니다.
- 동일 SQLite의 `speech_audit_events`에 `run_id`, 입력 SHA-256, 단계·모델, 시간·길이와 실패 코드를 남깁니다. 녹음과 전사 원문은 감사 DB에 복제하지 않으며, 검증 실행은 `--audit-db`와 `--scratch-dir`로 결과 폴더 바깥의 경로를 지정할 수 있습니다. 임시 PCM은 실행 후 지웁니다. 모델 가중치·녹음·전사 결과 파일을 커밋하지 않습니다.

### Drive 원본 → 로컬 전사 테스트 모드

위 [Drive 테스트 구독](#google-drive-테스트-접수-모드)과 동일한 테스트 계정·비공개 폴더를 사용합니다. 기존 서버 대신 아래처럼 `--drive-transcribe`와 로컬 모델 경로를 함께 지정합니다. 모달에서 전사까지 명시적으로 승인하는 **새 접수**만 대상입니다. 기존 저장 전용 승인, 거절, 일반 Drive 업로드는 전사를 시작하지 않습니다.

```bash
PYTHONPATH=src .venv/Scripts/python.exe -m jeonggi_workflow.server \
  --port 8000 --slack-intake --drive-intake --drive-transcribe \
  --cohere-python "D:/models/cohere/.venv/Scripts/python.exe" \
  --cohere-model "D:/models/cohere/model" \
  --diarizen-root "D:/models/diarizen" --diarizen-image "local/diarizen-test:s80" \
  --language auto
```

1. 테스트 HTTPS와 Drive 구독을 확인하고, 승인 계정으로 새 Slack 모달에 합성 녹음 한 건을 첨부합니다. **Drive 저장 및 로컬 전사 승인**을 선택해 제출합니다.
2. `.runtime/state.sqlite3`에서 동일 `run_id`의 `DRIVE_CHANGE_CONFIRMED` → `DRIVE_TRANSCRIPTION_QUEUED` → `DRIVE_TRANSCRIPTION_STARTED` → `DRIVE_TRANSCRIPTION_SUCCEEDED`를 확인합니다. `drive_transcription_jobs`에는 원본 Drive ID와 확인된 버전이 한 건 남고, `speech_audit_events`의 다운로드·엔진 기록도 같은 `run_id`를 사용합니다.
3. `.runtime/transcripts/<run_id>/`의 `transcript.json`, `transcript.txt`를 확인합니다. 변경 알림 재수신에도 작업과 결과가 늘지 않아야 합니다. 전사 원문을 Drive로 다시 올리거나 외부 모델 API·LLM·게시 서비스에 보내지 않습니다.

원본의 폴더·권한·버전·바이트가 대조되지 않거나 모델이 실패하면 실패 코드를 남기고 재시도하지 않습니다. 서버 재시작 시 `QUEUED`는 이어서 처리할 수 있지만 강제 종료로 남은 `RUNNING`은 자동 재실행하지 않습니다. 정상 종료는 진행 중인 작업을 마친 뒤 종료합니다. 시험이 끝나면 구독과 테스트 터널을 닫고, 시험 녹음 및 전사 결과를 커밋하지 않습니다.

## 도구와 기술

- 현재: Python(`http.server`, `sqlite3`, `unittest`), Slack·Google Drive 공식 Python SDK, Google OAuth Desktop 인증, `python-dotenv`, 로컬 Cohere Transcribe 2.0·DiariZen, Ollama 기반 독립 추출과 Pydantic 결과 검증.
- 설계: LangGraph로 승인·재개, SQLite로 감사 이력, Slack·Google Drive·Notion·Google Calendar는 공식 API·SDK, Langfuse는 허용된 지표 전송에 사용합니다. API 전사와 운영 워크플로우의 추출 연결은 후속 작업입니다.

## 워크플로우

1. Slack 접수 요청을 검증하고 승인 대기 상태를 기록한 뒤 모달을 엽니다.
2. 승인된 제출만 Drive에 복사하고, 변경 목록에서 원본을 확인한 뒤 전사·추출합니다.
3. 팀장 검토 후 최신 초안이 승인된 경우에만 Notion·Calendar에 반영하고, 최종 담당자에게 Slack으로 알립니다.

[문제 정의](docs/problem.md) · [아키텍처](docs/architecture.md) · [요구사항](docs/requirements.md) · [산출물](docs/deliverables.md) · [완료 기준](docs/completion-criteria.md)

## 아직 안 되는 것

승인·확인된 Drive 원본의 로컬 전사는 테스트 모드에서 지원합니다. LLM 추출은 별도 CLI로 실행하며 전사 완료 뒤 자동 호출하지 않습니다. 전사 원문의 Drive 보관, API 전사, LangGraph 실행·재개, 승인 후 게시와 전체 평가 실행은 아직 연결하지 않았습니다.
