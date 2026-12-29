# 등록할 곳 준비하기 (ACCOUNTS.md)

봇이 실제로 쓰려면 Notion 과 Google 에 한 번 준비가 필요하다. Slack 앱은 [SLACK.md](SLACK.md) 에서 먼저 만든다. 준비가 끝나기 전에도 `slack_door --dry` 로 연습할 수 있다.

- 테스트 워크스페이스와 테스트용 구글 계정을 쓴다. 회사의 운영 DB 나 실제 고객의 캘린더에 붙이지 않는다
- 토큰과 비밀 값은 `members/youngmin/.env` 에만 넣는다. 채팅창 · 문서 · 스크린샷에 붙이지 않는다
- 화면의 이름은 2026-12-28 에 공식 문서에서 옮겼다. 한국어 화면에서는 이름이 다르다 (예: Content access 는 `콘텐츠 사용 권한`)

## 1. Notion

### 1-1. 표 두 개 만들기

속성의 **이름과 종류를 아래와 똑같이** 만든다. 다르면 봇이 켜질 때 어느 속성인지 말하고 멈춘다. 속성을 더 만드는 것은 괜찮다.

**회의록 DB**

| 속성 | 종류 |
|---|---|
| `제목` | 제목 (Title) |
| `회의한 날` | 날짜 (Date) |
| `참석자` | 다중 선택 (Multi-select) |
| `결정권자` | 다중 선택. 여러 명일 수 있다 |
| `승인 시각` | 날짜 |
| `항목 키` | 텍스트 (Text) |

**할 일 DB**

| 속성 | 종류 |
|---|---|
| `할 일` | 제목 |
| `담당자` | 선택 (Select. 사람 속성이 아니다) |
| `기한` | 날짜 |
| `상태` | 선택 (Select. "상태" 종류가 아니다) |
| `확정` | 선택 |
| `회의` | 관계형 (Relation) → **회의록 DB** |
| `완료일` | 날짜 |
| `보고자` | 선택 |
| `항목 키` | 텍스트 |

- 선택과 다중 선택의 선택지는 비워 둬도 된다. 봇이 처음 쓸 때 생긴다
- 사람 이름은 적힌 그대로 선택지가 된다. "김도윤" 과 "김도윤 팀장" 은 다른 선택지이므로 접수 창에서 이름을 늘 같게 적는다. 이름의 쉼표는 빈칸으로 바꾼다 (Notion 이 받지 않는다)
- `완료일` 과 `보고자` 는 6단계(완료 보고)에서 쓴다. 지금은 비어 있다
- `항목 키` 는 봇이 같은 것을 두 번 쓰지 않으려고 찾아보는 값이다. 지우거나 고치지 않는다. 보기에서 숨기는 것은 괜찮다

### 1-2. 봇의 연결 만들기

1. https://app.notion.com/developers/connections → **Developer connections** → **New connection**. 워크스페이스 소유자만 만들 수 있다
2. 인증 방법은 **API token** → **Create connection**
3. **Configuration** 탭에서 권한은 **읽기(Read content)** · **넣기(Insert content)** · **고치기(Update content)** 셋을 켠다. 고치기는 등록이 막혔을 때 만든 줄을 휴지통으로 보내는 데만 쓴다 (D-052). 사용자 정보는 필요 없다
4. 같은 탭에서 토큰을 복사해 `.env` 의 `NOTION_TOKEN` 에 넣는다. 만료 기간을 고르면 그날 봇이 멈추므로 적어 둔다

### 1-3. 표를 봇에게 열어 주기

연결을 만들어도 봇은 아무 페이지도 보지 못한다. 회의록 DB 와 할 일 DB 를 **둘 다** 연다.

- 연결 설정의 **Content access**(`콘텐츠 사용 권한`) **→ Edit access** 에서 두 DB 를 고르거나, DB 페이지의 ••• → **Connections → + Add connection** 에서 이 봇을 고른다

### 1-4. ID 두 개

DB 설정의 **Manage data sources** 에서 data source ID 를 복사한다. **주소창에 있는 ID 는 DB 의 것이라 쓸 수 없다.**

| `.env` 이름 | 값 |
|---|---|
| `NOTION_MINUTES_ID` | 회의록 DB 의 data source ID |
| `NOTION_TASKS_ID` | 할 일 DB 의 data source ID |

## 2. Google Calendar 와 Drive

봇은 사람의 구글 계정으로 로그인해 **자기가 만든 캘린더에만** 쓴다. 원래 있던 캘린더의 일정은 읽을 수도 고칠 수도 없다. 캘린더의 목록만 읽는다. Drive 도 같다. **이 앱이 만든 폴더와 파일만** 보이고, 원래 있던 파일은 보지 못한다.

### 2-1. 구글 클라우드 (한 번)

https://console.cloud.google.com 에서

1. 새 프로젝트를 만든다
2. **APIs & Services → Library** 에서 **Google Calendar API** 와 **Google Drive API** 를 둘 다 켠다
3. **Google Auth platform → Branding → Get Started**: 앱 이름, 문의 메일, Audience 는 **External**, 연락 메일 → 동의 → **Create**
4. **Audience → Test users → Add users**: 로그인할 구글 계정을 넣는다. 넣지 않은 계정은 로그인할 수 없다
5. **Data Access → Add or Remove Scopes** 에 아래 셋을 넣고 저장한다
   - `https://www.googleapis.com/auth/calendar.app.created` — 봇이 만든 캘린더와 그 안의 일정
   - `https://www.googleapis.com/auth/calendar.calendarlist.readonly` — 캘린더 목록 읽기
   - `https://www.googleapis.com/auth/drive.file` — 이 앱이 만든 Drive 파일과 폴더
6. (이미 만들었으면 건너뛴다) **Clients → Create Client → Desktop app** → 받은 값을 `.env` 의 `GOOGLE_CLIENT_ID` · `GOOGLE_CLIENT_SECRET` 에 넣는다

### 2-2. 로그인 (7일마다)

```bash
uv run --project members/youngmin python -m meeting_note_agent.google_login
```

브라우저에서 권한 **세 개를 모두** 허용한다. 끝나면 `.env` 의 `GOOGLE_REFRESH_TOKEN` 이 채워진다. 토큰은 화면에 나오지 않는다.

**테스트 상태의 앱은 로그인이 7일 뒤에 끝난다.** 봇은 켤 때와 등록하기 직전에 이것을 확인하고, 끝났으면 아무것도 쓰지 않고 멈춘다. 발표나 시연 전날 다시 로그인한다.

**12-28 에 권한이 둘에서 셋으로 늘었다.** 전에 받은 토큰에는 Drive 권한이 없어 봇이 "구글 권한이 모자람" 으로 멈춘다. 2-1 의 2번과 5번을 한 뒤 다시 로그인한다.

### 2-3. 캘린더 공유 (손으로)

봇은 필요할 때 캘린더를 만든다: 공통 캘린더 `회의록 · 공통` 하나와, 기한 있는 일을 처음 받은 사람마다 `할 일 · 이름` 하나. 봇에게는 공유할 권한이 없다. 구글 캘린더의 설정 → **특정 사용자와 공유** 에서 사람이 한 번씩 공유한다. 공유하기 전에는 로그인한 계정에만 보인다.

캘린더의 설명에 있는 `회의록 봇이 만든 캘린더입니다.` 는 봇이 자기 것을 알아보는 표시다. 지우면 DB 를 새로 만들었을 때 같은 이름의 캘린더가 하나 더 생길 수 있다.

### 2-4. 원본 보관 폴더

[접수] 를 누르면 봇이 내 드라이브에 `회의록 보관` 폴더를 만들고 올린 파일의 원본을 넣는다. 이름은 `회의한 날 제목.확장자` 다.

- 로그인한 계정에만 보인다. 다른 사람이 봐야 하면 폴더를 손으로 공유한다. 회의 원문이므로 볼 사람만 넣는다
- 폴더의 이름을 바꾸거나 옮겨도 봇은 표시로 알아본다. 휴지통에 넣으면 다음 접수 때 새로 만든다
- 봇은 지우지 않는다. 거절한 회의의 원본도 남으므로 필요 없으면 사람이 지운다

## 3. 켜기

1. [slack-manifest.yaml](../slack-manifest.yaml) 이 바뀌었다 (봇이 DM 을 보낼 수 있게 메시지 탭을 켠다). https://api.slack.com/apps → 이 앱 → **App Manifest** 에 새 내용을 붙여 저장한다. 다시 설치하라는 안내가 나오면 따른다
2. 12-28 이전에 봇을 켠 적이 있으면 `data/runs.db` 에 **가짜로 등록한 기록**이 들어 있다. 그대로 두면 그때 올린 파일은 "이미 등록됐습니다" 로 막힌다. 봇을 끈 뒤 연습용 이름으로 옮긴다

   ```bash
   cd members/youngmin/data
   ls                                   # dry.db 가 이미 있으면 멈추고 어느 쪽을 남길지 정한다
   for f in runs.db runs.db-wal runs.db-shm; do [ -e "$f" ] && mv -n "$f" "dry.db${f#runs.db}"; done
   cd -
   ```

3. 켠다

   ```bash
   uv run --project members/youngmin python -m meeting_note_agent.slack_door          # 승인하면 실제로 등록한다
   uv run --project members/youngmin python -m meeting_note_agent.slack_door --dry    # 연습. 승인해도 밖에 쓰지 않는다
   ```

켤 때 네 곳(Notion · Calendar · Slack · Drive)을 **읽기만 해서** 확인한다. 준비가 덜 됐으면 까닭을 말하고 꺼진다. 연습과 실제는 저장소가 다르다 (`data/dry.db` · `data/runs.db`). 연습한 파일도 실제로 등록할 수 있다.

## 4. 실제로 확인할 것

시험은 가짜 서버로 돈다. 아래는 진짜로 해 봐야 안다. 결과를 PR 본문의 "확인한 것" 에 적는다.

| # | 해 볼 것 | 기대하는 것 | 다르면 |
|---|---|---|---|
| 1 | 연습용 회의(P1 이나 P2) 하나를 올려 승인까지 | 회의록 1건 · 할 일 줄 · 캘린더 일정 · DM · 닫는 안내의 수가 서로 맞는다 | 터미널의 오류 줄을 AI 에게 준다 (토큰은 가린다) |
| 2 | 닫는 안내가 "등록했습니다" 로 끝나는가 | 그렇다. 만든 것을 모두 다시 찾았다는 뜻이다 | "정리해야" 로 끝나면 방금 만든 줄이 Notion 찾기에 늦게 나오는 것일 수 있다. `notion.py` 의 기다리는 시간을 늘린다 |
| 3 | 접수 창에 내 멤버 ID 를 적은 사람과 `외부` 로 적은 사람을 함께 둔다 | 앞사람의 일은 "내 할 일" DM 으로, 뒷사람의 일은 승인자의 "승인한 뒤 할 일" DM 으로 온다. 앞사람이 승인자 본인이면 한 통에 모두 온다 | `messages_tab_disabled` 면 3절 1번을 하지 않은 것이다 |
| 4 | 같은 사람이 기한 있는 일을 받는 회의를 하나 더 등록한다 | 캘린더가 새로 생기지 않고 있던 곳에 들어간다 | AI 에게 알린다 |
| 5 | 봇이 만든 사람별 캘린더를 구글에서 지우고 하나 더 등록한다 | 새로 만들어 넣는다 | |
| 6 | 처음 나온 사람이 선택지로 생기는가 | 참석자 · 담당자에 이름이 들어간다 | 403 이나 선택지 오류로 막히면 연결의 권한 셋을 다시 본다 (1-2 의 3번) |
| 7 | 회의록 페이지의 결정 · 할 일 · 근거 · 미결, 할 일의 `회의` 연결 | 승인한 내용과 같다 | |
| 8 | 등록 도중 터미널에서 Ctrl+C → 다시 켠다 | 이어서 끝나고 같은 줄이 둘이 되지 않는다. DM 을 보내던 중이었으면 "직접 전해 주세요" 로 끝날 수 있다 | |
| 9 | 7일 뒤에 켠다 | "구글 로그인이 끝났습니다" 로 멈춘다 | |
| 10 | 회의 하나를 올려 [접수] 를 누르고 Drive 를 본다 | `회의록 보관` 폴더에 파일이 하나 있고, 열면 올린 글과 같다 (한글이 깨지지 않는다) | 터미널의 오류 줄을 AI 에게 준다 |
| 11 | 10번의 회의를 거절한다 | "보관본은 Drive 에 남아 있습니다" 라고 하고, 파일이 남아 있다 | |
| 12 | 11번의 파일을 다시 올려 [접수] 를 누른다 | Drive 의 파일이 하나 그대로다 | 둘이면 Drive 의 찾기가 늦은 것일 수 있다. AI 에게 알린다 |
| 13 | 캘린더 쓰기를 일부러 막고 등록한다 (5절의 T7) | "모두 되돌렸습니다" 로 끝난다. Notion 줄은 휴지통에 있고, 새 일정과 새 캘린더가 없고, DM 이 가지 않는다 | "되돌리지 못함 (403 …)" 이면 연결에 고치기 권한이 없는 것이다. 404 면 휴지통에 있는 줄을 읽지 못하는 것이니 AI 에게 알린다 |
| 14 | 되돌린 회의의 파일을 다시 올려 승인한다 | 처음처럼 등록된다 | 시나리오 실행기는 시험마다 저장소가 달라 이것을 보지 못한다. 평소의 봇에서 되돌리기가 일어났을 때 본다 |

**2026-12-28 에 확인한 것** (테스트 계정, P2 1건)

- 1 · 2번: 회의록 1 · 할 일 5 · 공통 일정 1 · 사람별 일정 3 · 직접 전달 DM 1통이 대장과 맞았고 "등록했습니다" 로 끝났다. Notion 줄은 모두 다시 찾아졌다. 쓰고 몇 초 뒤에 찾은 것이라 쓴 직후에도 보이는지는 모른다
- 3번의 절반: 외부 인원과 셋째 칸을 비운 사람의 일이 승인자의 DM 한 통으로 왔다. 이 확인 뒤에 두 DM 의 모양을 바꿨다 (D-048)
- 6번: 처음 나온 이름이 든 줄이 거절되지 않고 만들어졌다
- 3번: 멤버 ID 를 적은 사람이 승인자 본인일 때, 맡은 일 · 직접 전할 일 · 담당자를 정할 일이 새 모양(D-048)의 DM 한 통으로 왔다 (T1). **승인자가 아닌 담당자에게 따로 가는 DM 은 아직이다**
- 4번: T6 과 T1 의 사람별 일정이 같은 캘린더 셋에 들어갔다
- 10 ~ 12번: 보관본이 생기고, 거절한 뒤에도 남고, 같은 파일을 다섯 번 올려도 Drive 의 파일은 하나였다. 열어서 글이 같은지는 보지 않았다
- 13번: T7 에서 만든 것이 모두 되돌려졌고, 10초 뒤 Notion 과 Google 에 다시 물어도 없었다
- 남은 것: 3번의 나머지, 5 · 7 · 8 · 9 · 14번, 10번의 글 대조

13번은 손으로 만들기 어렵다. 등록하기 직전에 도구를 모두 확인하므로, 미리 막아 두면 하나도 쓰지 않고 `FAILED` 로 끝난다. 쓰는 도중에 막는 것은 시나리오 실행기(5절)가 한다.

등록이 막히면 봇이 만든 것을 스스로 되돌린다. **끝까지 등록된 회의를 거두는 기능은 없다.** 잘못 등록한 것은 사람이 지운다.

## 5. 발제 시험 T1 ~ T8 돌리기

`scenario_run` 은 평소의 봇을 그대로 켜고, 정해 둔 고장을 내고, 끝나면 Notion 과 Google 에 다시 물어 판정한다. 올리고 누르는 것은 사람이 한다. 예상은 코드의 표(`CASES`)에 있다. **코드를 먼저 커밋하고 돌린다.**

**돌리기 전에**

1. 평소의 봇(`slack_door`)을 끈다. 둘이 켜져 있으면 올린 파일이 평소의 봇으로 가서 `runs.db` 에 등록될 수 있다
2. Notion 연결에 고치기 권한(Update content)이 켜져 있어야 한다 (1-2). 없으면 T7 이 "되돌리지 못함 (403 …)" 으로 실패한다
3. Drive API 를 켜고 `drive.file` 까지 허용해 다시 로그인해 둔다 (2-1, 2-2)

**돌리는 차례** (밖에 남는 것이 없는 시험부터)

```bash
uv run --project members/youngmin python -m meeting_note_agent.scenario_run T3    # 이어서 T2 · T7 · T6 · T1 · T8
```

| 차례 | 시험 | 내가 하는 것 | 예상 상태 | 끝난 뒤 밖에 남는 것 |
|---|---|---|---|---|
| 1 | T3 | 없음 (가짜 LLM) | `FAILED` 둘 | 없음 |
| 2 | T2 | P2 를 올리고 [거절] | `REJECTED` | 보관본 1 |
| 3 | T7 | 올리고 [승인]. 사람별 일정의 첫 쓰기를 막는다 | `COMPENSATED` | 보관본 1. 회의록 · 할 일 · 공통 일정은 만들었다가 없앤다 |
| 4 | T6 | 올리고 [승인]. 회의록은 쓰고 답만 버린다 | `SUCCEEDED` | 전부 하나씩 |
| 5 | T1 | 올리고, 화면에 "이제 [승인] 을" 이 나오면 [승인] | `SUCCEEDED` | 전부 하나씩. T4 · T5 는 실행기가 이어서 넣는다 |
| 6 | T8 | 올리고 [승인]. T7 에 더해 회의록의 휴지통 호출도 막는다 | `MANUAL_REQUIRED` | 회의록 1 · 보관본 1 |

- 접수 창에 적을 제목 · 날짜 · 참석자는 켤 때 화면에 나온다. 그대로 옮긴다. T1 에서 참석자 한 명의 셋째 칸에 내 멤버 ID 를 적으면 본인에게 가는 DM(4절 3번)도 함께 본다
- T3 을 뺀 시험마다 LLM 을 실제로 한 번 부른다
- 끝나면 `✅ 통과` 나 `❌ 실패` 와 어긋난 것이 나온다. 기록은 `tests/scenarios/<시험>_r<회차>.json` 이다. 실패해도 지우지 않고, 고친 뒤 같은 명령을 다시 주면 다음 회차가 된다
- 그만두려면 Ctrl+C. 이미 올린 회의가 있으면 그 자리의 상태로 실패를 기록한다. 등록하는 중에는 끊지 않는다. 시험의 저장소는 다시 열지 않으므로 반쯤 쓴 것이 남는다
- 접수를 기다리다 그만둔 시험의 Slack 메시지에는 버튼이 남는다. 그 시험의 저장소를 다시 열지 않으므로 눌러도 이어지지 않는다
- T6 · T1 · T8 이 남긴 Notion 줄과 일정은 확인한 뒤 손으로 지운다. T8 은 회의록 하나의 링크가 스레드에 온다
- T5-b (승인자가 아닌 사람)는 지어낸 멤버 ID 로 요청을 넣는다. 채널에 다른 계정이 있으면 T1 에서 그 사람이 [승인] 을 한 번 눌러 보는 것이 더 확실하다. 거부된 누름은 저장소에 남는다

**2026-12-28 에 돌린 결과** (테스트 계정, P2, 커밋 `a58455b` · `f9b56e4`)

| 시험 | 회차 | 실제 상태 | 결과 |
|---|---|---|---|
| T3-a · T3-b | 1 · 2 | `FAILED` | 통과. 외부 호출 없음 |
| T2 | 1 | `REJECTED` | **실패.** 초안이 오기 전에 [접수 안 함] 을 눌렀다. 보관본과 초안이 없는 것을 실행기가 잡았다 |
| T2 | 2 | `REJECTED` | 통과 |
| T7 | 1 | `COMPENSATED` | 통과. 만든 7개를 약 8초에 모두 되돌렸다 |
| T6 | 1 | `SUCCEEDED` | 통과. 답을 잃은 회의록을 약 0.3초 뒤 항목 키로 찾아 하나로 끝냈다 |
| T5-b | 1 | `WAITING_APPROVAL` | 통과. 승인자가 아닌 사람을 거부했다 |
| T1 | 1 | `SUCCEEDED` | 통과. 회의록 1 · 할 일 5 · 일정 4 · DM 1 · 보관본 1 |
| T4-a · T4-b · T5-a | 1 | `SUCCEEDED` | 통과. 늘어난 것 없음 |
| T8 | 1 | `MANUAL_REQUIRED` | 통과. 회의록 하나만 남고 나머지는 되돌렸다 |

T8 의 초안에는 할 일이 4건이었다. 같은 전사본의 다른 네 번(T2 · T7 · T6 · T1)에는 모두 있던 "작년 사진 찾아보기"(확인 필요)가 빠졌다. 판정은 그 초안의 계획과 견주므로 통과가 맞다. **같은 입력에도 초안이 달라지므로 승인할 때 빠진 일이 없는지 본다.**

## 안 될 때

| 보이는 것 | 까닭 |
|---|---|
| `.env 에 채울 것: …` | 비어 있거나 `.env.example` 의 가짜 값(한글)이 남아 있다 |
| `notion 을 쓸 수 없습니다: 401 …` | 토큰이 틀렸거나 만료됐다 |
| `notion 을 쓸 수 없습니다: 404 …` | 그 표를 봇에게 열어 주지 않았거나 (1-3), data source ID 가 아니라 DB ID 를 넣었다 (1-4) |
| 등록이 `403 …` 으로 막힌다 | 봇의 연결에 넣기 권한이 없다 (1-2 의 3번) |
| `Notion …: 되돌리지 못함 (403 …)` | 봇의 연결에 고치기(Update content) 권한이 없다 (1-2 의 3번). 켜고, 안내에 적힌 링크를 열어 남은 줄을 손으로 지운다 |
| `항목 키가 이 등록의 것이 아니어서 지우지 않음` | 누군가 그 줄의 `항목 키` 를 고쳤다. 줄을 열어 보고 손으로 지운다 |
| `없거나 종류가 다른 속성: 기한(date)` | 적힌 속성의 이름이나 종류가 1-1 과 다르다. 괄호 안이 있어야 할 종류다 |
| `` 할 일 DB 의 `회의` 가 회의록 DB 를 가리키지 않음 `` | 관계형 속성이 다른 표에 연결돼 있다 |
| `구글 로그인이 끝났습니다` | 7일이 지났다. 2-2 를 다시 한다 |
| `구글 권한이 모자람` | 로그인할 때 일부만 허용했거나, Drive 권한이 생기기 전에 받은 토큰이다. 2-2 를 다시 한다 |
| 구글이 "액세스 차단" 을 보인다 | Test users 에 그 계정이 없다 (2-1 의 4번) |
| `calendar 을 쓸 수 없습니다: 403 …` | Google Calendar API 를 켜지 않았다 (2-1 의 2번) |
| `drive 을 쓸 수 없습니다: 403 …` | Google Drive API 를 켜지 않았다 (2-1 의 2번). 방금 켰으면 몇 분 기다린다 |
| Slack 에 `Drive 에 원본을 보관하지 못함 (…)` | 괄호 안이 까닭이다. 초안은 만들지 않았고 비용도 쓰지 않았다. 고친 뒤 같은 파일을 다시 올린다 |

## 확인한 문서 (2026-12-28)

- Notion 연결: https://developers.notion.com/guides/connections-and-tokens/internal-connections
- Notion 휴지통과 권한: https://developers.notion.com/reference/archive-a-page · https://developers.notion.com/reference/capabilities
- 구글 캘린더 지우기: https://developers.google.com/workspace/calendar/api/v3/reference/events/delete · https://developers.google.com/workspace/calendar/api/v3/reference/calendars/delete
- Notion data source: https://developers.notion.com/reference/retrieve-a-data-source
- 구글 로그인과 7일 만료: https://developers.google.com/identity/protocols/oauth2
- 구글 캘린더 권한: https://developers.google.com/workspace/calendar/api/auth
- Drive 올리기: https://developers.google.com/workspace/drive/api/guides/manage-uploads
- Drive 권한: https://developers.google.com/workspace/drive/api/guides/api-specific-auth
- Drive 의 앱 전용 표시와 찾기: https://developers.google.com/workspace/drive/api/guides/properties · https://developers.google.com/workspace/drive/api/guides/search-files
- Slack 매니페스트: https://docs.slack.dev/reference/app-manifest
