"""여러 폴더가 함께 쓰는 타입."""

from dataclasses import dataclass
from datetime import date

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

    @property
    def transcript(self) -> str:
        """LLM에 넣는 전사본. U-번호 없이 '이름: 발언'만 (CONVENTION C3)."""
        return "\n".join(f"{u.speaker}: {u.text}" for u in self.utterances)


class Extraction(BaseModel):
    action_items: list[ActionItem]
    decisions: list[Note]
    open_items: list[Note]
