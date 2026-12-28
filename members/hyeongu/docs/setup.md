# 설정하기

설정은 **외부 서비스에서 값을 만들고, 그 값을 `.env` 하나에 모으는** 순서로 한다. 필요한 것만 하면 된다.

| 하려는 것 | 필요한 설정 |
|---|---|
| 평가셋 돌리기 | 1 |
| Slack에서 회의를 올리고 승인해 등록하기 | 1~5 |
| 녹음 올리기 | 1~5와 6 |
| 회의 파일을 Drive에 저장하기 | 1~5와 7 |

먼저 `members/hyeongu/.env.example`을 `members/hyeongu/.env`로 복사한다. `.env`는 커밋되지 않는다. 명령은 모두 저장소 루트에서 실행한다.

## 어디에서 무엇을 설정하나

| 설정하는 곳 | 하는 일 | `.env`에 넣는 값 |
|---|---|---|
| OpenAI | API 키 만들기 | `OPENAI_API_KEY` |
| 내 PC | DB 계정 정하기 | `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `DATABASE_URL` |
| Notion | 표 2개 만들고 연결하기 | `NOTION_TOKEN`, `NOTION_DB_ID`, `NOTION_MEETING_DB_ID` |
| Google Cloud, Calendar | 서비스 계정 만들고 캘린더 공유하기 | `GOOGLE_SERVICE_ACCOUNT_FILE`, `GOOGLE_CALENDAR_ID` |
| Slack 앱 | 권한, 명령어, 요청 주소, 홈 탭 | `SLACK_BOT_TOKEN`, `SLACK_SIGNING_SECRET`, `SLACK_CHANNEL_ID`, `SLACK_USER_ID` |
| GPU가 있는 PC (선택) | 전사 서버 켜기 | `SPEECH_URL`, `SPEECH_TOKEN`, `VOICE_MEMORY` |
| Google Cloud (선택) | Drive 연결하기 | `GOOGLE_DRIVE_TOKEN_FILE` |
| Langfuse (선택) | LLM 호출 기록 보기 | `LANGFUSE_SECRET_KEY`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_BASE_URL` |

모델 이름과 제한 시간 같은 값은 기본값이 있어 넣지 않아도 된다. 기본값은 `src/hyeongu/core/config.py`에 있다.

## 1. OpenAI

API 키를 만들어 `OPENAI_API_KEY`에 넣는다.

## 2. PostgreSQL

Docker가 필요하다. `POSTGRES_*` 세 값을 정하고, `DATABASE_URL`에도 같은 값을 넣은 뒤 켠다.

```powershell
docker compose -f members/hyeongu/compose.yaml up -d --wait
```

## 3. Notion

1. integration을 만들고 토큰을 `NOTION_TOKEN`에 넣는다.
2. 표 두 개를 아래 칸 이름 그대로 만든다.
3. 두 표에 같은 integration을 연결하고, 표 ID를 `.env`에 넣는다.

| 변수 | 표의 칸 |
|---|---|
| `NOTION_DB_ID` (업무) | `제목`(제목), `담당자`(선택), `마감일`(날짜), `상태`(선택), `근거`(텍스트), `회의록 링크`(URL), `run_id`(텍스트), `run_item_key`(텍스트), `calendar_event_id`(텍스트) |
| `NOTION_MEETING_DB_ID` (회의) | `제목`(제목), `회의 날짜`(날짜), `참석자`(텍스트), `run_id`(텍스트) |

## 4. Google Calendar

1. Google Cloud에서 Google Calendar API를 켜고 서비스 계정을 만든다.
2. 키 파일(JSON)을 저장소 밖에 내려받고, 경로를 `GOOGLE_SERVICE_ACCOUNT_FILE`에 넣는다.
3. 테스트 캘린더를 서비스 계정 이메일에 "일정 변경" 권한으로 공유한다.
4. 캘린더 ID를 `GOOGLE_CALENDAR_ID`에 넣는다.

## 5. Slack

Slack은 우리 서버로 요청을 보내므로 서버의 공개 주소가 필요하다. [Slack 앱 설정](https://api.slack.com/apps)에서 아래 순서로 한다.

1. **공개 주소 만들기:** 아래 명령이 보여 주는 `https://…` 주소를 쓴다. 서버는 아직 켜지 않아도 된다.

   ```powershell
   tailscale funnel 8000
   ```

2. **봇 권한(OAuth & Permissions → Bot Token Scopes):**

   | 권한 | 쓰는 곳 |
   |---|---|
   | `chat:write` | 메시지 보내기와 고치기 |
   | `commands` | `/회의등록` 같은 명령어 |
   | `files:read` | 올린 대본과 녹음 받기 |
   | `channels:manage`, `channels:read` | 프로젝트 채널 만들기, 초대, 찾기 |

3. **요청 주소:**

   | Slack 설정 | 값 |
   |---|---|
   | Slash Commands: `/회의등록`, `/프로젝트등록`, `/프로젝트종료` | 셋 모두 `공개 주소/slack/commands` |
   | Interactivity & Shortcuts → Request URL | `공개 주소/slack/interactions` |

4. **홈 탭:** App Home → Show Tabs에서 Home Tab을 켠다.
5. **설치하고 `.env` 채우기:** 앱을 워크스페이스에 설치한다. 권한이나 명령어를 바꾸면 다시 설치한다.
   - `SLACK_BOT_TOKEN`: OAuth & Permissions의 봇 토큰
   - `SLACK_SIGNING_SECRET`: Basic Information의 Signing Secret
   - `SLACK_CHANNEL_ID`: 프로젝트 없이 올린 회의의 업무 현황이 갈 채널. 봇을 이 채널에 초대한다.
   - `SLACK_USER_ID`: 터미널 명령으로 시작한 회의의 승인자. Slack에서 올릴 때는 입력창에서 고른다.
6. **서버 켜기:** 1~5번의 값이 `.env`에 모두 있어야 켜진다.

   ```powershell
   uv run --project members/hyeongu uvicorn hyeongu.server:app --port 8000
   ```

## 6. 전사 서버 (선택)

녹음을 올릴 때만 필요하다. 없으면 대본 파일만 받는다.

1. NVIDIA GPU가 있는 PC에서 [전사 서버](../speech/README.md)를 설치하고 켠다. 명령은 그 문서의 "설치"와 "켜기"에 있다. 전사 서버는 `.env`가 아니라 **환경 변수**를 읽는다.
2. 회의 서버의 `.env`에 `SPEECH_URL`과 `SPEECH_TOKEN`을 넣는다. 값은 전사 서버를 어디에서 켜는지에 따라 다르다.

   | 값 | 넣는 곳 | 회의 서버와 같은 PC | 다른 PC |
   |---|---|---|---|
   | `SPEECH_HOST` | 전사 서버의 환경 변수 | 넣지 않는다 | 전사 서버 PC의 Tailscale IP. `http://`와 포트는 빼고 넣는다 |
   | `SPEECH_URL` | 회의 서버의 `.env` | `http://127.0.0.1:8100` | `http://전사 서버 PC의 Tailscale IP:8100` |
   | `SPEECH_TOKEN` | 양쪽 모두 | 직접 정한 같은 값 | 직접 정한 같은 값 |

3. 목소리를 기억해 다음 회의에서 이름을 붙이려면 `VOICE_MEMORY=true`를 넣는다. 목소리 특징은 민감한 정보이므로 **참여자가 모두 동의했을 때만 켠다.**

## 7. Google Drive (선택)

연결하면 등록이 끝난 회의의 대본과 녹음을 `Dispatch/프로젝트/날짜 회의 이름/`에 저장한다. 실제 대화와 목소리가 저장되므로 폴더를 공유할 때 주의한다.

1. Google Cloud에서 Google Drive API를 켠다.
2. Google Auth Platform에서 앱을 만든다. 게시 상태는 테스트로 두고, 저장할 계정을 테스트 사용자로 추가한다.
3. 데스크톱 앱 OAuth 클라이언트를 만들어 JSON 파일을 저장소 밖에 내려받는다.
4. `GOOGLE_DRIVE_TOKEN_FILE`에 토큰을 저장할 경로를 넣는다. 이것도 저장소 밖이어야 한다.
5. 아래 명령을 실행하고 브라우저에서 저장할 계정으로 허락한다.

```powershell
uv run --project members/hyeongu python -m hyeongu.integrations.drive_login <클라이언트 JSON 경로>
```

테스트 상태에서는 **7일 뒤 연결이 끊긴다.** 그때마다 5번을 다시 한다.

## 바꾼 뒤에 할 일

| 바꾼 것 | 할 일 |
|---|---|
| `.env` | 회의 서버를 껐다 켠다 |
| 공개 주소 | Slack의 요청 주소 네 곳(명령어 3개, Interactivity)을 고친다 |
| Slack 권한, 명령어 | 앱을 다시 설치한다 |
| `SPEECH_TOKEN` | 전사 서버와 회의 서버 양쪽을 같게 고치고 둘 다 다시 켠다 |
