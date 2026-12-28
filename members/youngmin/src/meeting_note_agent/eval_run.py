"""평가 실행기: 평가셋 회의 하나를 transcript 방식으로 돌려 팀 결과 파일을 쓴다.

사용법 (저장소 루트에서)
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P1
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P2 --trial 2
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P1 --preview   (API 호출 없이 입력만 본다)
"""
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

from shared.schemas.result import ModelUse, ResultFile, RunInfo
from shared.tools.validate import check

PRACTICE = {"P1", "P2", "P3"}


def _workflow_version() -> tuple[str | None, bool]:
    """(커밋 해시 앞 7자리, 내 폴더에 커밋하지 않은 변경이 있는가)."""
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
    started_at = datetime.now().astimezone()
    t0 = time.perf_counter()
    final = graph.invoke({"meeting": meeting, "utterances": utterances, "absent_recipients": [], "usage": [], "errors": []})
    total_seconds = time.perf_counter() - t0
    finished_at = datetime.now().astimezone()

    draft = final.get("draft") or {"action_items": [], "decisions": [], "open_items": []}
    changes = final.get("auto_changes") or []
    version, dirty = _workflow_version()
    notes = []
    if changes:
        notes.append("규칙 검사가 바꾼 것 %d건: " % len(changes) + " | ".join(f"{c['field']} ← {c['reason']}" for c in changes))
    if dirty:
        notes.append("커밋하지 않은 변경이 있는 코드로 실행")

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
        meeting, utterances = load_eval_meeting(args.meeting_id)
        print(SYSTEM_PROMPT)
        print("=" * 60)
        print(build_user_message(meeting, utterances, []))
        return

    require_price(config.OPENAI_MODEL)
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY 가 없습니다. members/youngmin/.env.example 을 .env 로 복사해 키를 넣으세요.")

    path = run(args.meeting_id, args.trial, args.out_dir)
    sys.exit(0 if check(path) else 1)


if __name__ == "__main__":
    main()
