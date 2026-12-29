"""여러 폴더가 함께 쓰는 타입."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from pydantic import BaseModel

from shared.schemas.result import ActionItem, Note


@dataclass(frozen=True)
class Utterance:
    speaker: str
    text: str


@dataclass(frozen=True)
class Meeting:
    meeting_id: str
    title: str
    date: date
    attendees: dict[str, str]  # 이름 → 역할
    utterances: list[Utterance]
    recorded: bool = False  # 녹음에서 만든 대본. 근거를 찾는 방법이 다르다

    @property
    def transcript(self) -> str:
        """LLM에 넣는 전사본. U-번호 없이 '이름: 발언'만 (CONVENTION C3)."""
        return "\n".join(f"{u.speaker}: {u.text}" for u in self.utterances)


@dataclass(frozen=True)
class Segment:
    """녹음에서 한 사람이 이어 말한 부분. 아직 이름을 모른다."""

    start: float  # 초
    label: str  # 화자A, 화자B … 먼저 말한 순서
    text: str


@dataclass(frozen=True)
class Speaker:
    label: str
    name: str | None  # 누구인지 모르면 None
    quote: str  # 누구 목소리인지 떠올릴 발언. 한 줄에 하나씩 `03:12 “…”`
    lines: list[int]  # 대본에서 이 사람이 말한 줄. 이름을 고칠 때 쓴다
    source: str | None = None  # 이름을 붙인 방법: 목소리, 대화, 승인자


class ProposedSpeaker(BaseModel):
    """LLM이 짐작한 화자 한 명. 아직 검사하지 않았다."""

    label: str
    name: str | None


class ProposedSpeakers(BaseModel):
    speakers: list[ProposedSpeaker]


class Extraction(BaseModel):
    action_items: list[ActionItem]
    decisions: list[Note]
    open_items: list[Note]


class ProposedChange(BaseModel):
    """LLM이 낸 이전 회의 업무의 변경 하나. 아직 검사하지 않았다."""

    task_number: int  # LLM에 보여 준 목록의 번호
    cancel: bool
    new_owner: str | None
    new_due: date | None
    same_as: int | None  # 이번 회의에서 뽑은 할 일 중 같은 일의 번호
    evidence: str


class ProposedRepeat(BaseModel):
    """LLM이 바뀌지 않은 이전 업무와 같은 일로 본 이번 회의의 할 일. 아직 검사하지 않았다."""

    item_number: int  # 이번 회의에서 뽑은 할 일의 번호
    task_number: int  # 이전 회의 업무 목록의 번호


class ProposedChanges(BaseModel):
    changes: list[ProposedChange]
    repeats: list[ProposedRepeat]


class TaskChange(BaseModel):
    """검사를 통과한 변경. 바뀌지 않는 값은 new_owner와 new_due에도 지금 값이 들어 있다."""

    run_id: UUID  # 업무를 등록한 회의의 실행 ID
    number: int
    version: int  # 제안할 때의 업무 버전. 그사이 바뀌었으면 반영하지 않는다
    title: str
    owner: str | None
    due: date | None
    cancel: bool
    new_owner: str | None
    new_due: date | None
    same_as: int | None
    evidence: str
