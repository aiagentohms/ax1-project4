""" 
transcript.py: 회의 정보와 전사본을 읽어 그래프에 넣을 모양으로 만듦.
- 그래프 재료 : 회의 정보(Meeting)와 발화 목록(Utterance 들)
"""

from __future__ import annotations

import json
import re
from typing import TypedDict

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


#: 평가셋 대본의 한 줄: `[U06] 임준혁: 식당 예약은 제가 …`
#:   \[U\d+\]          U-번호 (버린다)
#:   (?P<speaker>[^:]+) 첫 콜론 앞까지가 이름
#:   (?P<text>.+)       나머지가 발언. 발언 안에 콜론이 또 있어도 된다 (예: "3:30 에 봐요")
_SCRIPT_LINE = re.compile(r"^\[U\d+\]\s*(?P<speaker>[^:]+):\s*(?P<text>.+)$")


def parse_script_md(markdown: str) -> list[Utterance]:
    """script.md 에서 `## 대본` 아래의 발화만 뽑는다. U-번호는 뗀다."""
    #: 팀 규약 C3 (transcript 입력 규칙):
    #:   - `## 대본` 아래의 `[Uxx] 이름: 발언` 줄에서 U-번호를 떼고 `이름: 발언` 만 넣는다
    #:   (참석자와 역할은 input.json 으로 받음)
    #: 입력 문을 만드는 단계에서 U-번호 선택으로 바꿈
    utterances: list[Utterance] = []
    in_script = False
    for line in markdown.splitlines():
        if line.startswith("## "):
            #: `## 대본` 을 만나면 켜고, 그 뒤에 다른 `## ` 제목이 나오면 끈다.
            in_script = line.strip() == "## 대본"
            continue
        if not in_script:
            continue
        m = _SCRIPT_LINE.match(line.strip())
        if m:
            utterances.append(
                {"no": len(utterances) + 1, "speaker": m["speaker"].strip(), "text": m["text"].strip()}
            )
    return utterances


def load_eval_meeting(meeting_id: str) -> tuple[Meeting, list[Utterance]]:
    """평가셋 회의 하나를 읽기 여는 파일: input.json, script.md"""
    #: 팀 규칙(AGENTS.md): answer.json · conditions.md · cuts.md (정답과 시험 조건) 는
    #: 워크플로우 코드나 프롬프트에 쓰지 않는다.
    folder = EVAL_SET_DIR / meeting_id
    meeting: Meeting = json.loads((folder / "input.json").read_text(encoding="utf-8"))
    utterances = parse_script_md((folder / "script.md").read_text(encoding="utf-8"))
    return meeting, utterances


def numbered_transcript(utterances: list[Utterance]) -> str:
    """LLM 에 보여 줄 전사본. 한 줄이 `줄 번호| 이름: 발언`"""
    return "\n".join(f"{u['no']}| {u['speaker']}: {u['text']}" for u in utterances)


def decision_makers(meeting: Meeting) -> list[str]:
    """역할에 '결정권자' 가 적힌 참석자 이름."""
    return [a["name"] for a in meeting["attendees"] if "결정권자" in a["role"]]
