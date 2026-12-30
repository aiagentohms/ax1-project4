""" 
transcript.py: 회의 정보와 전사본을 읽어 그래프에 넣을 모양으로 만듦.
- 그래프 재료 : 회의 정보(Meeting)와 발화 목록(Utterance 들)
"""

from __future__ import annotations

import json
import re
from typing import NotRequired, TypedDict

from .config import EVAL_SET_DIR


#: TypedDict 타입 표시는 읽는 사람과 편집기를 위한 것
class Attendee(TypedDict):
    name: str
    role: str


class Meeting(TypedDict):
    """평가셋 input.json 과 같은 모양."""

    meeting_id: str
    title: str
    date: str  # YYYY-MM-DD
    meeting_type: str
    attendees: list[Attendee]


class Utterance(TypedDict):
    no: int  # 우리가 새로 매긴 줄 번호 (1부터)
    speaker: str
    text: str
    time: NotRequired[str]  # 전사본에 적혀 있을 때만. LLM 에는 넣지 않는다

#: 줄 앞의 `[U01]` 이나 시각 `[00:12]` · `[1:02:03]` 은 떼고 읽는다. 시각은 팀 규약의 전사본 모양이고, LLM 에는 보내지 않는다.
_LINE = re.compile(r"^(?:\[(?:U\d+|(?P<time>\d{1,2}(?::\d{2}){1,2}))\]\s*)?(?P<speaker>[^:]{1,20}?)\s*(?:(?<!\d):|:(?!\d))\s*(?P<text>.+)$")

def parse_transcript(text: str) -> tuple[list[Utterance], int]:
    """전사본에서 (발화 목록, 읽지 못한 줄 수) 를 뽑는다. `## 대본` 제목이 있으면 그 아래만 본다."""
    lines = [line.strip() for line in text.splitlines()]
    in_script = "## 대본" not in lines
    utterances: list[Utterance] = []
    unread = 0
    for line in lines:
        if line.startswith("## "):
            in_script = line == "## 대본" or "## 대본" not in lines
        elif in_script and line:
            m = _LINE.match(line)
            if m:
                utterances.append({"no": len(utterances) + 1, "speaker": m["speaker"], "text": m["text"], **({"time": m["time"]} if m["time"] else {})})
            else:
                unread += 1
    return utterances, unread


def load_meeting(meeting_id: str) -> Meeting:
    """평가셋 회의의 정보만. 여는 파일: input.json"""
    return json.loads((EVAL_SET_DIR / meeting_id / "input.json").read_text(encoding="utf-8"))


def load_eval_meeting(meeting_id: str) -> tuple[Meeting, list[Utterance]]:
    """평가셋 회의 하나를 읽기 여는 파일: input.json, script.md"""
    utterances, _ = parse_transcript((EVAL_SET_DIR / meeting_id / "script.md").read_text(encoding="utf-8"))
    return load_meeting(meeting_id), utterances


def numbered_transcript(utterances: list[Utterance]) -> str:
    """LLM 에 보여 줄 전사본. 한 줄이 `줄 번호| 이름: 발언`"""
    return "\n".join(f"{u['no']}| {u['speaker']}: {u['text']}" for u in utterances)


def decision_makers(meeting: Meeting) -> list[str]:
    """역할에 '결정권자' 가 적힌 참석자 이름."""
    return [a["name"] for a in meeting["attendees"] if "결정권자" in a["role"]]
