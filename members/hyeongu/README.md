# 정현구 구현

회의 전사본에서 할 일·결정·미결을 뽑고, 사람 승인 후 Notion·Calendar·Slack에 반영하는 LangGraph 워크플로우.

> 2026-12-24 기준 추출·검증·승인 대기, DB 저장, Slack 입력창으로 회의 올리기, 버튼 승인, Notion과 Calendar 쓰기까지 동작한다. 등록하다 실패하면 만든 것을 되돌리고, 등록한 업무는 Slack에서 상태를 바꿀 수 있다. 같은 프로젝트의 다음 회의에서 나온 기한·담당자 변경과 취소도 승인받아 반영한다. 최종용 전사본 27회 결과는 `results/hyeongu/`에, T1~T8 시험 결과는 [tests/scenarios/README.md](tests/scenarios/README.md)에 있다.

## 실행 방법

Python 3.13과 uv가 필요하다. 모든 명령은 저장소 루트에서 실행한다.

1. `members/hyeongu/.env.example`을 `members/hyeongu/.env`로 복사하고 `OPENAI_API_KEY`를 채운다. 평가 실행에는 이 값만 있으면 된다.
2. 평가셋 회의를 돌려 결과 파일을 만든다. 실제 OpenAI API를 호출한다.

```powershell
uv run --project members/hyeongu hyeongu P1 --trial 1
```

결과는 `results/hyeongu/`(연습용은 `practice/`)에 저장된다. 이미 있는 회차는 다시 돌리지 않는다. 연습용만 `--overwrite`로 덮어쓸 수 있다.

최종용 전사본 27회는 한 번에 돌린다. 도중에 멈추면 다시 실행한다. 결과가 있는 회차는 건너뛴다.

```powershell
$env:PYTHONIOENCODING='utf-8'; uv run --project members/hyeongu python -m hyeongu.evaluation.final
```

녹음부터 실행하려면 [전사 서버](speech/README.md)를 켜고 녹음 파일을 넘긴다. 최종용은 이름이 회의 ID인 녹음 11개(`M1.m4a` 등)를 한 폴더에 두고 33회를 돌린다. 만든 대본은 결과 파일 옆에 `.transcript.txt`로 저장된다.

```powershell
uv run --project members/hyeongu hyeongu P1 --trial 1 --audio C:/recordings/P1.m4a
```
```powershell
$env:PYTHONIOENCODING='utf-8'; uv run --project members/hyeongu python -m hyeongu.evaluation.final --audio C:/recordings
```

3. 결과 파일을 검사한다.

```powershell
$env:PYTHONIOENCODING='utf-8'; uv run --project members/hyeongu python shared/tools/validate.py results/hyeongu/practice/P1_transcript_r1.json
```

### 승인과 거절까지 돌리기

Docker가 필요하다. `.env`에 `POSTGRES_*`와 `DATABASE_URL`을 채우고 DB를 켠다. 승인하면 Notion과 Google Calendar에 실제로 쓴다. `GOOGLE_SERVICE_ACCOUNT_FILE`(키 파일 경로)과 `GOOGLE_CALENDAR_ID`를 채우고, 캘린더를 서비스 계정 이메일에 "일정 변경" 권한으로 공유한다. Notion은 `.env`에 `NOTION_TOKEN`과 아래 두 표의 ID가 필요하고, 두 표에 같은 integration을 연결해야 한다.

| 변수 | 표의 칸 |
|---|---|
| `NOTION_DB_ID` (할 일) | `제목`(제목), `담당자`(선택), `마감일`(날짜), `상태`(선택), `근거`(텍스트), `회의록 링크`(URL), `run_id`(텍스트), `run_item_key`(텍스트), `calendar_event_id`(텍스트) |
| `NOTION_MEETING_DB_ID` (회의) | `제목`(제목), `회의 날짜`(날짜), `참석자`(텍스트), `run_id`(텍스트) |

```powershell
docker compose -f members/hyeongu/compose.yaml up -d --wait
```
```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner start P2
```

승인 대기가 되면 승인자에게 DM으로 승인 메시지가 간다. 명령으로 시작하면 승인자는 `SLACK_USER_ID`이다. 메시지가 가지 않았으면 `notify <run_id>`로 다시 보낸다.

할 일마다 등록할지 고를 수 있다. `확정` 할 일은 기본값이 `등록`이고, `확인 필요` 할 일은 담당자를 골라야 등록된다. `미등록`인 것은 승인해도 Notion과 Calendar에 쓰지 않는다. 명령으로 승인하면(`resume`) `확정` 할 일을 모두 등록한다.

참석자 모두가 같은 업무를 하나씩 맡았으면(업무명과 기한이 같을 때) `전체 (4명)` 한 줄로 보여 준다. 담당자가 비어 있는 업무에도 `전체`를 고를 수 있다. 등록은 참석자마다 하나씩 하므로 완료도 각자 표시한다(D39).

버튼을 받으려면 서버를 켜고, 공개 주소의 `/slack/interactions`를 Slack 앱의 Interactivity Request URL에 등록한다.

```powershell
uv run --project members/hyeongu uvicorn hyeongu.server:app --port 8000
```
```powershell
tailscale funnel 8000
```

Slack에서 회의를 올리려면 Slack 앱의 Slash Commands에 `/회의등록`, `/프로젝트등록`, `/프로젝트종료`를 만들고 모두 Request URL에 `/slack/commands`를 등록한 뒤 앱을 다시 설치한다. 프로젝트 채널에서 `/회의등록`을 치면 그 프로젝트가 골라져 있다. 봇에 `files:read` 권한도 필요하다.

- 명령 → [회의 등록]: 프로젝트(없어도 됨), 참석자, 결정권자(선택), 승인자, 대본 파일(`.txt`, `.md`)이나 녹음 파일(`.m4a`, `.mp3`, `.wav` 등)을 받는다. 녹음은 [전사 서버](speech/README.md)를 켜고 `.env`에 `SPEECH_URL`과 `SPEECH_TOKEN`을 넣어야 처리한다.
- 프로젝트를 만들면 Slack 채널(`dispatch-…`)이 생기고 참여자를 초대한다. 등록한 할 일의 현황이 여기로 간다. 봇에 `channels:manage`(생성, 초대)와 `channels:read`(이름으로 찾기) 권한이 필요하다. 권한이 없거나 단발성 회의면 `SLACK_CHANNEL_ID`를 쓴다.
- `/프로젝트종료`는 프로젝트를 회의 등록 목록에서 빼고 채널을 보관한다. 만든 사람과 연결된 참여자만 할 수 있다. Slack에서 채널만 보관하면 목록에는 남는다.
- 등록이 끝나면 Slack에 연결한 담당자는 DM을 받고, 상태를 `시작 전`, `진행 중`, `완료`, `보류`, `취소`로 바꿀 수 있다. 연결하지 않은 담당자의 할 일은 채널 현황에서 누구나 바꾼다. 바꾸면 Notion의 `상태`도 바뀌고, `취소`면 Calendar 일정을 지운다. 메시지가 가지 않았으면 `notify <run_id>`로 다시 보낸다.
- 앱의 홈 탭에 승인할 회의와 모든 회의의 내 업무가 모인다(D40). Slack 앱 설정의 App Home에서 Home Tab을 켜야 하고, 켜기 전에 등록한 업무는 `home` 명령을 한 번 실행하면 나온다: `uv run --project members/hyeongu python -m hyeongu.workflow.runner home`
- 같은 프로젝트의 다음 회의를 올리면 승인 메시지에 이전 업무의 변경이 나온다. 변경마다 `반영`, `미반영`을 고른다. 바뀌었거나 그대로 다시 말한 이전 업무("예정대로 10일에 할게요")와 같은 일로 보이는 새 업무는 기본값이 `미등록`이다.
- Google 계정을 연결하면 승인한 회의의 대본과 녹음을 그 계정의 Drive에 저장한다. 아래 "Drive 연결"을 본다.
- 대본은 한 줄에 `이름: 내용` 하나씩 적는다. 앞에 `[00:12]`나 `[U01]`이 있어도 된다.

버튼 대신 명령으로도 처리할 수 있다. 출력된 실행 ID로 승인하거나(`approve`) 거절한다(`reject`). 프로그램을 껐다 켜도 이어진다.

```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner resume <run_id> approve
```
```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner log <run_id>
```

분석하는 도중에 프로그램이 꺼졌으면(`RECEIVED`, `VALIDATED`, `PLANNED`) 끝난 단계 다음부터 이어서 승인 메시지까지 보낸다. 입력창을 제출하면 Slack에 응답하기 전에 실행을 만들므로, 응답한 직후 꺼진 회의도 이어서 할 수 있다. 승인한 뒤 쓰거나 되돌리는 도중에 프로그램이 꺼졌으면(`EXECUTING`, `COMPENSATING`) 이어서 끝낸다. 이미 만든 것은 건너뛴다. 만들었는지 확인되지 않으면 나머지를 되돌리고 `MANUAL_REQUIRED`로 끝난다.

```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner continue <run_id>
```

### Drive 연결 (선택)

연결하지 않으면 저장만 건너뛰고 나머지는 그대로 동작한다. 연결하면 등록이 끝난 회의마다 `Dispatch/프로젝트/날짜 회의 이름/`에 `대본.txt`와 녹음을 저장한다. 프로젝트가 없는 회의는 `Dispatch` 바로 아래에 저장한다. 실제 대화와 목소리가 저장되므로 폴더를 공유할 때 주의한다.

1. Google Cloud에서 Google Drive API를 켠다.
2. Google Auth Platform에서 앱을 만들고, 게시 상태는 테스트로 둔 채 저장할 계정을 테스트 사용자로 추가한다. 테스트 상태면 7일 뒤 연결이 끊기므로 5번을 다시 한다.
3. 데스크톱 앱 OAuth 클라이언트를 만들어 JSON 파일을 저장소 밖에 내려받는다.
4. `.env`의 `GOOGLE_DRIVE_TOKEN_FILE`에 토큰을 저장할 경로를 넣는다. 저장소 밖이어야 한다.
5. 아래 명령을 실행하고 브라우저에서 저장할 계정으로 허락한다.

```powershell
uv run --project members/hyeongu python -m hyeongu.integrations.drive_login <클라이언트 JSON 경로>
```

저장하지 못해도 등록은 `SUCCEEDED`로 남고, 승인 메시지에 경고가 나온다. 아래 명령으로 다시 저장한다. 이미 올린 파일은 건너뛴다.

```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner archive <run_id>
```

## 시험

T1~T8을 pytest로 확인한다. LLM과 외부 서비스는 가짜라 API 키가 필요 없고, 외부로 연결하려 하면 실패한다. PostgreSQL만 켜고 `DATABASE_URL`을 `.env`나 환경 변수로 넣는다. 시험용 DB를 새로 만들어 쓰고 지우므로 개발 DB는 바뀌지 않는다.

```powershell
uv run --project members/hyeongu pytest members/hyeongu/tests
```

`-k t6`을 붙이면 T6만 돈다. `--real`을 붙이면 `.env`의 테스트 계정으로 실제 Notion, Calendar, Slack에 쓰는 시험도 함께 돈다. 만든 것은 끝날 때 지운다. T3은 외부에 쓰지 않아 가짜 시험에만 있다.

## 도구와 모델

- LangGraph(평가는 메모리, 승인 실행은 PostgreSQL 체크포인터), PostgreSQL 17, OpenAI SDK(Responses API, 구조화 출력), Pydantic
- 추출 모델: OpenAI `gpt-6-luna`, reasoning effort는 모델 기본값(medium)

비용은 2026-12-22 [공식 가격표](https://developers.openai.com/api/docs/pricing) 정가로 계산한다(100만 토큰당 달러).

| 입력 토큰 | 입력 | 캐시 입력 | 캐시 쓰기(30분) | 출력 |
|---|---|---|---|---|
| 272,000 이하 | 0.10 | 0.01 | 0.125 | 0.50 |
| 272,000 초과 (요청 전체에 적용) | 0.20 | 0.02 | 0.25 | 0.75 |

## 흐름

녹음을 올리면 그래프를 시작하기 전에 전사 서버가 글로 옮기고 화자를 나눈다. LLM이 대화와 역할을 보고 화자에 참석자 이름을 붙이며, 참석자가 아닌 이름은 코드가 뺀다. 이름이 틀렸으면 승인 메시지에서 골라 바꾸고 `이름 고쳐서 다시 분석`을 누른다. 전사는 다시 하지 않고 업무만 다시 뽑는다. 그다음부터는 대본을 올렸을 때와 같다.

`.env`에 `VOICE_MEMORY=true`를 넣으면 프로젝트 회의를 승인할 때 확인된 이름으로 목소리 특징을 저장하고, 다음 회의에서 비교해 이름을 붙인다(D38). 녹음은 저장하지 않지만 목소리 특징도 민감한 정보이므로 **참여자가 모두 동의했을 때만 켠다.** 전사 서버도 이 기능이 있는 코드여야 한다.

```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner voices
```
```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner voice "프로젝트 이름" "사람" off
```

앞의 것은 기억한 사람을 보여 주고, 뒤의 것은 그 사람의 목소리를 지우고 다시 저장하지 않는다. 프로젝트를 종료하면 모두 지운다.

```
load → extract → clean → verify → find_changes → wait_approval → execute → apply_changes → notify
          └ 재시도할 수 있는 오류면                      │             └ 실패하면 compensate
            최대 3번, 아니면 fail ┘                      └ 거절하면 reject
```

- **extract:** LLM이 할 일·결정·미결을 뽑는다. 요청마다 횟수, 토큰, 비용을 기록한다.
- **clean:** 할 일과 근거가 같은 결정·미결을 빼고, 명단에 없는 담당자를 비운다. 비운 담당자의 원래 이름은 감사로그의 `cleared_owners`에 남긴다.
- **verify:** 근거가 대본에 있는지, 담당자가 참석자인지, 기한이 회의 날짜보다 빠르지 않은지 검사한다. 녹음으로 만든 대본은 문장이 여러 줄로 쪼개지므로, 근거와 거의 같은 말을 가까운 줄에서 찾아 원문으로 바꾼 뒤 검사한다. 마지막 시도에도 근거를 찾지 못한 항목은 빼고 승인 메시지에 보여 준다.
- **find_changes:** 같은 프로젝트의 끝나지 않은 업무 중에서 이번 회의에서 기한이나 담당자가 바뀌거나 취소된 것, 그대로 다시 말한 것을 LLM이 찾는다. 코드가 업무 번호, 근거, 담당자, 기한을 검사해 틀린 제안은 뺀다. 프로젝트가 없는 회의와 평가 실행에서는 LLM을 부르지 않는다.
- **wait_approval:** `interrupt()`로 멈춘다. Slack 메시지에서 할 일, 결정, 미결을 보고 지정된 승인자가 승인하거나 거절한다. `확인 필요` 할 일은 담당자를 고른 것만 등록한다. 평가 실행은 여기서 멈춘 결과를 저장하고 끝난다.
- **execute:** Notion에 회의 페이지(결정, 미결, 확인이 필요한 업무)와 `확정` 할 일을 쓰고, Calendar에 마감 일정을 만든 뒤 다시 읽어 비교한다. 만든 것은 `external_items` 테이블에 적는다. 결과를 모르는 쓰기는 먼저 조회한다. 없으면 Notion은 `MANUAL_REQUIRED`로 넘기고, Calendar는 같은 ID로 다시 보낸다.
- **apply_changes:** 승인한 변경을 `tasks` 테이블, Notion, Calendar에 반영한다. 제안한 뒤에 바뀐 업무와 사람이 고친 값은 덮어쓰지 않는다. 반영하지 못하면 되돌리지 않고 승인 메시지와 업무 메시지에 경고를 보여 준다.
- **compensate:** 외부 서비스에 쓰다가 실패하면 Calendar 일정 → Notion 업무 → 회의 페이지 순서로 지운다. 모두 지우면 `COMPENSATED`, 사람이 고쳤거나 지우지 못한 것이 있으면 `MANUAL_REQUIRED`이고 승인 메시지에 남은 것과 직접 지우는 방법을 보여 준다.
- **notify:** 채널에 업무 현황을, 연결된 담당자에게 DM을 보낸다.

그래프가 `SUCCEEDED`로 끝난 뒤, Google 계정을 연결했으면 회의 파일을 Drive에 저장한다. 만들 파일의 ID를 먼저 받아 `external_items`에 적으므로, 다시 해도 같은 파일이 두 개 생기지 않는다.

설계 이유는 [docs/decisions.md](docs/decisions.md)에 있다.

## 아직 안 되는 것

- 목소리 기억은 같은 팀 4명의 회의 3개로만 확인했다. 이어서 한 말이 적은 사람은 목소리로 알아보지 못하고 대화로 짐작한다.
- 녹음의 화자 이름은 자주 틀릴 수 있다. 80분짜리 실제 회의(화자 4명)에서 AI가 붙인 이름은 2명만 맞았다. 승인 메시지에서 고친 뒤 뽑은 업무는 모두 맞았고, Notion과 Calendar에 등록했다. 한 문장만 다른 사람에게 붙은 것은 고칠 수 없다.
- 최종용 녹음 33회는 아직 돌리지 않았다.
