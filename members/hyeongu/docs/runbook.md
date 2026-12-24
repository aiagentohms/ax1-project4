# 운영 안내서 (정현구 구현)

> **초안, 2026-12-24.** 처음 설치하는 방법과 `.env`에 넣을 값은 [README](../README.md)에 있다. 명령은 모두 저장소 루트의 PowerShell에서 실행한다.

## 1. 켜고 끄기

| 순서 | 명령 | 켜졌는지 확인 |
|---|---|---|
| 1. DB | `docker compose -f members/hyeongu/compose.yaml up -d --wait` | `Healthy`가 나온다 |
| 2. 회의 서버 | `uv run --project members/hyeongu uvicorn hyeongu.server:app --port 8000` | `http://127.0.0.1:8000/health`가 `{"status":"ok"}` |
| 3. 공개 주소 | `tailscale funnel 8000` | 휴대폰처럼 다른 네트워크에서 `https://공개주소/health`가 열린다 |
| 4. 전사 서버 (녹음을 받을 때만) | GPU PC에서 [speech/README.md](../speech/README.md)대로 | 회의 서버 PC에서 `/health`를 부른다. 토큰이 없으면 401이 정상이다 |

- 끌 때는 반대 순서로 `Ctrl+C`를 누른다. 공개 주소는 쓸 때만 켠다.
- DB는 `docker compose -f members/hyeongu/compose.yaml stop`으로 끈다. **`down -v`는 실행 기록과 회의를 모두 지우므로 쓰지 않는다.**
- 코드나 `.env`를 바꿨으면 회의 서버를 껐다 켠다.
- 서버를 끄기 전에 처리 중인 회의가 없는지 본다(2장). 처리 중에 껐으면 3장대로 이어서 한다.

## 2. 상태 확인하기

끝나지 않은 실행을 모두 본다.

```powershell
"SELECT run_id, status, updated_at FROM runs WHERE status IN ('RECEIVED','VALIDATED','PLANNED','WAITING_APPROVAL','EXECUTING','COMPENSATING') ORDER BY updated_at" | docker compose -f members/hyeongu/compose.yaml exec -T db sh -c 'psql -U $POSTGRES_USER -d $POSTGRES_DB'
```

실행 하나에 일어난 일을 순서대로 본다. 오류에 회의 내용이 섞여 있을 수 있으니 그대로 공유하지 않는다.

```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner log <run_id>
```

| 상태 | 뜻 | 할 일 |
|---|---|---|
| `RECEIVED`, `VALIDATED`, `PLANNED` | 분석하는 중 | 서버가 꺼졌던 것이면 `continue` |
| `WAITING_APPROVAL` | 승인자를 기다림 | 메시지가 안 갔으면 `notify` |
| `EXECUTING`, `COMPENSATING` | 쓰거나 되돌리는 중 | 서버가 꺼졌던 것이면 `continue` |
| `SUCCEEDED` | 등록 끝 | 업무 메시지가 안 갔으면 `notify` |
| `REJECTED` | 거절했거나 이름을 고쳐 다시 분석함 | 없음 |
| `FAILED` | 분석 실패. 외부에 등록한 것은 없다 | `log`에서 원인을 보고 회의를 새로 올림 |
| `COMPENSATED` | 등록하다 실패해 모두 되돌림 | 원인을 고치고 회의를 새로 올림 |
| `MANUAL_REQUIRED` | 외부에 남은 것이 있거나 있을 수 있음 | 4장 |

## 3. 멈춘 실행 이어서 하기

```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner continue <run_id>
```

- `처리함`이면 이어서 끝낸 것이다. 이미 만든 것은 건너뛰므로 중복되지 않는다.
- `처리하지 않음`이면 다른 곳에서 처리 중이거나 이어서 할 상태가 아니다. 이유는 `log`의 마지막 줄에 있다. 오래 걸리는 것뿐일 수 있으니 서버를 억지로 끄지 말고 기다린다. 80분 녹음 하나는 승인 메시지까지 3분쯤 걸렸다.
- 분석 중이던 실행은 LLM을 다시 부를 수 있어 비용이 조금 든다.
- `continue`도 설정이 모두 있어야 한다. 녹음이면 전사 서버도 켜 둔다.

메시지만 다시 보낼 때는 `notify`를 쓴다. 승인 메시지가 두 번 가도 승인은 한 번만 된다. 업무 메시지는 이미 간 것도 새로 보내므로, 받지 못했을 때만 쓴다.

```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.runner notify <run_id>
```

## 4. `MANUAL_REQUIRED` 정리하기

1. **승인 메시지를 연다.** 남은 것의 이름, Notion 링크나 일정 날짜, 이유가 있다.
2. **이유에 따라 처리한다.**

| 이유 | 할 일 |
|---|---|
| 만들어졌는지 확인하지 못했습니다 | Notion 표의 `run_id` 칸이나 Calendar의 그 날짜에서 찾는다. 있으면 지우고, 없으면 할 일이 없다 |
| 사람이 고친 것이라 지우지 않았습니다 | 고친 사람에게 물어보고 지울지 정한다 |
| 지우지 못했습니다 | 링크나 날짜로 찾아 직접 지운다 |
| 아직 지우지 않았습니다 | 되돌리기를 시작하지 못한 것이다. 모두 직접 지운다 |

3. **원인을 확인한다.** `log`에서 `error`나 `undo_failed` 줄을 본다.
4. **남은 것이 없는지 본 뒤 회의를 새로 올린다.** 먼저 올리면 업무가 중복된다.

정리해도 상태는 `MANUAL_REQUIRED`로 남는다. 정리했다는 것은 따로 적어 둔다. DB의 상태를 직접 고치지 않는다.

## 5. 자주 나는 문제

| 보이는 것 | 원인 | 할 일 |
|---|---|---|
| Slack 명령에 `dispatch_unknown_error` 등 오류 | 회의 서버나 공개 주소에 닿지 않았을 수 있다 | 1장의 확인을 차례로 한다. 막 켰으면 잠시 뒤 다시 한다. 서버 화면에 `POST /slack/commands`가 없으면 Slack 앱의 Request URL을 본다 |
| 서버에 401이 찍힘 | 서명이 맞지 않거나 5분이 지난 요청 | `SLACK_SIGNING_SECRET`과 PC 시계를 확인한다 |
| 서버가 켜지지 않음 | `.env` 값이 빠짐 | 오류에 나온 변수를 채운다 |
| DB에 연결하지 못함 | Docker나 DB가 꺼짐, `DATABASE_URL`이 다름 | Docker를 켜고 1장의 1번을 한다. 포트는 5433이다 |
| `처리하지 못했습니다` 안내 | 승인할 때 고른 값이 맞지 않음 | `log`의 `approval_refused` 줄에서 이유를 본다 |
| 근거나 담당자 검사로 `FAILED` | LLM 출력이 세 번 모두 검사에 걸림 | 대본의 이름이 참석자와 같은지 본다. 같으면 새로 올린다 |
| Notion 404 | 표에 integration이 연결되지 않음 | 두 표 모두 연결한다 |
| Calendar 403이나 404 | 서비스 계정에 공유하지 않음 | "일정 변경" 권한으로 공유한다 |
| 업무 메시지에 경고가 붙음 | 상태나 기한을 Notion·Calendar에 반영하지 못함 | 담당자가 Slack에서 상태를 다시 고르면 다시 맞춘다. 사람이 고친 칸은 직접 바꾼다 |
| 녹음에서 "전사 서버" 오류 | GPU PC가 꺼졌거나 주소·토큰이 다름 | 전사 서버를 켜고 `SPEECH_URL`, `SPEECH_TOKEN`을 확인한 뒤 새로 올린다 |
| 화자 이름이 틀림 | LLM이 대화로 짐작한 이름 | 승인 메시지에서 이름을 고르고 `이름 고쳐서 다시 분석`을 누른다 |

## 6. 토큰과 회의 내용

- 키와 토큰은 `.env`에만 둔다. 로그, 문서, 채팅에 붙이지 않는다.
- 토큰이 새어 나갔으면 그 서비스에서 바로 폐기하고 새로 만들어 `.env`를 바꾼 뒤 서버를 다시 켠다.
- 대본은 `meetings` 테이블과 체크포인트에 계속 남는다. 회의 하나만 지우는 명령은 없다.
- 감사로그는 고치거나 지울 수 없게 막아 두었다.

## 7. 고친 뒤 확인하기

DB만 켜고 시험을 돌린다. 외부 서비스에는 쓰지 않는다.

```powershell
uv run --project members/hyeongu pytest members/hyeongu/tests
```

`--real`을 붙이면 `.env`의 테스트 계정에 실제로 쓰고, 끝나면 지운다.

## 아직 확인하지 않은 것

- DB 백업과 복원
- 이 문서만 보고 다른 사람이 설치부터 승인까지 해 보기
