"""평가 실행기: 평가셋 회의 하나를 transcript 방식으로 돌려 팀 결과 파일을 쓴다.

사용법 (저장소 루트에서)
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P1
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P2 --trial 2
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P1 --preview   (API 호출 없이 입력만 본다)
"""
#: ──────────────────────────────────────────────────────────────────────
#: 읽는 순서 9/9 — eval_run.py
#: "그래프 하나, 문 둘" 에서 첫 번째 문이다. (두 번째 문은 Slack 이고 뒤 단계에서 만든다)
#: 이 문이 하는 일:
#:   1) 평가셋에서 재료를 읽는다 (input.json + script.md 의 대본만)
#:   2) 그래프를 돌린다 → 초안(PLANNED) 또는 FAILED
#:   3) 팀 결과 형식(ResultFile)으로 싸서 results/youngmin/ 에 쓴다
#:   4) 팀 검사기로 방금 쓴 파일을 검사한다
#: 평가 실행은 초안에서 멈춘다. 승인 요청을 보내지 않고, 밖에 아무것도 등록하지 않는다.
#: 채점은 사람이 고치기 전 초안으로 하기 때문이다 (팀 규약 C4, 평가셋 README 3장).
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import config
from .graph import build_graph
from .prompt import SYSTEM_PROMPT, build_user_message
from .transcript import load_eval_meeting
from .usage import build_metrics, require_price

#: 아래 두 줄은 저장소 루트의 shared/ 에서 온다. config 를 먼저 import 했으므로 sys.path 에 루트가 있다.
from shared.schemas.result import ModelUse, ResultFile, RunInfo
from shared.tools.validate import check

PRACTICE = {"P1", "P2", "P3"}


def _workflow_version() -> tuple[str | None, bool]:
    """(커밋 해시 앞 7자리, 내 폴더에 커밋하지 않은 변경이 있는가)."""
    #: 결과 파일의 run.workflow_version 은 "어느 코드로 돌렸는가" 를 남기는 칸이다.
    #: 커밋하지 않은 코드로 돌리면 해시만으로는 그 코드를 다시 찾을 수 없다. 그래서 notes 에 표시한다.
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=config.REPO_ROOT, capture_output=True, text=True).stdout.strip()

    return git("rev-parse", "--short=7", "HEAD") or None, bool(git("status", "--porcelain", "--", "members/" + config.MEMBER))


def result_path(meeting_id: str, trial: int, out_dir: Path | None = None) -> Path:
    """팀 규약 C4 의 파일 이름: results/<이름>/[practice/]<회의ID>_transcript_r<회차>.json"""
    base = out_dir or config.RESULTS_DIR
    if meeting_id in PRACTICE:
        #: 연습용 결과는 practice/ 아래에 둔다. 팀 검사기가 폴더 이름까지 본다.
        base = base / "practice"
    return base / f"{meeting_id}_transcript_r{trial}.json"


def run(meeting_id: str, trial: int, out_dir: Path | None = None, llm_extract=None) -> Path:
    """회의 하나를 돌려 결과 파일을 쓰고 그 경로를 돌려준다."""
    path = result_path(meeting_id, trial, out_dir)
    if path.exists():
        #: 팀 규칙: 실패한 실행 결과도 지우지 않는다. 그래서 덮어쓰지 않고, API 를 부르기 전에 멈춘다.
        raise SystemExit(f"이미 있는 결과입니다: {path}\n다시 돌리려면 --trial 로 다른 회차(1~3)를 주세요.")

    try:
        meeting, utterances = load_eval_meeting(meeting_id)
    except FileNotFoundError as e:
        raise SystemExit(f"{meeting_id}: 평가셋에 input.json 또는 script.md 가 없습니다 (M2 · M3 · P3 는 녹음으로만 돌립니다). {e.filename}")

    graph = build_graph(llm_extract) if llm_extract else build_graph()

    #: 시각은 둘을 따로 잰다.
    #:   started_at / finished_at : 사람이 읽는 시각 (시간대 포함). 결과 파일에 그대로 적는다
    #:   perf_counter             : 걸린 시간 계산용. 컴퓨터 시계가 중간에 맞춰져도 흔들리지 않는다
    started_at = datetime.now().astimezone()
    t0 = time.perf_counter()
    #: invoke 에 넘기는 dict 가 그래프의 첫 상태다. 평가 실행에서 불참 수신자는 항상 빈 목록이다.
    final = graph.invoke({"meeting": meeting, "utterances": utterances, "absent_recipients": [], "usage": [], "errors": []})
    total_seconds = time.perf_counter() - t0
    finished_at = datetime.now().astimezone()

    #: FAILED 로 끝났으면 draft 가 없다. 빈 목록으로 결과 파일을 쓴다.
    #: (평가셋 README 1장: "끝까지 결과가 나오지 않으면 할 일을 0개 낸 것으로 채점합니다")
    draft = final.get("draft") or {"action_items": [], "decisions": [], "open_items": []}
    changes = final.get("auto_changes") or []
    version, dirty = _workflow_version()
    notes = []
    if changes:
        notes.append("규칙 검사가 바꾼 것 %d건: " % len(changes) + " | ".join(f"{c['field']} ← {c['reason']}" for c in changes))
    if dirty:
        notes.append("커밋하지 않은 변경이 있는 코드로 실행")

    #: 여기서 팀 스키마(pydantic)가 형식을 검사한다. 칸 이름이 틀리거나 값이 규칙 밖이면 바로 오류가 난다.
    result = ResultFile(
        meeting_id=meeting_id,
        input_mode="transcript",
        **draft,
        run=RunInfo(
            member=config.MEMBER,
            trial=trial,
            practice=meeting_id in PRACTICE,
            workflow_version=version,
            started_at=started_at,
            finished_at=finished_at,
            models=[
                ModelUse(
                    step="extract",
                    provider="openai",
                    model=config.OPENAI_MODEL,
                    version=final.get("model_version"),
                    effort=config.OPENAI_REASONING_EFFORT,
                )
            ],
            metrics=build_metrics(final.get("usage", []), total_seconds),
            #: 승인과 외부 등록을 돌리지 않았으므로 approval · effects 는 비워 둔다 (팀 규약 C4).
            final_status=final["status"],
            errors=final.get("errors", []),
            notes=" / ".join(notes),
        ),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="평가셋 회의 하나를 transcript 방식으로 실행")
    parser.add_argument("meeting_id", help="예: P1, P2, M1")
    parser.add_argument("--trial", type=int, default=1, choices=[1, 2, 3], help="회차 (기본 1)")
    parser.add_argument("--preview", action="store_true", help="API 를 부르지 않고 LLM 에 보낼 글만 출력")
    parser.add_argument("--out-dir", type=Path, default=None, help="결과를 쓸 폴더 (기본: results/youngmin)")
    args = parser.parse_args()

    if args.preview:
        #: 돈을 쓰기 전에 "LLM 이 실제로 무엇을 받는지" 를 눈으로 본다. 프롬프트를 고칠 때 가장 먼저 쓰는 명령이다.
        meeting, utterances = load_eval_meeting(args.meeting_id)
        print(SYSTEM_PROMPT)
        print("=" * 60)
        print(build_user_message(meeting, utterances, []))
        return

    require_price(config.OPENAI_MODEL)
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY 가 없습니다. members/youngmin/.env.example 을 .env 로 복사해 키를 넣으세요.")

    path = run(args.meeting_id, args.trial, args.out_dir)
    #: 방금 쓴 파일을 팀 검사기로 검사한다. 통과하면 ✅, 아니면 ❌ 와 사유가 찍힌다.
    #: 검사기는 형식만 본다. 내용이 맞는지(채점)는 보지 않는다.
    sys.exit(0 if check(path) else 1)


if __name__ == "__main__":
    main()
