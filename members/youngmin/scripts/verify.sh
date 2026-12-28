#!/usr/bin/env bash
# members/youngmin 의 단일 확인 명령. "끝났다" 고 말하기 전에 돌린다.
#   bash members/youngmin/scripts/verify.sh      (어느 폴더에서 불러도 저장소 루트로 옮겨 가서 돈다)
# 실제 LLM 호출은 하지 않는다. 비용이 들고 결과 파일이 남기 때문이다.

#: 이 파일은 AGENTS.md 의 "끝났다고 말하기 전에" 와 CONTRIBUTING.md 4절의 표가 가리키는 장치다.
#: 문서에 "지켜라" 고만 적힌 규칙은 깨지므로, 기계가 볼 수 있는 것 네 가지를 한 명령으로 묶었다.
#: 종료 코드: 전부 통과하면 0, 하나라도 실패하면 1.

#: set -u  : 값이 없는 변수를 쓰면 바로 멈춘다 (오타를 잡는다).
#: set -e 는 쓰지 않는다. 한 검사가 실패해도 나머지를 끝까지 돌려 한 번에 다 보여 주기 위해서다.
set -u

#: 이 스크립트가 있는 폴더에서 git 에게 저장소 루트를 묻고 그리로 옮긴다.
#: uv 명령과 shared/ 경로가 모두 저장소 루트 기준이라서다.
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)" || exit 2

fail=0
step() { printf '\n== %s\n' "$1"; }

step "1/4 shared/ 가 origin/main 과 같은가"
#: 팀의 평가셋 · 결과 형식 · 검사기는 shared/ 에 있고 main 으로만 바뀐다.
#: main 을 가져오지 않은 브랜치에서는 옛 형식으로 검사하게 된다
#: (12-23: shared/schemas/result.py 에 UsageItem 이 없어 ImportError).
#: 비교 대상은 마지막으로 fetch 한 origin/main 이다. 여기서 fetch 하지는 않는다 (네트워크 없이도 돌게).
if git rev-parse -q --verify origin/main >/dev/null; then
  if git diff --quiet HEAD origin/main -- shared/; then
    echo "✅ 같다"
  else
    echo "❌ shared/ 가 origin/main 과 다르다. 저장소 README 의 sync-main 절차로 main 을 먼저 가져온다"
    fail=1
  fi
else
  echo "⚠️  origin/main 을 찾지 못했다 (git fetch 를 먼저). 이 검사는 건너뛴다"
fi

step "2/4 시험 (API 호출 없음)"
uv run --project members/youngmin pytest members/youngmin/tests -q || fail=1

step "3/4 결과 파일을 팀 검사기로"
#: results/youngmin 아래의 결과 파일 전부를 팀 검사기에 넘긴다. 검사기는 하나라도 틀리면 1 로 끝난다.
#: 결과 파일 경로에는 공백이 없다 (팀 규약 C4 의 이름 규칙). 그래서 $files 를 따옴표 없이 펼친다.
files=$(find results/youngmin -name '*.json' 2>/dev/null | sort)
if [ -n "$files" ]; then
  # shellcheck disable=SC2086
  uv run --project members/youngmin python shared/tools/validate.py $files || fail=1
else
  echo "결과 파일이 아직 없다. 건너뛴다"
fi

step "4/4 정답 파일 참조 · 키로 보이는 값"
#: 팀 규칙: answer.json · conditions.md · cuts.md 는 코드와 프롬프트에 쓰지 않는다.
#: 첫 grep 이 이름이 나오는 줄을 찾고, 둘째 grep 이 주석 줄(# 로 시작)을 뺀다. 남는 줄이 있으면 실패다.
#: 이름만 본다. 변수로 조립한 경로까지 잡지는 못한다.
if grep -rnE 'answer\.json|conditions\.md|cuts\.md' members/youngmin/src --include='*.py' \
    | grep -vE '^[^:]+:[0-9]+:[[:space:]]*#'; then
  echo "❌ 위 줄에 정답 · 시험 조건 파일 이름이 있다 (주석 밖)"
  fail=1
else
  echo "✅ 정답 파일 참조 없음"
fi
#: -I 는 바이너리 파일을 건너뛰고, -l 은 파일 이름만 찍는다 (키 값 자체는 화면에 찍지 않는다).
#: .env 는 키를 두는 곳이라 뺀다. .venv 는 설치된 패키지다.
#: 3단계: Slack 토큰(xoxb- 봇, xapp- 앱)의 모양도 함께 본다.
#: 4단계: Notion 토큰(ntn_), 구글 클라이언트 비밀(GOCSPX-)과 갱신 토큰(1//0)의 모양도 본다.
if grep -rIlE '(sk-|xox[a-z]-|xapp-|ntn_|GOCSPX-|1//0)[A-Za-z0-9_-]{20,}' members/youngmin results/youngmin \
    --exclude-dir=.venv --exclude-dir=.pytest_cache --exclude=.env 2>/dev/null; then
  echo "❌ 위 파일에 API 키로 보이는 값이 있다"
  fail=1
else
  echo "✅ 키로 보이는 값 없음"
fi

echo
if [ "$fail" -eq 0 ]; then echo "verify: 통과"; else echo "verify: 실패"; fi
exit "$fail"
