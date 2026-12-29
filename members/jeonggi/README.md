# 정기 — 회의 접수와 승인된 업무 배정

## 로컬 Langfuse (1~3단계, Windows Docker Desktop)

센서 점검: `src`를 PYTHONPATH에 추가하고 `python -m jeonggi_workflow.resource_trace`를 실행한다. 8초 동안 로컬에서만 측정하며 회의를 처리하거나 Langfuse에 전송하지 않는다. 지표 단위와 제한은 [관측 단계](docs/architecture.md#로컬-관측-단계)를 참고한다.

`members/jeonggi`에서 `src`를 PYTHONPATH에 추가하고 `python -m jeonggi_workflow.langfuse_local up`을 실행한다. 상태 확인은 `up` 대신 `status`, 볼륨을 유지한 중지는 `stop`이다. 재부팅 후에는 수동으로 시작한다. `desktop-linux`에서 웹만 http://127.0.0.1:3000 으로 공개한다. 터널에 연결하지 않는다.

첫 기동 시 `%LOCALAPPDATA%\JeonggiLangfuse\.env`에 서버 전용 키를 생성한다. 기존 파일을 덮어쓰지 않는다. 볼륨과 별도로 안전하게 백업하고 유실 시 재기동 전에 복원한다. 앱 설정과 별개이며 프로젝트 생성이나 회의 데이터 전송은 하지 않는다.

관측을 승인한 경우에만 `%LOCALAPPDATA%\JeonggiLangfuse\client\.env`에 프로젝트 ID, 비밀 키, 로컬 주소를 설정한다. 비공개 Slack 실행기에서 설정 후 최초 관측 시작 이후 승인된 접수만 대상으로 한다. 설정 파일이 없으면 관측 없이 처리한다. 과거 회의를 재처리하지 않는다. 서버 상태와 빈 OTLP 요청 성공만으로는 실제 기록 저장을 확인할 수 없다.

## Google Calendar 읽기 점검

저장소 밖 Calendar 전용 `.env`의 `CALENDAR_CLIENT_ID`, `CALENDAR_CLIENT_SECRET`, `CALENDAR_REFRESH_TOKEN`을 사용합니다. 기존 인증을 덮어쓰지 않습니다.
설치 환경에서 `python -m jeonggi_workflow.calendar_setup --calendar-env "C:/Private/Calendar/.env"`로 점검합니다. 종료 코드 2는 인증 및 API 읽기 성공·대상 미설정, 0은 앱 전용 보조 캘린더 `CALENDAR_TEST_ID`까지 조회 성공, 1은 실패입니다. 일정은 읽거나 쓰지 않습니다.

## 실행 방법

Windows에서 `Start-Slack-Review.pyw`는 `%LOCALAPPDATA%/JeonggiSlackPrivateReview/launch.toml`이 있으면 우선 선택합니다. **접수 시작** 후 실제 회의용 비공개 Drive 문구를 확인합니다. 합성 전용 표시가 나오면 실제 녹음을 제출하지 않습니다. 기존 접수는 Slack 앱과의 원래 DM에서 확인하며, 대표 음성 공유와 화자 확인은 별도 버튼입니다.

Python 3.11 이상이 필요합니다. 저장소 루트에서 가상환경을 만들고 의존성을 설치합니다(Windows Git Bash, `uv` 기준).

```bash
cd members/jeonggi
uv venv .venv
uv pip install --python .venv/Scripts/python.exe -r pyproject.toml
PYTHONPATH=src .venv/Scripts/python.exe -m jeonggi_workflow.server --port 8000
```

다른 터미널에서 `curl --fail http://127.0.0.1:8000/health`로 `{"status":"ok"}` 응답을 확인합니다. 기본 모드는 `.env`를 읽거나 DB를 만들지 않습니다. 서버는 루프백 주소에서만 수신하며 `Ctrl+C`로 종료합니다.

전체 로컬 시험은 저장소 루트에서 `PYTHONPATH=members/jeonggi/src members/jeonggi/.venv/Scripts/python.exe -m jeonggi_workflow.qa_cli unit`으로 실행합니다. 합성 서명·임시 SQLite·대체 API 전송을 사용하므로 실제 `.env`, 계정, HTTPS 터널은 사용하지 않습니다. 로그는 성공·실패 모두 시험 목적이 표시된 폴더에 남고, 원본 프로젝트의 `members/jeonggi/.runtime/test-history/README.md`에서 바로 열 수 있습니다. 이름과 목록 갱신 방식은 [테스트 이력](docs/test-history.md)을 참고하세요.

**LLM 추출:** 공통 프롬프트 `ko-extract-v5`는 할 일과 배정 상태를 분리하고, 실행에 필요한 대상과 범위를 업무 본문에 보존하도록 지시합니다. 로컬 Basalt의 Gemma 4 31B(추론 OFF)는 별도 P1·P2 대본 비교에서 할 일을 각각 2/2, 5/5 포착했습니다. Basalt는 Ollama와 함께 명시적으로 선택할 수 있는 로컬 어댑터이며 운영 기본 모델은 아직 없습니다. [모델 선정 및 시험 범위](docs/llm-extraction.md#로컬-파이프라인-모델-선정)를 참고하세요.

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

### 음성 접수 → 화자 확인 → 로컬 초안 테스트 모드

#### 이 PC의 빠른 실행 (Windows Git Bash)

이 PC에 `members/jeonggi/.runtime/launch/review.sh`와 `llm-profiles.toml`을 준비했습니다. 설치 경로가 들어 있어 Git에는 올리지 않습니다. 다른 PC에서는 아래 [직접 실행](#직접-실행)의 경로를 바꾸세요.

1. 저장소 루트에서 `bash members/jeonggi/.runtime/launch/review.sh check`로 로컬 파일·Docker 이미지·모델 프로필을 확인합니다. Slack·Drive 계정 없이 전사만 시험하려면 같은 스크립트에 `speech "음성 경로" "새 결과 디렉터리"`를 붙입니다. 이 명령은 화자 확인 화면이나 LLM을 시작하지 않습니다.
2. **승인된 Slack·Drive 테스트 설정에서만** `bash members/jeonggi/.runtime/launch/review.sh sandbox`로 서버를 엽니다. 8000의 HTTPS 콜백과 Drive 구독이 유효한지 확인한 뒤 합성 파일 한 건을 새로 승인합니다. 실행 스크립트는 터널이나 구독을 자동으로 열지 않습니다.
3. `http://127.0.0.1:8001/`에 `화자 확인 대기`가 뜨면 날짜·화자를 확인하고 **화자 확인하고 로컬 초안 만들기**를 누릅니다. 같은 워커가 전사와 추출을 순서대로 처리합니다. 추출 차례에 이 PC의 Basalt/Gemma 4 31B가 자동 기동되며, 작업 뒤 종료하므로 `model`·`ready`를 따로 실행하지 않습니다. 모델 포트(59295)와 화자 확인 포트(8001)는 터널에 연결하지 않습니다. 시험이 끝나면 Drive 구독과 테스트 터널, 콜백 서버를 닫습니다.

#### 직접 실행

기존 Slack·Drive 테스트 설정을 사용합니다. **저장소 루트**에서 시작하고, [모델 프로필](docs/llm-extraction.md#모델-프로필-설정)을 준비해 로컬 모델을 직접 선택합니다. 예시는 설치된 Basalt와 모델 팩을 작업 중에만 자동으로 실행합니다. 이미 실행 중인 호환 로컬 서버를 사용할 때만 `--basalt-exe`와 `--basalt-pack`을 둘 다 생략하세요.

```bash
PYTHONPATH=members/jeonggi/src members/jeonggi/.venv/Scripts/python.exe -m jeonggi_workflow.server \
  --project-dir members/jeonggi --port 8000 --slack-intake --drive-intake --drive-transcribe \
  --cohere-python "D:/models/cohere/.venv/Scripts/python.exe" --cohere-model "D:/models/cohere/model" \
  --diarizen-root "D:/models/diarizen" --diarizen-image "local/diarizen-test:s80" \
  --speaker-review --review-port 8001 --llm-profile-file "D:/test-config/llm-profiles.toml" --llm gemma31 \
  --basalt-exe "D:/models/basalt/bin/basalt.exe" --basalt-pack "D:/models/basalt/gemma31.basalt"
```

1. HTTPS 터널과 Drive 구독은 기존 **8000 콜백 포트에만** 연결합니다. 화자 확인 화면은 처리 컴퓨터의 브라우저에서 `http://127.0.0.1:8001/`로 엽니다. 이 화면에 별도 로그인 계층은 없으므로 신뢰할 수 있는 로컬 환경 전용이며 **터널에 연결하지 않습니다**.
2. 새 `회의 접수` 모달에서 합성 녹음 한 건만 첨부하고 **Drive 저장 및 로컬 처리 승인**으로 제출합니다. 기존 저장·전사 전용 승인은 새 정책으로 승격되지 않고, 이미 대기 중인 기존 전사 작업은 기존 전사 모드에서만 처리합니다. 파일 제한과 형식은 동일하며 M4A 변환을 하지 않습니다.
3. 로컬 화면에서 전사한 실행을 열고, 라벨별 짧은 발화와 가능한 전사 문맥을 봅니다. 날짜를 확인하고, 확인된 참석자의 이름·역할(선택)을 입력한 뒤 라벨에 매칭합니다. 이름을 모르면 `미확인`을 선택하세요. 이름이 하나도 없어도 진행할 수 있습니다. 듣기 구간은 모델이 다른 화자와 겹치지 않는다고 표시한 부분만 사용하며 타임스탬프가 맞는 전사 문맥이 없으면 붙이지 않습니다.
4. **화자 확인하고 로컬 초안 만들기**를 누르면 같은 `run_id`에서 모델을 한 번 호출하고, 검증이 성공하면 `.runtime/drafts/<run_id>/<프로필>/r1/`에 초안 JSON과 `evidence.json`을 저장합니다. 원본 라벨 전사와 듣기 구간(`.runtime/transcripts/<run_id>/speaker-samples/`)은 로컬에 남습니다. 같은 확인을 반복해도 다시 추출하지 않습니다. 강제 종료 후 `RUNNING`과 검증 실패는 자동 재처리하지 않습니다. 게시·Slack 알림·원문 대조는 이 모드에서 하지 않습니다.

테스트는 승인된 샌드박스의 가상 자료만 사용합니다. 실서비스·모델 연동 검증을 로컬 합성 회귀 시험과 구분합니다. 클라우드 전달 기능을 켠 모델 서버나 권한 없는 공유 PC에서는 사용하지 않습니다.

### Notion 테스트 DB에 승인한 초안 게시

이 단계는 **화자 확인과 별개**입니다. 검증을 통과한 기존 초안의 `run_id`를 이어받아 초안과 근거 파일을 감사 기록의 해시와 대조합니다. 승인자가 미리 본 회의록과 선택한 확정 업무를 별도 페이지로 만듭니다. 담당자 미확인·보류 업무, 전사 원문과 근거 인용은 전송하지 않습니다. 근거는 발화 ID로만 남습니다. Drive·Calendar·Slack은 이 명령으로 변경되지 않습니다.

실제 비공개 테스트 DB에서는 승인한 가상 회의록 한 페이지의 생성과 제목·본문·`Automation Key` 재조회를 확인했습니다. 개별 업무 페이지 등록과 실패 후 실제 휴지통 처리는 아직 실서비스에서 검증하지 않았습니다.

1. [Notion Developer portal](https://app.notion.com/developers/connections)에서 워크스페이스 소유자가 **내부 연결**을 만듭니다. `API token` 방식을 선택하고 읽기·추가 및 보상용 수정 권한만 켭니다. [공식 설정 가이드](https://developers.notion.com/guides/connections-and-tokens/internal-connections)를 참고하세요.
2. 공개하지 않은 **원본 테스트 DB 한 곳**만 `Content access` 또는 DB의 `Connections → Add connection`에서 공유합니다. 기본 제목 속성에 더해 이름이 `Automation Key`인 **텍스트** 속성을 추가합니다. DB의 `Manage data sources → Copy data source ID`에서 데이터 소스 ID를 복사합니다. DB 링크나 보기 ID와 다른 값입니다.
3. Windows에서는 `%LOCALAPPDATA%\JeonggiNotionTest\.env`를 로컬에 직접 만들고 [`.env.example`](.env.example)의 Notion 항목만 채웁니다. `NOTION_APPROVER_LOGIN`은 게시를 맡은 OS 사용자의 로그인 이름(`python -c "import os; print(os.getlogin())"`)입니다. 토큰을 채팅, 실행 인자, 로그, Git에 넣지 않습니다.

저장소 루트에서 설치된 Python 환경을 사용합니다. Windows에서는 아래 예시처럼 로그인한 승인자가 **Windows Terminal/PowerShell**에서 직접 실행하세요. 인증 파일을 다른 위치에 두었으면 `notion_cli` 바로 뒤, 하위 명령 앞에 `--env <저장소 밖 .env 절대 경로>`를 추가합니다.

```powershell
$env:PYTHONPATH = 'members/jeonggi/src'
python -B -m jeonggi_workflow.notion_cli check
python -B -m jeonggi_workflow.notion_cli publish --runtime-dir 'members/jeonggi/.runtime' --run-id '<가상 실행 ID>'
python -B -m jeonggi_workflow.notion_cli status --runtime-dir 'members/jeonggi/.runtime' --run-id '<가상 실행 ID>'
```

- `check`는 대상과 속성만 읽으며 쓰기 권한이나 실제 등록을 검증하지 않습니다. `401`은 토큰, `403`은 권한, `404`는 공유 여부와 데이터 소스 ID부터 확인합니다.
- `--runtime-dir`은 초안 `drafts/`와 `state.sqlite3`를 보관한 **같은** 기존 로컬 폴더입니다. `publish`는 대상·내용·되돌릴 범위를 보여 주고 화면에 표시된 `PUBLISH …`를 정확히 입력한 경우에만 진행합니다. `REJECT`는 게시 없이 종료합니다. `--items 1 3`은 할 일 배열의 1번과 3번만 선택합니다. `--items`만 주면 회의록만 게시합니다. 옵션을 안 주면 확정 업무를 모두 미리 보여 줍니다. 승인 전에 중단하면 나중에 다시 검토할 수 있습니다.
- 각 페이지는 원본 데이터 소스·제목·키·본문을 재조회해 확인합니다. 후속 등록 실패 시, 이 실행에서 새로 생성하고 검증한 미변경 페이지만 승인 범위에서 휴지통으로 보내고 재조회합니다. `MANUAL_REQUIRED`나 중단된 `EXECUTING`은 무조건 다시 실행하지 않습니다. 같은 SQLite의 `notion_publications`, `notion_publish_events`와 테스트 DB의 `Automation Key`로 남은 객체를 대조하세요. 기존 페이지 수정, 자동 재게시, 공유 PC/원격 승인, LangGraph 연결은 이 시험 경로의 범위 밖입니다.

### CMD 없이 Slack 검토 시험 열기 (Windows)

이 경로는 **승인된 합성 자료·비공개 테스트 공간 전용**입니다. 처음 한 번만 다음 설정을 준비합니다. 기존 실제 회의 폴더나 이미 승인한 접수를 새 모드로 올리지 않습니다.

1. [Slack 앱 설정](https://api.slack.com/apps)의 **OAuth & Permissions → Bot Token Scopes**에서 기존 `commands`, `files:read`에 `im:write`, `chat:write`를 추가합니다. 대표 음성 공유까지 시험할 때만 `files:write`도 추가합니다. 권한을 바꿨으면 해당 테스트 앱을 다시 설치하고 로컬 `.env`의 토큰을 운영자가 확인합니다. **Interactivity & Shortcuts**의 Request URL은 승인된 ngrok 원점의 `/slack/interactions`로 설정합니다. 모델·화자 검토 포트는 등록하지 않습니다.
2. [창 실행 설정 예제](slack-review-launch.example.toml)를 `%LOCALAPPDATA%\JeonggiSlackReviewTest\launch.toml`로 복사합니다. `project_dir`은 저장소 밖의 별도 테스트 폴더이며 새 접수 원장과 결과를 이곳에 저장합니다. 승인된 Slack·Drive 테스트용 `.env`가 다른 위치에 있으면 `intake_env`에 그 절대 경로를 지정합니다. 파일이나 기존 원장을 복사하지 않습니다. 생략하면 `project_dir/.env`를 읽습니다. ngrok 설치·승인된 도메인·전사 모델·Basalt 경로를 설정합니다. `slack_samples`는 플레이어 시험이 승인된 경우만 `true`로 둡니다.
3. 비공개 실행기는 시작 전 **Notion 게시 검토 활성화**를 선택하면 `%LOCALAPPDATA%\JeonggiNotionTest\.env`만 사용합니다. `notion_env`를 따로 지정한 설정은 체크 여부와 무관하게 시작 확인 창에서 게시 검토 모드를 표시합니다. 위와 같이 전용 테스트 DB를 연결하고, 전용 `.env`의 `NOTION_SLACK_APPROVER_USER_ID`에 `SLACK_APPROVER_USER_ID`와 같은 지정 검토자 Slack 사용자 ID를 설정합니다. OS 로그인 이름은 로컬 CLI에만 사용합니다. 이 모드를 켜도 접수나 화자 확인만으로는 게시되지 않습니다.
4. 의존성이 설치된 Windows 가상환경의 `Scripts\pythonw.exe`로 [Start-Slack-Review.pyw](Start-Slack-Review.pyw)를 엽니다. 자주 쓰면 Windows 바로가기 대상에 **가상환경 `pythonw.exe`의 절대 경로**와 **이 `.pyw`의 절대 경로**를 차례로 한 번 설정합니다. 창의 **시험 시작**을 누르면 로컬 수신기를 확보한 다음 ngrok을 열고, 해당 수신기·인증 경계 확인 뒤 Drive 구독을 등록합니다. **준비 완료**가 뜬 뒤 Slack에서 접수합니다. 창을 닫거나 종료 시간이 되면 이 창의 수신기·터널·구독만 닫습니다. 기존 구독이나 포트를 점유한 프로세스는 종료하지 않습니다.

Slack에서는 **Drive·로컬 처리 + 내 검토 DM 승인**을 선택합니다. 이 실행의 상태가 봇과의 1:1 DM 메시지 하나에 갱신됩니다. **대표 음성 DM 공유**를 별도로 확인하면 라벨별 WAV 한 개(합계 최대 12개)가 그 메시지의 스레드에 첨부됩니다. 공유하지 않거나 샘플이 없는 경우에는 창의 **로컬 화자 검토**에서 재생할 수 있습니다. **화자 확인**에서는 날짜와 이름을 입력하며, 모르는 사람은 비워 둡니다. 초안이 검증되면 **할 일 검토·수정**을 눌러 근거 발화와 확인된 이름을 Slack 팝업에 표시하는 데 동의한 뒤 업무·담당자·기한·상태를 수정합니다. 담당자를 비우면 보류합니다. **수정본 저장**은 로컬에 새 버전만 남깁니다. 창을 닫으면 저장하지 않습니다. 16건을 초과하거나 Slack 표시 한도를 넘으면 일부만 보여주지 않고 중단합니다. 게시 기능을 별도로 설정한 환경만 **Notion 게시 검토**에서 게시 대상 DB와 전체 게시 항목을 보고 **Notion 게시 승인**, **수정 요청**, **게시 보류**(수정 없이 재검토 가능), **처리 종료**(미게시·재개 불가) 중 선택합니다. 수정 요청과 종료에는 사유가 필요합니다. 수정 요청 후 같은 DM에서 **할 일 검토·수정**으로 사유를 확인하고 실제 변경을 저장한 뒤 **Notion 게시 검토**에서 다시 승인합니다. 승인된 항목의 재조회가 끝나면 같은 DM에 회의록 링크를 표시합니다. Slack 팝업에 담을 수 없는 큰 게시안이나 항목별 선택은 로컬 승인 명령을 사용합니다.

메모: 상태 DM은 승인된 검토자에게만 보내고 녹음 원본·전사문은 첨부하지 않습니다. 공유를 승인한 샘플 파일은 Slack에 남습니다. DM이나 샘플 전송을 확인하지 못하면 자동으로 재전송하지 않으므로 앱 DM과 로컬 `slack_intake_events`를 먼저 대조하세요. 전사·추출 또는 Notion 작업 중에는 PC와 창을 켜 둡니다. Windows 창과 로컬 대역으로 전체 흐름을 시험했으며, **새 Slack DM의 WAV 재생 및 Slack에서 승인한 Notion 게시의 실서비스 검증은 별도**입니다.

기존 수동 서버 실행을 유지하려면 위 `--speaker-review` 명령에 `--slack-review`를 추가합니다. 필요한 경우 `--intake-env <승인된 테스트 .env 절대 경로>`, `--slack-review-samples`, `--slack-notion-env <전용 .env 절대 경로>`를 지정할 수 있습니다. 수동 명령에서는 기존대로 운영자가 터널·구독을 별도로 관리합니다.

## 도구와 기술

- 현재: Python(`http.server`, `sqlite3`, `unittest`), Slack·Google Drive 공식 Python SDK, Google OAuth Desktop 인증, Notion 공식 REST API 연동 시험 경로, `python-dotenv`, 로컬 Cohere Transcribe 2.0·DiariZen, 로컬 화자 확인, Ollama·Basalt 선택형 추출과 Pydantic 결과 검증.
- 설계: LangGraph로 승인·재개, SQLite로 감사 이력, Slack·Google Drive·Notion·Google Calendar는 공식 API·SDK, Langfuse는 허용된 지표 전송에 사용합니다. API 전사와 운영 모델 선정은 후속 작업입니다.

## 워크플로우

1. Slack 접수 요청을 검증하고 승인 대기 상태를 기록한 뒤 모달을 엽니다.
2. 승인된 제출만 Drive에 복사하고, 변경 목록에서 원본을 확인한 뒤 전사·추출합니다.
3. 로컬 또는 비공개 Slack 시험 검토에서 최신 초안을 별도 승인한 경우에만 테스트 Notion에 반영하고 재조회합니다.
4. Notion 게시 확인 뒤 개별 배정 승인으로 선택한 일정과 담당자 DM을 처리합니다.

[문제 정의](docs/problem.md) · [아키텍처](docs/architecture.md) · [요구사항](docs/requirements.md) · [산출물](docs/deliverables.md) · [완료 기준](docs/completion-criteria.md)

## 아직 안 되는 것

`--speaker-review`를 쓰지 않으면 기존대로 로컬 전사까지만 진행합니다. `--slack-review`를 쓰지 않으면 Slack 진행 DM이나 검토는 발송하지 않습니다. 전사 원문의 Drive 보관, API 전사, LangGraph 실행·재개, 전체 평가 실행은 아직 연결하지 않았습니다.
## 게시 후 개별 배정 (로컬 회귀 검증 범위)

Slack 봇에 `users:read`가 필요합니다. 추가 시 워크스페이스에 재설치하고 실행기를 다시 시작합니다. 기존 관리자 DM에서 **배정 검토** → Slack 수신 계정과 Notion 이름 대조 → 기한·종일 일정 선택 → 미리보기 → **배정 승인** 순서입니다. `%LOCALAPPDATA%/JeonggiCalendarTest/.env`의 전용 대상만 사용하며 참석자는 초대하지 않습니다. 수신자는 본인 DM에서 수락하거나 유형과 사유를 적어 재검토를 요청합니다. 관리자는 **배정 변경**에서 사유를 보고 이 업무만 다시 승인할 수 있습니다. 발송 여부가 불명확하면 재발송하지 말고 개별 기록을 대조합니다.

## 별도 로컬 처리와 접수 복구

### 로컬 녹음 → 액션 아이템 초안

`speech_cli`와 `extract_cli`를 사용자에게 따로 실행시키지 않는 로컬 진입점입니다. **별도 비공개 로컬 작업 환경**에서 녹음을 한 번 선택하고, 전사 후 같은 화면에서 화자와 회의 날짜만 확인합니다. Slack·Drive·ngrok·`.env`는 필요하지 않습니다.

저장소 루트에서 아래와 같이 기존 모델과 로컬 프로필을 지정합니다(Windows Git Bash 예시). `--workspace`는 Git 저장소와 동기화·공유 폴더 밖의 비공개 로컬 절대 경로를 사용합니다.

```bash
PYTHONPATH=members/jeonggi/src members/jeonggi/.venv/Scripts/python.exe -m jeonggi_workflow.local_meeting_server \
  --workspace "D:/private-meeting-work" --open-browser \
  --cohere-python "D:/models/cohere/.venv/Scripts/python.exe" --cohere-model "D:/models/cohere/model" \
  --diarizen-root "D:/models/diarizen" --diarizen-image "local/diarizen-test:s80" \
  --llm-profile-file "D:/model-config/llm-profiles.toml" --llm gemma31 \
  --basalt-exe "D:/models/basalt/bin/basalt.exe" --basalt-pack "D:/models/basalt/gemma31.basalt"
```

1. `http://127.0.0.1:8002/`에서 M4A·WAV·MP3·FLAC 한 건(512 MiB, 2시간 이내)을 골라 **로컬 처리 시작**을 누릅니다. 원본 파일은 변경하지 않습니다.
2. 전사·화자 분리가 끝나면 같은 화면에서 대표 구간을 듣고 날짜와 화자를 확인합니다. 모르는 라벨은 미확인으로 두어도 됩니다.
3. **화자 확인하고 로컬 초안 만들기**를 누르면 선택한 로컬 Basalt 모델이 자동 기동되어 같은 실행으로 검증된 액션 아이템·결정·미결 및 근거를 저장합니다. 화면에서 결과를 보거나 JSON을 내려받을 수 있습니다.

음성 접수 한도와 모델의 문맥 한도는 별개입니다. 긴 전사본이 선택한 프로필의 문맥 한도를 넘으면 추출이 실패할 수 있습니다. 전사본은 남으며, 자동으로 분할하거나 다른 모델로 재시도하지 않습니다.

작업 폴더에는 로컬 SQLite 감사 기록, 전사·듣기 구간(`transcripts/<run_id>/`), 검증된 초안과 근거(`drafts/<run_id>/`)가 남습니다. 접수용 원본 사본은 전사 시도 후 제거합니다. 같은 형식·내용을 다시 제출해도 같은 실행을 보여 주고 모델을 자동 재호출하지 않습니다. 정상 종료는 진행 중인 모델 작업을 마친 후 닫습니다. 비정상 종료 뒤 실행 잠금이 남으면 서버가 꺼진 것을 확인하고 별도 작업 폴더를 사용하세요. 진행이 끊긴 작업을 자동 재실행하지 않습니다. 화면과 모델을 외부 터널에 연결하거나 작업 결과를 저장소·테스트 이력에 복제하지 마세요. 이 모드에서는 배정, 게시, 알림, 클라우드 대체 호출이 없습니다.

장문용 `gemma31-long` 예시는 컨텍스트 49,152토큰, 제한 시간 480초입니다. 첫 추출 전에 명시적으로 선택하며 기본 설정은 바뀌지 않습니다.

### Drive 접수 복구

Drive 구독 종료 시 요청한 채널이 없다고 명시한 404만 정리 완료로 처리합니다. 원본 버전이 증가하면 Drive의 SHA-256이 승인한 파일과 일치해야 하며, 다운로드 전후 버전이 역행하면 중단합니다. `drive_original_changed` 실패는 운영자가 원본을 재검증한 뒤 `requeue_failed_drive_download`로 조건을 충족한 건만 한 번 다시 대기열에 넣을 수 있습니다. 자동 재시도나 재업로드는 하지 않습니다.
