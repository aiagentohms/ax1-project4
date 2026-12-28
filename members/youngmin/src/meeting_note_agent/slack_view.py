"""Slack 화면: 메시지와 창의 모양(Block Kit)을 만들고, 창에 적힌 값을 읽는다. Slack 을 부르지 않는다."""
#: ──────────────────────────────────────────────────────────────────────
#: 3단계 읽는 순서 5/6 — slack_view.py
#: 화면은 넷이다.
#:   접수 메시지  : 파일을 올리면 스레드에 붙는다        [접수] [접수 안 함]
#:   접수 창      : 제목 · 회의일 · 참석자 · 결정권자 · 불참 수신자
#:   승인 메시지  : 초안 전체                             [승인] [고쳐서 승인] [거절]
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
#:   & < > 바꾸기                    : https://docs.slack.dev/messaging/formatting-message-text#escaping
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

from datetime import date

#: 고치기 창은 할 일 하나에 블록 넷을 쓴다. 100블록 한도에 맨 위 안내 하나를 빼면 24개까지 들어간다.
# ponytail: 할 일이 24개를 넘으면 [고쳐서 승인] 을 내지 않는다. 넘는 회의가 실제로 나오면 창을 나눈다.
MAX_EDITABLE = 24

_NOBODY = "-"

#: 끝 상태마다 접수 스레드에 남기는 말. 되돌리기 쪽 두 상태(COMPENSATED · MANUAL_REQUIRED)는 5단계에서 더한다.
#: SUCCEEDED 의 말은 4단계에서 회의록 링크와 건수로 바뀐다. 지금은 등록이 없으므로 "등록했다" 고 말하지 않는다.
_CLOSING = {
    "SUCCEEDED": "승인을 받았습니다. 등록 도구를 아직 연결하지 않아 Notion · Calendar · 알림에는 아무것도 쓰지 않았습니다.",
    "REJECTED": "등록하지 않고 끝냈습니다. 등록된 것은 없습니다. 같은 파일을 다시 올리면 새로 시작합니다.",
    "FAILED": "초안을 만들지 못했습니다. 등록된 것은 없습니다. 같은 파일을 다시 올리면 새로 시작합니다.",
}


def esc(text: str) -> str:
    """Slack 이 특별하게 읽는 글자 셋을 바꾼다."""
    #: 전사본은 누가 무엇을 적었을지 모르는 입력이다. `<!channel>` 이 그대로 나가면 채널 전체에 알림이 간다.
    #: 파일에서 온 글(발화, 할 일, 이름, 제목, 파일 이름)은 화면에 넣기 전에 반드시 이 함수를 지난다.
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _plain(text: str) -> dict:
    return {"type": "plain_text", "text": text}


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _sections(title: str, lines: list[str]) -> list[dict]:
    """줄들을 3,000자가 넘지 않게 section 몇 개로 나눠 담는다."""
    #: 한 줄이 통째로 다음 section 으로 넘어간다. 할 일 하나가 중간에서 잘려 두 덩이로 보이지 않는다.
    if not lines:
        return []
    chunks = [f"*{title} {len(lines)}건*"]
    for line in lines:
        line = line[:2900]
        if len(chunks[-1]) + len(line) > 2900:
            chunks.append(line)
        else:
            chunks[-1] += "\n" + line
    return [_section(c) for c in chunks]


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


def intake_modal(run_id: str, title: str, day: str, names: list[str], roles: dict[str, str]) -> dict:
    #: 참석자 칸은 전사본에서 말한 사람으로 미리 채운다. 전에 접수한 회의에서 역할을 적었던 사람은 역할까지 채워진다.
    #: 설계에는 "역할을 모르는 새 사람만 둘째 창에서" 였는데, 한 칸에 미리 채워 두면 둘째 창이 필요 없다 (D-028).
    people = "\n".join(f"{n} / {roles.get(n, '')}" for n in names)
    return _modal("accept", "회의 정보 확인", "접수", run_id, [
        _input("title", "회의 제목", {**_text(title[:150]), "max_length": 150}),
        _input("date", "회의한 날", {"type": "datepicker", "initial_date": day}, "“다음 주 목요일” 같은 기한을 이 날짜로 계산합니다."),
        _input("people", "참석자와 역할", _text(people, multiline=True), "한 줄에 한 명, `이름 / 역할`. 전사본에서 말한 사람은 모두 있어야 합니다."),
        _input("makers", "결정권자", _text(), "참석자 가운데 결정을 내리는 사람. 쉼표로 여럿. 적으면 이 사람이 말한 것만 결정으로 싣습니다.", optional=True),
        _input("absent", "참석하지 않았지만 일을 받는 사람", _text(), "쉼표로 여럿.", optional=True),
    ])


def _value(values: dict, block_id: str) -> str:
    return (values[block_id]["v"].get("value") or "").strip()


def _names(text: str) -> list[str]:
    return [n.strip() for n in text.split(",") if n.strip()]


def read_intake(values: dict, spoke: list[str]) -> tuple[dict, list[str], dict[str, str]]:
    """접수 창의 값을 (회의 정보, 불참 수신자, 칸별 오류) 로 읽는다. 오류가 비어 있을 때만 앞의 둘을 쓴다."""
    errors: dict[str, str] = {}
    attendees, no_role = [], []
    for line in filter(str.strip, _value(values, "people").splitlines()):
        name, _, role = (part.strip() for part in line.partition("/"))
        attendees.append({"name": name, "role": role})
        if not (name and role):
            no_role.append(line.strip())
    names = [a["name"] for a in attendees]
    #: 전사본의 화자 이름과 참석자 이름이 다르면 담당자 대조가 통째로 틀어진다. 말한 사람은 회의에 있었던 사람이므로 빠지면 되묻는다.
    missing = [s for s in spoke if s not in names]
    if no_role:
        errors["people"] = "`이름 / 역할` 로 적어 주세요: " + ", ".join(no_role)
    elif len(set(names)) < len(names):
        errors["people"] = "같은 이름이 두 번 있습니다. 구분되게 적어 주세요."
    elif missing:
        errors["people"] = "전사본에서 말했는데 여기 없는 사람: " + ", ".join(missing)

    makers, absent = _names(_value(values, "makers")), _names(_value(values, "absent"))
    if unknown := [m for m in makers if m not in names]:
        errors["makers"] = "참석자에 없는 이름: " + ", ".join(unknown)
    if both := [a for a in absent if a in names]:
        errors["absent"] = "참석자에도 있는 이름: " + ", ".join(both)
    #: 그래프는 역할에 "결정권자" 가 적혔는지로 결정권자를 알아본다 (평가셋 input.json 과 같은 모양). 그 모양에 맞춘다.
    for a in attendees:
        if a["name"] in makers and "결정권자" not in a["role"]:
            a["role"] += ", 결정권자"
    meeting = {"title": _value(values, "title"), "date": values["date"]["v"]["selected_date"], "meeting_type": "", "attendees": attendees}
    return meeting, absent, errors


# ── 승인 ──────────────────────────────────────────────


def approval_message(run: dict, draft: dict, review: dict) -> list[dict]:
    """초안 전체와 버튼. run 의 상태가 승인 대기가 아니면 버튼 대신 결과를 적는다."""
    meeting, absent = review["meeting"], review.get("absent_recipients", [])
    items, changes = draft["action_items"], review.get("auto_changes") or []
    weak = sum(i["status"] == "확인 필요" for i in items)
    away = sum(i["owner"] in absent for i in items)
    #: 맨 위에 "조심해서 볼 것" 을 숫자로 먼저 보인다. 0 인 것은 적지 않는다.
    notices = [(weak, "확인 필요"), (len(changes), "자동으로 바꾼 것"), (away, "불참자에게 가는 일"), (review.get("unread_lines", 0), "읽지 못한 줄")]
    notice = " · ".join(f"{label} {n}" for n, label in notices if n) or "없음"
    owners = {i["owner"] for i in items if i["owner"]}
    plan = f"Notion 회의록 1건 · 할 일 {len(items)}건 · Calendar 일정 {sum(bool(i['due']) for i in items)}건 · 알림 {len(owners)}명"

    blocks = [
        {"type": "header", "text": _plain(f"승인 요청 · {meeting['title']}"[:150])},
        _section(f"<@{run['approver']}> 님, 초안을 확인해 주세요.\n회의한 날 {meeting['date']} · 참석자 {len(meeting['attendees'])}명\n*주의해서 볼 것*: {notice}"),
        *_sections("할 일", [
            f"• {esc(i['task'])}\n　담당 {esc(i['owner'] or '없음')} · 기한 {i['due'] or '없음'} · {i['status']}\n　_근거: {esc(i['evidence'][:200])}_" for i in items
        ]),
        *_sections("결정", [f"• {esc(d['text'])}" for d in draft["decisions"]]),
        *_sections("미결", [f"• {esc(o['text'])}" for o in draft["open_items"]]),
        *_sections("자동으로 바꾼 것", [f"• {esc(c['task'])}: {esc(c['reason'])} (원래 값: {esc(str(c['was']))})" for c in changes]),
    ]
    if run["status"] != "WAITING_APPROVAL":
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
    text = _CLOSING[run["status"]]
    return f"{text}\n사유: {esc(run['reason'])}" if run["reason"] else text
