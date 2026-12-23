"""팀 결과 파일(ResultFile) 조립과 저장 (CONVENTION C4)."""

import subprocess
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from hyeongu import ROOT
from hyeongu.core.config import settings
from hyeongu.core.usage import build_metrics
from hyeongu.models import Extraction
from shared.schemas.result import ModelUse, ResultFile, RunInfo, RunStatus

MEMBER = "hyeongu"
PRACTICE_IDS = {"P1", "P2", "P3"}
RESULTS = ROOT / "results" / MEMBER


def build_result(
    state: Mapping[str, Any], trial: int, started_at: datetime, finished_at: datetime
) -> ResultFile:
    """승인 대기에서 멈췄거나 FAILED로 끝난 그래프 State로 결과 파일을 만든다."""
    meeting_id = state["meeting_id"]
    failed = state.get("status") == RunStatus.FAILED

    # 실패해도 State에는 검증에서 막힌 추출 결과가 남아 있을 수 있어 쓰지 않는다
    if failed:
        extraction = Extraction(action_items=[], decisions=[], open_items=[])
    else:
        extraction = state["extraction"]

    return ResultFile(
        meeting_id=meeting_id,
        input_mode="transcript",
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
            models=[
                ModelUse(
                    step="extract",
                    provider="openai",
                    model=settings.openai_model,
                    effort="medium",  # 요청에 넣지 않아 모델 기본값이 쓰인다 (D8)
                )
            ],
            metrics=build_metrics(
                state["calls"], (finished_at - started_at).total_seconds()
            ),
            # 승인 전에 멈춘 실행은 끝난 상태가 아니므로 비워 둔다
            final_status=RunStatus.FAILED if failed else None,
            errors=[state["error"]] if failed and state["error"] else [],
        ),
    )


def result_path(meeting_id: str, trial: int) -> Path:
    folder = RESULTS / "practice" if meeting_id in PRACTICE_IDS else RESULTS

    return folder / f"{meeting_id}_transcript_r{trial}.json"


def check_overwrite(meeting_id: str, trial: int, overwrite: bool) -> None:
    """이미 있는 결과를 지우지 않는다. 연습용만 overwrite로 허락할 수 있다 (CONVENTION C6)."""
    if overwrite and meeting_id not in PRACTICE_IDS:
        raise ValueError("최종용 결과는 덮어쓸 수 없습니다.")

    path = result_path(meeting_id, trial)

    if path.exists() and not overwrite:
        hint = " 연습용은 --overwrite로 덮어씁니다." if meeting_id in PRACTICE_IDS else ""
        raise ValueError(f"결과가 이미 있습니다: {path.name}.{hint}")


def save(result: ResultFile, overwrite: bool = False) -> Path:
    path = result_path(result.meeting_id, result.run.trial)
    path.parent.mkdir(parents=True, exist_ok=True)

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
