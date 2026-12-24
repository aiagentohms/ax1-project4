"""Slack 입력창의 모양과, 제출한 값 읽기."""

from collections.abc import Iterable
from datetime import date
from typing import Any
from uuid import UUID

from hyeongu.core.meetings import ID_PREFIX, NewMeeting, Person
from hyeongu.integrations.slack_blocks import plain, section

NO_PROJECT = "none"
MAX_PROJECTS = 99  # 선택 메뉴는 100개까지. 하나는 `없음`이다
MAX_PEOPLE = 50
MAX_NAME = 30
MAX_POSITION = 30
GUESTS = "guests"
COMMANDS = {  # 명령 → 여는 입력창
    "/회의등록": "open_meeting",
    "/프로젝트등록": "open_project",
    "/프로젝트종료": "open_end",
}
PEOPLE_GUIDE = "한 줄에 한 명씩 '이름, 직위'로 적습니다. 직위는 비워도 됩니다."
DECIDER_GUIDE = "회의에서 결정을 내리는 사람입니다. 비워 두면 반대가 없었던 말도 결정으로 봅니다."

type View = dict[str, Any]
type Errors = dict[str, str]  # 칸의 block_id → 그 칸 아래에 보여 줄 이유


class FormError(ValueError):
    def __init__(self, errors: Errors) -> None:
        self.errors = errors
        super().__init__(str(errors))


def menu_blocks() -> list[dict[str, Any]]:
    """COMMANDS에 없는 명령을 친 사람에게 보여 주는 버튼."""
    buttons = [("회의 등록", "open_meeting"), ("프로젝트 등록", "open_project")]

    return [
        {
            "type": "actions",
            "elements": [
                {"type": "button", "text": plain(label), "action_id": action}
                for label, action in buttons
            ],
        }
    ]


def project_view() -> View:
    return modal(
        "project",
        "프로젝트 등록",
        "등록",
        [
            field("name", "프로젝트 이름", text_box(60)),
            field("people", "참여자", text_box(3000, multiline=True), PEOPLE_GUIDE),
        ],
    )


def members_view(project_id: UUID, name: str, members: list[Person]) -> View:
    """프로젝트를 만든 뒤, 참여자를 Slack 사용자와 연결하는 화면."""
    guide = f"*{name}* 프로젝트를 만들었습니다. 연결한 사람은 알림에서 멘션합니다. 비워 두어도 됩니다."
    selects = [
        field(f"member:{i}", label(person), {"type": "users_select"}, optional=True)
        for i, person in enumerate(members)
    ]
    view = modal("members", "Slack 사용자 연결", "저장", [section(guide), *selects])

    return {**view, "private_metadata": str(project_id)}


def end_view(projects: list[tuple[UUID, str]], project_id: UUID | None) -> View:
    """projects는 이 사람이 종료할 수 있는 것. project_id를 골라 둔다."""
    if not projects:
        text = "종료할 수 있는 프로젝트가 없습니다. 만든 사람이나 연결된 참여자만 종료할 수 있습니다."
        return done_view(text, "프로젝트 종료")

    options = [option(name, str(id)) for id, name in projects]
    select = {"type": "static_select", "options": options}
    selected = [o for o in options if o["value"] == str(project_id)]

    if selected:
        select["initial_option"] = selected[0]

    guide = (
        "종료하면 회의 등록 목록에서 빠지고 프로젝트 채널을 보관합니다. "
        "채널에서는 업무 상태를 더 바꿀 수 없고, 담당자 DM에서는 계속 바꿀 수 있습니다. "
        "Notion과 Calendar에 등록한 것은 그대로 둡니다."
    )

    return modal(
        "end", "프로젝트 종료", "종료", [field("project", "프로젝트", select), section(guide)]
    )


def done_view(text: str, title: str = "완료") -> View:
    return {
        "type": "modal",
        "title": plain(title),
        "close": plain("닫기"),
        "blocks": [section(text)],
    }


def meeting_view(
    projects: list[tuple[UUID, str]],
    project_id: UUID | None,
    members: list[Person],
    user_id: str,
    today: date,
) -> View:
    """프로젝트를 고르면 참석자와 결정권자 칸이 적는 칸에서 고르는 칸으로 바뀐다."""
    options = [option("없음 (단발성 회의)", NO_PROJECT)]
    options += [option(name, str(id)) for id, name in projects]
    selected = next((o for o in options if o["value"] == str(project_id)), options[0])

    if project_id:
        people = [option(label(p), p.name) for p in members]
        # 프로젝트마다 block_id를 다르게 해야 앞에서 고른 사람이 남지 않는다
        who = [
            field(
                f"attendees:{project_id}",
                "참석자",
                {"type": "multi_static_select", "options": people, "initial_options": people},
            ),
            field(
                GUESTS,
                "추가 참석자",
                text_box(3000, multiline=True),
                f"프로젝트 참여자가 아닌 사람. 이 회의에만 들어갑니다. {PEOPLE_GUIDE}",
                optional=True,
            ),
        ]
        decider = field(
            f"decider:{project_id}",
            "결정권자",
            {"type": "static_select", "options": people},
            DECIDER_GUIDE,
            optional=True,
        )
    else:
        who = [field("attendees", "참석자", text_box(3000, multiline=True), PEOPLE_GUIDE)]
        decider = field(
            "decider", "결정권자", text_box(MAX_NAME), f"이름만 적습니다. {DECIDER_GUIDE}", optional=True
        )

    return modal(
        "meeting",
        "회의 등록",
        "올리기",
        [
            {
                **section("*프로젝트*"),
                "block_id": "project",
                "accessory": {
                    "type": "static_select",
                    "action_id": "choose_project",
                    "options": options,
                    "initial_option": selected,
                },
            },
            field("title", "회의 이름", text_box(100)),
            field(
                "date",
                "회의 날짜",
                {"type": "datepicker", "initial_date": today.isoformat()},
                "'다음 주 금요일' 같은 기한을 이 날짜로 계산합니다.",
            ),
            *who,
            decider,
            field(
                "approver",
                "승인자",
                {"type": "users_select", "initial_user": user_id},
                "AI가 뽑은 업무를 확인하고 등록 버튼을 누르는 사람입니다.",
            ),
            field(
                "file",
                "대본이나 녹음 파일",
                {"type": "file_input", "max_files": 1},
                "대본(.txt, .md)은 한 줄에 '이름: 내용' 하나씩. 녹음은 .m4a, .mp3, .wav 등.",
            ),
        ],
    )


def read_project(view: View) -> tuple[str, list[Person]]:
    values = view["state"]["values"]
    name = (values["name"]["input"]["value"] or "").strip()

    if not name:
        raise FormError({"name": "이름을 적어 주세요."})

    return name, read_people(values["people"]["input"]["value"], "people")


def read_links(view: View, members: list[Person]) -> dict[str, str]:
    """연결한 사람만. 참여자 이름 → Slack 사용자 ID."""
    values = view["state"]["values"]
    chosen = {
        person.name: values.get(f"member:{i}", {}).get("input", {}).get("selected_user")
        for i, person in enumerate(members)
    }

    return {name: user_id for name, user_id in chosen.items() if user_id}


def read_end(view: View) -> UUID:
    return UUID(view["state"]["values"]["project"]["input"]["selected_option"]["value"])


def chosen_project(view: View) -> UUID | None:
    value = view["state"]["values"]["project"]["choose_project"]["selected_option"]["value"]

    return None if value == NO_PROJECT else UUID(value)


def read_meeting_form(view: View, members: list[Person], user_id: str) -> NewMeeting:
    """잘못 적은 칸이 있으면 FormError. members는 고른 프로젝트의 참여자."""
    values = view["state"]["values"]
    project_id = chosen_project(view)
    who, decide = "attendees", "decider"

    if project_id:
        who, decide = f"{who}:{project_id}", f"{decide}:{project_id}"

        if who not in values:  # 프로젝트를 바꾸고 화면이 바뀌기 전에 제출했다
            raise FormError({"title": "프로젝트를 다시 골라 주세요."})

        names = {o["value"] for o in values[who]["input"]["selected_options"]}
        attendees = [person for person in members if person.name in names]
        attendees += read_guests(values[GUESTS]["input"].get("value"), members)
        selected = values[decide]["input"].get("selected_option")
        decider = selected["value"] if selected else None
    else:
        if who not in values:
            raise FormError({"title": "프로젝트를 다시 골라 주세요."})

        attendees = read_people(values[who]["input"]["value"], who)
        decider = (values[decide]["input"].get("value") or "").strip() or None

    title = (values["title"]["input"]["value"] or "").strip()
    errors = {}

    if not title:
        errors["title"] = "회의 이름을 적어 주세요."
    if not attendees:
        errors[who] = "참석자가 필요합니다."
    if decider and decider not in {person.name for person in attendees}:
        errors[decide] = "참석자에 없는 이름입니다."
    if not (files := values["file"]["input"].get("files")):
        errors["file"] = "대본이나 녹음 파일을 올려 주세요."
    if not (approver_id := values["approver"]["input"].get("selected_user")):
        errors["approver"] = "승인자를 골라 주세요."
    if not (held_on := values["date"]["input"].get("selected_date")):
        errors["date"] = "날짜를 골라 주세요."
    if errors:
        raise FormError(errors)

    return NewMeeting(
        meeting_id=f"{ID_PREFIX}{view['id']}",
        project_id=project_id,
        title=title,
        date=date.fromisoformat(held_on),
        attendees=attendees,
        decider=decider,
        approver_id=approver_id,
        file_id=files[0]["id"],
        uploaded_by=user_id,
    )


def read_guests(text: str | None, members: list[Person]) -> list[Person]:
    """프로젝트 참여자가 아닌 참석자. 비워 두면 없다."""
    if not (text or "").strip():
        return []

    guests = read_people(text, GUESTS)
    names = {person.name for person in members}

    for guest in guests:
        if guest.name in names:
            reason = f"{guest.name}은(는) 프로젝트 참여자입니다. 참석자 칸에서 골라 주세요."
            raise FormError({GUESTS: reason})

    return guests


def read_people(text: str | None, block_id: str) -> list[Person]:
    """'이름, 직위' 줄을 읽는다."""
    people: list[Person] = []

    for number, line in enumerate((text or "").splitlines(), start=1):
        if not line.strip():
            continue

        name, _, position = (part.strip() for part in line.partition(","))

        if not name or ":" in name or len(name) > MAX_NAME or len(position) > MAX_POSITION:
            raise FormError({block_id: f"{number}번째 줄을 '이름, 직위' 형식으로 적어 주세요."})
        if name in {person.name for person in people}:
            raise FormError({block_id: f"{name}이(가) 두 번 있습니다."})

        people.append(Person(name, position))

    if not people:
        raise FormError({block_id: "한 명 이상 적어 주세요."})
    if len(people) > MAX_PEOPLE:
        raise FormError({block_id: f"{MAX_PEOPLE}명까지 적을 수 있습니다."})

    return people


def label(person: Person) -> str:
    return f"{person.name} {person.position}".strip()


def modal(callback_id: str, title: str, submit: str, blocks: Iterable[dict[str, Any]]) -> View:
    return {
        "type": "modal",
        "callback_id": callback_id,
        "title": plain(title),
        "submit": plain(submit),
        "close": plain("취소"),
        "blocks": list(blocks),
    }


def field(
    block_id: str,
    label: str,
    element: dict[str, Any],
    hint: str | None = None,
    optional: bool = False,
) -> dict[str, Any]:
    """입력 칸 하나. 값은 `state.values[block_id]["input"]`으로 온다."""
    block = {
        "type": "input",
        "block_id": block_id,
        "label": plain(label),
        "element": {**element, "action_id": "input"},
        "optional": optional,
    }

    return {**block, "hint": plain(hint)} if hint else block


def text_box(max_length: int, multiline: bool = False) -> dict[str, Any]:
    return {"type": "plain_text_input", "max_length": max_length, "multiline": multiline}


def option(text: str, value: str) -> dict[str, Any]:
    return {"text": plain(text), "value": value}
