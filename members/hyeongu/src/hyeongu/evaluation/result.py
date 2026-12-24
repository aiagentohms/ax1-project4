"""팀 결과 파일(ResultFile) 조립과 저장 (CONVENTION C4)."""

import subprocess
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from hyeongu import ROOT
from hyeongu.core.config import settings
from hyeongu.core.usage import build_metrics
from hyeongu.evaluation.audio import Heard
from hyeongu.models import Extraction
from shared.schemas.result import (
    Metrics,
    ModelUse,
    ResultFile,
    RunInfo,
    RunStatus,
    UsageItem,
)

type Mode = Literal["audio", "transcript"]

MEMBER = "hyeongu"
PRACTICE_IDS = {"P1", "P2", "P3"}
AUDIO_SPLIT = "화자 분리는 녹음 전체를 한 번에, 전사는 35초 이하 조각으로 나눠 처리"
RESULTS = ROOT / "results" / MEMBER


def build_result(
    state: Mapping[str, Any],
    trial: int,
    started_at: datetime,
    finished_at: datetime,
    heard: Heard | None = None,
) -> ResultFile:
    """승인 대기에서 멈췄거나 FAILED로 끝난 그래프 State로 결과 파일을 만든다.

    heard는 녹음부터 실행했을 때의 전사 기록.
    """
    meeting_id = state["meeting_id"]
    failed = state.get("status") == RunStatus.FAILED

    # 실패해도 State에는 검증에서 막힌 추출 결과가 남아 있을 수 있어 쓰지 않는다
    if failed:
        extraction = Extraction(action_items=[], decisions=[], open_items=[])
    else:
        extraction = state["extraction"]

    return ResultFile(
        meeting_id=meeting_id,
        input_mode="audio" if heard else "transcript",
        action_items=extraction.action_items,
        decisions=extraction.decisions,
        open_items=extraction.open_items,
        run=RunInfo(
            member=MEMBER,
            trial=trial,
            practice=meeting_id in PRACTICE_IDS,
            workflow_version=git_commit(),
            started_at=started_at,
            finished_at=finished_at,
            models=[*(audio_models(heard) if heard else []), llm("extract")],
            metrics=measure(state["calls"], (finished_at - started_at).total_seconds(), heard),
            audio_split=AUDIO_SPLIT if heard else None,
            # 승인 전에 멈춘 실행은 끝난 상태가 아니므로 비워 둔다
            final_status=RunStatus.FAILED if failed else None,
            errors=[state["error"]] if failed and state["error"] else [],
            notes=audio_notes(heard, state.get("dropped", [])) if heard else "",
        ),
    )


def llm(step: str) -> ModelUse:
    # effort는 요청에 넣지 않아 모델 기본값이 쓰인다 (D8)
    return ModelUse(step=step, provider="openai", model=settings.openai_model, effort="medium")


def audio_models(heard: Heard) -> list[ModelUse]:
    return [*(ModelUse(**model) for model in heard.recording.models), llm("speaker_mapping")]


def measure(calls: list[UsageItem], total_seconds: float, heard: Heard | None) -> Metrics:
    if heard is None:
        return build_metrics(calls, total_seconds)

    local = [
        UsageItem(
            step=model["step"],
            kind="stt",
            provider=model["provider"],
            model=model["model"],
            type="ok",
            calls=1,
            cost_usd=0,
        )
        for model in heard.recording.models
    ]
    metrics = build_metrics([*local, *heard.calls, *calls], total_seconds)

    return metrics.model_copy(update={"stt_seconds": heard.seconds})


def audio_notes(heard: Heard, dropped: list[str]) -> str:
    recording = heard.recording
    removed = f" 근거를 찾지 못해 뺀 항목: {', '.join(dropped)}." if dropped else ""

    return (
        f"전사 장비: {recording.device}. 모델은 전사 서버를 켤 때 한 번 불러오며 "
        f"{recording.load_seconds}초 걸렸고, 처리 시간에 넣지 않음.{removed}"
    )


def result_path(meeting_id: str, trial: int, mode: Mode = "transcript") -> Path:
    folder = RESULTS / "practice" if meeting_id in PRACTICE_IDS else RESULTS

    return folder / f"{meeting_id}_{mode}_r{trial}.json"


def check_overwrite(
    meeting_id: str, trial: int, overwrite: bool, mode: Mode = "transcript"
) -> None:
    """이미 있는 결과를 지우지 않는다. 연습용만 overwrite로 허락할 수 있다 (CONVENTION C6)."""
    if overwrite and meeting_id not in PRACTICE_IDS:
        raise ValueError("최종용 결과는 덮어쓸 수 없습니다.")

    path = result_path(meeting_id, trial, mode)

    if path.exists() and not overwrite:
        hint = " 연습용은 --overwrite로 덮어씁니다." if meeting_id in PRACTICE_IDS else ""
        raise ValueError(f"결과가 이미 있습니다: {path.name}.{hint}")


def save(result: ResultFile, overwrite: bool = False, transcript: str | None = None) -> Path:
    """결과 파일을 저장한다. 녹음부터 실행했으면 만든 대본도 옆에 둔다."""
    path = result_path(result.meeting_id, result.run.trial, result.input_mode)
    path.parent.mkdir(parents=True, exist_ok=True)

    if transcript is not None:  # 결과 파일이 있으면 끝난 회차로 보므로 대본을 먼저 쓴다
        path.with_suffix(".transcript.txt").write_text(transcript + "\n", encoding="utf-8")

    # x는 파일이 있으면 실패한다
    with path.open("w" if overwrite else "x", encoding="utf-8") as file:
        file.write(result.model_dump_json(indent=2) + "\n")

    return path


def git_commit() -> str | None:
    """지금 커밋 해시 앞 7자리. git을 쓸 수 없으면 null."""
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip()
