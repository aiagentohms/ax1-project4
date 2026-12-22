"""팀 결과 파일(ResultFile) 조립과 저장 (CONVENTION C4)."""
from datetime import datetime
from pathlib import Path

from hyeongu import ROOT
from hyeongu.models import Extraction, Meeting
from shared.schemas.result import Metrics, ModelUse, ResultFile, RunInfo

MEMBER = "hyeongu"
PRACTICE_IDS = {"P1", "P2", "P3"}


def build_result(
    meeting: Meeting, extraction: Extraction, trial: int, started_at: datetime, finished_at: datetime
) -> ResultFile:
    return ResultFile(
        meeting_id=meeting.meeting_id,
        input_mode="transcript",
        action_items=extraction.action_items,
        decisions=extraction.decisions,
        open_items=extraction.open_items,
        run=RunInfo(
            member=MEMBER,
            trial=trial,
            practice=meeting.meeting_id in PRACTICE_IDS,
            started_at=started_at,
            finished_at=finished_at,
            models=[ModelUse(step="extract", provider="local", model="fake")],
            metrics=Metrics(
                total_seconds=(finished_at - started_at).total_seconds(),
                llm_calls=0,
                input_tokens=0,
                output_tokens=0,
                cost_usd=0,
            ),
            notes="가짜 LLM 고정 출력. 추출 성능 결과가 아님",
        ),
    )


def save(result: ResultFile) -> Path:
    folder = ROOT / "results" / MEMBER
    if result.run.practice:
        folder /= "practice"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{result.meeting_id}_{result.input_mode}_r{result.run.trial}.json"
    path.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return path
