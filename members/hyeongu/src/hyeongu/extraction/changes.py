"""새 회의에서 이전 회의 업무의 기한·담당자 변경과 취소, 다시 말한 업무를 찾는다 (D13, D33).

LLM은 제안만 한다. 맞는 제안인지는 check_changes가 보고, 반영할지는 승인자가 고른다.
"""

from collections.abc import Collection, Sequence
from uuid import UUID

from hyeongu.core.tasks import Task
from hyeongu.extraction.grounding import is_quoted, locate
from hyeongu.extraction.llm import build_input, request
from hyeongu.models import Meeting, ProposedChange, ProposedChanges, ProposedRepeat, TaskChange
from shared.schemas.result import ActionItem, UsageItem

STEP = "find_changes"
MAX_CHANGES = 15  # 같은 일로 보이는 새 업무까지 선택 칸을 붙여도 slack_views.MAX_CHOICES 안이다
MAX_LINKED = 35  # 선택 칸이 꼭 필요한 것의 수. slack_views.MAX_CHOICES와 같다

INSTRUCTIONS = """이전 회의에서 등록한 업무 중에서 이번 회의에서 바뀐 것은 changes에, 그대로 다시 말한 것은 repeats에 적는다.

# changes에 적을 것
- 기한 변경: new_due에 새 기한을 적는다.
- 담당자 변경: new_owner에 새 담당자를 적는다.
- 취소: 하지 않기로 했으면 cancel을 true로 적는다.
- 바뀌지 않은 값은 null이나 false로 둔다. 바뀐 것이 없으면 빈 목록을 낸다.

# changes에 적지 않을 것
- 진행 상황만 말한 것, 끝났다고 한 것, 예정대로 한다고 한 것.
- 제안이나 질문만 하고 정하지 않은 것. "미룰까요?"에 답이 없으면 바뀐 것이 아니다.
- 이전 업무와 관련은 있지만 새로 생긴 일.
- 목록의 어느 업무인지 분명하지 않은 것.

# changes를 적는 법
- task_number는 이전 회의 업무 목록의 번호이다. 업무 하나는 한 번만 적는다.
- new_owner는 참석자 명단의 이름과 똑같이 적는다. 맡겠다고 했거나 부탁을 받아들인 사람만 적는다.
- new_due는 회의 날짜를 기준으로 계산한다. 한 주는 월요일에 시작한다. 하루로 정해지지 않으면 null이다.
- 여러 번 바뀌면 마지막에 한 말을 따른다.
- same_as는 이번 회의에서 뽑은 할 일 중에서 이 변경과 같은 일의 번호이다. 없으면 null이다.
- evidence는 바뀐 값을 말한 한 사람의 발언 일부를 대본에서 글자 그대로 복사한다. 이름을 붙이거나, 요약하거나, 여러 발언을 합치지 않는다.

# repeats에 적을 것
- 이번 회의에서 뽑은 할 일이 바뀌지 않은 이전 업무와 같은 일이면 두 번호를 적는다. "예정대로 할게요"처럼 다시 말한 업무이다.
- 표현이 달라도 한 번 끝내면 둘 다 끝나는 일이면 같은 일이다. 같은 결과물을 만들기, 완성하기, 전달하기, 제출하기로 다르게 적은 것도 같은 일이다.
- 관련은 있지만 따로 해야 하는 일은 적지 않는다. 장소 예약과 장소 안내문 쓰기는 다른 일이다.
- 같은 일인지 분명하지 않으면 적지 않는다. changes에 적은 업무도 적지 않는다.
"""


def build_changes_input(
    meeting: Meeting, tasks: Sequence[Task], items: Sequence[ActionItem]
) -> str:
    old = [
        f"{number}. {task.title} · 담당자 {task.owner or '없음'} · 기한 {task.due or '없음'}"
        for number, task in enumerate(tasks, start=1)
    ]
    new = [
        f"{number}. {item.task} · 담당자 {item.owner or '없음'} · 기한 {item.due or '없음'}"
        for number, item in enumerate(items, start=1)
    ]

    return "\n".join(
        [
            "이전 회의 업무:",
            *old,
            "",
            "이번 회의에서 뽑은 할 일:",
            *(new or ["없음"]),
            "",
            build_input(meeting),
        ]
    )


def find_changes_with_llm(
    meeting: Meeting, tasks: Sequence[Task], items: Sequence[ActionItem], attempt: int
) -> tuple[ProposedChanges, UsageItem]:
    text = build_changes_input(meeting, tasks, items)

    return request(STEP, INSTRUCTIONS, text, ProposedChanges, attempt)


def check_changes(
    proposed: Sequence[ProposedChange],
    tasks: Sequence[Task],
    items: Sequence[ActionItem],
    meeting: Meeting,
) -> tuple[list[TaskChange], list[str]]:
    """맞는 제안과, 뺀 제안의 이유. 틀린 제안 하나 때문에 회의 전체를 실패로 두지 않는다."""
    changes: list[TaskChange] = []
    dropped: list[str] = []
    seen: set[int] = set()

    for change in proposed:
        if meeting.recorded:
            evidence = locate(change.evidence, meeting.utterances)
            change = change.model_copy(update={"evidence": evidence})

        number = change.task_number

        if not 1 <= number <= len(tasks):
            dropped.append(f"없는 업무 번호: {number}")
            continue

        task = tasks[number - 1]

        if reason := problem(change, task, meeting):
            dropped.append(f"{number}번: {reason}")
        elif number in seen:
            dropped.append(f"{number}번: 같은 업무를 두 번 적음")
        elif len(changes) == MAX_CHANGES:
            dropped.append(f"{number}번: {MAX_CHANGES}개를 넘음")
        else:
            seen.add(number)
            changes.append(to_change(change, task, len(items)))

    return changes, dropped


def check_repeats(
    proposed: Sequence[ProposedRepeat],
    changes: Sequence[TaskChange],
    tasks: Sequence[Task],
    items: Sequence[ActionItem],
    same_runs: Collection[UUID] = (),
) -> tuple[dict[str, str], list[str]]:
    """이번에 뽑은 할 일의 번호 → 이미 등록된 업무, 그리고 뺀 제안의 이유.

    값이 다르면 놓친 변경일 수 있다. 빼 두어야 승인 메시지에 등록할 업무로 남아 눈에 띈다.
    same_runs는 같은 회의를 앞서 올린 실행이다. 그 업무와는 값이 달라도 바뀐 것이 아니다.
    """
    repeats: dict[str, str] = {}
    dropped: list[str] = []
    changed = {(change.run_id, change.number) for change in changes}
    linked = {change.same_as for change in changes}

    for repeat in proposed:
        number, old = repeat.item_number, repeat.task_number
        name = f"할 일 {number}번"

        if not 1 <= number <= len(items) or not 1 <= old <= len(tasks):
            dropped.append(f"{name}: 없는 번호 (이전 업무 {old}번)")
            continue

        item, task = items[number - 1], tasks[old - 1]

        if number in linked or (task.run_id, task.number) in changed:
            dropped.append(f"{name}: 이전 업무 {old}번의 변경에 이미 있음")
        elif task.run_id not in same_runs and (
            item.owner not in (None, task.owner) or item.due not in (None, task.due)
        ):
            dropped.append(f"{name}: 이전 업무 {old}번과 담당자나 기한이 다름")
        elif str(number) not in repeats and len(repeats) == MAX_LINKED - 2 * len(changes):
            dropped.append(f"{name}: 선택 칸이 모자람")
        else:
            due = f"{task.due.month}/{task.due.day}" if task.due else "기한 없음"
            repeats[str(number)] = f"{task.title} · {task.owner or '담당자 없음'} · {due}"

    return repeats, dropped


def split_same_meeting(
    changes: Sequence[TaskChange], tasks: Sequence[Task], same_runs: Collection[UUID]
) -> tuple[list[TaskChange], list[ProposedRepeat], list[str]]:
    """같은 회의를 다시 올렸으면 그 회의의 업무는 바뀔 수 없다. 변경을 다시 말한 업무로 돌린다."""
    kept = [change for change in changes if change.run_id not in same_runs]
    numbers = {(task.run_id, task.number): n for n, task in enumerate(tasks, start=1)}
    repeats, dropped = [], []

    for change in changes:
        if change.run_id in same_runs:
            number = numbers[change.run_id, change.number]
            dropped.append(f"{number}번: 같은 회의를 다시 올림")
            if change.same_as:
                repeats.append(ProposedRepeat(item_number=change.same_as, task_number=number))

    return kept, repeats, dropped


def problem(change: ProposedChange, task: Task, meeting: Meeting) -> str | None:
    if not change.evidence or not is_quoted(change.evidence, meeting):
        return f"evidence가 대본에 없음: {change.evidence!r}"
    if change.cancel:
        return None
    if change.new_owner is not None and change.new_owner not in meeting.attendees:
        return f"담당자 {change.new_owner!r}가 참석자가 아님"
    if change.new_due is not None and change.new_due < meeting.date:
        return f"기한 {change.new_due}이 회의 날짜 {meeting.date}보다 빠름"
    if change.new_owner in (None, task.owner) and change.new_due in (None, task.due):
        return "바뀐 값이 없음"

    return None


def to_change(change: ProposedChange, task: Task, item_count: int) -> TaskChange:
    same_as = change.same_as

    return TaskChange(
        run_id=task.run_id,
        number=task.number,
        version=task.version,
        title=task.title,
        owner=task.owner,
        due=task.due,
        cancel=change.cancel,
        new_owner=task.owner if change.cancel else change.new_owner or task.owner,
        new_due=task.due if change.cancel else change.new_due or task.due,
        same_as=same_as if same_as is not None and 1 <= same_as <= item_count else None,
        evidence=change.evidence,
    )
