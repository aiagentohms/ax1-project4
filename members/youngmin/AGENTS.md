# 작업 규칙 — members/youngmin (AGENTS.md)

팀 저장소 `ax1-project4` 안의 영민 구현 폴더다. 팀 공통 규칙이 먼저이고, 이 파일은 그 위에 이 폴더에서만 더하는 것을 적는다. 팀 규칙을 여기에 옮겨 적지 않는다.

## 먼저 읽기

1. [../../AGENTS.md](../../AGENTS.md) — 팀 공통 AI 규칙 (정답 파일 금지, 승인 뒤에만 외부 변경, 재시도 제한, 비밀 값)
2. [../../CONVENTION.md](../../CONVENTION.md) — 팀 규약. 루트 `AGENTS.md` 가 이 파일을 가리키지 않으므로 직접 연다. 꼭 볼 곳: C1 브랜치, C3 입력 방식, C4 결과 파일, C6 실행 규칙
3. [GOAL.md](GOAL.md) — 목적, 하지 않는 것, 실패로 보는 것
4. [ARCHITECTURE.md](ARCHITECTURE.md) — 모듈 경계와 의존 방향
5. [DECISIONS.md](DECISIONS.md) — 열린 것과 정한 것. **"AI 가 정함 · 확인 전" 은 결정이 아니다**
6. [docs/GLOSSARY.md](docs/GLOSSARY.md) — 헷갈린 적이 있는 말
7. 실제 등록을 다룰 때: [docs/ACCOUNTS.md](docs/ACCOUNTS.md) — 계정 준비와 아직 확인하지 못한 것

출력 값의 기준과 채점은 [평가셋 README](../../shared/eval-set/README.md) 2 · 3장이 주인이다.

## 끝났다고 말하기 전에

저장소 루트에서 아래를 돌리고 출력을 그대로 보고한다.

```bash
bash members/youngmin/scripts/verify.sh
```

- 네 가지를 본다: `shared/` 가 `origin/main` 과 같은가 · 시험 · 결과 파일의 팀 검사 · 정답 파일 참조와 비밀 값
- 실제 LLM 호출(`eval_run` 실행)은 들어 있지 않다. 비용이 들고 결과 파일이 남기 때문이다
- 통과하지 못했으면 "끝났다" 고 하지 않고 실패한 줄을 그대로 옮긴다

## 혼자 해도 되는 일 · 물어볼 일 · 하지 않는 일

**혼자**
- `members/youngmin/` 안의 코드 · 시험 · 문서를 영민이 요청한 단계 범위 안에서 쓴다
- `pytest`, `eval_run <회의ID> --preview` (API 호출 없음), `verify.sh`
- 읽기 전용 확인: 다른 사람 브랜치를 `git show` 로 읽기, `git fetch`

**묻기**
- 다음 구현 단계의 착수. 코드는 단계별로, 영민이 말할 때만 쓴다 ([CONTRIBUTING.md](CONTRIBUTING.md))
- 새 의존성, 모델이나 설정값 변경
- 프롬프트 변경. 연습용 회의(P1 ~ P3)의 결과를 근거로만 고친다
- DECISIONS.md 의 열린 것이나 "확인 전" 항목을 코드로 굳히는 것
- 실제 LLM 호출, 공식 결과 파일(`results/youngmin/`)을 쓰는 실행, 실제 외부 서비스 호출
- `shared/` 와 저장소 루트 문서를 바꿔야 할 때 (팀 `main` 으로 가는 PR 이다)

**하지 않는다**
- commit · push · PR. 올리는 것은 영민이 한다
- 다른 사람 폴더와 `shared/` 수정
- `answer.json` · `conditions.md` · `cuts.md` 를 열거나 코드 · 프롬프트에 쓰는 것. 평가셋 폴더를 통째로 출력하지 않고 `input.json` 과 `script.md` 만 이름으로 연다. 예외는 채점뿐이다: `scoring/` 의 일을 맡은 AI 만 열고, 그 AI 는 코드와 프롬프트를 고치지 않는다 (D-076)
- 결과 파일을 지우거나 덮어쓰는 것 (실패한 실행도 남긴다. 다시 돌릴 때는 회차를 바꾼다)
- 최종용 회의의 결과를 보고 프롬프트나 설정을 고치는 것
- 키 · 토큰 · 실제 녹음과 전사 원문을 코드 · 기록 · 문서 · 대화에 넣는 것

## 코드를 쓸 때

- 영민은 코드를 고치지 않고 학습 주석을 읽으며 지운 뒤 올린다. 그래서 설명은 **`#:` 로 시작하는 온전한 한 줄**로만 쓴다. 코드 줄 끝에 붙이지 않는다. `#:` 줄을 모두 지워도 코드는 같아야 한다
- 이미 영민이 읽은 파일(`#:` 가 줄어든 파일)을 고칠 때는 바꾼 줄을 보고에 적는다. 읽은 내용이 말없이 달라지면 안 된다
- 외부 API 는 공식 문서를 확인하고 그 링크를 주석에 남긴다 (팀 규칙)
- 주석과 커밋 메시지는 한국어

## 코드만 봐선 모르는 함정

실제로 걸렸던 것만 적는다. 검사로 옮기면 여기서 지운다.

- **`shared/` 가 뒤처진 브랜치**: `main-youngmin` 을 `main` 과 맞추기 전에 딴 브랜치에서는 `shared/schemas/result.py` 에 `UsageItem` 이 없어 `ImportError` 가 난다 (12-23 ~ 24). → `verify.sh` 1번이 잡는다
- **U-번호**: 전사본 방식은 대본의 `[Uxx]` 를 떼고 `이름: 발언` 만 모델에 넣는다 (C3). 근거에 쓰는 줄 번호는 우리가 새로 매긴 것이다. → `tests/test_transcript.py`
- **"재시도 2회"**: 첫 호출 뒤 두 번 더, 최대 3번 호출이다. SDK 자동 재시도는 꺼 둔다 (`max_retries=0`). 켜면 호출 수 기록이 틀린다. → `tests/test_llm.py`
- **근거 문장**: LLM 은 근거를 줄 번호로만 내고 원문은 코드가 복사한다. 프롬프트를 고쳐 LLM 이 근거 문장을 쓰게 하지 않는다. → `tests/test_rules.py`
- **규칙 검사는 지우지 않는다**: 명단에 없는 담당자와 요일이 안 맞는 기한은 값만 비운다. 기한을 비워도 상태는 그대로다 (평가셋 기준이 "기한이 없어도 확정")
- **평가 실행은 초안에서 멈춘다**: 승인 요청을 보내지 않는다. 채점은 사람이 고치기 전 초안으로 한다
- **`interrupt()` 가 있는 노드는 재개할 때 처음부터 다시 실행된다**: 메시지 보내기나 쓰기를 `wait_approval` 에 넣으면 두 번 나간다. 보내기는 앞 노드(`request_approval`)에 둔다 (D-024)
- **`recover` 는 켤 때만**: 실행이 도는 중에 부르면 같은 실행을 겹쳐 돌린다
- **Slack 에 보이는 글은 `slack_view.esc` 를 지난다**: 전사본에서 온 글을 그대로 내보내면 `<!channel>` 이 채널 전체 알림이 된다. → `tests/test_slack.py`
- **Slack 버튼 · 창 처리의 첫 일은 `ack`**: 3초를 넘기면 누른 사람에게 오류가 보인다. LLM 이나 등록은 `ack` 뒤에 한다. → `tests/test_slack.py`
- **봇은 한 번에 하나**: 둘을 켜면 이벤트가 나뉘어 간다. `slack_door` 와 `scenario_run` 은 이미 켜진 봇이 있으면 시작하지 않는다 (`slack_door.alone`). → `tests/test_always_on.py`. 다른 컴퓨터에서 켠 것은 막지 못한다. `approval_run` 은 막지 않는다. 연습 봇(`--dry`)과 같은 DB 를 쓰므로 연습 봇을 끄고 돌린다
- **항상 켜 둔 봇은 켤 때의 코드로 돈다**: 코드나 `.env` 를 바꿔도 `scripts/bot.sh restart` 전에는 바뀌지 않는다. 저절로 다시 켜질 때는 그때 작업 폴더에 있는 코드를 읽는다. 켜고 끄는 것은 영민이 한다 (D-068)
- **`slack_door` 는 실제로 쓴다**: `--dry` 를 빼고 켜면 승인이 Notion · Calendar · DM 으로 나간다. 확인하려고 켤 때는 `--dry` 다. 실제로 켜는 것은 영민이 한다. `scenario_run` 도 T3 을 빼면 실제로 쓰므로 같다
- **쓰기를 다시 보내는 코드를 도구에 넣지 않는다**: 다시 보낼지는 등록 대장이 정한다. `slack_sdk` 는 연결이 끊기면 기본으로 한 번 더 보내므로 알림용 연결(`notice_client`)에서 껐다. → `tests/test_tools.py`
- **감사 기록(`store.note`)에 글을 넘기지 않는다**: 할 일 · 이름 · 사유 · 오류 글은 적지 않고 수 · 종류 · 코드만 넘긴다. 새 바깥 호출은 `registration.audited` 로 부른다. → `tests/test_audit.py`
- **시나리오의 예상(`scenario_run.CASES`)은 결과를 보고 고치지 않는다**: 어긋나면 코드나 환경을 고치고 다음 회차로 다시 돌린다. 예상 자체가 틀렸으면 까닭을 D-054 에 적고 고친다
- **Notion 속성 이름은 코드와 문서 두 곳에 있다**: `notion.py` 의 `MINUTES` · `TASKS` 를 바꾸면 [docs/ACCOUNTS.md](docs/ACCOUNTS.md) 1-1 과 이미 만든 DB 도 바꿔야 한다

## 작업일지

영민의 개인 작업일지를 쓸 때는 [docs/WORKLOG.md](docs/WORKLOG.md) 를 따른다.
