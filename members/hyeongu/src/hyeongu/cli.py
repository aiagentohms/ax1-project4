"""실행 명령: hyeongu P1 [--trial 1]"""
import argparse
from datetime import datetime
from pathlib import Path

from hyeongu import ROOT
from hyeongu.evaluation.loader import load_meeting
from hyeongu.evaluation.result import build_result, save
from hyeongu.extraction.extractor import extract
from hyeongu.extraction.verifier import verify


def run(meeting_id: str, trial: int = 1) -> Path:
    """workflow/graph.py가 완성되면 그래프 실행으로 바꾼다."""
    started_at = datetime.now().astimezone()
    meeting = load_meeting(meeting_id)
    extraction = extract(meeting)
    verify(extraction, meeting)
    finished_at = datetime.now().astimezone()
    return save(build_result(meeting, extraction, trial, started_at, finished_at))


def main() -> None:
    parser = argparse.ArgumentParser(prog="hyeongu")
    parser.add_argument("meeting_id", help="평가셋 회의 ID (예: P1)")
    parser.add_argument("--trial", type=int, choices=(1, 2, 3), default=1)
    args = parser.parse_args()
    try:
        path = run(args.meeting_id, args.trial)
    except (ValueError, FileNotFoundError) as e:
        raise SystemExit(f"실패: {e}")
    print(f"저장: {path.relative_to(ROOT)}")
