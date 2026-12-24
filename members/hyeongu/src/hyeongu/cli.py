"""실행 명령: hyeongu P1 [--trial 1] [--audio 녹음파일] [--overwrite]"""

import argparse
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from langchain_core.runnables import RunnableConfig

from hyeongu import ROOT
from hyeongu.core.config import settings
from hyeongu.core.tracing import flush_tracing, tracing_callbacks
from hyeongu.evaluation.audio import hear
from hyeongu.evaluation.result import build_result, check_overwrite, save
from hyeongu.workflow.graph import build_graph
from hyeongu.workflow.state import InputState


def run(
    meeting_id: str, trial: int = 1, overwrite: bool = False, audio: Path | None = None
) -> Path:
    """audio를 넘기면 녹음부터, 아니면 평가셋 대본부터 실행한다."""
    mode = "audio" if audio else "transcript"
    check_overwrite(meeting_id, trial, overwrite, mode)  # LLM을 부르기 전에 본다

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

    heard = hear(meeting_id, audio) if audio else None
    graph_input: InputState = {"meeting_id": meeting_id}
    if heard:
        graph_input["transcript"] = heard.transcript

    state = graph.invoke(graph_input, config=config)
    finished_at = datetime.now().astimezone()

    result = build_result(state, trial, started_at, finished_at, heard)
    path = save(result, overwrite, heard.transcript if heard else None)

    flush_tracing()

    return path


def main() -> None:
    parser = argparse.ArgumentParser(prog="hyeongu")
    parser.add_argument("meeting_id", help="평가셋 회의 ID (예: P1)")
    parser.add_argument("--trial", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--audio", type=Path, help="녹음 파일. 넣으면 녹음부터 실행한다")
    parser.add_argument("--overwrite", action="store_true", help="연습용 결과를 덮어쓴다")
    args = parser.parse_args()
    try:
        path = run(args.meeting_id, args.trial, args.overwrite, args.audio)
    except (ValueError, FileNotFoundError) as e:
        raise SystemExit(f"실패: {e}")
    print(f"저장: {path.relative_to(ROOT)}")
