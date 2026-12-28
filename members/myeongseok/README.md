# 명석 — 회의 전사본 승인·등록 워크플로우

필요할 때 `members/myeongseok/Start_Dispatch.cmd`를 더블클릭하면 Slack·전사·ngrok을 한 번에 준비합니다. [원클릭 실행·Notion 등록 시각 안내](docs/start_and_timestamps.md). Notion 새 프로그램 등록은 한국시간·초 단위 시각을 남기며, 기존 항목의 복원 불가능한 초는 미확인으로 구분합니다.

운영 근거 인용은 [원문 구간 번호 선택·원문 복사 방식](docs/evidence_references.md)을 사용합니다. AI의 인용 생략으로 중단되던 사례를 수정했으며, 사용자가 승인한 재추출1건의 실제 검토 대기 전환을 확인했습니다.

2026-12-28: [로컬 음성 전사·화자 확인 확장](docs/audio_transcription.md)을 추가했습니다. 기존 전사본 경로와 별도로 설치하며, 실제 가상 M4A의 Drive→Slack→전사→화자 확인→추출→전체 거절을 검증했습니다. [개발 내역·역할 구분](docs/development_log.md)도 함께 기록합니다.

첫 목표인 `전사본 → OpenAI 추출 → 결과 저장 → 팀 형식 검사`를 LangGraph로 연결한 프로그램입니다.
먼저 작동하는 작은 완성본을 보고, 읽기·추출·검증·저장 코드를 하나씩 바꾸며 배웁니다.

현재는 Slack·Drive 접수, AI 추출, 사람 검토·최종 승인 또는 거절, Notion·Calendar 등록·역순 보상, 본인 전용 DM과 업무 후속 관리까지 연결했습니다. [운영·재현 안내](docs/operations.md), [검증 기록](docs/verification.md), [구현 계획](docs/implementation_plan.md)을 참고합니다. 무료 기반 시연은 [승인·예산 안내](docs/control_demo.md)에 있습니다.

수신자는 관리자 본인으로만 고정한 테스트 모드입니다. 캔버스는 무료 플랜에서 비활성화하며 본인 DM의 현황 화면을 사용합니다. 최종 전사본 27회 결과는 고정 후 보존했고, 12회는 출력 검증 실패로 빈 결과가 저장됐습니다. 형식 통과를 내용 정답으로 해석하지 않습니다. 최종 결과를 이용한 프롬프트 튜닝은 하지 않습니다.

## 실행 준비

프로젝트 루트 PowerShell에서 실행합니다. 이 환경에는 `.venv`와 패키지를 준비해 두었습니다.

```powershell
Set-Location -LiteralPath 'C:\Users\mango\Documents\ax_study\ax1-project4'
```

다른 환경에서 설치할 때:

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r members/myeongseok/requirements-lock.txt
```

키는 `members/myeongseok/.env`의 `OPENAI_API_KEY`에만 입력합니다.
예제는 `.env.example`이며, 기존 `.env`는 덮어쓰지 않습니다. 키를 터미널·채팅·로그에 출력하지 않습니다.

실제 추출을 새로 실행하려면 비용을 기록할 프로젝트도 초기화합니다. 기존 프로젝트가 있으면 init은 생략합니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli init --project dispatch --admin myeongseok
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli import-practice --project dispatch --actor myeongseok
.\.venv\Scripts\python.exe -m members.myeongseok.src.control_cli budget --project dispatch
```

기본 상한은 한국 날짜 기준 프로젝트 하루 $1입니다. 요청 전 예산을 예약하고 사용량으로 정산합니다.
데모·미리보기에는 예산 초기화나 키가 필요하지 않습니다. 운영 장부와 체크포인트는 Git에서 제외한 data/에 저장합니다.

## 먼저 흐름 보기 — API 호출 없음

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.main P1 --demo
```

고정 응답으로 같은 LangGraph를 실행합니다. **실제 LLM 추출 결과가 아닙니다.**
데모 출력은 `members/myeongseok/demo/<실행시각>/practice/`에 저장되며 Git에서 제외됩니다.
데모를 여러 번 실행해도 실제 평가 결과를 덮어쓰지 않습니다.

모델에 전달할 입력만 보려면:

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.main P2 --preview
```

## 실제 OpenAI 실행

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.main P1
.\.venv\Scripts\python.exe -m members.myeongseok.src.main P2
```

각 명령은 최대 1회 요청합니다. 모델은 `gpt-6-luna`, reasoning effort는 `medium`, 응답 출력 상한은 8,000토큰입니다.
SDK 자동 재시도는 0회, 네트워크 요청 timeout은 90초입니다. 실패 시 자동 재요청하지 않습니다.

결과는 `results/myeongseok/practice/P1_transcript_r1.json` 및 `P2_transcript_r1.json`입니다.
동일 결과가 있으면 API 요청 전에 중단합니다. 다시 실행할 때만 `--trial 2` 또는 `--trial 3`을 지정합니다.
실패 결과도 지우거나 덮어쓰지 않습니다.

```powershell
.\.venv\Scripts\python.exe -m members.myeongseok.src.main P1 --trial 2
```

## 내부 흐름

```mermaid
flowchart LR
    A[회의정보·대본 읽기] --> B[LLM 1회 추출]
    B --> C[형식·담당자·날짜·근거 검증]
    C --> D[실행 기록·JSON 저장]
    D --> E[팀 형식 검사]
```

| 파일 | 읽어 볼 내용 |
|---|---|
| `src/main.py` | 실행 옵션과 화면 출력 |
| `src/workflow.py`의 `read_practice` | 입력 읽기와 U번호 제거 |
| `src/prompt.txt` | 모델에 전달하는 공통 판단 규칙 |
| `src/workflow.py`의 `openai_extractor` | OpenAI 요청과 실제 사용량 수집 |
| `src/workflow.py`의 `validate_content` | 담당자·날짜·근거 검사 |
| `src/workflow.py`의 `build_graph` | 네 단계의 연결과 실행 기록 저장 |
| `examples/demo_response.json` | 사용자가 흐름을 볼 수 있게 작성한 고정 응답 예제 |

정답·시험조건 파일은 읽지 않습니다. `## 대본` 아래 발화 줄만 추출하고 `[Uxx]`는 제거합니다.
현재 실행 대상은 연습용 P1·P2로 제한했습니다.

## 실패와 검사의 의미

- API 오류, 거절·중단 응답, 잘못된 JSON, 명단 밖 담당자, 회의보다 이른 기한, 전사본에 없는 근거는 실패 처리합니다.
- 실패하면 `run.final_status=FAILED`, 빈 추출 목록과 오류·사용량을 저장합니다. 오류 본문이나 원래 잘못된 응답은 로그에 출력하지 않습니다.
- 성공하면 `PLANNED`로 저장합니다. 아직 승인·외부 서비스 반영을 마친 상태가 아닙니다.
- 응답이 있어 사용량을 알면 실패한 응답도 비용을 기록합니다. 사용량을 알 수 없으면 비용을 추측하지 않고 null로 남깁니다.
- 팀 검사기는 파일 형식·기본 규칙을 확인합니다. **정답 여부와 정밀도·재현율을 채점하지 않습니다.**
- 근거 원문 일치 검사는 문장이 전사본에 있는지만 확인합니다. 그 문장이 추출 내용을 충분히 뒷받침하는지는 사람이 확인해야 합니다.
- 감사 로그, Checkpointer 기반 승인·재개, Drive 업로드 감지, 외부 등록·보상은 다음 단계에서 구현합니다.

팀 검사기를 다시 실행하려면 디렉터리가 아니라 파일 경로를 넘깁니다.

```powershell
.\.venv\Scripts\python.exe -X utf8 shared/tools/validate.py results/myeongseok/practice/P1_transcript_r1.json results/myeongseok/practice/P2_transcript_r1.json
```

Windows에서 공용 검사기의 이모지가 정상 출력되도록 `-X utf8`을 사용합니다. 공용 코드는 수정하지 않았습니다.

## 실제 첫 실행 기록 (2026-12-22)

| 입력 | 할 일/결정/미결 | 소요 시간 | API 호출 | 기록 비용(USD) | 형식 검사 |
|---|---|---:|---:|---:|---|
| P1 r1 | 2/1/0 | 약 6.53초 | 1 | 0.00041680 | 통과 |
| P2 r1 | 4/3/2 | 약 13.37초 | 1 | 0.00121480 | 통과 |

합계 비용은 $0.00163160입니다. 실제 응답은 수정하지 않고 보관했습니다.
P2에서는 약한 약속인 사진 찾기가 누락됐고, 간식 준비를 ‘담당자 정하기’로 바꾸어 추출했으며 같은 내용이 결정에도 나타납니다.
이는 전사본과 규칙을 대조한 개선점이며 정식 교차 채점 결과가 아닙니다. 정답 파일을 읽거나 프롬프트에 사용하지 않았습니다.

## 비용 기준과 공식 문서

2026-12-22 기준 Standard 정가, 100만 토큰당 USD:

| 입력 구간 | 일반 입력 | 캐시 입력 | 출력(추론 포함) |
|---|---:|---:|---:|
| 272,000토큰 이하 | 0.10 | 0.01 | 0.50 |
| 272,000토큰 초과 | 0.20 | 0.02 | 0.75 |

Standard 요청으로 실행하며 캐시 읽기를 반영합니다. 별도의 캐시 쓰기 옵션·지역 처리 옵션은 요청하지 않습니다.
무료 크레딧과 무관하게 정가를 기록합니다. 금액은 청구서가 아니라 응답 usage를 이 가격표로 계산한 값입니다.

- 모델·단가: https://developers.openai.com/api/docs/models/gpt-6-luna
- 가격표: https://developers.openai.com/api/docs/pricing
- 구조화 출력: https://developers.openai.com/api/docs/guides/structured-outputs
- SDK 재시도·timeout: https://github.com/openai/openai-python#retries
- LangGraph: https://docs.langchain.com/oss/python/langgraph/graph-api

## 자동 검사

Google Drive 보관 연결은 [설정 안내](docs/drive_setup.md)를 따릅니다. 개인 Google 계정으로 로그인하고 앱 전용 폴더를 사용합니다.
Slack에서 보관·분석 시작을 승인한 `.txt`·`.md`를 Drive에 보관하고 추출 후 검토 대기로 저장합니다. Drive 직접 입력은 보관된 원본을 재업로드하지 않고 같은 승인·추출 경로로 연결합니다. 업무 등록은 별도의 최종 승인 뒤에 실행합니다.

```powershell
.\.venv\Scripts\python.exe -m pytest members/myeongseok/tests -q -p no:cacheprovider
```

자동 검사는 네트워크를 사용하지 않습니다. 입력 경계, 잘못된 출력 거부, 실패 기록, 중복 실행 차단, 비용 계산, SDK 요청 형식을 확인합니다.
운영 기반 검사는 동시 예산 예약·과거 비용 중복 없는 이관·한국 날짜 경계·승인 권한·재시작 후 재개·중복 승인·예약 알림과 재시도 상한을 추가로 확인합니다.
