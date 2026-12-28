# 회의록 → 업무 등록 자동화 (정현구)

회의 대본이나 녹음을 Slack에 올리면 AI가 업무를 뽑는다. 승인자가 승인하면 Notion과 Google Calendar에 등록하고 담당자에게 Slack으로 알린다. 등록하다 실패하면 만든 것을 되돌린다.

![회의 하나가 등록되기까지](docs/images/flow.png)

| 찾는 것 | 볼 곳 |
|---|---|
| 처음 설정하기 | [docs/setup.md](docs/setup.md) |
| T1~T8 시험 결과와 증빙 | [tests/scenarios/README.md](tests/scenarios/README.md) |
| 이렇게 만든 이유 | [docs/decisions.md](docs/decisions.md) |
| 녹음을 글로 옮기는 서버 | [speech/README.md](speech/README.md) |
| 최종용 전사본 27회 결과 | 저장소의 `results/hyeongu/` |

## 빠르게 실행하기

Python 3.13과 uv가 필요하다. 명령은 모두 저장소 루트에서 실행한다.

### 평가셋만 돌리기

OpenAI 키만 있으면 된다. `members/hyeongu/.env.example`을 `.env`로 복사해 `OPENAI_API_KEY`를 채우고 실행한다. 실제 OpenAI API를 호출한다.

```powershell
uv run --project members/hyeongu hyeongu P1 --trial 1
```

결과는 `results/hyeongu/`(연습용은 `practice/`)에 저장된다.

### Slack에서 전체 흐름 쓰기

[설정하기](docs/setup.md)의 1~5번을 끝낸 뒤 이 폴더의 `start.cmd`를 더블클릭한다. Docker Desktop, DB, 회의 서버, Funnel을 차례로 켜고, 전사 서버와 Funnel이 연결되지 않으면 경고한다. 끌 때는 Ctrl+C를 누른다. 터미널에서는 아래 명령을 쓴다.

```powershell
powershell -ExecutionPolicy Bypass -File members/hyeongu/start.ps1
```

- 이미 켜져 있으면 새로 켜지 않고 상태만 보여 준다.
- `-NoFunnel`: Slack 없이 쓸 때 붙인다. Funnel은 이 서버를 인터넷에 공개하므로, 허용하지 않는 네트워크에서는 켜지 않는다.

하나씩 켜려면 아래 명령을 쓴다. 뒤의 두 명령은 각각 다른 터미널에서 실행한다.

```powershell
docker compose -f members/hyeongu/compose.yaml up -d --wait
```
```powershell
uv run --project members/hyeongu uvicorn hyeongu.server:app --port 8000
```
```powershell
tailscale funnel 8000
```

## Slack에서 쓰는 법

1. **프로젝트 만들기 (선택):** `/프로젝트등록`을 입력하면 채널이 생기고 참여자를 초대한다. 업무 현황이 이 채널로 간다.
2. **회의 올리기:** `/회의등록`에 참석자, 승인자, 파일을 넣는다. 대본(`.txt`, `.md`)은 한 줄에 `이름: 내용` 하나씩 적는다. 앞에 `[00:12]`가 있어도 된다. 녹음(`.m4a`, `.mp3`, `.wav` 등)은 전사 서버가 켜져 있어야 한다.
3. **승인하기:** 승인자가 DM에서 등록하지 않을 업무를 `미등록`으로 바꾸고 승인한다. 담당자가 불분명한 업무는 담당자를 골라야 등록된다.
4. **진행하기:** 담당자는 DM이나 앱의 홈 탭에서 상태를 바꾼다. Notion에도 반영되고, `취소`하면 Calendar 일정을 지운다.
5. **다음 회의:** 같은 프로젝트에 올리면 이전 업무의 기한·담당자 변경과 취소도 승인 메시지에 나온다.
6. **끝내기:** `/프로젝트종료`는 채널을 보관하고 저장한 목소리를 지운다. 만든 사람과 연결된 참여자만 할 수 있다.

**녹음을 올렸을 때:** 화자 이름이 틀렸으면 승인 메시지에서 고치고 `이름 고쳐서 다시 분석`을 누른다. 전사는 다시 하지 않는다.

**모두가 하는 업무:** 참석자 전원이 같은 업무를 맡았으면 `전체 (4명)` 한 줄로 나온다. 등록은 사람마다 하나씩 한다.

## 문제가 생겼을 때

`<run_id>`는 실행마다 붙는 ID다. 아래 명령 앞에 `uv run --project members/hyeongu python -m hyeongu.workflow.runner`를 붙인다.

| 상황 | 명령 |
|---|---|
| 무슨 일이 있었는지 보기 | `log <run_id>` |
| 처리하는 도중에 프로그램이 꺼짐 | `continue <run_id>` |
| Slack 메시지가 오지 않음 | `notify <run_id>` |
| Slack 없이 평가셋 회의로 시작 | `start P2` |
| 버튼 대신 명령으로 승인, 거절 | `resume <run_id> approve`, `resume <run_id> reject` |
| Drive에 저장하지 못함 | `archive <run_id>` |
| 홈 탭이 비어 있음 | `home` |
| 저장한 목소리 보기 | `voices` |
| 한 사람의 목소리를 지우고 저장하지 않기 | `voice "프로젝트 이름" "사람" off` |

예:

```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner log <run_id>
```

`continue`는 끝난 단계 다음부터 이어서 하고, 이미 만든 것은 건너뛴다. 결과가 `MANUAL_REQUIRED`면 자동으로 되돌리지 못한 것이 있다는 뜻이다. 승인 메시지에 남은 것과 지우는 방법이 나온다.

## 시험

T1~T8을 pytest로 확인한다. LLM과 외부 서비스는 가짜라 API 키가 필요 없다. PostgreSQL만 켜면 되고, 시험용 DB를 따로 만들어 쓰고 지운다.

```powershell
uv run --project members/hyeongu pytest members/hyeongu/tests
```

- `-k t6`: T6만 돌린다.
- `--real`: `.env`의 테스트 계정으로 실제 Notion, Calendar, Slack에 쓰는 시험도 돌린다. 만든 것은 끝날 때 지운다.

## 평가 실행

이미 결과가 있는 회차는 건너뛴다. 연습용만 `--overwrite`로 덮어쓸 수 있다. 녹음은 [전사 서버](speech/README.md)가 켜져 있어야 한다.

최종용 전사본 27회:

```powershell
$env:PYTHONIOENCODING='utf-8'; uv run --project members/hyeongu python -m hyeongu.evaluation.final
```

최종용 녹음 33회. 이름이 회의 ID인 녹음 11개(`M1.m4a` 등)를 한 폴더에 둔다:

```powershell
$env:PYTHONIOENCODING='utf-8'; uv run --project members/hyeongu python -m hyeongu.evaluation.final --audio C:/recordings
```

녹음 하나만:

```powershell
uv run --project members/hyeongu hyeongu P1 --trial 1 --audio C:/recordings/P1.m4a
```

Slack에서 올려 승인한 실행의 성공률과 처리 시간. DB는 읽기만 하고, `--since`로 집계를 시작할 시각을 바꾼다:

```powershell
uv run --project members/hyeongu python -m hyeongu.evaluation.metrics
```

결과 파일 검사:

```powershell
$env:PYTHONIOENCODING='utf-8'; uv run --project members/hyeongu python shared/tools/validate.py results/hyeongu/practice/P1_transcript_r1.json
```

## 안에서 하는 일

LangGraph 그래프로 만들었다. 평가 실행은 `wait_approval`에서 멈춘 결과를 저장하고 끝난다.

```
load → extract → clean → verify → find_changes → wait_approval → execute → apply_changes → notify
          └ 재시도할 수 있는 오류면                      │             └ 실패하면 compensate
            최대 3번, 아니면 fail ┘                      └ 거절하면 reject
```

| 단계 | 하는 일 |
|---|---|
| `extract` | LLM이 업무, 결정, 미결을 뽑는다. 횟수, 토큰, 비용을 기록한다 |
| `clean` | 겹치는 항목을 빼고, 참석자가 아닌 담당자를 비운다 |
| `verify` | 근거가 대본에 있는지, 담당자와 기한이 맞는지 검사한다. 마지막까지 근거를 못 찾은 항목은 빼고 승인자에게 알린다 |
| `find_changes` | LLM이 이전 업무의 변경을 찾고 코드가 검사한다. 프로젝트가 없는 회의와 평가에서는 건너뛴다 |
| `wait_approval` | 승인을 기다리며 멈춘다. 프로그램을 껐다 켜도 이어진다 |
| `execute` | Notion과 Calendar에 쓰고 다시 읽어 비교한다. 결과를 모르면 다시 보내기 전에 먼저 조회한다 |
| `apply_changes` | 승인한 변경을 반영한다. 그사이 사람이 고친 값은 덮어쓰지 않고 경고한다 |
| `compensate` | Calendar → Notion 순서로 지운다. 사람이 고친 것은 남기고 `MANUAL_REQUIRED`로 알린다 |
| `notify` | 채널에 현황을, 담당자에게 DM을 보낸다 |

- **녹음:** 그래프를 시작하기 전에 전사 서버가 글로 옮기고 화자를 나눈다. 이름은 기억한 목소리로 먼저 붙이고, 없으면 LLM이 대화를 보고 짐작한다.
- **Drive:** 그래프가 끝난 뒤 저장한다. 저장하지 못해도 등록은 그대로 두고 승인 메시지에 경고한다.

## 도구와 모델

LangGraph, PostgreSQL 17, FastAPI, Pydantic, OpenAI SDK(Responses API, 구조화 출력)를 쓴다.

| 쓰는 곳 | 모델 | 크기 | effort |
|---|---|---|---|
| 업무 뽑기 | OpenAI `gpt-6-luna` | 비공개 | medium (기본값) |
| 녹음을 글로 옮기기 | `CohereLabs/cohere-transcribe-2.0` | 2B | 해당 없음 |
| 화자 나누기 | `nvidia/Nemotron-3-Diarization` | 99.2M | 해당 없음 |

비용은 2026-12-22 [공식 가격표](https://developers.openai.com/api/docs/pricing) 정가로 계산한다(100만 토큰당 달러).

| 입력 토큰 | 입력 | 캐시 입력 | 캐시 쓰기(30분) | 출력 |
|---|---|---|---|---|
| 272,000 이하 | 0.10 | 0.01 | 0.125 | 0.50 |
| 272,000 초과 (요청 전체에 적용) | 0.20 | 0.02 | 0.25 | 0.75 |

## 한계

- 프로그램이 꺼지면 저절로 이어지지 않는다. `continue`를 실행해야 한다.
- 업무 하나만 등록하지 못해도 전부 되돌리고, 회의를 다시 올려야 한다.
- 대화로 짐작한 화자 이름은 자주 틀린다. 80분짜리 실제 회의에서 4명 중 2명만 맞았다. 승인자가 고칠 수 있지만, 한 문장만 다른 사람에게 붙은 것은 고칠 수 없다.
- 목소리 기억은 같은 팀 4명의 회의 3개로만 확인했다. 말이 적은 사람은 목소리로 알아보지 못한다.
- 최종용 녹음 33회는 아직 돌리지 않았다.
