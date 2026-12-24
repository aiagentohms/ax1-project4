"""평가셋 회의 읽기. answer.json 등 정답 파일은 읽지 않는다."""

import json
import re
from datetime import date
from typing import Any

from hyeongu import ROOT
from hyeongu.models import Meeting, Utterance
from hyeongu.transcript import parse_transcript

EVAL_SET = ROOT / "shared" / "eval-set"
SCRIPT_HEADING = "## 대본"
LINE_RE = re.compile(r"^\[U\d+\]\s*(?P<speaker>[^:]+):\s*(?P<text>.+)$")


def parse_script(markdown: str) -> list[Utterance]:
    lines = markdown.splitlines()
    if SCRIPT_HEADING not in lines:
        raise ValueError(f"'{SCRIPT_HEADING}' 제목이 없음")

    utterances = []
    for line in lines[lines.index(SCRIPT_HEADING) + 1 :]:
        if not line.strip():
            continue
        if line.startswith("## "):
            break
        m = LINE_RE.match(line)
        if m is None:
            # 조용히 건너뛰면 발언이 빠진 채 추출되므로 멈춘다
            raise ValueError(f"대본 형식이 아닌 줄: {line!r}")
        utterances.append(Utterance(m["speaker"].strip(), m["text"].strip()))
    if not utterances:
        raise ValueError("대본에 발언이 없음")
    return utterances


def load_attendees(meeting_id: str) -> dict[str, str]:
    """참석자 이름 → 역할."""
    return {a["name"]: a["role"] for a in read_info(meeting_id)["attendees"]}


def read_info(meeting_id: str) -> dict[str, Any]:
    return json.loads((EVAL_SET / meeting_id / "input.json").read_text(encoding="utf-8"))


def load_meeting(meeting_id: str, transcript: str | None = None) -> Meeting:
    """transcript는 녹음에서 만든 대본. 있으면 평가셋의 대본(script.md)을 열지 않는다."""
    info = read_info(meeting_id)
    attendees = load_attendees(meeting_id)

    if transcript is None:
        script = (EVAL_SET / meeting_id / "script.md").read_text(encoding="utf-8")
        utterances = parse_script(script)
    else:
        utterances = parse_transcript(transcript, attendees)

    return Meeting(
        meeting_id=info["meeting_id"],
        title=info["title"],
        date=date.fromisoformat(info["date"]),
        attendees=attendees,
        utterances=utterances,
        recorded=transcript is not None,
    )
