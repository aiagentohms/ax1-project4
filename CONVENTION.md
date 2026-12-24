# 팀 공통 규약 v0.2

> **목적:** 각자 자유롭게 워크플로우를 만들되, 같은 시험 데이터를 넣고 같은 형식으로 결과를 내서 비교하고 최종본으로 합치기 위한 최소한의 약속입니다.
>
> **v0.2 변경 (12/21):** 팀원이 만든 **평가셋 1.0**(`shared/eval-set/`)을 공식 기준으로 채택했습니다. 입력·출력·채점·실행 규칙은 **평가셋 README가 우선**이고, 이 문서는 평가셋이 다루지 않는 것만 정합니다.
>
> **12/22 추가:** C3에 transcript 입력 규칙(U-번호 제거), C4에 "metrics 재는 법"과 `metrics.usage`(호출 내역) 칸을 추가했습니다. `usage`는 선택 칸이라 기존 결과 파일은 그대로 통과합니다.
>
> **피드백:** 항목마다 👍 또는 💬(이유 한 줄)를 Slack 스레드에 남겨 주세요. 12/22(화) 16:00에 💬 항목만 논의하고 18:00에 v1.0으로 고정합니다.

---

## 한눈에 보기

```
shared/eval-set/<회의>/input.json  ─┐
   + 녹음 파일  또는  script.md 대본 ─┴─▶ [ 각자의 워크플로우 ]  ──▶  results/<이름>/<회의>_<방식>_r<회차>.json
                                        members/<이름>/                  (평가셋 출력 형식 + run 실행 기록)
                                        (도구·모델 자유)                           │
shared/eval-set/<회의>/answer.json  ─────────── 채점할 때만 ─────────────────────┘
```

**꼭 맞출 것:** ① 평가셋 입력을 그대로 넣기 ② 평가셋 출력 형식으로 결과 내기 ③ 평가셋 실행 규칙 지키기

---

## C1. 저장소와 브랜치 — 👍 / 💬

```
ax1-project4/
├── CONVENTION.md        ← 이 문서
├── AGENTS.md            ← AI 코딩 도구 공통 규칙
├── shared/              ← 모두가 같이 쓰는 것 (main으로 PR해서만 수정)
│   ├── eval-set/            평가셋 1.1 (README, check.py, 회의 14개)
│   ├── schemas/result.py    결과 파일 형식
│   └── tools/validate.py    결과 파일 검사기
├── members/<이름>/      ← 각자 워크플로우 (안은 자유)
└── results/<이름>/      ← 각자 결과 파일 (연습용은 results/<이름>/practice/)
```

```
main                 ← 최종 통합본 (PR + 1명 승인)
├── main-myeongseok  ← 각자의 main (작업 브랜치에서 PR → 본인이 직접 merge)
├── main-youngmin        작업 브랜치 이름: <이름>/<작업내용>  예) youngmin/llm-extract
├── main-jeonggi
└── main-hyeongu
```

| 이름 | GitHub | 브랜치 |
|---|---|---|
| 명석 (팀장) | aiagentohms | `main-myeongseok` |
| 이영민 | growthandy | `main-youngmin` |
| 홍정기 | Jeong-Hong | `main-jeonggi` |
| 정현구 | qwwe132 | `main-hyeongu` |

- `main`, `main-*`에는 직접 push할 수 없습니다(저장소 규칙). PR 기록이 개인 기여 증빙입니다.
- 남의 `main-<이름>`에는 merge하지 않습니다. (GitHub에서 막을 수 없어 팀 약속으로 지킵니다)
- `shared/` 변경은 `main`으로 PR → 각자 `main`의 변경을 자기 `main-<이름>`으로 가져옵니다.

## C2. 시험 데이터 = 평가셋 1.1 — 👍 / 💬

`shared/eval-set/`을 그대로 씁니다. **평가셋 README를 꼭 읽어 주세요.**

| 구분 | 회의 | 용도 |
|---|---|---|
| 연습용 | P1, P2, P3 | 프롬프트·설정 조정은 **여기서만** |
| 최종용 | S1, S2, M1~M7, L1, L2 (11개) | 비교·발표용. 결과를 보고 프롬프트를 고치면 안 됨 |

- **워크플로우에 넣는 것:** `input.json` + (녹음 파일 **또는** `script.md`의 대본 부분)
- **절대 넣지 않는 것:** `answer.json`, `conditions.md`, `cuts.md`, `check.py`
- 대본이나 정답을 고치면 `python3 shared/eval-set/check.py`를 돌리고, 평가셋 버전을 올립니다.
- 녹음 파일은 용량과 개인정보 때문에 **저장소에 올리지 않습니다.** 보관 위치는 v1.0에서 정합니다 (아래 "나중에 정할 것").

## C3. 입력 방식 — 👍 / 💬

| 방식 | 넣는 것 | 대상 | 필수 여부 |
|---|---|---|---|
| `transcript` (정답 전사본부터) | 대본 + `input.json` | M2·M3 뺀 9개 | **전원 필수** |
| `audio` (녹음부터) | 녹음 + `input.json` | 최종 11개 | 각자 완성 후 도전 (12/21 회의 합의) |

**transcript 입력 규칙:** `script.md`의 `## 대본` 아래 `[Uxx] 이름: 발언` 줄에서 **U-번호를 떼고 `이름: 발언`만** 넣습니다. 빈 줄, 녹음 안내, 참석자 표는 넣지 않습니다(참석자와 역할은 `input.json`으로). 녹음 전사본에는 U-번호가 없어서, transcript에만 번호를 주면 "정답 전사본 − 녹음" 비교에 번호 효과가 섞이기 때문입니다. 자기 코드에서 줄 번호를 새로 매기는 건 괜찮지만 **두 방식에 똑같이** 적용합니다.

음성 전사를 먼저 만든 사람은 다른 사람이 붙여 쓸 수 있게 **공통 모듈**로 공유합니다. 모듈 출력은 평가셋이 요구하는 `[시작 시각] 이름: 내용` 전사본입니다.

## C4. 결과 파일 — 👍 / 💬

한 번 돌릴 때마다 결과 파일 1개를 남깁니다.

- **위치·이름:** `results/<이름>/<회의ID>_<audio|transcript>_r<1~3>.json`
  - 예: `results/youngmin/M1_transcript_r2.json`
  - 연습용: `results/youngmin/practice/P2_transcript_r1.json`
  - 녹음부터 돌렸으면 화자 이름을 붙인 전사본을 옆에 함께: `M1_audio_r1.transcript.txt`
- **내용:** 평가셋 README 2장의 출력 형식 그대로 + `run` 실행 기록 1칸
- **견본:** `results/example/M1_transcript_r1.json`
- **검사:** 커밋 전 `python shared/tools/validate.py results/<이름>/*.json`

`run` 실행 기록에 적는 것 (평가셋 README 4장 "처리 시간, 비용, 모델과 버전"을 한 형식으로 맞춘 것):

| 칸 | 내용 |
|---|---|
| `member`, `trial`, `practice` | 누가, 몇 번째(1~3), 연습용인지 |
| `models` | 단계별 모델: 제공사, 모델명, 버전, 파라미터 수, effort |
| `metrics` | 처리 시간(승인 대기 제외), 전사 시간, LLM 호출 수, 토큰, 비용 + 호출 내역 `usage`(선택). 재는 법은 아래 |
| `audio_split` | 녹음을 나눠 넣었으면 그 방법 |
| `final_status`, `approval`, `effects` | 승인·외부 등록까지 돌렸을 때만 (채점과 무관) |

> 채점은 **사람이 승인하며 고치기 전** 결과로 합니다 (평가셋 README 3장). 결과 파일에는 고치기 전 AI 결과를 적습니다.

### metrics 재는 법

| 칸 | 재는 법 |
|---|---|
| `total_seconds` | 실행 시작부터 끝까지에서 **사람 승인 대기만** 뺍니다. 모델 로딩, 전사, LLM 호출, 재시도 대기, 외부 등록 모두 포함. 로컬 모델이면 장비(GPU, 메모리)를 `notes`에 적습니다 |
| `stt_seconds` | 녹음부터일 때: **변환 + 화자 분리 + 이름 붙이기(LLM 포함)**. `total_seconds`에 포함됩니다 |
| `llm_calls` | 실제로 보낸 LLM 요청 수 전부(재시도, 검증 실패 뒤 재요청 포함) |
| `input_tokens`, `output_tokens` | API 응답의 실제 사용량 합. 응답을 못 받은 요청은 0, reasoning 토큰은 출력에, 캐시 입력은 입력에 포함 |
| `cost_usd` | API는 **2026-12-22 기준 각 제공사 공식 가격표 정가**(무료 크레딧을 써도 정가). 로컬 모델은 0. LLM + STT 합계 |

**호출 내역 `usage` (선택, 권장):** 비고가 아니라 이 칸에 (단계, 종류, 제공사, 모델, type)마다 한 줄씩 호출 수·토큰·비용을 적습니다. `usage`를 쓰면 위 합계 칸은 `usage`의 합과 같아야 하고, 검사기가 확인합니다(`llm_calls`는 `kind`가 `llm`인 줄만).

| type | 조건 (요청마다 위에서부터 먼저 맞는 하나) |
|---|---|
| `error` | 응답을 받지 못함: timeout, 5xx, 429, 연결 실패 |
| `invalid` | 응답은 받았지만 출력이 스키마 검증에 실패함 |
| `ok` | 첫 시도에서 응답을 받고 검증도 통과함 |
| `retry` | 재시도로 보낸 요청이 응답을 받고 검증도 통과함 |

```json
"usage": [
  {"step": "extract", "kind": "llm", "provider": "openai", "model": "<모델명>", "type": "ok",    "calls": 1, "input_tokens": 3000, "output_tokens": 500, "cost_usd": 0.010},
  {"step": "extract", "kind": "llm", "provider": "openai", "model": "<모델명>", "type": "error", "calls": 2, "input_tokens": 0,    "output_tokens": 0,   "cost_usd": 0},
  {"step": "stt",     "kind": "stt", "provider": "assemblyai", "model": "<모델명>", "type": "ok", "calls": 1, "input_tokens": null, "output_tokens": null, "cost_usd": 0.12}
]
```

쓴 가격표 링크와 단가는 각자 `members/<이름>/README.md`에 적습니다.

## C5. 값을 정하는 기준과 채점 — 👍 / 💬

**평가셋 README 2장 "값을 정하는 기준"과 3장 "채점"을 그대로 따릅니다.** 핵심만 옮기면:

- 할 일 상태는 `확정` / `확인 필요` 둘 중 하나. 이미 끝난 일·취소된 일·의견은 할 일이 아님
- 번복은 **마지막 말**이 정답. 모르는 값은 추측하지 말고 `null`
- 날짜는 회의 날짜 기준, **한 주는 월요일 시작**
- 결정은 **결정권자**(input.json의 역할)가 정한 것만. 한 번 할 일로 적은 것은 결정·미결에 다시 적지 않음
- 대표 점수: 최종용 전체를 합친 **정밀도·재현율** (완전 정답 = 같은 할 일 + 담당자 + 기한)
- 같은 할 일인지는 **두 사람이 따로 판정**하고, 갈리면 함께 정함

## C6. 실행 규칙 — 👍 / 💬

평가셋 README 4장 그대로입니다.

- 프롬프트와 설정은 **연습용(P1~P3)으로만** 고칩니다
- 최종용은 방식마다 **3번씩** 돌리고 결과를 모두 남깁니다 (실패한 실행도 지우지 않음)
  - 전사본부터: 9개 × 3회 = 27회 (전원)
  - 녹음부터: 11개 × 3회 = 33회 (도전)
- 처리 시간·비용·모델과 버전을 `run`에 적습니다

## C7. 워크플로우 상태 이름 — 👍 / 💬

승인·외부 등록까지 구현할 때는 발제문 권장 상태명을 씁니다. 결과 파일의 `run.final_status`에도 이 이름을 씁니다.

`RECEIVED → VALIDATED → PLANNED → WAITING_APPROVAL → EXECUTING → SUCCEEDED`
실패 쪽: `REJECTED` / `FAILED` / `COMPENSATING` / `COMPENSATED` / `MANUAL_REQUIRED`

## C8. 외부 서비스 — 👍 / 💬

- 등록 서비스는 **Slack · Notion · Google Calendar**로 통일합니다 (통합할 때 바로 합치기 위해)
- 테스트 공간은 사람마다 따로 씁니다: 개인 Notion DB, 개인 테스트 캘린더, 공용 Slack 테스트 워크스페이스의 `#test-<이름>` 채널
- 전사(STT) API와 LLM API는 발제문의 "외부 서비스 3종"에 세지 않습니다

## C9. AI로 코딩할 때 약속 — 👍 / 💬

1. **AI가 짠 코드도 내가 설명할 수 있어야 올린다**
2. **API 키·비밀번호·실제 회의 녹음과 전사 원문은 AI 채팅창에 붙여넣지 않는다** (평가셋의 가상 데이터는 괜찮음)

자세한 내용은 `AGENTS.md`에 있습니다.

## C10. 매일 공유 — 👍 / 💬

- **매일 16:00 (1시간 이내):** 오늘 구현한 것 / 배운 것 / 써 본 도구와 효과 / 막힌 것
- **12/23(수) 16:00:** 각자 연습용 P1·P2를 `transcript` 방식으로 돌려 결과 파일이 검사기를 통과하는지 확인
- **12/28(월):** 각자 구현 설명 → 월·화 영민님 프로젝트로 통합

---

## 나중에 정할 것 (12/25 금요일까지, v1.1)

| 항목 | 담당 | 메모 |
|---|---|---|
| 녹음 파일 보관 위치 | 평가셋 작성자 | 저장소 밖 공유 드라이브 등. 링크만 README에 |
| 채점 판정표 양식 | 팀장 + 1명 | "두 사람이 따로 판정"할 때 쓸 표. 평가셋 README 3장 기준 |
| 개인정보 가리기 | Jeong | 마스킹 오픈소스 공유 후 결정 |
| 음성 전사 공통 모듈 | 먼저 만드는 사람 | 출력은 `[시작 시각] 이름: 내용` 전사본 |
