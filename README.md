# AX1 프로젝트(4) — 회의록 전사 및 인원별 태스크 자동 할당 워크플로우

회의 녹음(또는 전사본)을 받아 AI가 할 일·결정·미결 사항을 정리하고, 사람이 확인하면 Notion·Google Calendar·Slack에 등록하는 워크플로우입니다.
팀원 각자 `members/<이름>/`에서 자기 방식으로 끝까지 만든 뒤, **같은 평가셋**으로 결과를 비교하고 최종본으로 합칩니다.

👉 **먼저 읽을 것 두 가지**
1. [CONVENTION.md](CONVENTION.md) — 팀 공통 규약 (저장소, 브랜치, 결과 파일)
2. [shared/eval-set/README.md](shared/eval-set/README.md) — 평가셋 1.0 (입력, 출력, 채점, 실행 규칙)

## 처음 설정

```bash
git clone https://github.com/aiagentohms/ax1-project4.git
cd ax1-project4
pip install -r requirements.txt
git switch main-youngmin                      # 내 main으로 이동 (youngmin 자리에 내 이름)
mkdir -p members/youngmin results/youngmin/practice
```

## 매일 작업 흐름

```bash
git switch main-youngmin && git pull
git switch -c youngmin/llm-extract            # 작업 브랜치 만들기
# ... 코드 작성 → 연습용 P1~P3로 돌려 보기 ...
python shared/tools/validate.py results/youngmin/practice/*.json   # 결과 파일 검사
git add . && git commit -m "할 일 추출 1차 구현"
git push -u origin youngmin/llm-extract
# → GitHub에서 PR: youngmin/llm-extract → main-youngmin, 본인이 직접 Merge
```

공통 파일(`shared/`)이 바뀌었을 때 내 main으로 가져오기:

```bash
git fetch origin
git switch main-youngmin && git pull
git switch -c youngmin/sync-main
git merge origin/main
git push -u origin youngmin/sync-main          # → main-youngmin으로 PR 후 Merge
```

## 결과 파일 한 줄 요약

`results/<이름>/<회의ID>_<audio|transcript>_r<1~3>.json` — 평가셋 출력 형식 + `run` 실행 기록.
견본은 [results/example/M1_transcript_r1.json](results/example/M1_transcript_r1.json).

Python이면 형식 정의를 바로 쓸 수 있습니다:

```python
from shared.schemas.result import ResultFile   # 저장소 루트에서 실행
result = ResultFile(meeting_id="P1", input_mode="transcript", action_items=[...], decisions=[...], open_items=[...], run={...})
open("results/youngmin/practice/P1_transcript_r1.json", "w", encoding="utf-8").write(result.model_dump_json(indent=2))
```

## 평가셋을 고쳤을 때

```bash
python3 shared/eval-set/check.py      # 대본·정답표가 서로 맞는지 검사
```
