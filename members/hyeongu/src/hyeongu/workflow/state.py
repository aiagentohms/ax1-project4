from typing import TypedDict

from hyeongu.models import Extraction, Meeting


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
