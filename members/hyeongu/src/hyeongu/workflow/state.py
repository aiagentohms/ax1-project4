from dataclasses import dataclass
from typing import TypedDict
from uuid import UUID

from hyeongu.core.db import Pool
from hyeongu.models import Extraction, Meeting
from shared.schemas.result import UsageItem


@dataclass(frozen=True)
class Context:
    """노드가 쓰지만 체크포인트에는 저장하지 않는 것. runner.py가 넘긴다."""

    pool: Pool
    run_id: UUID


class InputState(TypedDict):
    meeting_id: str


class State(InputState):
    meeting: Meeting
    extraction: Extraction
    decision: str
    status: str

    attempts: int
    error: str | None

    retryable: bool

    calls: list[UsageItem]
