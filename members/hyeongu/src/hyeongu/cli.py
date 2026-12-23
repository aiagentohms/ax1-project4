"""실행 명령: hyeongu P1 [--trial 1] [--overwrite]"""

import argparse
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from langchain_core.runnables import RunnableConfig

from hyeongu import ROOT
from hyeongu.core.config import settings
from hyeongu.core.tracing import flush_tracing, tracing_callbacks
from hyeongu.evaluation.result import build_result, check_overwrite, save
from hyeongu.workflow.graph import build_graph


def run(meeting_id: str, trial: int = 1, overwrite: bool = False) -> Path:
    check_overwrite(meeting_id, trial, overwrite)  # LLM을 부르기 전에 본다

    callbacks = tracing_callbacks()
    started_at = datetime.now().astimezone()

    thread_id = str(uuid4())
    config: RunnableConfig = {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": settings.recursion_limit,
        "callbacks": callbacks,
        "metadata": {"langfuse_session_id": thread_id},
    }
    graph = build_graph()

    state = graph.invoke({"meeting_id": meeting_id}, config=config)
    finished_at = datetime.now().astimezone()

    path = save(build_result(state, trial, started_at, finished_at), overwrite)

    flush_tracing()

    return path


def main() -> None:
    parser = argparse.ArgumentParser(prog="hyeongu")
    parser.add_argument("meeting_id", help="평가셋 회의 ID (예: P1)")
    parser.add_argument("--trial", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--overwrite", action="store_true", help="연습용 결과를 덮어쓴다")
    args = parser.parse_args()
    try:
        path = run(args.meeting_id, args.trial, args.overwrite)
    except (ValueError, FileNotFoundError) as e:
        raise SystemExit(f"실패: {e}")
    print(f"저장: {path.relative_to(ROOT)}")
