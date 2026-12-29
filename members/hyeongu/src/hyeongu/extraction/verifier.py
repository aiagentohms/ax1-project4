"""추출 결과를 대본·참석자·회의 날짜와 대조한다 (T3)."""

from hyeongu.extraction.grounding import is_quoted
from hyeongu.models import Extraction, Meeting


class VerificationError(ValueError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__(
            "추출 결과 검증 실패:\n" + "\n".join(f"  - {p}" for p in problems)
        )


def verify(extraction: Extraction, meeting: Meeting) -> None:
    """문제를 모두 모아 한 번에 알린다. 값을 고치지는 않는다."""
    problems = []

    for group in ("action_items", "decisions", "open_items"):
        for i, item in enumerate(getattr(extraction, group)):
            if not is_quoted(item.evidence, meeting):
                problems.append(
                    f"{group}[{i}]: evidence가 대본에 없음: {item.evidence!r}"
                )

    for i, item in enumerate(extraction.action_items):
        if item.owner is not None and item.owner not in meeting.attendees:
            problems.append(f"action_items[{i}]: 담당자 {item.owner!r}가 참석자가 아님")
        if item.due is not None and item.due < meeting.date:
            problems.append(
                f"action_items[{i}]: 기한 {item.due}이 회의 날짜 {meeting.date}보다 빠름"
            )

    if problems:
        raise VerificationError(problems)
