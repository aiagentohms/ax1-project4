# youngmin — 회의록 오케스트레이션

회의 전사본에서 할 일 · 결정 · 미결을 뽑아 초안을 만들고, 사람이 승인한 뒤에만 Notion · Google Calendar · Slack 에 등록하는 워크플로우입니다.
지금은 **6단계의 넷째 묶음(등록한 뒤의 [고치기])** 과, 앞단을 다듬는 첫 묶음(접수할 때 채널 참여자와 잇기)까지 있습니다. 녹음도 Slack 으로 받습니다. 승인자가 [받아쓰기 시작] 을 누르면 화자가 나뉜 전사본으로 바뀌고, 그 뒤는 전사본을 올렸을 때와 같습니다. Drive 에는 회의마다 폴더가 하나 생기고 원본 · 전사본 · 회의록이 들어갑니다. Slack 에 전사본을 올리면 말한 사람이 채널의 누구인지 `@이름` 으로 찾아 고릅니다. 버튼으로 승인하면 Notion · Google Calendar 에 쓰고 담당자에게 DM 을 보내고, 모두가 볼 수 있게 회의록을 채널에 한 통 올립니다. 봇이 일하는 동안에는 메시지의 모래시계와 지난 시간이 움직여서, 기다리면 되는지 멈춘 것인지 알 수 있습니다. 담당자가 DM 에서 끝난 일을 체크하면 Notion 의 그 할 일이 `완료` 로 바뀝니다. 채널의 캔버스 한 장에는 모든 회의의 결정과 함께, 사람마다 몇 건 중 몇 건을 끝냈는지, 기한이 지난 일이 무엇인지 보입니다. 승인자는 봇의 홈 탭에서 같은 현황을 보고 버튼 하나로 남은 일을 알립니다. 자기 DM 에서는 [고치기] 로 등록된 할 일의 담당자와 기한을 바꾸고 할 일을 취소할 수 있습니다. 등록하다 도중에 막히면 만든 것을 되돌립니다. 실행마다 있었던 일은 감사 기록 파일에 남습니다. 발제 시험 T1 ~ T8 을 돌려 예상과 실제를 나란히 기록하는 실행기가 있고, 2026-12-28 에 테스트 계정으로 돌려 여덟 시험이 모두 통과했습니다 (결과: [docs/ACCOUNTS.md](docs/ACCOUNTS.md) 5절, 남은 확인: 4절). `--dry` 로 켜면 계정 없이 연습할 수 있습니다.

## 문서

| 알고 싶은 것 | 문서 |
|---|---|
| 무엇을 위해 만들고 무엇을 하지 않나 | [GOAL.md](GOAL.md) |
| 모듈이 어떻게 나뉘고 무엇이 무엇을 가져오나 | [ARCHITECTURE.md](ARCHITECTURE.md) |
| 왜 그렇게 골랐나, 무엇이 아직 열려 있나 | [DECISIONS.md](DECISIONS.md) |
| 브랜치 · PR · 사람과 AI 의 역할 | [CONTRIBUTING.md](CONTRIBUTING.md) |
| AI 가 이 폴더에서 지킬 것 | [AGENTS.md](AGENTS.md) |
| 헷갈리는 말 | [docs/GLOSSARY.md](docs/GLOSSARY.md) |
| Slack 앱을 만들고 켜는 법 | [docs/SLACK.md](docs/SLACK.md) |
| 등록할 Notion · Google 을 준비하는 법 | [docs/ACCOUNTS.md](docs/ACCOUNTS.md) |
| 멈췄거나 되돌리지 못했을 때 사람이 할 일 | [docs/runbook.md](docs/runbook.md) |
| 돌려 본 결과와 지표, 어디까지 쓸 수 있나 | [report.md](report.md) |

팀 공통 규칙은 저장소 루트의 [CONVENTION.md](../../CONVENTION.md) 와 [AGENTS.md](../../AGENTS.md), 채점 기준은 [평가셋 README](../../shared/eval-set/README.md) 에 있습니다.

## 1. 실행 방법

저장소 루트에서 실행합니다. [uv](https://docs.astral.sh/uv/) 가 필요합니다.

```bash
uv sync --project members/youngmin                       # 설치 (members/youngmin/.venv 에만 깔린다)
cp members/youngmin/.env.example members/youngmin/.env   # 키 입력 (.env 는 커밋되지 않는다)

uv run --project members/youngmin pytest members/youngmin/tests -q                      # 시험 (API 호출 없음)
uv run --project members/youngmin python -m meeting_note_agent.eval_run P1 --preview    # LLM 에 보낼 글만 보기 (API 호출 없음)
uv run --project members/youngmin python -m meeting_note_agent.eval_run P1              # 실제 실행 → 결과 파일 + 팀 검사
uv run --project members/youngmin python -m meeting_note_agent.eval_run P1 --trial 2    # 다시 돌릴 때는 회차를 바꾼다
uv run --project members/youngmin python -m meeting_note_agent.eval_run P1 --audio 녹음.m4a    # 녹음부터 돌리기 (실제 전사 + LLM, 먼저 docs/ACCOUNTS.md 6절)

uv run --project members/youngmin python -m meeting_note_agent.slack_door --dry                                 # Slack 봇 연습. 승인해도 밖에 쓰지 않는다 (먼저 docs/SLACK.md)
uv run --project members/youngmin python -m meeting_note_agent.google_login                                     # 구글 로그인 (7일마다, 먼저 docs/ACCOUNTS.md)
uv run --project members/youngmin python -m meeting_note_agent.slack_door                                       # Slack 봇 켜기. 승인하면 실제로 등록한다
bash members/youngmin/scripts/bot.sh on                                                                        # 그 봇을 항상 켜 두기 (macOS). off · restart · status · log 도 있다 (docs/SLACK.md 7절)

uv run --project members/youngmin python -m meeting_note_agent.approval_run start P2 --by 영민                    # 승인 대기까지 (실제 LLM 호출)
uv run --project members/youngmin python -m meeting_note_agent.approval_run approve <실행ID> <판> --by 영민      # 이어 가기. 등록은 가짜
uv run --project members/youngmin python -m meeting_note_agent.approval_run show <실행ID>                       # 상태 · 초안 · 등록 대장 · 누름 기록
uv run --project members/youngmin python -m meeting_note_agent.approval_run recover                             # 꺼져서 멈춘 실행 잇기

uv run --project members/youngmin python -m meeting_note_agent.audit                                           # 마지막 실행의 감사 기록 보기 (읽기만 한다)
uv run --project members/youngmin python -m meeting_note_agent.audit <실행ID> --dry                             # 실행을 골라서. --dry 는 연습의 기록

uv run --project members/youngmin python -m meeting_note_agent.hide                                            # 등록한 회의 목록. 지운 회의를 현황에서 빼기 (docs/SLACK.md 5절)
uv run --project members/youngmin python -m meeting_note_agent.hide --before "2026-12-29 15:00"                # 이 시각 전에 접수한 회의를 모두 빼기. 되돌리기는 --undo <실행ID>

uv run --project members/youngmin python -m meeting_note_agent.scenario_run T3                                 # 발제 시험. T3 은 가짜 LLM 이라 계정이 필요 없다
uv run --project members/youngmin python -m meeting_note_agent.scenario_run T7                                 # T1 · T2 · T6 · T7 · T8 은 실제로 쓴다 (먼저 docs/ACCOUNTS.md 5절)

uv run --project members/youngmin python -m meeting_note_agent.stt_run 녹음.m4a --names 배수현,노아름            # 녹음 하나 받아쓰기 (실제 호출, 먼저 docs/ACCOUNTS.md 6절)

bash members/youngmin/scripts/verify.sh                                                # 올리기 전 확인 (API 호출 없음)
python3 members/youngmin/scoring/score.py ai1 ai2                                      # 27회의 점수와 판정이 갈린 것 (API 호출 없음)
```

- 결과는 `results/youngmin/<회의ID>_transcript_r<회차>.json` 에 씁니다. 녹음부터 돌리면 `<회의ID>_audio_r<회차>.json` 이고, 이름을 붙인 전사본 `<회의ID>_audio_r<회차>.transcript.txt` 가 옆에 생깁니다. 연습용(P1 ~ P3)은 `results/youngmin/practice/` 아래입니다.
- 같은 이름의 결과가 이미 있으면 API 를 부르기 전에 멈춥니다. 실패한 실행의 결과도 지우지 않습니다.
- `approval_run` 은 결과 파일을 쓰지 않습니다. 실행 기록은 `members/youngmin/data/dry.db` 에 남습니다. 연습(`slack_door --dry`)도 이 파일을 쓰고, 실제 등록은 `runs.db` 를 씁니다. 둘 다 커밋되지 않습니다. `start` · `approve` · `reject` 는 각각 다른 프로세스입니다.
- 감사 기록은 저장소 옆에 남습니다: 실제는 `data/runs.audit.jsonl`, 연습은 `data/dry.audit.jsonl`. 이것도 커밋되지 않습니다. 평가 실행(`eval_run`)은 감사 기록을 남기지 않습니다.
- 봇은 한 번에 하나만 켜집니다. 이미 켜져 있으면 연습 봇과 시나리오 실행기도 까닭을 말하고 끝납니다. 항상 켜 둔 봇이 있으면 먼저 `bot.sh off` 를 합니다. 항상 켜 둔 봇이 찍는 글은 `data/bot.log` 에 남습니다.
- 시나리오 실행기는 시험마다 새 저장소(`data/scenario/`)를 쓰고, 기록은 `tests/scenarios/<시험>_r<회차>.json` 에 남깁니다. 기록은 커밋합니다. 실패한 회차도 지우거나 덮어쓰지 않습니다.
- 받아쓴 글은 `data/transcripts/<녹음 이름>.txt` 에 남습니다. 녹음과 함께 커밋되지 않습니다. 평가셋과 가상 회의의 녹음만 넣습니다.
- 실행이 끝나면 방금 쓴 파일을 팀 검사기(`shared/tools/validate.py`)로 검사해 ✅ / ❌ 를 찍습니다.

## 2. 도구 · 모델 · 기술 스택

| 항목 | 값 |
|---|---|
| 언어 · 환경 | Python 3.12, uv |
| 그래프 | LangGraph 1.3 (`StateGraph`, `interrupt()`) |
| Slack | Slack Bolt 1.31 (Socket Mode, 공개 주소 필요 없음). 봇 권한은 `files:read` · `chat:write` · `channels:read` · `groups:read` · `users:read` · `canvases:write` · `files:write` 일곱 |
| 등록 | Notion API (`2026-12-01`) · Google Calendar API v3 · Google Drive API v3 (원본 · 전사본 · 회의록 보관) 를 `httpx` 로 직접 호출. 구글 권한은 `calendar.app.created` · `calendar.calendarlist.readonly` · `drive.file` 셋. 알림은 봇이 보내는 Slack DM |
| 전사 | 리턴제로(RTZR) 파일 전사 API, 모델 `sommers`, 화자 분리. 다른 서비스로 바꾸는 법은 `src/meeting_note_agent/stt.py` 맨 위에 있습니다 (D-061) |
| 저장소 | SQLite 한 파일. 실행 상태는 표준 라이브러리 `sqlite3`, 체크포인트는 `langgraph-checkpoint-sqlite` 3.2 |
| LLM | OpenAI `gpt-6-luna`, reasoning effort `medium`, Responses API + Structured Outputs (strict) |
| 검증 | pydantic 2 (LLM 출력 스키마, 팀 결과 스키마) |
| 재시도 | 첫 호출 + 재시도 2회 = 최대 3번. SDK 자동 재시도는 끕니다 (`max_retries=0`) |

비용은 2026-12-22 기준 공식 정가로 계산합니다 (100만 토큰당 달러).

| 모델 | 입력 | 캐시된 입력 | 캐시 쓰기 (30분) | 출력 |
|---|---|---|---|---|
| `gpt-6-luna` (입력 272,000 토큰 이하) | 0.10 | 0.01 | 0.125 | 0.50 |
| `gpt-6-luna` (입력 272,000 토큰 초과, 요청 전체) | 0.20 | 0.02 | 0.25 | 0.75 |

- 모델 문서: https://developers.openai.com/api/docs/models/gpt-6-luna
- 가격표: https://developers.openai.com/api/docs/pricing

전사는 한 시간에 1,000원(부가세 별도)이고 초 단위로 셉니다. 달러로는 2026-12-22 유럽중앙은행 고시 환율 1달러 = 1,338.88원으로 바꿉니다. 무료 600분으로 돌려도 이 값으로 적습니다 (D-069).

- 전사 가격표: https://developers.rtzr.ai/docs/pricing/

## 3. 워크플로우 흐름

```mermaid
flowchart TB
  RE["Slack: 녹음 올림"] -->|"받아쓰기 시작"| T["전사 서비스: 화자가 나뉜 글"]
  T --> S
  S["Slack: 전사본 올림 → 접수 창"] --> AR["Drive: 원본 보관"]
  AR --> A["회의 정보 + 전사본"]
  AR -->|"보관 못 함"| F
  A --> B["validate: 입력 확인"]
  B --> C["extract: LLM 추출 (스키마 검증, 재시도 2회)"]
  C --> D["check_rules: 근거 · 담당자 · 기한 요일 · 결정권자 대조"]
  D --> E["초안 (PLANNED)"]
  E -->|"평가 실행"| Z["끝"]
  E -->|"서비스 실행"| W["승인 대기 (WAITING_APPROVAL): 멈춤"]
  W -->|"승인"| K["precheck: 도구가 준비됐나"]
  K --> X["회의록 → 할 일 → 캘린더 → 알림 "]
  X --> V["verify: 계획한 것이 모두 밖에 있나"]
  V -->|"모두 있음"| OK["SUCCEEDED"]
  OK --> DP["Drive: 전사본과 회의록 저장"]
  V -->|"빠지거나 모름"| M["MANUAL_REQUIRED"]
  K -->|"안 됨"| F
  X -->|"쓴 것 없이 막힘"| F
  X -->|"일부 쓰고 막힘"| R["compensate: 만든 것을 거꾸로 없앰"]
  R -->|"모두 없어짐"| CO["COMPENSATED"]
  R -->|"남거나 모름"| M
  W -->|"거절"| Y["REJECTED"]
  B -->|"입력이 틀림"| F["FAILED"]
  C -->|"세 번 모두 실패"| F
```
*등록은 사람이 승인한 뒤에만 시작하고, 성공은 밖에서 다시 찾아진 것만 센다.*

- 녹음을 올리면 받아쓸지 먼저 묻습니다. 승인자가 [받아쓰기 시작] 을 누르기 전에는 녹음이 이 컴퓨터 밖으로 나가지 않습니다. 받아쓰는 동안에도 다른 버튼은 움직이고, 봇이 꺼졌다 켜지면 같은 작업을 이어 받습니다. 녹음에서 온 회의의 승인 메시지에는 기한과 담당자를 견줘 달라는 말이 붙습니다 (D-060 · D-062).
- 받아쓰기가 끝나면 화자마다 짧은 소리 파일이 스레드에 올라옵니다. 접수 창에서는 그 화자가 한 말을 글로 보고, [▶ 듣기] 로 목소리를 들은 뒤 누구인지 고릅니다. Slack 의 창은 소리를 재생하지 못해서 버튼이 파일을 따로 엽니다. 소리를 올리지 못해도 접수는 그대로 할 수 있습니다 (D-070).
- [접수] 를 누르면 올린 파일의 원본을 Drive 의 `회의록 보관` 안에 만든 그 회의의 폴더에 넣은 뒤에 초안을 만듭니다. 보관하지 못하면 LLM 을 부르지 않고 `FAILED` 로 끝냅니다. 거절해도 보관본은 남고, 같은 파일을 다시 올리면 있던 보관본을 씁니다.
- 등록이 끝나면 같은 폴더에 전사본과 회의록(`.md`)을 넣습니다. 승인한 시점의 기록이라 그 뒤에 바뀐 담당자 · 기한 · 완료 여부는 옮기지 않습니다. 넣지 못해도 등록은 그대로이고 끝 안내에 까닭을 적습니다 (D-063).
- 이어서 회의록을 채널에 한 통 올립니다. 제목은 Drive 폴더와 같은 `2026-12-22 제목` 이고 Notion 회의록의 제목도 같습니다. 올리는 파일의 이름을 이렇게 지으면 접수 창의 날짜와 제목이 채워집니다 (D-071). 결정 · 사람별 할 일과 근거 발화 · 미결 · 누가 언제 승인했는지가 있고, 스레드와 Notion 으로 가는 링크가 있습니다. 등록이 끝난 회의만 한 번 올립니다. 연습 · 거절 · 되돌린 회의는 올리지 않습니다. 올리지 못해도 등록은 그대로입니다 (D-066).
- 접수 창에서 말한 사람마다 채널 참여자 · `외부` · `Slack 을 쓰지 않음` 가운데 고릅니다. 이름이 똑같은 참여자가 한 명일 때만 미리 채우고, 동명이인이나 일부만 같은 이름은 사람이 고릅니다. 회의록과 할 일의 이름은 접수할 때의 이름이 기준입니다. "화자 1" 같은 표시는 접수 창에서 정한 이름으로 바꾼 뒤 초안을 만들고, 전사본에 있는 이름은 그대로 씁니다. 고른 Slack 사람은 알림을 보내는 데만 씁니다 (D-072). 이름은 전에 등록한 것에서 고르거나 새로 적습니다. 최근 것부터 보이고 `ㅇㅁ` 처럼 자음만 쳐도 찾습니다. 말하지 않은 참석자와 불참 수신자도 전에 등록한 이름이 있으면 그 이름으로 적습니다 (D-073). 올린 원본은 그대로 둡니다. 채널 참여자를 읽지 못하면 창을 열지 않습니다 (D-059).
- 접수 창에 불참 수신자를 적은 회의에만 "분명히 맡긴 일은 `확정`" 이라는 기준이 LLM 입력에 붙습니다. 평가 실행의 입력은 그대로입니다 (D-034).
- LLM 은 근거를 줄 번호로 내고, 코드가 전사본 원문을 그대로 복사합니다.
- 규칙 검사는 할 일을 지우지 않습니다. 명단에 없는 담당자와 요일이 맞지 않는 기한은 값만 비웁니다.
- 전사본은 `이름: 발언` 한 줄 모양으로 읽습니다. 읽지 못한 줄은 버리되 몇 줄인지 접수 메시지와 승인 메시지에 적습니다.
- [고쳐서 승인] 은 할 일의 내용 · 담당자 · 기한 · 확정 여부를 고치거나 할 일을 빼고, 빠진 할 일을 한 건 더하고, 결정과 미결을 뺍니다. 담당자는 명단에 없는 사람도 이름을 적어 정할 수 있습니다. 승인한 뒤 화면에 고친 곳이 몇 군데인지 남고, AI 가 낸 처음 초안은 따로 남습니다.
- [승인] 을 누르면 등록을 시작하기 전에 버튼이 사라지고, 그 자리에 `14건 가운데 6건` 처럼 막대가 찹니다.
- 봇이 일하는 동안에는 메시지를 처음 1분은 3초마다, 그 뒤로는 10초마다 고쳐 그립니다. 모래시계가 뒤집히고 지난 시간이 올라가고 막대가 움직입니다. 맨 위 한 줄은 접수 › 초안 › 승인 › 등록 가운데 어디까지 왔는지이고, 사람의 차례면 🙋 가 붙습니다. 봇이 꺼지면 고칠 수 없으므로 마지막 모습으로 멈춥니다. 오류로 멈추면 "⏸️ 멈췄습니다" 로 바꿉니다. 화면을 그리지 못해도 하던 일은 계속합니다 (D-065).
- 승인자가 자리를 비우면 승인자 목록의 다른 사람이 [승인 넘겨받기] 로 이어받습니다. 목록에서 빠진 사람은 이미 접수한 회의도 승인할 수 없습니다.
- 승인은 초안의 판(내용 해시)에 묶입니다. 승인자가 아닌 사람 · 이미 처리된 실행 · 옛 판의 누름은 기록만 남기고 아무것도 바꾸지 않습니다.
- 기한 있는 할 일은 담당자의 캘린더에, 회의는 공통 캘린더에 종일 일정으로 넣습니다. 담당자나 기한이 없는 일은 Notion 에만 남고, 승인 화면과 끝 안내에 몇 건인지 적습니다.
- 멤버 ID 를 아는 담당자에게는 맡은 일을 DM 으로 보냅니다. 기한이 빠른 일이 위에 옵니다. 승인자에게는 승인한 뒤 할 일을 한 통에 모아 보냅니다: 본인이 맡은 일 · 직접 전할 사람(외부 인원과 Slack 을 쓰지 않는 사람) · 담당자를 정할 일.
- 그 DM 에서 끝난 일을 체크합니다. 체크는 저장소에 먼저 적고, DM 을 다시 그리고, Notion 할 일 줄의 `상태` · `완료일` · `보고자` 를 고칩니다. 체크를 끄면 다시 열립니다. DM 이나 Notion 을 고치지 못해도 체크는 남고, 다음에 누가 체크하거나 봇을 켤 때 마저 옮깁니다. 체크할 수 있는 사람은 그 DM 을 받은 사람뿐이라, 외부 인원과 Slack 을 쓰지 않는 사람, 담당자가 없는 일은 승인자가 체크합니다 (D-055).
- 채널의 캔버스 한 장이 현황판입니다. 맨 위는 최근 30일의 결정, 그다음은 할 일 현황(전체 수와 완료율 · 사람마다 몇 건 중 몇 건을 끝냈는지 · 기한이 지난 일), 맨 아래는 회의마다 그 회의의 결정과 사람별 할 일입니다. 네모 하나가 할 일 하나입니다: 🟩 완료 · ⬜ 남은 일 · 🟥 기한 지남. 승인을 기다리거나 사람 손이 필요한 회의가 있으면 함께 적습니다. 회의의 상태가 바뀌거나 누가 체크하거나 날이 바뀌면 저장소를 보고 통째로 다시 씁니다. 보기만 하는 곳이라, 캔버스에서 고친 것은 다음 갱신 때 사라집니다. 채널의 모두가 보므로 근거 발화는 넣지 않습니다. 캔버스를 쓰지 못해도 등록과 완료 체크는 그대로 됩니다 (D-056 · D-064).
- 캔버스에는 버튼을 둘 수 없어서, 같은 사람별 현황에 버튼을 단 화면이 봇의 홈 탭에 따로 있습니다. 승인자 목록에 있는 사람이 열면 [모두에게 알리기] 와 사람마다의 [알리기] 가 보이고, 누르면 남은 일이 바로 DM 으로 갑니다. 여러 회의의 일을 한 통에 모으고, 같은 할 일은 하루에 한 번만 알립니다. 알릴 수 없는 사람에게는 버튼 대신 까닭을 적습니다 (D-067).
- 승인자의 DM 맨 아래에는 자기 DM 에서 스스로 체크하는 사람들의 진행이 보입니다. 사람마다 몇 건이 끝났고 무엇이 남았는지 나오고, [다시 알리기] 를 누르면 그 회의에서 그 사람에게 남은 일만 새 DM 으로 갑니다. 하루 한 번은 홈 탭과 함께 셉니다. 승인자가 대신 체크할 수는 없습니다 (D-057 · D-067).
- 마지막 알림에서 60일이 지난 열린 할 일은 봇이 받는 사람별로 모아 새 DM 으로 보냅니다. 무료 Slack 은 90일이 지난 메시지를 숨겨 체크할 곳이 사라지기 때문입니다. 옛 DM 과 새 DM 은 같은 할 일을 가리켜서 어느 쪽에서 체크해도 됩니다 (D-039 · D-057).
- 승인자의 DM 에 있는 [고치기] 로 등록된 할 일 하나의 담당자 · 기한을 바꾸거나 취소합니다. 저장소에 먼저 적고 DM → 현황판 → Notion → 캘린더의 순서로 옮깁니다. 하던 사람과 새로 맡은 사람에게는 새 DM 이 갑니다. 캘린더는 새 일정을 만든 뒤에 옛 일정을 지웁니다. 끝난 일은 체크를 꺼야 고칠 수 있고, 취소한 일은 같은 창에서 되살립니다. 승인된 초안과 Notion 의 회의록 페이지는 고치지 않습니다 (D-058).
- 등록은 쓰기마다 대장에 "보내는 중" 을 먼저 적고, 쓴 뒤에 받은 ID 를 적습니다. 도중에 꺼지면 대장을 보고 끝난 것은 건너뛰고, 보내다 만 것은 밖에 있는지 찾아본 뒤에 이어 갑니다. 갔는지 모르는 Slack 알림만은 다시 보내지 않고 승인자에게 이름을 알려 줍니다.
- 회의록 · 할 일 · 캘린더를 쓰다 막히면 만든 것을 거꾸로 되돌립니다. Notion 줄은 휴지통으로 보내고 캘린더 일정은 지웁니다. 모두 없어진 것을 다시 본 뒤에만 "되돌렸습니다" 라고 하고, 같은 파일을 다시 올릴 수 있습니다. 하나라도 남거나 모르면 `MANUAL_REQUIRED` 로 끝내고 남은 것의 종류 · 건수 · 링크를 스레드에 적습니다. 알림이 나간 뒤에는 되돌리지 않습니다 (D-052).
- 상태가 바뀔 때, 버튼을 누를 때, LLM 이나 바깥 서비스를 부를 때마다 감사 기록에 한 줄을 덧붙입니다. 실패한 줄은 지우거나 고치지 않습니다. 회의 내용은 적지 않고, 멤버 ID 와 외부 ID 는 끝 네 자리만, 오류는 종류와 코드만 적습니다. 기록을 남기지 못해도 등록은 계속합니다. 실습용 기록이고 위변조를 막지는 않습니다 (D-053).
- 발제 시험의 고장(Notion 의 답을 잃음 · 캘린더 쓰기 실패 · 휴지통 호출 실패)은 시나리오 실행기 안에서만 냅니다. 평소의 봇에는 그 코드가 없습니다. 끝난 뒤 밖에 무엇이 있는지는 저장소가 아니라 Notion 과 Google 에 다시 물어 판정합니다 (D-054).
- 평가 실행은 초안에서 멈춥니다. 채점은 사람이 고치기 전 초안으로 하기 때문입니다.
- 평가를 녹음부터 돌리면 접수 창이 없으므로 LLM 이 화자 번호에 이름을 붙입니다. 명단에 없는 이름, 근거 줄이 없는 이름, 다른 사람일 수도 있다고 한 이름은 코드가 버리고 `화자 2` 로 남깁니다. 그 뒤는 전사본부터 돌릴 때와 같은 길입니다. Slack 으로 받은 녹음은 여전히 사람이 고릅니다 (D-060 · D-069).

구조와 이유는 [ARCHITECTURE.md](ARCHITECTURE.md) 와 [DECISIONS.md](DECISIONS.md) 에 있습니다.

## 4. 아직 안 되는 것

- 실제 계정에서 아직 확인하지 못한 것: 승인자가 아닌 담당자에게 따로 가는 DM, 등록 도중 꺼졌다 켜기, 되돌린 회의를 다시 등록하기 ([docs/ACCOUNTS.md](docs/ACCOUNTS.md) 4절)
- 받아쓰는 중에 봇이 꺼졌다 켜지는 것과 같은 녹음을 다시 올리는 것을 실제로 확인하기 ([docs/SLACK.md](docs/SLACK.md) 4절 22 · 23번)
- Drive 의 회의별 폴더를 열어 이름과 내용을 보는 것, 10MB 가 넘는 녹음을 올려 보는 것. 세 파일을 넣는 호출이 성공한 것까지 봤습니다 ([docs/ACCOUNTS.md](docs/ACCOUNTS.md) 4절 28 · 29번)
- 맥이 꺼져 있거나 덮개를 닫아 잠든 동안의 봇. 항상 켜 두기는 맥북이 깨어 있는 동안만 됩니다. 구글 로그인도 7일마다 사람이 다시 합니다 (D-068)
- 사람이 말한 녹음의 정확도 확인. 실제 리턴제로는 합성 목소리 80초로 두 번 돌려 봤습니다 ([docs/ACCOUNTS.md](docs/ACCOUNTS.md) 6절)
- 보관본의 공유와 삭제. 사람이 손으로 합니다 (D-051)
- 사람별 캘린더의 공유. 사람이 손으로 합니다 (D-045)
- 결정 · 할 일 · 미결을 합쳐 90건 남짓을 넘는 회의의 등록. 쓰기 전에 거절합니다
- 성공한 등록을 통째로 취소하는 것. 만들지 않습니다 (D-023)
- 사람이 정리를 끝낸 `MANUAL_REQUIRED` 회의를 풀어 주는 명령. 같은 파일은 계속 막힙니다 ([docs/runbook.md](docs/runbook.md) 4-5)
- 현황판의 할 일에서 그 DM 이나 Notion 으로 바로 가는 링크
- 등록한 뒤에 할 일의 내용(글)을 고치거나 할 일을 더하는 것. [고치기] 는 담당자 · 기한 · 취소만 바꿉니다 (D-058)
- 체크를 끄는 것과 [다시 알리기], [고치기] 가 실제 Slack · Notion · Google 에서 도는지. 가짜 서버로만 시험했습니다 ([docs/ACCOUNTS.md](docs/ACCOUNTS.md) 4절 16번, 18 ~ 27번)
- 기다리는 동안 움직이는 줄, 채널에 올리는 회의록, 홈 탭의 현황과 [알리기] 가 실제 Slack 에서 도는지. 가짜 Slack 으로만 시험했습니다. 홈 탭은 앱 설정을 다시 붙여야 보입니다 ([docs/SLACK.md](docs/SLACK.md) 4절 24 ~ 29번, 6절)
- 채널에 올린 회의록을 나중에 고치거나 거두는 것. 승인한 때의 내용으로 남습니다 (D-066)
- 현황판의 새 모양(표와 네모)이 실제 Slack 에서 제대로 보이는지, 캔버스가 잠기는지. 만들어지고 갱신되는 것까지 확인했습니다 ([docs/SLACK.md](docs/SLACK.md) 5절)
- 현황판에서 회의를 접었다 펴는 것. Slack 캔버스에 그 기능이 없습니다 (D-064)
- 실제 Slack 에서 아직 확인하지 못한 것 (봇을 끈 동안 올린 파일, 채널에 있는 사람의 `@` 등): [docs/SLACK.md](docs/SLACK.md) 4절
- 승인 화면에서 빠진 할 일을 두 건 이상 더하거나, 규칙 검사가 뺀 결정을 되살리는 것
- 접수 창의 [▶ 듣기] 와 스레드의 소리 파일이 실제 Slack 에서 재생되는지. 앱에 `files:write` 권한을 더해 다시 설치해야 합니다 ([docs/SLACK.md](docs/SLACK.md) 1절 4번, 4절 30 ~ 32번)
- 녹음부터 돌리는 `audio` 방식의 정확도. 합성 녹음 P1 · P2 로 두 번씩 실제로 돌렸습니다. 이름 붙이기 프롬프트를 고친 뒤 P1 의 담당자는 맞았고, P2 는 전사 서비스가 두 사람을 한 화자로 묶어 하나가 여전히 틀립니다 (D-069, [report.md](report.md) 5-3). 사람이 읽은 녹음은 아직 없습니다 ([docs/ACCOUNTS.md](docs/ACCOUNTS.md) 6절)
- 최종용 27회의 점수를 두 사람이 확인하는 것. 지금 점수는 AI 둘의 예비 채점입니다 ([report.md](report.md) 5절). 프롬프트는 연습용 P1 · P2 로 고친 뒤 `8c69deb` 에서 고정했습니다 (D-037)

## 코드 읽는 순서

`src/meeting_note_agent/` 는 이 순서로 읽습니다: `config` → `transcript` → `schemas` → `prompt` → `usage` → `llm` → `rules` → `graph` → `eval_run`, 이어서 `store` → `approval` → `approval_run`, 그다음 `people` → `slack_view` → `slack_door`, 그리고 `registration` (이어서 `store` 의 맨 아래와 `graph` 의 등록 노드), 마지막으로 `web` → `notion` → `gcal` → `gdrive` → `slack_notice` → `google_login`. 되돌리기는 `registration` 의 `compensate` → `graph` → `notion` · `gcal` 의 `remove` 와 `tidy` → `slack_view` 의 `closing` 순서로 읽습니다. 감사 기록은 `audit` → `store` 의 `note` → `registration` 의 `audited` → `approval` 순서로 읽습니다. 시나리오 실행기는 `scenario_run` 하나이고, 함께 쓰는 켜기 함수 셋이 `slack_door` 의 맨 아래에 있습니다. 완료 체크는 `slack_door` 의 `on_done` → `followup` → `store` 의 `check` → `slack_view` 의 `_box` 와 `_boxes` → `notion` 의 `report` 순서로 읽습니다. 현황판은 `board` → `slack_notice` 의 캔버스 함수 셋 → `followup` 의 `show` → `slack_door` 의 `announce` 와 `main` 순서로 읽습니다. 팀 진행 확인과 다시 알리기는 `registration` 의 `build_plan` 과 `shown` → `slack_view` 의 `handover_message` 와 `reminder_message` → `slack_door` 의 `on_nudge` 와 `keep` → `followup` 의 `nudge` 와 `renew` → `store` 의 `begin_reminder` 순서로 읽습니다. 등록 뒤 고치기는 `slack_door` 의 `on_open_change` · `on_pick` · `on_change` → `slack_view` 의 `change_modal` → `followup` 의 `change` · `_tell` · `catch_up` · `_move` → `store` 의 맨 아래 → `registration` 의 `revised` · `checker` · `by_care` 순서로 읽습니다. 받아쓰기는 `stt` → `rtzr` → `stt_run` 순서로 읽습니다. 녹음부터 돌리는 평가는 `eval_run` 의 `hear` → `naming` → `llm` 의 `ask` → `usage` 의 `stt_row` 순서로 읽습니다. Slack 에서 녹음을 받는 길은 `recorder` → `store` 의 맨 아래 → `slack_view` 의 `recording_message` → `slack_door` 의 `_take_recording` · `on_transcribe` · `_heard` · `open_recorder` 순서로 읽습니다. Drive 의 회의별 폴더는 `papers` → `gdrive` → `web` 의 `call` → `approval` 의 `_archive` 와 `file_papers` 순서로 읽습니다. 기다리는 동안 움직이는 줄은 `slack_view` 의 `live` 와 `_where` → `slack_door` 의 `_alive` · `_show_work` · `_live` → `registration` 의 `progress` 순서로 읽습니다. 채널에 올리는 회의록은 `slack_view` 의 `minutes_message` → `slack_door` 의 `_share` 와 `_post_minutes` 순서로 읽습니다. 홈 탭은 `board` 의 `by_person` 과 `people` → `slack_view` 의 `home` → `slack_door` 의 `on_home` · `on_urge` · `_draw_home` → `followup` 의 `to_urge` · `urge` · `told_today` 순서로 읽습니다. 지운 회의를 현황에서 빼는 길은 `hide` → `store` 의 `hide` 와 `runs_in` → `followup` 의 `_ids` 순서로 읽습니다.
`#:` 로 시작하는 줄은 읽고 지우는 학습 주석입니다.
