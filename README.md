# AX1 프로젝트(4) — 회의록 전사 및 인원별 태스크 자동 할당 워크플로우

회의 전사본을 받아 AI가 안건·결정·할 일을 정리하고, 사람이 확인하면 Notion·Google Calendar·Slack에 등록하는 워크플로우입니다.
팀원 각자 `members/<이름>/`에서 자기 방식으로 끝까지 만든 뒤, 같은 입력·같은 결과 형식으로 비교하고 최종본으로 합칩니다.

👉 **먼저 [CONVENTION.md](CONVENTION.md)를 읽어 주세요.**

## 처음 설정

```bash
pip install -r requirements.txt
python shared/tools/validate.py shared/data/M01/transcript.json results/example_M01_20261223-1600.json
```

## 자주 쓰는 명령

```bash
# 새 대본을 전사본으로 변환
python shared/tools/convert_script.py shared/data/M02/script.md --id M02 --date 2027-01-11 --title "회의 제목"

# 내 결과 파일 검사 (커밋 전 필수)
python shared/tools/validate.py results/내이름_M01_20261223-1630.json
```

## 매일 작업 흐름 (브랜치)

```bash
# 처음 한 번
git clone https://github.com/aiagentohms/ax1-project4.git
cd ax1-project4
git switch main-youngmin                     # 내 main으로 이동 (youngmin 자리에 내 이름)

# 작업할 때마다
git switch -c youngmin/llm-extract           # 내 main에서 작업 브랜치 만들기
# ... 코드 작성 ...
git add . && git commit -m "할 일 추출 1차 구현"
git push -u origin youngmin/llm-extract
# → GitHub에서 PR 만들기: youngmin/llm-extract → main-youngmin, 본인이 직접 Merge

# 공통 파일(shared/)이 바뀌었을 때 내 main으로 가져오기
git fetch origin
git switch main-youngmin && git pull
git switch -c youngmin/sync-main
git merge origin/main
git push -u origin youngmin/sync-main        # → main-youngmin으로 PR 후 Merge
```

자세한 규칙은 [CONVENTION.md](CONVENTION.md)의 "브랜치 규칙"을 보세요.

## 내 워크플로우에서 공통 형식 쓰기 (Python 예시)

```python
from shared.schemas.models import Transcript, RunResult

transcript = Transcript.model_validate_json(open("shared/data/M01/transcript.json", encoding="utf-8").read())
# ... 내 워크플로우 ...
result = RunResult(...)   # 필드는 CONVENTION.md C4 참고
open("results/youngmin_M01_20261223-1630.json", "w", encoding="utf-8").write(result.model_dump_json(indent=2))
```

Python이 아닌 언어를 쓰면 `results/example_*.json`과 같은 모양의 JSON만 만들면 됩니다.
