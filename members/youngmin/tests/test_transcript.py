"""전사본 읽기 시험."""
#: 실행: (저장소 루트에서) uv run --project members/youngmin pytest members/youngmin/tests -q
#: 시험은 API 호출X 
from meeting_note_agent.transcript import decision_makers, load_eval_meeting, numbered_transcript, parse_script_md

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
    utterances = parse_script_md(SCRIPT)
    assert utterances == [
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
