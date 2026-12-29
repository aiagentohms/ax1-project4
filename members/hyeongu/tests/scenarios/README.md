# T1~T8 시험 결과 (정현구)

2026-12-23에 확인했다. 8개 시나리오 모두 예상과 같았다.

| ID | 시험 | 결과 상태 | 외부 쓰기 | 증빙 |
|---|---|---|---|---|
| T1 | 승인 | `SUCCEEDED` | 실제 서비스, 실제 Slack 화면 | [real](evidence/T1-T6-real.txt), [화면](evidence/slack-screen-audit.txt) |
| T2 | 거절 | `REJECTED` | 실제 서비스, 실제 Slack 화면 | [real](evidence/T1-T6-real.txt), [화면](evidence/slack-screen-audit.txt) |
| T3 | 잘못된 입력, 잘못된 LLM 출력 | `FAILED` | 입력은 실제 Slack 화면, LLM 출력은 가짜 | [화면](evidence/slack-screen-audit.txt), [fake](evidence/T3-T6-fake.txt) |
| T4 | 같은 이벤트를 다시 받음 | 처음 상태 그대로 | 실제 서비스 | [real](evidence/T1-T6-real.txt), [fake](evidence/T3-T6-fake.txt) |
| T5 | 같은 승인을 다시 보냄, 권한 없는 승인 | 처음 상태 그대로 | 실제 서비스 | [real](evidence/T1-T6-real.txt), [화면](evidence/slack-screen-audit.txt) |
| T6 | 쓰기 timeout | `SUCCEEDED` | 실제 서비스 + timeout 주입 | [real](evidence/T1-T6-real.txt), [fake](evidence/T3-T6-fake.txt) |
| T7 | 일부 성공 후 실패, 되돌리기 성공 | `COMPENSATED` | 실제 서비스 + 실패 주입 | [real](evidence/T6-T8-real.txt) |
| T8 | 되돌리기 실패 | `MANUAL_REQUIRED` | 실제 서비스 + 실패 주입 | [real](evidence/T6-T8-real.txt) |

## 무엇이 실제이고 무엇이 가짜인가

| 구분 | 실제 | 가짜 |
|---|---|---|
| **화면** | Slack 화면에서 올리고 누름, LLM, 외부 서비스, DB | 없음 |
| **real** | Notion·Calendar 쓰기와 재조회, Slack 메시지, PostgreSQL | LLM 결과(저장해 둔 P2 결과), 올린 파일, 승인자가 아닌 사용자의 ID |
| **fake** | PostgreSQL | LLM, Notion, Calendar, Slack |

- **real**의 T1, T2, T4~T6은 Slack 화면을 누르는 대신, 진짜 서명 비밀로 서명한 요청을 서버 코드에 직접 보냈다. T7과 T8은 승인 함수를 직접 불렀다.
- **real**은 커밋 `5c54faa`에서 테스트용 Notion, 캘린더, Slack 워크스페이스로 돌렸다. 시험으로 만든 페이지, 일정, 메시지는 끝난 뒤 모두 지웠다.
- 입력은 평가셋 P2(가상 회의)다. `확정` 업무 3개는 모두 기한이 있어서, 승인하면 회의 페이지 1개, 업무 페이지 3개, 일정 3개가 생겨야 한다.
- 아래의 "재조회"는 저장한 기록이 아니라 Notion과 Calendar에 다시 물어본 결과다.

## 다시 돌려 보기

위 결과와 증빙은 12-23에 정리 전 스크립트로 확인한 것이다. 같은 시나리오를 pytest로 정리해 두었다. 실행 방법은 [README](../../README.md)의 "시험"에 있다.

| ID | 가짜 서비스 (`test_scenarios.py`) | 실제 서비스 (`real/test_real.py`, `--real`) |
|---|---|---|
| T1 | `test_t1_…` 1개 | `test_t1_t4_t5_approve_once` |
| T2 | `test_t2_…` 1개 | `test_t2_reject` |
| T3 | `test_t3_…` 3개: 모르는 사람이 말하는 대본, 대본에 없는 근거, LLM 오류 | 없음 (외부에 쓰지 않음) |
| T4 | `test_t4_…` 3개: 다시 제출, 동시에 제출, 응답 직후 꺼짐 | `test_t1_t4_t5_approve_once` |
| T5 | `test_t5_…` 5개: 다른 사람, 가짜 서명, 끝난 뒤 승인 2개, 동시에 승인 | `test_t1_t4_t5_approve_once` |
| T6 | `test_t6_…` 5개: 응답 잃음 2개, 요청이 못 감, 조회해도 없음, 쓴 직후 꺼짐 | `test_t6_write_timeouts` |
| T7 | `test_t7_…` 2개: 모두 되돌림, 되돌리다 꺼짐 | `test_t7_undo_everything` |
| T8 | `test_t8_…` 2개: 사람이 고친 페이지, 지우기 실패 | `test_t8_keep_edited_page` |

녹음을 올렸을 때의 T1, T3, T4, T6과 화자 이름을 고칠 때의 T1, T3, T4, T5, T8은 `tests/test_speech.py`에 있다. 전사 서버의 실제 코드에 가짜 전사 결과를 넣어 확인했다(12-24). 실제 전사 서버로는 P1 합성 음성을 평가 실행(`--audio`)으로 한 번 처리했다. Slack에서도 같은 음성을 올려 이름을 세 번 고친 뒤 승인했다. 전사는 한 번, 등록은 회의 1개, 업무 2개, 일정 2개로 중복이 없었다(12-24).

등록한 회의를 Google Drive에 저장할 때의 T1, T2, T4, T6, T7은 `tests/test_drive.py`에 있다. 가짜 Drive로 확인했다. 실제 Drive에는 가상 회의 2개의 대본과 녹음을 저장하고 다시 읽어 내용이 같은 것과, 다시 저장해도 늘어나지 않는 것을 확인했다. Slack에서 승인한 실제 회의의 긴 녹음도 이어서 저장됐다(12-24).

목소리를 기억해 다음 회의에서 이름을 붙이는 것의 T1, T2, T4는 `tests/test_voices.py`에 있다. 목소리 특징은 가짜 숫자다. 실제 회의 3개(화자 4명)로 확인했다. 첫 회의에서는 AI가 붙인 이름 4개 중 3개를 고쳤고, 다음 두 회의에서는 고칠 이름이 없었다. 두 번째는 3명을 목소리로 알아보고 1명은 말이 짧아 대화로 짐작했다. 다른 날 녹음한 세 번째는 4명을 모두 목소리로 알아봤다.

담당자 `전체`의 T1, T4, T6은 `tests/test_everyone.py`에 있다. 가짜 서비스로 확인했다. 홈 탭(D40)은 `tests/test_home.py`에서 가짜 Slack으로 확인했다.

2026-12-24에 가짜 서비스 시험과 실제 서비스 시험이 모두 통과했다. 중복 확인이나 되돌리기 같은 코드를 15가지로 망가뜨려 보니 매번 하나 이상 실패했다.

## T1. 승인

- **입력:** 회의 등록 입력창 제출 → 승인자가 [승인]
- **예상:** 승인 전에는 Notion과 Calendar에 아무것도 없다. 승인하면 `SUCCEEDED`가 되고 7개가 생긴다.
- **실제:** `SUCCEEDED`. run `fbfdf36f-2392-4073-8e42-deb30006d4a5`

| 재조회 | 회의 페이지 | 업무 | 일정 |
|---|---|---|---|
| 승인 전 | 0 | 0 | 0 |
| 승인 후 | 1 | 3 | 3 |

| 외부 객체 | ID |
|---|---|
| Notion 회의 | `43f6d0d2-5caa-81ad-ae11-d652ba17f7b7` |
| Notion 업무 1~3 | `43f6d0d2-5caa-817b-b212-d4e5bdbce0e2`, `43f6d0d2-5caa-8138-982f-fb238a440318`, `43f6d0d2-5caa-8189-a612-c8ce63ab1c40` |
| Calendar 일정 1~3 | `fbfdf36f239240738e42deb30006d4a51`, `…d4a52`, `…d4a53` |

- **실제 Slack 화면:** run `adc5e61f-10db-42b0-a344-e74cdd5ec369`. 화면에서 올리고 DM에서 승인했다. LLM도 실제로 불렀고 Notion 페이지 4개, 일정 2개, Slack 메시지 4개가 생겼다.

## T2. 거절

- **입력:** 회의 등록 → 승인자가 [거절]
- **예상:** `REJECTED`. Notion과 Calendar에 쓰지 않는다.
- **실제:** `REJECTED`. run `34704a1d-5315-4e43-812b-092fc00bd900`. 재조회 0개, 쓰기 요청 0번.
- **외부 객체:** Slack 접수·승인 메시지 2개뿐이다. 승인을 받기 위한 안내라서 승인 전에 보낸다.
- **실제 Slack 화면:** run `6f7d60a9`

## T3. 잘못된 입력, 잘못된 LLM 출력

| 입력 | 예상 | 실제 | 방법 |
|---|---|---|---|
| 참석자에 없는 이름이 나오는 대본 | LLM을 부르지 않고 `FAILED` | 같음. run `13ccae33`, 11번째 줄을 알려 줌 | 실제 Slack 화면 |
| 대본에 없는 근거를 계속 내는 LLM | 3번 부르고 `FAILED`, 쓰기 없음 | 같음 | 가짜 LLM |
| 계속 timeout 나는 LLM | 3번 부르고 `FAILED`, 쓰기 없음 | 같음 | 가짜 LLM |

- **외부 객체:** Notion과 Calendar에는 없다.

## T4. 같은 이벤트를 다시 받음

- **입력:** 같은 입력창 제출을 승인 전에 한 번, 등록이 끝난 뒤에 한 번 더 보냄 (T1과 같은 run)
- **예상:** 실행은 1개. Notion, Calendar, Slack에 새로 생기는 것이 없다.
- **실제:** 실행 1개. 등록 뒤 재조회는 1 / 3 / 3 그대로, Slack 메시지도 3개 그대로.
- **외부 객체:** T1의 ID와 같다.
- **가짜 서비스로 더 본 것:** 같은 제출 5개를 동시에 보내도 실행은 1개였다. Slack에 응답한 직후 꺼져도 `RECEIVED` 실행과 감사로그가 남고, `continue`로 이어서 승인하고 등록까지 됐다(12-23에 추가, 증빙 파일에는 없음).

## T5. 같은 승인을 다시 보냄, 권한 없는 승인

| 하위 시험 | 예상 | 실제 |
|---|---|---|
| 승인자가 아닌 사용자가 승인 | 거절하고 기록, 상태 그대로 | `WAITING_APPROVAL` 그대로, 감사로그에 `승인자가 아닙니다.` |
| 등록이 끝난 뒤 같은 승인을 다시 보냄 | 다시 쓰지 않고 기록 | 쓰기 횟수(Notion 4, Calendar 3) 그대로, 감사로그에 거절 1건 추가 |

- **외부 객체:** T1과 같은 run이라 T1의 ID와 같다.
- **실제 Slack 화면:** run `813bb610`에서 [거절]을 두 번 눌렀다. 두 번째는 처리하지 않고 기록만 남았다.
- **한계:** 워크스페이스에 사용자가 한 명이라, 승인자가 아닌 사용자는 가짜 ID로 서명한 요청으로 확인했다.

## T6. 쓰기 timeout

- **입력:** 승인한 뒤 쓰기 요청 세 개에 timeout을 주입
- **주입 지점:** HTTP 요청을 보내는 곳. 응답 잃음 2번(Notion 두 번째 쓰기, Calendar 첫 번째 쓰기), 요청이 못 감 1번(Calendar 두 번째 쓰기)
- **예상:** 바로 다시 보내지 않고 먼저 조회한다. 있으면 넘어가고, 없으면 같은 ID로 다시 보낸다. 중복도 누락도 없다.
- **실제:** `SUCCEEDED`. run `68a5e3d3-bc14-42fc-b1fb-3bc773d49159`

| | Notion | Calendar |
|---|---|---|
| 쓰기 시도 | 4 | 4 (못 간 요청 1번 포함) |
| 재조회 | 회의 1, 업무 3 | 3 |

| 외부 객체 | ID |
|---|---|
| Notion 회의 | `43f6d0d2-5caa-811d-987d-d42a68afb24c` |
| Notion 업무 1~3 | `43f6d0d2-5caa-812c-ac11-fff450e7251b`, `43f6d0d2-5caa-81f7-a3b7-fb8edc6ba167`, `43f6d0d2-5caa-81fc-b5b5-e6c781cacf52` |
| Calendar 일정 1~3 | `68a5e3d3bc1442fcb1fb3bc773d491591`, `…91592`, `…91593` |

- **만든 직후 꺼진 경우:** 페이지 3개를 만든 직후 프로그램을 끄고, 이어서 할 때 캘린더 접근도 실패하게 했다. 만든 페이지를 조회로 찾아 모두 지우고 `COMPENSATED`로 끝났다. run `67ee15de-8ac2-4521-94f9-3a2d193cec65`

## T7. 일부 성공 후 실패, 되돌리기 성공

- **입력:** 승인
- **주입 지점:** 마지막 일정을 만드는 함수. 요청을 보내지 않고 거절 오류를 낸다.
- **예상:** 만든 것을 일정 → 업무 → 회의 페이지 순서로 실제로 지우고 `COMPENSATED`로 끝난다.
- **실제:** `COMPENSATED`. run `c973d316-8a08-4a94-bea9-5a906ef0699f`

| 외부 객체 | ID | 되돌린 뒤 재조회 |
|---|---|---|
| Calendar 일정 1 | `c973d3168a084a94bea95a906ef0699f1` | `cancelled` |
| Calendar 일정 2 | `c973d3168a084a94bea95a906ef0699f2` | `cancelled` |
| Calendar 일정 3 | 만들지 않음 (주입) | 없음 |
| Notion 업무 1 | `43f6d0d2-5caa-81da-bb37-f52bd720a6cb` | 휴지통 |
| Notion 업무 2 | `43f6d0d2-5caa-817c-b472-d5a0563d0929` | 휴지통 |
| Notion 업무 3 | `43f6d0d2-5caa-81b4-9a77-d63461f0f50d` | 휴지통 |
| Notion 회의 | `43f6d0d2-5caa-8168-ab45-c851cd0e1939` | 휴지통 |

## T8. 되돌리기 실패

- **입력:** 승인. 마지막 일정을 만들기 전에 사람이 업무 1의 상태를 바꾼 것처럼 Notion 페이지를 실제로 고침
- **주입 지점:** T7과 같다.
- **예상:** 사람이 고친 페이지는 지우지 않는다. 나머지는 되돌리고 `MANUAL_REQUIRED`로 끝난다. 남은 것과 직접 지우는 방법을 보여 준다.
- **실제:** `MANUAL_REQUIRED`. run `84456502-7148-4a6a-9021-ec467bfde264`

| 외부 객체 | ID | 되돌린 뒤 재조회 |
|---|---|---|
| **Notion 업무 1** | `43f6d0d2-5caa-8154-9103-d34abf886eae` | **남아 있음** |
| Notion 업무 2 | `43f6d0d2-5caa-8173-b548-df219b615cd8` | 휴지통 |
| Notion 업무 3 | `43f6d0d2-5caa-811a-8283-e1547d9844cb` | 휴지통 |
| Notion 회의 | `43f6d0d2-5caa-81dd-aa7e-c209003f4599` | 휴지통 |
| Calendar 일정 1 | `8445650271484a6a9021ec467bfde2641` | `cancelled` |
| Calendar 일정 2 | `8445650271484a6a9021ec467bfde2642` | `cancelled` |
| Calendar 일정 3 | 만들지 않음 (주입) | 없음 |

**승인 메시지에 나오는 수동 복구 절차**

1. Notion은 링크를 열어 페이지를 휴지통으로 옮긴다. 링크가 없으면 표의 `run_id` 칸에서 찾는다.
2. Calendar는 적힌 날짜에서 같은 제목의 일정을 지운다.
3. 모두 지운 뒤 회의를 다시 올린다.
