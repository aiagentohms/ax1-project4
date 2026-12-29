# LLM이 놓친 중복과, 명단에 없는 담당자 확인

from hyeongu.models import Extraction, Meeting


def clean(extraction: Extraction, meeting: Meeting) -> Extraction:
    evidence_set = set()
    for item in extraction.action_items:
        evidence_set.add(item.evidence)

    # 업무에 있는 내용과 중복되는 결정 거르기
    filter_decision = [
        decision
        for decision in extraction.decisions
        if decision.evidence not in evidence_set
    ]

    # 업무에 있는 내용과 중복된느 미결 거르기
    filter_open_items = [
        open_item
        for open_item in extraction.open_items
        if open_item.evidence not in evidence_set
    ]

    # 명단에 없는 담당자 비우기
    fixed_items = []
    for item in extraction.action_items:
        if item.owner is not None and item.owner not in meeting.attendees:
            item = item.model_copy(update={"owner": None, "status": "확인 필요"})
        fixed_items.append(item)

    return Extraction(
        action_items=fixed_items,
        decisions=filter_decision,
        open_items=filter_open_items,
    )
