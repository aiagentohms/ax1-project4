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
    cleared_owners: dict[str, str]  # 참석자가 아니라 코드가 비운 담당자. 할 일 번호 → 원래 이름
    decision: str
    owners: dict[str, str]  # 승인자가 지정한 담당자. 할 일 번호 → 이름
    excluded: list[str]  # 승인자가 `미등록`으로 바꾼 할 일 번호
    status: str

    attempts: int
    error: str | None

    retryable: bool
    unknown: bool  # 마지막 외부 쓰기가 처리됐는지 모른다

    calls: list[UsageItem]
