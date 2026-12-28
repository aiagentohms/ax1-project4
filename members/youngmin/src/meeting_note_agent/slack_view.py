"""Slack 화면: 메시지와 창의 모양(Block Kit)을 만들고, 창에 적힌 값을 읽는다. Slack 을 부르지 않는다."""
#: ──────────────────────────────────────────────────────────────────────
#: 3단계 읽는 순서 5/6 — slack_view.py
#: 화면은 넷이다.
#:   접수 메시지  : 파일을 올리면 스레드에 붙는다        [접수] [접수 안 함]
#:   접수 창      : 제목 · 회의일 · 참석자 · 결정권자 · 불참 수신자
#:   승인 메시지  : 결정 → 사람마다 맡은 일 → 확인이 필요한 일(체크)   [승인] [고쳐서 승인] [거절]
#:   고치기 창 · 거절 창
#: 이 파일의 함수는 모두 "값을 넣으면 dict 가 나오는" 함수다. 저장소도 Slack 도 모른다. 그래서 시험하기 쉽다.
#:
#: 메시지는 저장소의 지금 값으로 매번 처음부터 다시 만든다. 버튼을 누른 뒤에는 상태가 바뀌어 있으므로
#: 같은 함수가 버튼 없는 메시지를 낸다. "버튼을 지우는 코드" 가 따로 없다.
#:
#: 확인한 문서 (2026-12-24)
#:   한 메시지 50블록 · 한 창 100블록 : https://docs.slack.dev/reference/block-kit/blocks
#:   section 글 3,000자              : https://docs.slack.dev/reference/block-kit/blocks/section-block
#:   창 제목 24자, private_metadata 3,000자 : https://docs.slack.dev/reference/views/modal-views
#:   rich_text (목록 · @ · 코드 모양)  : https://docs.slack.dev/reference/block-kit/blocks/rich-text-block (2026-12-28)
#:   코드 블록                       : https://docs.slack.dev/reference/block-kit/block-elements/rich-text-preformatted-element (2026-12-28)
#:   체크박스 (메시지에서도 쓴다)      : https://docs.slack.dev/reference/block-kit/block-elements/checkboxes-element (2026-12-28)
#:   & < > 바꾸기                    : https://docs.slack.dev/messaging/formatting-message-text#escaping
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import re
from datetime import date

#: 고치기 창은 할 일 하나에 블록 넷을 쓴다. 100블록 한도에 맨 위 안내 하나를 빼면 24개까지 들어간다.
# ponytail: 할 일이 24개를 넘으면 [고쳐서 승인] 을 내지 않는다. 넘는 회의가 실제로 나오면 창을 나눈다.
MAX_EDITABLE = 24

#: 한 메시지는 50블록까지다. 사람 묶음과 체크 묶음의 수를 여기서 막아, 사람이나 할 일이 아무리 많아도 넘지 않는다.
MAX_PEOPLE_BLOCKS = 20
MAX_CHECKS = 15

_NOBODY = "-"

#: 접수 창의 셋째 칸: 멤버 ID 거나 이 말이거나 비어 있다 (D-031).
OUTSIDE = "외부"
_MEMBER_ID = re.compile(r"[UW][A-Z0-9]{5,}")

#: 끝 상태마다 접수 스레드에 남기는 말. 되돌리기가 끝난 상태(COMPENSATED)는 5단계에서 더한다.
#: SUCCEEDED 의 말은 4단계에서 회의록 링크와 건수로 바뀐다. 지금은 등록이 없으므로 "등록했다" 고 말하지 않는다.
_CLOSING = {
    "SUCCEEDED": "승인을 받았습니다. 등록 도구를 아직 연결하지 않아 Notion · Calendar · 알림에는 아무것도 쓰지 않았습니다.",
    "REJECTED": "등록하지 않고 끝냈습니다. 등록된 것은 없습니다. 같은 파일을 다시 올리면 새로 시작합니다.",
    "FAILED": "초안을 만들지 못했습니다. 등록된 것은 없습니다. 같은 파일을 다시 올리면 새로 시작합니다.",
    "MANUAL_REQUIRED": "등록을 끝내지 못했습니다. 이미 등록된 것이 남아 있을 수 있어, 같은 파일을 다시 올려도 새로 시작하지 않습니다. 사람이 확인해야 합니다.",
}
#: 승인한 뒤의 FAILED 는 초안이 아니라 등록이 막힌 것이다. 쓴 것이 하나도 없을 때만 이 상태가 된다.
_NOT_REGISTERED = "승인은 받았지만 등록하지 못했습니다. 등록된 것은 없습니다. 같은 파일을 다시 올리면 새로 시작합니다."


def esc(text: str) -> str:
    """Slack 이 특별하게 읽는 글자 셋을 바꾼다."""
    #: 전사본은 누가 무엇을 적었을지 모르는 입력이다. `<!channel>` 이 그대로 나가면 채널 전체에 알림이 간다.
    #: 파일에서 온 글(발화, 할 일, 이름, 제목, 파일 이름)은 화면에 넣기 전에 반드시 이 함수를 지난다.
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _plain(text: str) -> dict:
    return {"type": "plain_text", "text": text}


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _button(action: str, label: str, value: str, **extra) -> dict:
    return {"type": "button", "action_id": action, "text": _plain(label), "value": value, **extra}


def _input(block_id: str, label: str, element: dict, hint: str | None = None, optional: bool = False) -> dict:
    #: 창에 적힌 값은 {block_id: {action_id: {...}}} 로 돌아온다. action_id 는 모두 "v" 로 두고 block_id 로만 구분한다.
    #: 칸에 오류를 띄울 때도 block_id 로 가리킨다.
    block = {"type": "input", "block_id": block_id, "label": _plain(label), "element": {"action_id": "v", **element}, "optional": optional}
    return {**block, "hint": _plain(hint)} if hint else block


def _text(initial: str = "", multiline: bool = False) -> dict:
    element = {"type": "plain_text_input", "multiline": multiline}
    return {**element, "initial_value": initial[:3000]} if initial else element


def _modal(callback_id: str, title: str, submit: str, metadata: str, blocks: list[dict]) -> dict:
    #: private_metadata: 창을 연 버튼의 정보(실행 ID, 판)를 실어 두면 제출할 때 그대로 돌아온다.
    return {
        "type": "modal", "callback_id": callback_id, "private_metadata": metadata,
        "title": _plain(title), "submit": _plain(submit), "close": _plain("닫기"), "blocks": blocks,
    }


def speakers(utterances: list[dict]) -> list[str]:
    """전사본에 나온 이름을 처음 말한 순서대로."""
    return list(dict.fromkeys(u["speaker"] for u in utterances))


# ── 접수 ──────────────────────────────────────────────


def intake_message(run: dict, file_name: str, utterances: list[dict], unread: int) -> list[dict]:
    names = speakers(utterances)
    shown = ", ".join(names[:20]) + (f" 외 {len(names) - 20}명" if len(names) > 20 else "")
    text = f"*{esc(file_name)}* 을 받았습니다. 발화 {len(utterances)}개 · 말한 사람 {esc(shown)}"
    if unread:
        text += f"\n:warning: `이름: 발언` 모양이 아니어서 읽지 못한 줄이 {unread}개 있습니다. 그 내용은 초안에 들어가지 않습니다."
    if run["status"] == "RECEIVED":
        actions = [_button("open_accept", "접수", run["run_id"], style="primary"), _button("decline", "접수 안 함", run["run_id"])]
        return [_section(text + "\n회의록을 만들까요?"), {"type": "actions", "elements": actions}]
    if run["approver"] is None:
        return [_section(text + "\n접수하지 않았습니다.")]
    return [_section(text + f"\n<@{run['approver']}> 님이 접수했습니다. 이 회의의 승인자입니다.")]


def intake_modal(run_id: str, title: str, day: str, names: list[str], roles: dict[str, str], contacts: dict[str, str]) -> dict:
    #: 참석자 칸은 전사본에서 말한 사람으로 미리 채운다. 전에 접수한 회의에서 역할을 적었던 사람은 역할까지 채워진다.
    #: 설계에는 "역할을 모르는 새 사람만 둘째 창에서" 였는데, 한 칸에 미리 채워 두면 둘째 창이 필요 없다 (D-028).
    #: 셋째 칸(멤버 ID 나 '외부')도 전에 적은 것이 있으면 채운다.
    people = "\n".join(f"{n} / {roles.get(n, '')}" + (f" / {contacts[n]}" if n in contacts else "") for n in names)
    return _modal("accept", "회의 정보 확인", "접수", run_id, [
        _input("title", "회의 제목", {**_text(title[:150]), "max_length": 150}),
        _input("date", "회의한 날", {"type": "datepicker", "initial_date": day}, "“다음 주 목요일” 같은 기한을 이 날짜로 계산합니다."),
        _input("people", "참석자", _text(people, multiline=True), "한 줄에 한 명, `이름 / 역할 / 멤버 ID`. 회사 밖 사람은 셋째 칸에 `외부`, Slack 을 쓰지 않으면 비워 둡니다. 전사본에서 말한 사람은 모두 있어야 합니다."),
        _input("makers", "결정권자", _text(), "참석자 가운데 결정을 내리는 사람. 쉼표로 여럿. 적으면 이 사람이 말한 것만 결정으로 싣습니다.", optional=True),
        _input("absent", "참석하지 않았지만 일을 받는 사람", _text(multiline=True), "참석자와 같은 모양으로 한 줄에 한 명. 역할은 비워도 됩니다.", optional=True),
    ])


def _value(values: dict, block_id: str) -> str:
    return (values[block_id]["v"].get("value") or "").strip()


def _names(text: str) -> list[str]:
    return [n.strip() for n in text.split(",") if n.strip()]


def _people(text: str) -> list[list[str]]:
    """`이름 / 역할 / 셋째 칸` 줄들을 [이름, 역할, 셋째 칸] 으로. 빠진 칸은 빈 글이다."""
    return [([part.strip() for part in line.split("/", 2)] + ["", ""])[:3] for line in text.splitlines() if line.strip()]


def read_intake(values: dict, spoke: list[str]) -> tuple[dict, list[str], dict[str, str], dict[str, str]]:
    """접수 창의 값을 (회의 정보, 불참 수신자, 이름마다 셋째 칸, 칸별 오류) 로 읽는다. 오류가 비어 있을 때만 앞의 셋을 쓴다."""
    errors: dict[str, str] = {}
    present, away = _people(_value(values, "people")), _people(_value(values, "absent"))
    #: 셋째 칸은 회의 정보(attendees)에 섞지 않고 따로 둔다. attendees 는 LLM 입력을 만드는 재료라, 멤버 ID 가 모델로 나가지 않게 한다.
    contacts = {name: contact for name, _, contact in present + away if contact}
    attendees = [{"name": name, "role": role} for name, role, _ in present]
    no_role = [name or "(이름 없음)" for name, role, _ in present if not (name and role)]
    names = [a["name"] for a in attendees]
    #: 전사본의 화자 이름과 참석자 이름이 다르면 담당자 대조가 통째로 틀어진다. 말한 사람은 회의에 있었던 사람이므로 빠지면 되묻는다.
    missing = [s for s in spoke if s not in names]
    if no_role:
        errors["people"] = "`이름 / 역할` 로 적어 주세요: " + ", ".join(no_role)
    elif len(set(names)) < len(names):
        errors["people"] = "같은 이름이 두 번 있습니다. 구분되게 적어 주세요."
    elif missing:
        errors["people"] = "전사본에서 말했는데 여기 없는 사람: " + ", ".join(missing)

    makers, absent = _names(_value(values, "makers")), [name for name, _, _ in away]
    for block_id, rows in (("people", present), ("absent", away)):
        if odd := [c for _, _, c in rows if c and c != OUTSIDE and not _MEMBER_ID.fullmatch(c)]:
            errors.setdefault(block_id, "셋째 칸은 멤버 ID (U 로 시작) 나 `외부` 만 적을 수 있습니다: " + ", ".join(odd))
    if unknown := [m for m in makers if m not in names]:
        errors["makers"] = "참석자에 없는 이름: " + ", ".join(unknown)
    if both := [a for a in absent if a in names]:
        errors["absent"] = "참석자에도 있는 이름: " + ", ".join(both)
    elif not all(absent) or len(set(absent)) < len(absent):
        errors["absent"] = "이름이 비었거나 두 번 있습니다. 한 줄에 한 명씩 구분되게 적어 주세요."
    #: 그래프는 역할에 "결정권자" 가 적혔는지로 결정권자를 알아본다 (평가셋 input.json 과 같은 모양). 그 모양에 맞춘다.
    for a in attendees:
        if a["name"] in makers and "결정권자" not in a["role"]:
            a["role"] += ", 결정권자"
    meeting = {"title": _value(values, "title"), "date": values["date"]["v"]["selected_date"], "meeting_type": "", "attendees": attendees}
    return meeting, absent, contacts, errors


# ── 승인 ──────────────────────────────────────────────


def _packs(rows: list, most: int) -> list[list]:
    """줄들을 순서대로 most 묶음 이하로 나눈다. 보통은 한 묶음에 하나씩이다."""
    size = max(1, -(-len(rows) // most))
    return [rows[i:i + size] for i in range(0, len(rows), size)]


#: rich_text 는 mrkdwn 과 달리 글을 있는 그대로 보여 준다. `<!channel>` 도 글자로만 나오므로 esc 를 거치지 않는다.
#: 여기에 esc 를 쓰면 오히려 `&lt;` 가 화면에 그대로 보인다.
def _t(text: str, **style) -> dict:
    return {"type": "text", "text": text, **({"style": style} if style else {})}


def _line(*parts: dict) -> dict:
    return {"type": "rich_text_section", "elements": list(parts)}


def _list(lines: list[dict]) -> dict:
    return {"type": "rich_text_list", "style": "bullet", "elements": lines}


def _rich(*elements: dict) -> dict:
    return {"type": "rich_text", "elements": list(elements)}


def _day(due: str | None) -> str:
    return f"{due} ({'월화수목금토일'[date.fromisoformat(due).weekday()]})" if due else "없음"


def _tag(name: str, contacts: dict[str, str], absent: list[str]) -> str:
    return (" · 외부" if contacts.get(name) == OUTSIDE else "") + (" · 불참자" if name in absent else "")


def approval_message(run: dict, draft: dict, review: dict, members: frozenset[str] | set[str] = frozenset()) -> list[dict]:
    """초안 전체와 버튼. run 의 상태가 승인 대기가 아니면 버튼 대신 결과를 적는다.

    members 는 채널에 있는 사람의 멤버 ID 다. 여기에 있는 사람만 @ 로 부르고, 나머지는 이름을 코드 모양으로 적는다.
    """
    #: 위에서 아래로: 머리말 → 결정 → 사람마다 맡은 일 → 미결 → 확인이 필요한 일 → 버튼 (D-041).
    #: '확인 필요' 인 일은 사람 칸에 넣지 않고 맨 아래에 모아 하나씩 체크하게 한다. 같은 일이 두 번 보이지 않는다.
    meeting, absent, contacts = review["meeting"], review.get("absent_recipients", []), review.get("contacts", {})
    items, changes = draft["action_items"], review.get("auto_changes") or []
    waiting = run["status"] == "WAITING_APPROVAL"
    firm = [i for i in items if i["status"] != "확인 필요"]
    weak = [(n, i) for n, i in enumerate(items) if i["status"] == "확인 필요"]
    away = sum(i["owner"] in absent for i in items)
    #: 맨 위에 "조심해서 볼 것" 을 숫자로 먼저 보인다. 0 인 것은 적지 않는다.
    notices = [(len(weak), "확인 필요"), (len(changes), "자동으로 바꾼 것"), (away, "불참자에게 가는 일"), (review.get("unread_lines", 0), "읽지 못한 줄")]
    notice = " · ".join(f"{label} {n}" for n, label in notices if n) or "없음"
    owners = {i["owner"] for i in items if i["owner"]}
    plan = f"Notion 회의록 1건 · 할 일 {len(items)}건 · Calendar 일정 {sum(bool(i['due']) for i in items)}건 · 알림 {len(owners)}명"

    def who(name: str) -> dict:
        return {"type": "user", "user_id": contacts[name]} if contacts.get(name) in members else _t(name, code=True)

    blocks = [
        {"type": "header", "text": _plain(f"승인 요청 · {meeting['title']}"[:150])},
        _section(f"<@{run['approver']}> 님, 초안을 확인해 주세요.\n회의한 날 {meeting['date']} · 참석자 {len(meeting['attendees'])}명\n*주의해서 볼 것*: {notice}"),
    ]
    if draft["decisions"]:
        decided = _list([_line(_t(d["text"], bold=True)) for d in draft["decisions"]])
        blocks.append(_rich(_line(_t(f"✅ 결정 {len(draft['decisions'])}건", bold=True)), decided))
    blocks.append({"type": "divider"})

    #: 사람의 순서는 참석자 명단 → 불참 수신자 → 담당자 없음이다. 맡은 일이 없는 사람은 적지 않는다.
    people = []
    for name in dict.fromkeys([a["name"] for a in meeting["attendees"]] + absent + [i["owner"] for i in firm if i["owner"]] + [None]):
        if mine := [i for i in firm if i["owner"] == name]:
            tag = _tag(name, contacts, absent) if name else ""
            lines = [_line(who(name) if name else _t("담당자 없음", bold=True), _t(f"{tag} · 할 일 {len(mine)}건"))]
            for i in mine:
                #: 할 일 한 줄 다음에 근거 발화를 코드 블록으로 붙인다. 근거가 없는 할 일에는 블록을 만들지 않는다 (빈 글은 Slack 이 받지 않는다).
                lines.append(_list([_line(_t(i["task"], bold=True), _t(f" · 기한 {_day(i['due'])}"))]))
                if i["evidence"]:
                    lines.append({"type": "rich_text_preformatted", "elements": [_t(i["evidence"][:200])]})
            people.append(lines)
    blocks += [_rich(*(line for lines in pack for line in lines)) for pack in _packs(people, MAX_PEOPLE_BLOCKS)]

    if draft["open_items"]:
        blocks.append(_rich(_line(_t(f"미결 {len(draft['open_items'])}건", bold=True)), _list([_line(_t(o["text"])) for o in draft["open_items"]])))

    if weak or changes:
        blocks.append({"type": "divider"})
    if weak:
        ask = "하나씩 확인하고 체크해 주세요. *모두 체크해야 [승인] 됩니다.* 틀린 것은 [고쳐서 승인] 에서 고치거나 뺍니다." if waiting else "확인되지 않은 채로 남은 일입니다."
        blocks.append(_section(f"*⚠️ 확인이 필요한 일 {len(weak)}건*\n{ask}"))
        #: 할 일마다 section 하나를 쓰고 오른쪽에 체크박스를 붙인다. 체크박스 한 묶음에 몰아 넣으면 글이 75자에서 잘린다.
        #: 할 일이 많아 묶음이 커지면 체크박스 하나가 여러 일을 맡는다. value 에 그 번호들을 적어 둔다.
        for pack in _packs(weak, MAX_CHECKS):
            room = 2900 // len(pack)
            text = "\n".join(_weak_line(i, contacts, members, absent, room) for _, i in pack)
            box = {"type": "checkboxes", "action_id": "check", "options": [{"text": _plain("확인했습니다"), "value": " ".join(str(n) for n, _ in pack)}]}
            blocks.append({**_section(text), "block_id": f"check:{pack[0][0]}", **({"accessory": box} if waiting else {})})
    if changes:
        rows = [_line(_t(c["task"], bold=True), _t(f": {c['reason']} "), _t(f"원래 값: {c['was']}", code=True)) for c in changes]
        blocks.append(_rich(_line(_t(f"자동으로 바꾼 것 {len(changes)}건", bold=True)), _list(rows)))

    if not waiting:
        said = {"approve": "승인했습니다", "reject": "거절했습니다"}.get(run["decision"], "끝났습니다")
        reason = f"\n사유: {esc(run['reason'])}" if run["reason"] else ""
        return [*blocks, _section(f"*<@{run['approver']}> 님이 {said}.* {run['decided_at'] or ''}{reason}")]

    #: 버튼에 실행 ID 와 판을 함께 싣는다. 누를 때 이 판과 저장소의 판을 견줘, 사람이 본 초안과 등록될 초안이 같은지 확인한다.
    value = f"{run['run_id']}:{run['draft_version']}"
    confirm = {"title": _plain("이대로 승인할까요?"), "text": _plain(f"승인하면 만들 것: {plan}"), "confirm": _plain("승인"), "deny": _plain("더 보기")}
    actions = [_button("approve", "승인", value, style="primary", confirm=confirm)]
    if 0 < len(items) <= MAX_EDITABLE:
        actions.append(_button("open_edit", "고쳐서 승인", value))
    actions.append(_button("open_reject", "거절", value, style="danger"))
    return [*blocks, _section(f"*승인하면 만들 것*: {plan}"), {"type": "actions", "elements": actions}]


def _weak_line(item: dict, contacts: dict[str, str], members: frozenset[str] | set[str], absent: list[str], room: int) -> str:
    """확인이 필요한 일 하나를 room 글자 안에 담는다. 체크박스를 붙이려면 section 이어야 해서 여기만 mrkdwn 이고, 그래서 esc 를 지난다."""
    #: 굵은 글은 한 줄 안에서만 되므로 줄바꿈을 빈칸으로 바꾼다. 글 안의 백틱은 코드 블록을 일찍 닫지 않게 따옴표로 바꾼다.
    def flat(text: str) -> str:
        return " ".join(esc(text).split()).replace("`", "'")

    owner = item["owner"]
    who = "없음" if not owner else f"<@{contacts[owner]}>" if contacts.get(owner) in members else f"`{flat(owner)}`"
    tail = f"\n담당 {who}{_tag(owner, contacts, absent) if owner else ''} · 기한 {_day(item['due'])}"
    if item["evidence"]:
        tail += f"\n```{flat(item['evidence'][:min(200, room // 10)])}```"
    #: 길면 할 일 글을 자른다. 끝에서 자르면 코드 블록이 닫히지 않아 뒤의 할 일까지 코드로 보인다.
    return f"*{flat(item['task'])[:room - len(tail) - 2]}*{tail}"


def read_checks(state: dict | None, draft: dict) -> tuple[dict, int]:
    """승인 메시지의 체크를 (체크한 일을 '확정' 으로 바꾼 초안, 아직 체크하지 않은 수) 로 읽는다."""
    #: 체크할 때마다 저장하지 않는다. 버튼을 누르는 요청에 그 메시지의 체크 상태가 함께 온다.
    #: 체크가 오지 않으면 "아무것도 확인하지 않았다" 로 본다. 틀리더라도 등록하지 않는 쪽으로 틀린다.
    checked = {
        int(n) for block in ((state or {}).get("values") or {}).values() if "check" in block
        for option in block["check"].get("selected_options") or [] for n in option["value"].split()
    }
    items = [{**i, "status": "확정"} if n in checked else i for n, i in enumerate(draft["action_items"])]
    return {**draft, "action_items": items}, sum(i["status"] == "확인 필요" for i in items)


def reject_modal(metadata: str) -> dict:
    return _modal("reject", "거절", "거절", metadata, [_input("reason", "거절하는 까닭", _text(multiline=True))])


def edit_modal(metadata: str, draft: dict, review: dict) -> dict:
    """할 일마다 내용 · 담당자 · 기한 · 표시를 고치는 창."""
    #: 담당자는 글로 받지 않고 명단에서 고르게 한다. 명단에 없는 이름이 들어올 길이 없어 규칙 검사를 다시 돌릴 것이 없다.
    names = [a["name"] for a in review["meeting"]["attendees"]] + review.get("absent_recipients", [])
    options = [{"text": _plain("담당자 없음"), "value": _NOBODY}] + [{"text": _plain(n[:75]), "value": n[:150]} for n in names]
    firm = {"text": _plain("확정된 일입니다 (끄면 ‘확인 필요’)"), "value": "firm"}
    drop = {"text": _plain("등록하지 않습니다"), "value": "drop"}
    blocks = [_section("고친 내용으로 바로 승인합니다. 결정과 미결은 여기서 고칠 수 없습니다.")]
    for n, item in enumerate(draft["action_items"]):
        owner = next((o for o in options if o["value"] == item["owner"]), options[0])
        due = {"type": "datepicker", **({"initial_date": item["due"]} if item["due"] else {})}
        flags = {"type": "checkboxes", "options": [firm, drop], **({"initial_options": [firm]} if item["status"] == "확정" else {})}
        blocks += [
            _input(f"task:{n}", f"할 일 {n + 1}", _text(item["task"], multiline=True)),
            _input(f"owner:{n}", "담당자", {"type": "static_select", "options": options, "initial_option": owner}),
            _input(f"due:{n}", "기한", due, optional=True),
            _input(f"flags:{n}", "표시", flags, optional=True),
        ]
    return _modal("edit", "고쳐서 승인", "이대로 승인", metadata, blocks)


def read_edit(values: dict, draft: dict, meeting_date: str) -> tuple[dict, dict[str, str]]:
    """고치기 창의 값을 (고친 초안, 칸별 오류) 로 읽는다. 근거 발화와 결정 · 미결은 그대로 둔다."""
    items, errors = [], {}
    for n, item in enumerate(draft["action_items"]):
        flags = {o["value"] for o in values[f"flags:{n}"]["v"]["selected_options"]}
        if "drop" in flags:
            continue
        owner = values[f"owner:{n}"]["v"]["selected_option"]["value"]
        due = values[f"due:{n}"]["v"]["selected_date"]
        if due and date.fromisoformat(due) < date.fromisoformat(meeting_date):
            errors[f"due:{n}"] = f"회의한 날({meeting_date})보다 앞설 수 없습니다."
        task = _value(values, f"task:{n}")
        if not task:
            errors[f"task:{n}"] = "내용을 적어 주세요. 등록하지 않으려면 아래에서 ‘등록하지 않습니다’ 를 고르세요."
        items.append({
            **item, "task": task, "owner": None if owner == _NOBODY else owner, "due": due,
            "status": "확정" if "firm" in flags else "확인 필요",
        })
    return {**draft, "action_items": items}, errors


def closing(run: dict) -> str:
    """끝난 실행을 접수 스레드에 알리는 말."""
    text = _NOT_REGISTERED if run["status"] == "FAILED" and run["decision"] == "approve" else _CLOSING[run["status"]]
    return f"{text}\n사유: {esc(run['reason'])}" if run["reason"] else text
