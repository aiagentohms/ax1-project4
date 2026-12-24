"""녹음에서 만든 대본에서 LLM이 적은 근거를 찾는다 (T3).

녹음 대본은 화자가 바뀔 때마다 줄이 나뉘어, 한 문장이 여러 줄로 쪼개지고 맞장구가 끼어든다.
그래서 실제로 한 말도 한 줄에 글자 그대로 없을 때가 많다. 거의 같은 말을 찾으면 대본의 원문으로 바꾼다.
"""

from collections.abc import Sequence
from difflib import SequenceMatcher

from hyeongu.models import Extraction, Meeting, Utterance
from shared.schemas.result import ActionItem, Note

JOINT = " … "  # 여러 줄에서 가져온 원문을 잇는 표시
MIN_SAME = 0.9  # 근거의 글자 중 대본에 같은 순서로 있어야 하는 비율
NEARBY = 30  # 사이에 낀 맞장구를 건너뛰며 살펴볼 앞뒤 글자 수


def ground(extraction: Extraction, meeting: Meeting) -> Extraction:
    """근거를 대본의 원문으로 바꾼 사본. 찾지 못한 근거는 그대로 둔다."""

    def fix[T: (ActionItem, Note)](items: list[T]) -> list[T]:
        return [
            item.model_copy(update={"evidence": locate(item.evidence, meeting.utterances)})
            for item in items
        ]

    return Extraction(
        action_items=fix(extraction.action_items),
        decisions=fix(extraction.decisions),
        open_items=fix(extraction.open_items),
    )


def drop_unquoted(extraction: Extraction, meeting: Meeting) -> tuple[Extraction, list[str]]:
    """근거를 찾지 못한 항목을 뺀 사본과, 뺀 항목의 이름. 남는 것이 없으면 빼지 않는다."""
    kept: dict[str, list] = {}
    dropped = []

    for group, kind, title in (
        ("action_items", "업무", "task"),
        ("decisions", "결정", "text"),
        ("open_items", "미결", "text"),
    ):
        items = getattr(extraction, group)
        kept[group] = [item for item in items if is_quoted(item.evidence, meeting)]
        dropped += [
            f"{kind}: {getattr(item, title)}"
            for item in items
            if not is_quoted(item.evidence, meeting)
        ]

    if not any(kept.values()):
        return extraction, []

    return Extraction(**kept), dropped


def is_quoted(evidence: str, meeting: Meeting) -> bool:
    """근거가 대본에 글자 그대로 있는지. 녹음이면 여러 줄에서 이은 근거도 줄마다 본다."""
    pieces = evidence.split(JOINT) if meeting.recorded else [evidence]

    return all(any(piece in u.text for u in meeting.utterances) for piece in pieces)


def locate(evidence: str, utterances: Sequence[Utterance]) -> str:
    """근거와 거의 같은 말의 원문. 없으면 받은 그대로."""
    if any(evidence in u.text for u in utterances):
        return evidence

    # 띄어쓰기와 문장부호를 뺀 글자만 비교하고, 원문에서의 위치를 함께 기억한다
    places = [(n, i) for n, u in enumerate(utterances) for i, c in enumerate(u.text) if c.isalnum()]
    spoken = "".join(utterances[n].text[i] for n, i in places)
    wanted = "".join(c for c in evidence if c.isalnum())
    if not wanted:
        return evidence

    longest = SequenceMatcher(None, spoken, wanted, autojunk=False).find_longest_match()
    begin = longest.a - longest.b
    first = max(begin - NEARBY, 0)
    window = spoken[first : begin + len(wanted) + NEARBY]
    blocks = SequenceMatcher(None, window, wanted, autojunk=False).get_matching_blocks()
    same = [b for b in blocks if b.size >= 2]  # 한 글자는 우연히도 맞는다

    if sum(b.size for b in same) < MIN_SAME * len(wanted):
        return evidence

    found: dict[int, tuple[int, int]] = {}  # 줄 번호 → 원문에서 가져올 처음과 끝
    for block in same:
        for n, i in places[first + block.a : first + block.a + block.size]:
            found[n] = (found[n][0] if n in found else i, i + 1)

    return JOINT.join(utterances[n].text[start:end] for n, (start, end) in found.items())
