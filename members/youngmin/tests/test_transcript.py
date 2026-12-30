"""전사본 읽기 시험."""
#: 실행: (저장소 루트에서) uv run --project members/youngmin pytest members/youngmin/tests -q
#: 시험은 API 호출X 
import re

from meeting_note_agent.config import EVAL_SET_DIR
from meeting_note_agent.prompt import build_user_message
from meeting_note_agent.transcript import decision_makers, load_eval_meeting, numbered_transcript, parse_transcript

SCRIPT = """# 대본 견본

| 이름 | 역할 |
|---|---|
| 가나 | 진행 |

## 대본

[U01] 가나: 3:30 에 시작할게요.

[U02] 다라: 네, 제가 금요일까지 보내겠습니다.

## 뒤에 붙은 다른 절
[U99] 가나: 이 줄은 대본 밖이라 읽지 않는다.
"""


def test_parse_strips_u_number_and_keeps_only_script_section():
    utterances, unread = parse_transcript(SCRIPT)
    assert unread == 0 and utterances == [
        {"no": 1, "speaker": "가나", "text": "3:30 에 시작할게요."},
        {"no": 2, "speaker": "다라", "text": "네, 제가 금요일까지 보내겠습니다."},
    ]
    #: LLM 에 보내는 글에는 U-번호가 없어야 한다 (팀 규약 C3).
    assert numbered_transcript(utterances).splitlines()[1] == "2| 다라: 네, 제가 금요일까지 보내겠습니다."


def test_load_practice_meeting():
    meeting, utterances = load_eval_meeting("P1")
    assert meeting["meeting_id"] == "P1" and len(utterances) == 12
    assert "[U" not in numbered_transcript(utterances)
    assert decision_makers(meeting) == []  # P1 에는 결정권자가 없다
    assert decision_makers(load_eval_meeting("P2")[0]) == ["서정우"]


def test_plain_transcript_without_heading_and_u_number():
    #: 3단계: 사람이 Slack 에 올리는 모양. 이름이 없는 줄은 버리되 센다.
    utterances, unread = parse_transcript("주간 회의\n가나: 3:30 에 시작할게요.\n\n내일 3:30 에 봐요\n다라 : 네\n")
    assert [(u["speaker"], u["text"]) for u in utterances] == [("가나", "3:30 에 시작할게요."), ("다라", "네")]
    assert unread == 2


def test_absent_people_are_mentioned_only_when_there_are_any():
    #: D-034 의 기준은 불참 수신자를 적은 회의에만 붙는다. 평가 실행의 입력은 그대로여야 점수를 비교할 수 있다.
    plain, absent = (build_user_message(*load_eval_meeting("P1"), people) for people in ([], ["한지우"]))
    added = [line for line in absent.splitlines() if line not in plain.splitlines()]
    assert len(added) == 2 and "한지우" in added[0] and '분명히 맡겼으면 "확정"' in added[1]
    assert "참석하지 않았지만" not in plain and [line for line in absent.splitlines() if line not in added] == plain.splitlines()


def test_every_eval_script_reads_the_same_as_before():
    #: 읽는 법을 바꿔도 평가셋의 발화는 1단계와 한 글자도 달라지면 안 된다. 달라지면 점수를 비교할 수 없다.
    #: 아래 정규식은 1단계에서 쓰던 것이다.
    old = re.compile(r"^\[U\d+\]\s*(?P<speaker>[^:]+):\s*(?P<text>.+)$")
    scripts = sorted(EVAL_SET_DIR.glob("*/script.md"))
    assert len(scripts) == 11
    for path in scripts:
        text = path.read_text(encoding="utf-8")
        body = text.split("\n## 대본", 1)[1].split("\n## ", 1)[0]
        expected = [(m["speaker"].strip(), m["text"].strip()) for m in map(old.match, map(str.strip, body.splitlines())) if m]
        utterances, unread = parse_transcript(text)
        assert [(u["speaker"], u["text"]) for u in utterances] == expected and unread == 0, path


def test_time_in_front_of_a_line_is_dropped():
    #: 팀 규약의 전사본 모양 `[시작 시각] 이름: 내용`.
    utterances, unread = parse_transcript("[00:12] 가나: 3:30 에 봐요\n[1:02:03] 다라: 네\n[메모] 마바: 네")
    assert [(u["speaker"], u["text"]) for u in utterances[:2]] == [("가나", "3:30 에 봐요"), ("다라", "네")]
    assert utterances[2]["speaker"] == "[메모] 마바" and unread == 0
