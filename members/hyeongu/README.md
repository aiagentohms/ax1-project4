# 정현구 구현

회의 전사본에서 할 일·결정·미결을 뽑고, 사람 승인 후 Notion·Calendar·Slack에 반영하는 LangGraph 워크플로우.

> 2026-12-22 기준 추출·검증·승인 대기까지 동작한다. 외부 서비스 쓰기는 아직 없다.

## 실행 방법

Python 3.13과 uv가 필요하다. 모든 명령은 저장소 루트에서 실행한다.

1. `members/hyeongu/.env.example`을 `members/hyeongu/.env`로 복사하고 `OPENAI_API_KEY`를 채운다. 지금은 이 값만 쓴다.
2. 평가셋 회의를 돌려 결과 파일을 만든다. 실제 OpenAI API를 호출한다.

```powershell
uv run --project members/hyeongu hyeongu P1 --trial 1
```

결과는 `results/hyeongu/`(연습용은 `practice/`)에 저장된다. 같은 회차로 다시 돌리면 덮어쓴다.

3. 결과 파일을 검사한다.

```powershell
$env:PYTHONIOENCODING='utf-8'; uv run --project members/hyeongu python shared/tools/validate.py results/hyeongu/practice/P1_transcript_r1.json
```

승인과 거절까지 시험하려면(P2로 두 번 실행, 외부 쓰기는 출력만 함):

```powershell
uv run --project members/hyeongu python -m hyeongu.workflow.graph
```

## 도구와 모델

- LangGraph(메모리 체크포인터), OpenAI SDK(Responses API, 구조화 출력), Pydantic
- 추출 모델: OpenAI `gpt-6-luna`, reasoning effort는 모델 기본값(medium)

비용은 2026-12-22 [공식 가격표](https://developers.openai.com/api/docs/pricing) 정가로 계산한다(100만 토큰당 달러).

| 입력 토큰 | 입력 | 캐시 입력 | 캐시 쓰기(30분) | 출력 |
|---|---|---|---|---|
| 272,000 이하 | 0.10 | 0.01 | 0.125 | 0.50 |
| 272,000 초과 (요청 전체에 적용) | 0.20 | 0.02 | 0.25 | 0.75 |

## 흐름

```
load → extract → clean → verify → wait_approval → execute / reject
          └ 재시도할 수 있는 오류면 최대 3번, 아니면 fail ┘
```

- **extract:** LLM이 할 일·결정·미결을 뽑는다. 요청마다 횟수, 토큰, 비용을 기록한다.
- **clean:** 할 일과 근거가 같은 결정·미결을 빼고, 명단에 없는 담당자를 비운다.
- **verify:** 근거가 대본에 있는지, 담당자가 참석자인지, 기한이 회의 날짜보다 빠르지 않은지 검사한다.
- **wait_approval:** `interrupt()`로 멈춘다. 평가 실행은 여기서 멈춘 결과를 저장하고 끝난다.

설계 이유는 [docs/decisions.md](docs/decisions.md)에 있다.

## 아직 안 되는 것

- Notion·Calendar·Slack 쓰기와 되돌리기
- Slack 트리거, 승인 버튼, 승인자 확인
- PostgreSQL 저장과 감사로그. 지금은 프로그램을 끄면 승인 대기가 사라진다
- 녹음 파일 입력(audio 방식)
