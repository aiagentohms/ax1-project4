# Slack 문 켜기 (SLACK.md)

봇을 처음 붙일 때 한 번 하는 일과, 붙인 뒤 확인할 것을 적는다. 화면과 흐름의 이유는 [DECISIONS.md](../DECISIONS.md) D-027 ~ D-030 에 있다.

## 1. 앱 만들기 (테스트 워크스페이스에서, 한 번)

1. https://api.slack.com/apps → **Create New App** → **From a manifest** → 테스트 워크스페이스 → [slack-manifest.yaml](../slack-manifest.yaml) 의 내용을 붙여 넣는다
2. **Basic Information → App-Level Tokens → Generate**: 권한 `connections:write` 하나를 넣고 만든다 → `xapp-` 로 시작하는 값이 `SLACK_APP_TOKEN`
3. **Install App** → 설치 → `xoxb-` 로 시작하는 값이 `SLACK_BOT_TOKEN`
4. `#test-youngmin` 채널에서 `/invite @회의록 봇 (youngmin)`. 봇이 채널에 없으면 파일 이벤트가 오지 않는다

## 2. `.env` 채우기

`members/youngmin/.env` 에 넣는다. 이 파일은 커밋되지 않는다. 토큰을 채팅창 · 문서 · 스크린샷에 붙이지 않는다.

| 이름 | 어디서 |
|---|---|
| `SLACK_BOT_TOKEN` · `SLACK_APP_TOKEN` | 위 3번 · 2번 |
| `SLACK_CHANNEL_ID` | 채널 이름 클릭 → 맨 아래 채널 ID (`C…`) |
| `SLACK_APPROVERS` | 프로필 → ⋮ → 멤버 ID 복사 (`U…`). 여럿이면 쉼표 |
| `OPENAI_API_KEY` | 1단계와 같다 |

## 3. 켜고 써 보기

```bash
uv run --project members/youngmin python -m meeting_note_agent.slack_door
```

1. 채널에 `shared/eval-set/P2/script.md` 를 올린다 → 스레드에 접수 메시지
2. [접수] → 회의한 날을 `2027-02-23` 으로 바꾸고, 역할과 결정권자를 `shared/eval-set/P2/input.json` 대로 적어 제출한다. **여기서 실제 LLM 을 부른다**
3. 승인 메시지가 오면 [승인] · [고쳐서 승인] · [거절] 가운데 하나를 누른다. 지금은 승인해도 Notion · Calendar · 알림에 아무것도 쓰지 않는다

받는 파일은 UTF-8 `.txt` · `.md`, 1MB 까지, 한 줄에 `이름: 발언` 모양이다. 다른 형식의 파일에는 답하지 않는다.
봇은 한 번에 하나만 켠다. 둘을 켜면 이벤트가 나뉘어 간다. `approval_run` 도 봇을 끈 뒤에 쓴다 (같은 `data/runs.db` 를 쓴다).

## 4. 실제 Slack 에서 확인할 것

시험은 가짜 Slack 으로 돈다. 아래는 진짜로 해 봐야 안다. 결과를 PR 본문의 "확인한 것" 에 적는다.

| # | 해 볼 것 | 기대하는 것 | 다르면 |
|---|---|---|---|
| 1 | 위 3절을 끝까지 | 접수 → 승인 → 끝 안내가 한 스레드에 이어진다 | 터미널의 오류 줄을 AI 에게 준다 (토큰은 가린다) |
| 2 | 접수 메시지가 올린 파일의 스레드에 붙는가 | 붙는다 | `files.info` 의 `shares` 가 비어 온 것이다. 채널에 따로 올라오며 흐름은 그대로 이어진다 |
| 3 | 승인 대기 중에 봇을 껐다 켜고 [승인] | 이어진다 | |
| 4 | **봇을 끈 채로** 파일을 올리고 다시 켠다 | 모른다 (O-8) | 오지 않으면 파일을 다시 올린다. 이것을 규칙으로 적을지 보충 장치를 만들지 정한다 |
| 5 | 같은 파일을 다시 올린다 · [승인] 을 두 번 누른다 | 새 실행이 생기지 않는다 · "이미 처리된 요청" | |

## 안 될 때

| 보이는 것 | 까닭 |
|---|---|
| 켜자마자 `.env 에 채울 것: …` | 적힌 이름의 값이 비어 있다 |
| 파일을 올려도 조용하다 | 봇이 채널에 없다 · `SLACK_CHANNEL_ID` 가 다르다 · `.txt` · `.md` 가 아니다 |
| "이 버튼을 누를 수 있는 사람이 아닙니다" | `SLACK_APPROVERS` 에 내 멤버 ID 가 없다. 승인은 [접수] 를 누른 사람만 할 수 있다 |
| "파일을 내려받지 못했습니다" | 앱에 `files:read` 권한이 없다. 권한을 바꾸면 앱을 다시 설치해야 한다 |
