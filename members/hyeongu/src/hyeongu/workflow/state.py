from dataclasses import dataclass
from typing import NotRequired, TypedDict
from uuid import UUID

from hyeongu.core.db import Pool
from hyeongu.models import Extraction, Meeting, TaskChange
from shared.schemas.result import UsageItem


@dataclass(frozen=True)
class Context:
    """노드가 쓰지만 체크포인트에는 저장하지 않는 것. runner.py가 넘긴다."""

    pool: Pool
    run_id: UUID


class InputState(TypedDict):
    meeting_id: str
    transcript: NotRequired[str]  # 평가에서 녹음으로 만든 대본. 없으면 평가셋 대본을 읽는다


class State(InputState):
    meeting: Meeting
    extraction: Extraction
    dropped: list[str]  # 끝까지 근거를 찾지 못해 뺀 항목. 녹음에서만 생긴다
    cleared_owners: dict[str, str]  # 참석자가 아니라 코드가 비운 담당자. 할 일 번호 → 원래 이름
    changes: list[TaskChange]  # 이전 회의 업무의 변경 제안
    repeats: dict[str, str]  # 이미 등록된 업무를 다시 말한 할 일. 할 일 번호 → 이전 업무
    change_note: str | None  # 변경을 확인하지 못했을 때 승인자에게 보여 줄 안내
    decision: str
    owners: dict[str, str]  # 승인자가 지정한 담당자. 할 일 번호 → 이름
    excluded: list[str]  # 승인자가 `미등록`으로 바꾼 할 일 번호
    skipped_changes: list[str]  # 승인자가 `미반영`으로 바꾼 변경 번호
    change_results: dict[str, str]  # 변경 번호 → 반영한 결과
    status: str

    attempts: int
    error: str | None

    retryable: bool
    unknown: bool  # 마지막 외부 쓰기가 처리됐는지 모른다

    calls: list[UsageItem]
