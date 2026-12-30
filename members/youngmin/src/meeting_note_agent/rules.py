"""규칙 검사: LLM 이 낸 값을 코드가 원문과 대조하고, 팀 결과 형식의 초안으로 바꾼다."""
#: ──────────────────────────────────────────────────────────────────────
#: 읽는 순서 7/9 — rules.py
#: 설계 문서 ① 5절의 표를 코드로 옮긴 파일이다. 나누는 기준은 하나다.
#:   코드가 원문과 대조할 수 있는 것 → 여기서 검사한다
#:   대조할 수 없는 것 (할 일 빠뜨림, 번복 놓침, 확정/확인 필요 판단) → 평가셋 점수로 잰다
#:
#: 검사 넷과, 걸렸을 때 하는 일.
#:   1) 근거 발화   : 줄 번호를 원문으로 바꿔 넣는다 (LLM 이 쓴 글이 아니라 전사본의 글)
#:   2) 담당자      : 참석자 ∪ 불참 수신자 안의 이름이 아니면 → owner 를 비우고 status 를 "확인 필요" 로
#:   3) 기한        : 회의 날짜보다 앞서거나, 원문 표현의 요일과 다르면 → due 를 비운다
#:   4) 결정        : 결정권자가 있는 회의인데 근거 줄에 결정권자의 발화가 없으면 → 결정에서 뺀다
#: 영민 확정(12-23): "규칙 검사는 할 일을 지우지 않고 값만 비운다."
#:   평가셋은 사람이 고치기 전 초안을 채점한다. 할 일을 통째로 지우면 재현율이 깎인다.
#:   값만 비워 두면 사람이 승인 화면에서 채울 수 있다.
#: 코드가 바꾼 것은 전부 auto_changes 에 적어 둔다. 승인 화면의 "자동으로 바꾼 것" 이 된다.
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import re
from datetime import date

from .transcript import Meeting, Utterance, decision_makers

#: 요일 글자 → date.weekday() 값 (월요일이 0).
_WEEKDAY = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}
#: "금요일", "금 요일" 을 찾는다. "일요일" 의 첫 글자 "일" 만 잡히도록 뒤에 "요일" 을 요구한다.
#: ("2월 5일" 의 "일" 은 뒤에 "요일" 이 없어서 잡히지 않는다)
_WEEKDAY_WORD = re.compile(r"([월화수목금토일])\s*요일")
#: "금요일 전날까지", "금요일 회의 전까지", "금요일 전에" 처럼 말한 요일보다 앞선다는 표현을 찾는다.
#: (?<!오) : 바로 앞 글자가 "오" 가 아닐 때만. "금요일 오전까지" 의 "전" 은 앞선다는 뜻이 아니다.
_BEFORE_WORD = re.compile(r"(?<!오)전(?:날|까지|에)")


def _evidence(lines: list[int], by_no: dict[int, Utterance]) -> str:
    """줄 번호들을 발화 원문으로 바꾼다. 여러 줄이면 ' / ' 로 잇는다."""
    #: 팀 견본(results/example/M1_transcript_r1.json)이 여러 발화를 " / " 로 이어 적는다. 같은 모양으로 맞춘다.
    #: sorted(set(...)) : 같은 번호가 두 번 오면 하나로, 순서는 회의에서 말한 순서로.
    #: 번호가 범위 안인지는 schemas.py 가 이미 봤다. 여기서는 믿고 꺼낸다.
    return " / ".join(by_no[n]["text"] for n in sorted(set(lines)))


def _check_due(due: str | None, phrase: str | None, meeting_day: date) -> tuple[str | None, str | None]:
    """기한을 검사한다. (남길 기한, 비운 사유) 를 돌려준다. 사유가 None 이면 그대로 둔 것이다."""
    if due is None:
        return None, None
    day = date.fromisoformat(due)
    #: 팀 검사기도 "기한이 회의 날짜보다 앞서지 않는지" 를 본다. 걸리면 결과 파일이 통째로 불합격이다.
    if day < meeting_day:
        return None, f"기한 {due} 이 회의 날짜 {meeting_day.isoformat()} 보다 앞섬"
    #: 요일 대조. 원문 표현에 요일이 있으면, 계산한 날짜의 요일이 그 가운데 하나여야 한다.
    #:   "2월 5일 금요일까지" + 2027-02-05(금) → 통과
    #:   "다음 주 목요일"     + 2027-03-03(수) → 요일이 다르다 → 비운다
    #: 틀린 날짜를 고쳐 주지는 않는다. 어느 쪽이 맞는지 코드는 모른다. 비우고 사람에게 넘긴다.
    #: 표현에 요일이 없으면 ("3월 10일까지") 대조할 것이 없어 그대로 둔다.
    #: "금요일 전날까지" 는 목요일이 맞는 답이다. 말한 요일과 다른 것이 정상이므로 대조하지 않는다 (D-036).
    said = {_WEEKDAY[w] for w in _WEEKDAY_WORD.findall(phrase or "")}
    if said and day.weekday() not in said and not _BEFORE_WORD.search(phrase):
        return None, f"기한 {due} 의 요일이 원문 표현 '{phrase}' 과 다름"
    return due, None


def apply_rules(
    extraction: dict,
    meeting: Meeting,
    utterances: list[Utterance],
    absent_recipients: list[str],
) -> tuple[dict, list[dict]]:
    """LLM 출력(dict)을 검사해 (팀 형식 초안, 코드가 바꾼 것 목록) 을 돌려준다."""
    by_no = {u["no"]: u for u in utterances}
    meeting_day = date.fromisoformat(meeting["date"])
    #: 담당자로 받을 수 있는 이름 = 참석자 ∪ 불참 수신자.
    #: 평가 실행에서는 불참 수신자가 비어 있어, 팀 검사기의 "담당자는 참석자" 와 정확히 같은 검사가 된다.
    allowed_owners = {a["name"] for a in meeting["attendees"]} | set(absent_recipients)
    makers = set(decision_makers(meeting))
    changes: list[dict] = []

    action_items = []
    for item in extraction["action_items"]:
        owner, status = item["owner"], item["status"]
        if owner is not None and owner not in allowed_owners:
            #: 명단에 없는 이름 → 담당자를 비운다. 맡을 사람이 없는 일이 됐으므로 "확인 필요" 다
            #: (평가셋 README 2장: 확인 필요 = 하기로는 했지만 맡을 사람이 없거나 약속이 약함).
            changes.append({"where": "action_items", "task": item["task"], "field": "owner", "was": owner, "reason": "참석자 명단에 없는 이름"})
            owner, status = None, "확인 필요"

        due, reason = _check_due(item["due"], item["due_phrase"], meeting_day)
        if reason:
            #: 기한을 비워도 status 는 건드리지 않는다. 평가셋 기준에서 "기한이 없어도 확정" 이기 때문이다.
            changes.append({"where": "action_items", "task": item["task"], "field": "due", "was": item["due"], "reason": reason})

        #: 여기서 만드는 dict 의 키가 팀 결과 형식(shared/schemas/result.py 의 ActionItem)과 같다.
        #: due_phrase 와 evidence_lines 는 검사에 쓰고 버린다. 결과 파일에는 나가지 않는다.
        action_items.append(
            {"task": item["task"], "owner": owner, "due": due, "status": status, "evidence": _evidence(item["evidence_lines"], by_no)}
        )

    decisions = []
    for note in extraction["decisions"]:
        speakers = {by_no[n]["speaker"] for n in note["evidence_lines"]}
        if makers and not (speakers & makers):
            #: 평가셋 README 2장: "결정권자가 정했다고 말한 것만 셉니다."
            #: 근거 줄을 말한 사람 가운데 결정권자가 없으면 결정으로 싣지 않는다.
            #: 뺀 문장은 auto_changes 에 남아 승인 화면의 "자동으로 바꾼 것" 에 보인다. 되살리는 칸은 아직 없다 (D-018).
            #: 결정권자가 없는 회의(makers 가 빈 집합)는 코드로 가릴 방법이 없어 검사하지 않는다.
            changes.append({"where": "decisions", "task": note["text"], "field": "decision", "was": note["text"], "reason": "근거 발화에 결정권자의 말이 없음"})
            continue
        decisions.append({"text": note["text"], "evidence": _evidence(note["evidence_lines"], by_no)})

    #: 미결은 코드가 대조할 기준이 없다. 근거만 원문으로 바꾼다.
    open_items = [{"text": n["text"], "evidence": _evidence(n["evidence_lines"], by_no)} for n in extraction["open_items"]]

    draft = {"action_items": action_items, "decisions": decisions, "open_items": open_items}
    return draft, changes
