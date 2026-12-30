"""규칙 검사 시험. 걸렸을 때 "지우지 않고 값만 비우는지" 를 본다."""
from meeting_note_agent.rules import apply_rules

MEETING = {
    "meeting_id": "X1",
    "title": "시험",
    "date": "2027-02-03",  # 수요일
    "meeting_type": "시험",
    "attendees": [{"name": "가나", "role": "진행, 결정권자"}, {"name": "다라", "role": "개발"}],
}
UTTERANCES = [
    {"no": 1, "speaker": "가나", "text": "장소는 본사로 정할게요."},
    {"no": 2, "speaker": "다라", "text": "자료는 제가 2월 5일 금요일까지 보낼게요."},
    {"no": 3, "speaker": "다라", "text": "색은 파란색이 좋겠어요."},
]


def action(**over):
    base = {"task": "자료 보내기", "owner": "다라", "due": "2027-02-05", "due_phrase": "2월 5일 금요일까지", "status": "확정", "evidence_lines": [2]}
    return {**base, **over}


def run(actions=(), decisions=(), absent=()):
    extraction = {"action_items": list(actions), "decisions": list(decisions), "open_items": []}
    return apply_rules(extraction, MEETING, UTTERANCES, list(absent))


def test_clean_item_passes_and_evidence_is_copied_from_transcript():
    draft, changes = run([action(evidence_lines=[2, 1, 2])])
    assert changes == []
    assert draft["action_items"] == [
        {"task": "자료 보내기", "owner": "다라", "due": "2027-02-05", "status": "확정",
         "evidence": "장소는 본사로 정할게요. / 자료는 제가 2월 5일 금요일까지 보낼게요."}
    ]


def test_unknown_owner_is_blanked_not_dropped():
    draft, changes = run([action(owner="마바")])
    item = draft["action_items"][0]
    assert (item["owner"], item["status"]) == (None, "확인 필요")
    assert changes[0]["field"] == "owner"
    #: 불참 수신자로 적어 둔 이름이면 통과한다 (서비스 전용. 평가 실행에서는 늘 비어 있다).
    draft, changes = run([action(owner="마바")], absent=["마바"])
    assert draft["action_items"][0]["owner"] == "마바" and changes == []


def test_due_is_blanked_when_weekday_differs_or_before_meeting():
    #: 2027-02-04 는 목요일인데 원문은 금요일이라고 했다 → 비운다. status 는 그대로 확정.
    draft, changes = run([action(due="2027-02-04")])
    assert draft["action_items"][0]["due"] is None and draft["action_items"][0]["status"] == "확정"
    assert changes[0]["field"] == "due"
    #: 회의 날짜(02-03)보다 앞선 기한 → 비운다.
    draft, _ = run([action(due="2027-01-29", due_phrase="금요일까지")])
    assert draft["action_items"][0]["due"] is None
    #: 원문에 요일이 없으면 대조할 것이 없어 그대로 둔다.
    draft, changes = run([action(due="2027-03-10", due_phrase="3월 10일까지")])
    assert draft["action_items"][0]["due"] == "2027-03-10" and changes == []


def test_weekday_check_is_skipped_only_when_phrase_says_before():
    #: "금요일 전날" 의 답은 목요일이다. 요일이 달라도 틀린 것이 아니므로 남긴다.
    for phrase in ("금요일 전날까지", "금요일 회의 전까지", "금요일 전에"):
        draft, changes = run([action(due="2027-02-04", due_phrase=phrase)])
        assert draft["action_items"][0]["due"] == "2027-02-04" and changes == [], phrase
    #: "오전" 의 "전" 은 앞선다는 뜻이 아니다. 요일을 그대로 대조해 비운다.
    for phrase in ("금요일 오전까지", "금요일 오전에"):
        draft, _ = run([action(due="2027-02-04", due_phrase=phrase)])
        assert draft["action_items"][0]["due"] is None, phrase


def test_decision_needs_a_decision_maker_line():
    draft, changes = run(decisions=[{"text": "장소는 본사", "evidence_lines": [1]}, {"text": "색은 파란색", "evidence_lines": [3]}])
    assert [d["text"] for d in draft["decisions"]] == ["장소는 본사"]
    assert changes[0]["where"] == "decisions"
