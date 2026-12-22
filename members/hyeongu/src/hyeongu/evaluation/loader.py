"""평가셋 회의 읽기. answer.json 등 정답 파일은 읽지 않는다."""

import json
import re
from datetime import date

from hyeongu import ROOT
from hyeongu.models import Meeting, Utterance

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


def load_meeting(meeting_id: str) -> Meeting:
    folder = EVAL_SET / meeting_id
    info = json.loads((folder / "input.json").read_text(encoding="utf-8"))
    return Meeting(
        meeting_id=info["meeting_id"],
        title=info["title"],
        date=date.fromisoformat(info["date"]),
        attendees={a["name"]: a["role"] for a in info["attendees"]},
        utterances=parse_script((folder / "script.md").read_text(encoding="utf-8")),
    )
