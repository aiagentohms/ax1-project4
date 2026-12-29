"""Slack 화면: 메시지와 창의 모양(Block Kit)을 만들고, 창에 적힌 값을 읽는다. Slack 을 부르지 않는다."""
from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Callable

from .papers import folder_name
from .people import find, guess, is_label, place, search

MAX_MODAL_BLOCKS = 100
MAX_OPTIONS = 10
MAX_PEOPLE_BLOCKS = 20
MAX_CHECKS = 15
MAX_MESSAGE_BLOCKS = 50
MAX_ELEMENTS = 25
MAX_OPTION_TEXT = 75
MAX_CHOICES = 100
MAX_NAME = 30
MAX_TEAM = 20
MAX_LEFT = 10
MAX_HOME = 70
MAX_SQUARES = 60

_NOBODY = "-"
ADDED = "승인자가 추가"

_KEPT = {"decisions": "등록할 결정", "open_items": "등록할 미결"}

#: 할 일 하나를 네모 하나로 보인다: 완료 · 남은 일 · 기한 지남. 색만으로 알게 하지 않고 옆에 늘 수나 말을 함께 적는다. 네모를 늘어놓는 순서도 이 순서다.
DONE, LEFT, LATE = SQUARES = "🟩⬜🟥"

OUTSIDE = "외부"
NO_SLACK = "Slack 을 쓰지 않음"
#: 접수 창에 담을 수 있는 말한 사람의 수. 한 사람에 칸이 셋까지이고 나머지가 여덟이다.
MAX_SPEAKERS = 30

_CLOSING = {
    "SUCCEEDED": "승인을 받았습니다. 연습(--dry)으로 켠 봇이라 Notion · Calendar · 알림에는 아무것도 쓰지 않았습니다.",
    "REJECTED": "등록하지 않고 끝냈습니다. 등록된 것은 없습니다. 같은 파일을 다시 올리면 새로 시작합니다.",
    "FAILED": "초안을 만들지 못했습니다. 등록된 것은 없습니다. 같은 파일을 다시 올리면 새로 시작합니다.",
    "COMPENSATED": "등록하다 오류가 나서 만든 것을 모두 되돌렸습니다. Notion 페이지는 휴지통에 있습니다. 같은 파일을 다시 올리면 새로 시작합니다.",
    "MANUAL_REQUIRED": "등록을 끝내지 못했습니다. 이미 등록된 것이 남아 있을 수 있어, 같은 파일을 다시 올려도 새로 시작하지 않습니다. 사람이 확인해야 합니다.",
}

_NOT_REGISTERED = "승인은 받았지만 등록하지 못했습니다. 등록된 것은 없습니다. 같은 파일을 다시 올리면 새로 시작합니다."


def esc(text: str) -> str:
    """Slack 이 특별하게 읽는 글자 셋을 바꾼다."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _plain(text: str) -> dict:
    return {"type": "plain_text", "text": text}


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _button(action: str, label: str, value: str, **extra) -> dict:
    return {"type": "button", "action_id": action, "text": _plain(label), "value": value, **extra}


def _input(block_id: str, label: str, element: dict, hint: str | None = None, optional: bool = False) -> dict:
    block = {"type": "input", "block_id": block_id, "label": _plain(label), "element": {"action_id": "v", **element}, "optional": optional}
    return {**block, "hint": _plain(hint)} if hint else block


def _text(initial: str = "", multiline: bool = False) -> dict:
    element = {"type": "plain_text_input", "multiline": multiline}
    return {**element, "initial_value": initial[:3000]} if initial else element


def _modal(callback_id: str, title: str, submit: str, metadata: str, blocks: list[dict]) -> dict:
    return {
        "type": "modal", "callback_id": callback_id, "private_metadata": metadata,
        "title": _plain(title), "submit": _plain(submit), "close": _plain("닫기"), "blocks": blocks,
    }


def speakers(utterances: list[dict]) -> list[str]:
    """전사본에 나온 이름을 처음 말한 순서대로."""
    return list(dict.fromkeys(u["speaker"] for u in utterances))


def only(text: str) -> list[dict]:
    """글 한 덩이뿐인 메시지."""
    return [_section(text)]


# ── 기다리는 동안 ─────────────────────────────────────

#: 봇이 일하는 동안에는 메시지를 몇 초마다 고쳐 그린다. 모래시계가 뒤집히고, 초가 올라가고, 막대가 움직인다.
#: Slack 에는 스스로 도는 표시가 없다. 그래서 움직인다는 것은 곧 봇이 방금 고쳤다는 뜻이고, 멈춰 있으면 정말 멈춘 것이다.

BAR = 10

#: 봇이 하는 일마다 (무엇을 하는 중인가, 보통 얼마나 걸리는가). 여기에 없는 상태는 사람을 기다리는 중이거나 끝난 것이다.
#: 걸리는 시간은 12-28 ~ 29 실제 실행의 감사 기록에서 쟀다: 초안 7 ~ 15초, 등록 12 ~ 15초, 되돌리기 7 ~ 8초, 파일 넣기 6 ~ 12초.
_DOING = {
    "downloading": ("녹음을 내려받는 중입니다", "파일이 크면 몇 분 걸립니다"),
    "sending": ("녹음을 전사 서비스로 보내는 중입니다", "파일이 크면 몇 분 걸립니다"),
    "running": ("받아쓰는 중입니다", "전사 서비스가 붐비면 30분이 넘게 걸립니다"),
    "VALIDATED": ("초안을 만드는 중입니다", "보통 20초 안팎이고 회의가 길면 더 걸립니다"),
    "EXECUTING": ("등록하는 중입니다", "보통 20초 안팎이고 할 일이 많으면 더 걸립니다"),
    "COMPENSATING": ("등록하다 오류가 나서 만든 것을 되돌리는 중입니다", "보통 10초 안팎입니다"),
    "SUCCEEDED": ("등록을 마치고 전사본과 회의록을 Drive 에 넣는 중입니다", "보통 10초 안팎입니다"),
    "urging": ("남은 일을 알리는 중입니다", "한 사람에 1초 안팎입니다"),
}
#: 알림만 확인되지 않은 회의도 등록은 끝난 것이라 파일을 넣는다 (D-045).
_DOING["MANUAL_REQUIRED"] = _DOING["SUCCEEDED"]


def live(doing: str, beat: int = 0, seconds: int | None = 0, progress: tuple[int, int] | None = None) -> list[dict]:
    """봇이 지금 무엇을 하는지 보이는 움직이는 줄. 봇이 할 일이 없는 상태면 빈 목록이다.

    beat 는 몇 번째로 다시 그리는가, seconds 는 시작하고 지난 초(None 이면 멈춘 것), progress 는 (끝난 수, 전체 수)다.
    """
    if doing not in _DOING:
        return []
    if seconds is None:
        return only("⏸️ *멈췄습니다*. 봇을 다시 켜면 멈춘 곳부터 이어 갑니다.")
    what, usual = _DOING[doing]
    return [
        _section(f"{'⏳⌛'[beat % 2]} *{what}* · {_since(seconds)}\n{_bar(beat, progress)}"),
        _foot(f"{usual}. 초가 올라가는 동안은 열심히 일하고 있는 중이에요!"),
    ]


def _since(seconds: int) -> str:
    if not seconds:
        return "방금 시작"
    return f"{seconds // 60}분 {seconds % 60}초째" if seconds >= 60 else f"{seconds}초째"


def _bar(beat: int, progress: tuple[int, int] | None) -> str:
    """막대 열 칸. 몇 건인지 알면 끝난 만큼 채우고, 모르면 한 칸이 왼쪽에서 오른쪽으로 되풀이해 간다."""
    done, total = progress or (0, 0)
    if total:
        #: 나머지는 버린다. 다 끝나기 전에 가득 찬 것으로 보이지 않는다.
        full = done * BAR // total
        return f"{'🟩' * full}{'⬜' * (BAR - full)} {total}건 가운데 {done}건"
    return "⬜" * (beat % BAR) + "🟦" + "⬜" * (BAR - 1 - beat % BAR)


_STEPS = ("받아쓰기", "접수", "초안", "승인", "등록")

#: 실행 상태 → (몇 번째 단계인가, 그 단계의 표시). ⏳ 는 봇이 일하는 중, 🙋 는 사람을 기다리는 중이다.
_AT = {
    "RECEIVED": (1, "🙋"), "VALIDATED": (2, "⏳"), "WAITING_APPROVAL": (3, "🙋"), "REJECTED": (3, "🚫"),
    "EXECUTING": (4, "⏳"), "COMPENSATING": (4, "⏳"), "SUCCEEDED": (5, ""),
}


def _steps(at: int, mark: str, recorded: bool) -> dict:
    """어디까지 왔는지 한 줄. at 번째 단계에 mark 를 붙이고, 앞은 끝남(✅), 뒤는 아직(⬜)이다. 녹음에서 온 회의만 받아쓰기 단계가 있다."""
    marks = ["✅"] * at + [mark] + ["⬜"] * len(_STEPS)
    steps = [f"{m} *{name}*" if n == at else f"{m} {name}" for n, (m, name) in enumerate(zip(marks, _STEPS))]
    return _section("  ›  ".join(steps[0 if recorded else 1:]))


def _where(run: dict, recorded: bool) -> dict:
    """이 실행이 어디까지 왔는지 한 줄."""
    #: 끝내지 못한 실행은 승인을 받았는지로 어느 단계에서 막혔는지 안다.
    return _steps(*(_AT.get(run["status"]) or (4 if run["decision"] else 2, "⚠️")), recorded)


# ── 접수 ──────────────────────────────────────────────


_NOTE = {
    "WAITING_APPROVAL": " 초안이 아래에 있습니다. 승인을 기다립니다.",
    "EXECUTING": " 등록하는 중입니다. 얼마나 됐는지는 아래 승인 메시지에 보입니다.",
    "COMPENSATING": " 등록하다 오류가 났습니다. 얼마나 되돌렸는지는 아래 승인 메시지에 보입니다.",
}


def intake_message(run: dict, file_name: str, utterances: list[dict], unread: int, recorded: bool = False, moving: list[dict] | None = None) -> list[dict]:
    """접수 메시지. recorded 는 녹음에서 온 회의인가, moving 은 봇이 일하는 동안 붙는 움직이는 줄(live)이다."""
    names = speakers(utterances)
    shown = ", ".join(names[:20]) + (f" 외 {len(names) - 20}명" if len(names) > 20 else "")
    text = f"*{esc(file_name)}* 을 받았습니다. 발화 {len(utterances)}개 · 말한 사람 {esc(shown)}"
    if unread:
        text += f"\n:warning: `이름: 발언` 모양이 아니어서 읽지 못한 줄이 {unread}개 있습니다. 그 내용은 초안에 들어가지 않습니다."
    if run["status"] == "RECEIVED":
        actions = [_button("open_accept", "접수", run["run_id"], style="primary"), _button("decline", "접수 안 함", run["run_id"])]
        return [_where(run, recorded), _section(text + "\n회의록을 만들까요?"), {"type": "actions", "elements": actions}]
    if run["approver"] is None:
        return only(text + "\n접수하지 않았습니다.")
    return [_where(run, recorded), _section(text + f"\n이 회의의 승인자: <@{run['approver']}>.{_NOTE.get(run['status'], '')}"), *(moving or [])]


def downloading(file_name: str, beat: int = 0, seconds: int = 0) -> list[dict]:
    """녹음을 내려받는 동안의 메시지. 다 받으면 같은 자리가 recording_message 로 바뀐다."""
    return [_steps(0, "⏳", True), _section(f"녹음 *{esc(file_name)}* 이 올라왔습니다."), *live("downloading", beat, seconds)]


def recording_message(run: dict, file_name: str, rec: dict, moving: list[dict] | None = None) -> list[dict]:
    """아직 받아쓰지 않은 녹음의 접수 메시지. 다 받아쓰면 같은 자리가 intake_message 로 바뀐다."""
    text = f"녹음 *{esc(file_name)}* 을 받았습니다."
    if run["status"] != "RECEIVED":
        return only(text + "\n접수하지 않았습니다.")
    actions = [_button("decline", "접수 안 함", run["run_id"])]
    if rec["state"] == "waiting":
        actions.insert(0, _button("transcribe", "받아쓰기 시작", run["run_id"], style="primary"))
        text += "\n받아쓸까요? [받아쓰기 시작] 을 누르면 녹음과 채널 참여자의 한글 이름이 바깥 전사 서비스로 나갑니다. 누르기 전에는 나가지 않습니다."
    elif rec["state"] == "failed":
        actions.insert(0, _button("transcribe", "다시 받아쓰기", run["run_id"], style="primary"))
        text += f"\n:warning: 받아쓰지 못했습니다. {esc(rec['reason'] or '')}."
    mark = {"waiting": "🙋", "failed": "⚠️"}.get(rec["state"], "⏳")
    return [_steps(0, mark, True), _section(text), *(moving or []), {"type": "actions", "elements": actions}]


def intake_modal(run_id: str, title: str, day: str, utterances: list[dict], people: list[dict], roles: dict[str, str], before: dict[str, str], voices: dict[str, str] | None = None) -> dict:
    """접수 창. people 은 채널 참여자, roles 와 before 는 지난 회의에서 이름마다 적은 역할과 고른 사람, voices 는 화자마다 목소리를 듣는 주소다."""
    names = speakers(utterances)
    #: 듣기 줄까지 넣으면 한 사람에 넷이고 나머지가 여덟이다. 창에 다 담기지 않으면 듣기 줄을 뺀다. 목소리는 스레드에서 들을 수 있다.
    if len(names) * 4 + 8 > MAX_MODAL_BLOCKS:
        voices = None
    blocks = [
        _section("전사본에서 말한 사람이 채널의 누구인지 골라 주세요. 칸을 누르고 `@이름` 이나 이름을 치면 찾아집니다.\n회의록과 할 일에는 *전사본의 이름* 을, `화자 1` 같은 번호면 *여기에서 정한 이름* 을 씁니다. 고른 Slack 사람은 알림을 보내는 데만 씁니다."),
        _input("title", "회의 제목", {**_text(title[:150]), "max_length": 150}, "회의한 날을 앞에 붙인 `2026-12-29 제목` 이 채널에 올리는 회의록 · Notion 회의록 · Drive 폴더의 이름이 됩니다."),
        _input("date", "회의한 날", {"type": "datepicker", "initial_date": day}, "“다음 주 목요일” 같은 기한을 이 날짜로 계산합니다."),
    ]
    by_id = {p["id"]: p for p in people}
    for n, name in enumerate(names):
        picked = guess(name, people, before.get(name))
        person = by_id.get(picked)
        if link := (voices or {}).get(name):
            #: 창 안에서 소리를 재생하는 블록은 Slack 에 없다. 주소가 달린 버튼은 창을 열어 둔 채 브라우저에서 그 파일을 연다.
            #: https://docs.slack.dev/reference/block-kit/block-elements/button-element
            blocks.append({**_section(f"🔊 *{name}* 의 목소리"), "accessory": _button("listen", "▶ 듣기", str(n), url=link)})
        blocks.append(_input(f"who:{n}", name, _search("이름으로 찾기", initial_option=_choice(picked, by_id) if picked else None), _who_hint(name, utterances, people, picked)))
        if is_label(name):
            blocks.append(_input(f"name:{n}", f"{name} 의 이름", _search("고르거나 새 이름 치기"), "회의록과 할 일에 이 이름으로 적습니다. 전에 등록한 이름은 목록에서 고르고, 처음이면 이름을 치고 `새 이름` 을 고릅니다. `ㅇㅁ` 처럼 자음만 쳐도 찾아집니다."))
        role = roles.get(name) or (person or {}).get("title", "")
        blocks.append(_input(f"role:{n}", f"{name} 의 역할", {**_text(role[:75]), "max_length": 75}, optional=True))
    spoke = [{"text": _plain(name[:75]), "value": str(n)} for n, name in enumerate(names)]
    outside = "한 줄에 한 명, 이름만 적습니다. 회사 밖 사람은 `이름 / 역할 / 외부` 로 적습니다."
    again = "전에 등록한 이름이 있으면 그 이름으로, 없으면 Slack 의 이름으로 적습니다."
    return _modal("accept", "회의 정보 확인", "접수", run_id, blocks + [
        _input("makers", "결정권자", {"type": "multi_static_select", "options": spoke}, "고르면 이 사람이 말한 것만 결정으로 싣습니다.", optional=True),
        _input("silent", "말하지 않은 참석자", _search("이름으로 찾기", many=True), again, optional=True),
        _input("silent_text", "말하지 않은 참석자 (채널에 없는 사람)", _text(multiline=True), outside, optional=True),
        _input("absent", "참석하지 않았지만 일을 받는 사람", _search("이름으로 찾기", many=True), again, optional=True),
        _input("absent_text", "참석하지 않았지만 일을 받는 사람 (채널에 없는 사람)", _text(multiline=True), outside, optional=True),
    ])


def _search(placeholder: str, many: bool = False, **extra) -> dict:
    """치는 대로 봇에게 물어 찾는 칸. 선택지는 who_options 와 name_options 가 준다."""
    #: min_query_length 를 0 으로 두어 치기 전에도 목록을 보인다 (기본값은 3글자).
    #: https://docs.slack.dev/reference/block-kit/block-elements/select-menu-element
    element = {"type": "multi_external_select" if many else "external_select", "placeholder": _plain(placeholder), "min_query_length": 0}
    return element | {k: v for k, v in extra.items() if v}


def _choice(value: str, by_id: dict[str, dict]) -> dict:
    """사람 하나의 선택지. 멤버 ID 는 값에만 있고 보이지 않는다."""
    p = by_id.get(value)
    if p is None:
        return {"text": _plain("회사 밖 사람 (외부)" if value == OUTSIDE else value), "value": value}
    other = f" ({p['name']})" if p["name"] != p["shown"] else ""
    title = f" · {p['title']}" if p["title"] else ""
    return {"text": _plain(f"@{p['shown']}{other}{title}"[:MAX_OPTION_TEXT]), "value": value}


def _registered(people: list[dict], known: dict[str, str | None]) -> list[dict]:
    """채널 참여자의 Slack 실명을, 그 사람으로 마지막에 등록한 이름으로 바꾼다. 등록한 적이 없으면 그대로다. known 은 store.known_names 다."""
    names: dict[str | None, str] = {}
    for name, who in known.items():
        names.setdefault(who, name)
    return [{**p, "name": names.get(p["id"], p["name"])} for p in people]


def who_options(block_id: str, query: str, people: list[dict], known: dict[str, str | None]) -> list[dict]:
    """검색 칸에 친 글자에 맞는 선택지. 100개까지 보낼 수 있다."""
    found = search(query, people)
    if not block_id.startswith("who:"):
        #: 이름을 정하는 칸이 따로 없는 두 칸이다. 회의록에 적힐 이름을 보이고, 그 이름으로도 Slack 의 이름으로도 찾는다.
        people = _registered(people, known)
        found = [*(first := search(query, people)), *(p for p in found if p["id"] not in {f["id"] for f in first})]
    by_id = {p["id"]: p for p in people}
    #: 말한 사람의 칸에는 채널에 없는 사람도 고를 수 있게 둘을 늘 뒤에 붙인다.
    rest = [OUTSIDE, NO_SLACK] if block_id.startswith("who:") else []
    return [_choice(v, by_id) for v in [p["id"] for p in found][:MAX_CHOICES - len(rest)] + rest]


def name_options(block_id: str, query: str, values: dict, known: dict[str, str | None], people: list[dict]) -> list[dict]:
    """"화자 1 의 이름" 칸의 선택지: 이 창에서 이미 정한 이름 → 전에 등록한 이름(최근 것부터) → 친 글자를 새 이름으로.

    known 은 store.known_names, values 는 지금 창에 골라 둔 값이다.
    """
    #: 창의 값이 이 요청에 함께 온다고 문서에 적혀 있지는 않다 (예시에만 빈 칸으로 있다). 오지 않으면 전에 등록한 이름만 보인다.
    now = {b: picked[0] for b in values if b.startswith(("name:", "who:")) and "v" in values[b] and (picked := _picked(values, b))}
    here = {name: now.get(b.replace("name:", "who:")) for b, name in now.items() if b.startswith("name:") and b != block_id}
    by_id, hits = {p["id"]: p for p in people}, {p["id"] for p in search(query, people)}
    #: 이름으로도, 그 이름에 이어진 Slack 사람으로도 찾는다.
    rows = [(name, who) for name, who in {**here, **{n: w for n, w in known.items() if n not in here}}.items() if place(query, name) >= 0 or who in hits]
    #: 이 화자의 Slack 사람을 이미 골랐으면 그 사람의 이름을 맨 앞에 둔다. 나머지의 순서는 그대로다.
    if (mine := now.get(block_id.replace("name:", "who:"))) in by_id:
        rows.sort(key=lambda row: row[1] != mine)
    options = []
    for name, who in rows[:MAX_CHOICES - 1]:
        note = f"@{by_id[who]['shown']}" if who in by_id else OUTSIDE if who == OUTSIDE else ""
        options.append({"text": _plain((f"{name} · {note}" if note else name)[:MAX_OPTION_TEXT]), "value": name[:150]})
    new = " ".join(unicodedata.normalize("NFC", query).split()).lstrip("@")[:MAX_NAME]
    #: 자음이나 모음만 있는 글자가 남아 있으면 찾는 중이거나 덜 친 것이라 이름으로 권하지 않는다.
    if new and new not in dict(rows) and not is_label(new) and not re.search("[ㄱ-ㅣ]", new):
        options.append({"text": _plain(f"새 이름: {new}"), "value": new})
    return options


def _who_hint(name: str, utterances: list[dict], people: list[dict], picked: str | None) -> str | None:
    """고르는 데 도움이 되는 말. "화자 1" 이면 무슨 말을 한 사람인지, 비슷한 사람이 있으면 누구인지."""
    if is_label(name):
        said = [u["text"] for u in utterances if u["speaker"] == name]
        return f"이렇게 말한 사람: “{_short(max(said[:10], key=len))}”"
    if picked:
        return None
    same, near = find(name, people)
    if len(same) > 1:
        return f"이름이 같은 사람이 {len(same)}명입니다. 직함을 보고 골라 주세요."
    return "비슷한 사람: " + ", ".join(f"@{p['shown']}" for p in (same + near)[:5]) if same + near else "채널에서 같은 이름을 찾지 못했습니다."


def _value(values: dict, block_id: str) -> str:
    return (values[block_id]["v"].get("value") or "").strip()


def _people(text: str) -> list[list[str]]:
    """`이름 / 역할 / 외부` 줄들을 [이름, 역할, 셋째 칸] 으로. 빠진 칸은 빈 글이다."""
    return [([part.strip() for part in line.split("/", 2)] + ["", ""])[:3] for line in text.splitlines() if line.strip()]


def _picked(values: dict, block_id: str) -> list[str]:
    """고르는 칸에서 고른 값들. 하나만 고르는 칸이면 0개나 1개다."""
    v = values[block_id]["v"]
    return [o["value"] for o in v.get("selected_options") or [v.get("selected_option")] if o]


def read_intake(values: dict, spoke: list[str], people: list[dict], known: dict[str, str | None]) -> tuple[dict, dict[str, str]]:
    """접수 창의 값을 (재료, 칸별 오류) 로 읽는다. 오류가 비어 있을 때만 재료를 쓴다.

    재료의 renamed 는 전사본의 이름 → 초안에서 부를 이름, links 는 전사본의 이름 → 고른 값이다.
    """
    errors: dict[str, str] = {}
    by_id = {p["id"]: p for p in people}
    chosen: dict[str, str] = {}
    #: 채널에서 고른 사람마다 처음 적은 이름. 한 사람이 두 이름으로 나뉘지 않게 한다.
    first: dict[str, str] = {}

    def settle(name: str, choice: str) -> str:
        #: 초안에서는 사람을 이름으로만 구별한다. 이름만 같은 다른 사람이면 직함이나 번호를 붙여 가른다.
        title = by_id.get(choice, {}).get("title", "")
        tries = [name, *([f"{name} ({title[:20]})"] if title else []), *(f"{name} {n}" for n in range(2, 200))]
        final = next(t for t in tries if chosen.get(t, choice) == choice)
        chosen[final] = choice
        return final

    makers, roles, renamed, links = _picked(values, "makers"), {}, {}, {}
    for n, name in enumerate(spoke):
        picked = _picked(values, f"who:{n}")
        if not picked or not (picked[0] in by_id or picked[0] in (OUTSIDE, NO_SLACK)):
            errors[f"who:{n}"] = "누구인지 골라 주세요. 채널에 없으면 `외부` 나 `Slack 을 쓰지 않음` 을 고릅니다."
            continue
        #: 이름의 기준은 전사본과 이 창에서 정한 것이다. Slack 에 등록된 이름으로 바꾸지 않는다 (D-072).
        said = next(iter(_picked(values, f"name:{n}")), "") if is_label(name) else name
        if not said or is_label(said):
            errors[f"name:{n}"] = "회의록에 적을 이름을 고르거나 새로 적어 주세요."
            continue
        person = by_id.get(picked[0])
        if person and first.setdefault(picked[0], said) != said:
            if is_label(name):
                errors[f"name:{n}"] = f"위에서 같은 사람을 `{first[picked[0]]}` 이라고 정했습니다. 같은 이름을 고르거나 다른 사람을 골라 주세요."
                continue
            said = first[picked[0]]
        final = settle(said, picked[0])
        role = _value(values, f"role:{n}") or (person or {}).get("title") or "참석자"
        if str(n) in makers and "결정권자" not in role:
            role += ", 결정권자"
        #: 한 사람이 "화자 2" 와 "화자 5" 로 나뉘었으면 같은 사람을 고르는 것으로 합쳐진다. 결정권자라고 적힌 역할이 앞선다.
        if "결정권자" not in roles.get(final, ""):
            roles[final] = role
        renamed[name] = final
        if not is_label(name):
            links[name] = picked[0]

    absent: list[str] = []
    registered = {p["id"]: p["name"] for p in _registered(people, known)}
    for block_id in ("silent", "absent"):
        for user in _picked(values, block_id):
            if user not in by_id:
                errors[block_id] = "찾을 수 없는 사람이 있습니다. 지우고 다시 골라 주세요."
            elif user in chosen.values():
                errors[block_id] = f"이미 다른 칸에서 고른 사람입니다: {by_id[user]['shown']}"
            else:
                name = settle(registered[user], user)
                if block_id == "silent":
                    roles[name] = by_id[user]["title"] or "참석자"
                else:
                    absent.append(name)
        for name, role, third in _people(_value(values, f"{block_id}_text")):
            if not name or third not in ("", OUTSIDE):
                errors[f"{block_id}_text"] = "한 줄에 한 명씩 `이름` 이나 `이름 / 역할 / 외부` 로 적어 주세요. 채널에 있는 사람은 위 칸에서 고릅니다."
            elif name in chosen:
                errors[f"{block_id}_text"] = f"이미 있는 이름입니다: {name}. 다른 사람이면 구분되게 적어 주세요."
            else:
                chosen[name] = third or NO_SLACK
                if block_id == "silent":
                    roles[name] = role or "참석자"
                else:
                    absent.append(name)

    attendees = [{"name": name, "role": role} for name, role in roles.items()]
    meeting = {"title": _value(values, "title"), "date": values["date"]["v"]["selected_date"], "meeting_type": "", "attendees": attendees}
    contacts = {name: choice for name, choice in chosen.items() if choice != NO_SLACK}
    return {"meeting": meeting, "absent_recipients": absent, "contacts": contacts, "links": links, "renamed": renamed}, errors


# ── 승인 ──────────────────────────────────────────────


def _packs(rows: list, most: int) -> list[list]:
    """줄들을 순서대로 most 묶음 이하로 나눈다. 보통은 한 묶음에 하나씩이다."""
    size = max(1, -(-len(rows) // most))
    return [rows[i:i + size] for i in range(0, len(rows), size)]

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


def _task_lines(items: list[dict]) -> list[dict]:
    """할 일마다 목록 한 줄과 근거 발화의 코드 블록. 확정되지 않은 일에는 표시를 붙인다."""
    lines = []
    for i in items:
        tail = " · 확인 필요" if i["status"] == "확인 필요" else ""
        lines.append(_list([_line(_t(i["task"], bold=True), _t(f" · 기한 {_day(i['due'])}{tail}"))]))
        #: 근거가 없는 할 일에는 블록을 만들지 않는다 (빈 글은 Slack 이 받지 않는다).
        if i["evidence"]:
            lines.append({"type": "rich_text_preformatted", "elements": [_t(i["evidence"][:200])]})
    return lines


_COUNTED = {
    "minutes": "Notion 회의록 {}건", "task": "할 일 {}건", "meeting": "공통 캘린더 회의 {}건", "due": "사람별 캘린더 {}건",
    "notice": "알림 {}명", "handover": "직접 전달 {}명", "unowned": "담당자 정할 일 {}건",
}


def _made(counts: dict[str, int]) -> str:
    """만들 것(승인 화면)이나 만든 것(끝 안내)을 한 줄로. 0 인 것은 적지 않는다."""
    return " · ".join(text.format(counts[kind]) for kind, text in _COUNTED.items() if counts.get(kind))


def _absent(draft: dict, review: dict) -> list[str]:
    """회의에 없었지만 일을 받는 사람."""
    #: 고치기 창에서 이름을 적어 더한 담당자는 접수 창의 불참 수신자 칸에 없다. 참석자가 아니면 모두 불참자다 (D-033).
    present = {a["name"] for a in review["meeting"]["attendees"]}
    return list(dict.fromkeys(review.get("absent_recipients", []) + [i["owner"] for i in draft["action_items"] if i["owner"] and i["owner"] not in present]))


def _decisions(draft: dict) -> list[dict]:
    if not draft["decisions"]:
        return []
    return [_rich(_line(_t(f"✅ 결정 {len(draft['decisions'])}건", bold=True)), _list([_line(_t(d["text"], bold=True)) for d in draft["decisions"]]))]


def _tasks(items: list[dict], review: dict, absent: list[str], members: frozenset[str] | set[str]) -> list[dict]:
    """사람마다 맡은 할 일. 참석자 명단 → 불참 수신자 → 담당자 없음의 순서이고, 맡은 일이 없는 사람은 적지 않는다."""
    contacts, people = review.get("contacts", {}), []
    for name in dict.fromkeys([a["name"] for a in review["meeting"]["attendees"]] + absent + [None]):
        if mine := [i for i in items if i["owner"] == name]:
            #: 접수할 때 적은 이름이 먼저고, 채널에 있는 사람이면 `@` 를 덧붙인다. `@` 만 두면 Slack 에 등록된 이름이 보인다.
            who = [_t(name, code=True)] if name else [_t("담당자 없음", bold=True)]
            if contacts.get(name) in members:
                who += [_t(" "), {"type": "user", "user_id": contacts[name]}]
            people.append([_line(*who, _t(f"{_tag(name, contacts, absent) if name else ''} · 할 일 {len(mine)}건")), *_task_lines(mine)])
    return [_rich(*(line for lines in pack for line in lines)) for pack in _packs(people, MAX_PEOPLE_BLOCKS)]


def _open_items(draft: dict) -> list[dict]:
    if not draft["open_items"]:
        return []
    return [_rich(_line(_t(f"미결 {len(draft['open_items'])}건", bold=True)), _list([_line(_t(o["text"])) for o in draft["open_items"]]))]


def minutes_message(run: dict, state: dict, link: str | None, thread: str, members: frozenset[str] | set[str] = frozenset()) -> tuple[str, list[dict]]:
    """채널에 올리는 회의록: 모두가 볼 결정 · 할 일 · 미결. (알림 창에 뜨는 글, 블록) 을 돌려준다. link 는 Notion 회의록, thread 는 승인한 스레드의 주소다."""
    meeting, draft = state["meeting"], state["draft"]
    where = " · ".join([f"회의한 날 {_day(meeting['date'])}", f"참석자 {len(meeting['attendees'])}명", *([f"<{link}|Notion 에서 보기>"] if link else []), f"<{thread}|스레드 보기>"])
    parts = [b for b in (_decisions(draft), _tasks(draft["action_items"], state, _absent(draft, state), members), _open_items(draft)) if b]
    return f"회의록이 등록됐습니다: {esc(folder_name(meeting))}", [
        {"type": "header", "text": _plain(folder_name(meeting)[:150])}, _section(where), {"type": "divider"},
        *([b for part in parts for b in part] or only("정한 것과 할 일이 없는 회의입니다.")),
        _foot(f"<@{run['approver']}> 님이 승인했습니다 · {_when(run)}. 틀린 것이 있으면 승인자에게 알려 주세요. 승인한 때의 내용이고, 그 뒤에 바뀐 것과 진행은 이 채널의 현황판에 있습니다."),
    ]


def _when(run: dict) -> str:
    return (run["decided_at"] or "")[:16].replace("T", " ")


def approval_message(
    run: dict, draft: dict, review: dict, counts: dict[str, int], members: frozenset[str] | set[str] = frozenset(),
    today: date | None = None, heard: bool = False, moving: list[dict] | None = None,
) -> list[dict]:
    """초안 전체와 버튼. run 의 상태가 승인 대기가 아니면 버튼 대신 결과를 적는다.

    counts 는 승인하면 만들 것의 수다 (registration.count). members 는 채널에 있는 사람의 멤버 ID 다.
    여기에 있는 사람만 @ 로 부르고, 나머지는 이름을 코드 모양으로 적는다. heard 는 녹음을 받아쓴 글로 만든 초안인가다.
    moving 은 봇이 일하는 동안 붙는 움직이는 줄(live)이다.
    """
    meeting, contacts = review["meeting"], review.get("contacts", {})
    items, changes = draft["action_items"], review.get("auto_changes") or []
    absent, waiting = _absent(draft, review), run["status"] == "WAITING_APPROVAL"
    firm = [i for i in items if i["status"] != "확인 필요"]
    weak = [(n, i) for n, i in enumerate(items) if i["status"] == "확인 필요"]
    away = sum(i["owner"] in absent for i in items)
    #: 기한은 메시지를 그리는 날과 견준다. [승인] 을 누르면 메시지를 다시 그리므로 며칠 뒤에 승인해도 그날의 수가 남는다.
    now = (today or date.today()).isoformat()
    late = sum(bool(i["due"]) and i["due"] < now for i in items)
    notices = [
        (len(weak), "확인 필요"), (len(changes), "자동으로 바꾼 것"), (away, "불참자에게 가는 일"),
        (review.get("unread_lines", 0), "읽지 못한 줄"), (late, "기한 지난 일"),
    ]
    #: 아래 둘은 막지 않고 알리기만 한다 (D-035 · D-040). 멤버 ID 를 적지 않은 참석자가 승인자일 수도 있어서 "참석하지 않았다" 고 단정하지 않는다.
    remarks = ["회의한 날이 미래입니다"] if meeting["date"] > now else []
    if run["approver"] not in [contacts.get(a["name"]) for a in meeting["attendees"]]:
        remarks.append("승인자의 멤버 ID 가 참석자 칸에 없습니다")
    notice = " · ".join([f"{label} {n}" for n, label in notices if n] + remarks) or "없음"
    plan = _made(counts)
    off = counts.get("task", 0) - counts.get("due", 0)

    #: 받아쓴 글은 "2월 5일" 을 다른 말로 적은 적이 있다 (docs/ACCOUNTS.md 6절). 근거도 같은 글에서 오므로 근거만 봐서는 틀린 줄 모른다.
    listened = "\n:studio_microphone: *녹음을 받아쓴 글로 만든 초안입니다.* 이름 · 날짜 · 숫자가 잘못 적혔을 수 있으니 기한과 담당자를 회의 기억과 견줘 주세요." if heard else ""
    blocks = [
        {"type": "header", "text": _plain(f"승인 요청 · {meeting['title']}"[:150])},
        _section(f"<@{run['approver']}> 님, 초안을 확인해 주세요.\n회의한 날 {meeting['date']} · 참석자 {len(meeting['attendees'])}명\n*주의해서 볼 것*: {notice}{listened}"),
        _foot("승인자는 이 초안을 등록할지 정합니다. 결정권자는 회의에서 무엇을 정했는지의 기준이 되는 사람입니다."),
    ]
    blocks += [*_decisions(draft), {"type": "divider"}, *_tasks(firm, review, absent, members), *_open_items(draft)]
    if weak or changes:
        blocks.append({"type": "divider"})
    if weak:
        ask = "하나씩 확인하고 체크해 주세요. *모두 체크해야 [승인] 됩니다.* 틀린 것은 [고쳐서 승인] 에서 고치거나 뺍니다." if waiting else "확인되지 않은 채로 남은 일입니다."
        blocks.append(_section(f"*⚠️ 확인이 필요한 일 {len(weak)}건*\n{ask}"))
        for pack in _packs(weak, MAX_CHECKS):
            room = 2900 // len(pack)
            text = "\n".join(_weak_line(i, contacts, members, absent, room) for _, i in pack)
            box = {"type": "checkboxes", "action_id": "check", "options": [{"text": _plain("확인했습니다"), "value": " ".join(str(n) for n, _ in pack)}]}
            blocks.append({**_section(text), "block_id": f"check:{pack[0][0]}", **({"accessory": box} if waiting else {})})
    if changes:
        rows = [_line(_t(c["task"], bold=True), _t(f": {c['reason']} "), _t(f"원래 값: {c['was']}", code=True)) for c in changes]
        blocks.append(_rich(_line(_t(f"자동으로 바꾼 것 {len(changes)}건", bold=True)), _list(rows)))

    if not waiting:
        edits = draft.get("edits")
        approved = f"고쳐서 승인했습니다 (고친 곳 {edits})" if edits else "승인했습니다"
        said = {"approve": approved, "reject": "거절했습니다"}.get(run["decision"], "끝났습니다")
        reason = f"\n사유: {esc(run['reason'])}" if run["reason"] else ""
        #: 버튼이 있던 자리에 바로 보여야 한 번 더 누르지 않는다. 일하는 동안에는 움직이는 줄이, 끝나면 끝났다는 말이 붙는다.
        end = "" if moving or run["decision"] != "approve" else "\n✅ 끝났습니다. 결과는 아래 글에 있습니다." if run["status"] == "SUCCEEDED" else "\n⚠️ 확인할 것이 있습니다. 아래 글을 봐 주세요."
        return [*blocks, _section(f"*<@{run['approver']}> 님이 {said}.* {_when(run)}{reason}{end}"), *(moving or [])]

    value = f"{run['run_id']}:{run['draft_version']}"
    confirm = {"title": _plain("이대로 승인할까요?"), "text": _plain(f"승인하면 만들 것: {plan}"), "confirm": _plain("승인"), "deny": _plain("더 보기")}
    actions = [_button("approve", "승인", value, style="primary", confirm=confirm)]
    #: 할 일이 없는 초안에도 낸다. 빠진 할 일을 더할 곳이 이 창뿐이다.
    if _edit_size(draft) <= MAX_MODAL_BLOCKS:
        actions.append(_button("open_edit", "고쳐서 승인", value))
    actions.append(_button("open_reject", "거절", value, style="danger"))
    #: 메시지 하나를 모두가 같이 봐서 사람마다 다른 버튼을 보일 수 없다. 누를 자격은 누른 뒤에 본다.
    mine = {"title": _plain("승인을 넘겨받을까요?"), "text": _plain("이 회의의 승인자가 나로 바뀝니다. 지금 승인자는 더 이상 승인하거나 거절할 수 없습니다."), "confirm": _plain("넘겨받기"), "deny": _plain("닫기")}
    actions.append(_button("take_over", "승인 넘겨받기", value, confirm=mine))
    note = f"\n담당자나 기한이 없는 {off}건은 캘린더에 넣지 않습니다." if off else ""
    return [*blocks, _section(f"*승인하면 만들 것*: {plan}{note}"), {"type": "actions", "elements": actions}]


def _weak_line(item: dict, contacts: dict[str, str], members: frozenset[str] | set[str], absent: list[str], room: int) -> str:
    """확인이 필요한 일 하나를 room 글자 안에 담는다. 체크박스를 붙이려면 section 이어야 해서 여기만 mrkdwn 이고, 그래서 esc 를 지난다."""
    def flat(text: str) -> str:
        return " ".join(esc(text).split()).replace("`", "'")

    owner = item["owner"]
    who = f"`{flat(owner)}`" + (f" <@{contacts[owner]}>" if contacts.get(owner) in members else "") if owner else "없음"
    tail = f"\n담당 {who}{_tag(owner, contacts, absent) if owner else ''} · 기한 {_day(item['due'])}"
    if item["evidence"]:
        tail += f"\n```{flat(item['evidence'][:min(200, room // 10)])}```"
    return f"*{flat(item['task'])[:room - len(tail) - 2]}*{tail}"


def read_checks(state: dict | None, draft: dict) -> tuple[dict, int]:
    """승인 메시지의 체크를 (체크한 일을 '확정' 으로 바꾼 초안, 아직 체크하지 않은 수) 로 읽는다."""
    checked = {
        int(n) for block in ((state or {}).get("values") or {}).values() if "check" in block
        for option in block["check"].get("selected_options") or [] for n in option["value"].split()
    }
    items = [{**i, "status": "확정"} if n in checked else i for n, i in enumerate(draft["action_items"])]
    return {**draft, "action_items": items}, sum(i["status"] == "확인 필요" for i in items)


def reject_modal(metadata: str) -> dict:
    return _modal("reject", "거절", "거절", metadata, [_input("reason", "거절하는 까닭", _text(multiline=True))])


def _edit_size(draft: dict) -> int:
    """고치기 창의 블록 수: 머리말과 더하기 칸 6개, 할 일마다 5개, 결정과 미결은 10개마다 하나."""
    return 6 + 5 * len(draft["action_items"]) + sum(-(-len(draft[kind]) // MAX_OPTIONS) for kind in _KEPT)


def _item_inputs(n: int | str, label: str, item: dict, options: list[dict]) -> list[dict]:
    """할 일 하나의 칸 넷. n 은 초안에서의 순서이고, 더하는 할 일은 "new" 다."""
    return [
        _input(f"task:{n}", label, _text(item["task"], multiline=True), optional=n == "new"),
        *_who_when(n, item, options),
    ]


def _who_when(n: int | str, item: dict, options: list[dict]) -> list[dict]:
    """담당자와 기한의 칸 셋. 승인 전의 고치기 창과 등록한 뒤의 고치기 창이 함께 쓴다."""
    owner = next((o for o in options if o["value"] == item["owner"]), options[0])
    due = {"type": "datepicker", **({"initial_date": item["due"]} if item["due"] else {})}
    return [
        _input(f"owner:{n}", "담당자", {"type": "static_select", "options": options, "initial_option": owner}),
        _input(f"other:{n}", "명단에 없는 담당자", {**_text(), "max_length": 75}, "적으면 위에서 고른 사람 대신 이 이름으로 하고, 직접 전달 목록에 넣습니다.", optional=True),
        _input(f"due:{n}", "기한", due, optional=True),
    ]


def _owners(review: dict, *more: str | None) -> list[dict]:
    """담당자 칸의 선택지: 없음 → 참석자 → 불참 수신자 → more(명단에 없는 지금 담당자)."""
    names = [a["name"] for a in review["meeting"]["attendees"]] + review.get("absent_recipients", [])
    names += [n for n in more if n and n not in names]
    return [{"text": _plain("담당자 없음"), "value": _NOBODY}] + [{"text": _plain(n[:75]), "value": n[:150]} for n in names]


def edit_modal(metadata: str, draft: dict, review: dict) -> dict:
    """할 일을 고치거나 빼거나 한 건 더하고, 결정과 미결을 빼는 창."""
    options = _owners(review)
    firm = {"text": _plain("확정된 일입니다 (끄면 ‘확인 필요’)"), "value": "firm"}
    drop = {"text": _plain("등록하지 않습니다"), "value": "drop"}
    blocks = [_section("고친 내용으로 바로 승인합니다.")]
    for n, item in enumerate(draft["action_items"]):
        flags = {"type": "checkboxes", "options": [firm, drop], **({"initial_options": [firm]} if item["status"] == "확정" else {})}
        blocks += [*_item_inputs(n, f"할 일 {n + 1}", item, options), _input(f"flags:{n}", "표시", flags, optional=True)]
    for kind, label in _KEPT.items():
        #: 선택지의 글은 75자까지다. 잘려 보여도 저장된 글은 그대로이고, 전체 글은 승인 메시지에 있다.
        rows = [{"text": _plain(note["text"] if len(note["text"]) <= 75 else note["text"][:74] + "…"), "value": str(n)} for n, note in enumerate(draft[kind])]
        for i in range(0, len(rows), MAX_OPTIONS):
            some = rows[i:i + MAX_OPTIONS]
            blocks.append(_input(f"{kind}:{i}", label, {"type": "checkboxes", "options": some, "initial_options": some}, "끄면 회의록에 싣지 않습니다.", optional=True))
    blocks.append(_section("*빠진 할 일 더하기*\n한 건을 더할 수 있습니다. 비워 두면 더하지 않습니다."))
    blocks += _item_inputs("new", "할 일", {"task": "", "owner": None, "due": None}, options)
    return _modal("edit", "고쳐서 승인", "이대로 승인", metadata, blocks)


def _read_item(values: dict, n: int | str, meeting_date: str, errors: dict[str, str]) -> dict:
    """할 일 하나의 칸들을 읽는다."""
    return {"task": _value(values, f"task:{n}"), **_read_who_when(values, n, meeting_date, errors)}


def _read_who_when(values: dict, n: int | str, meeting_date: str, errors: dict[str, str]) -> dict:
    """담당자와 기한을 읽는다. 기한이 회의한 날보다 앞서면 errors 에 적는다."""
    owner, due = values[f"owner:{n}"]["v"]["selected_option"]["value"], values[f"due:{n}"]["v"]["selected_date"]
    if due and date.fromisoformat(due) < date.fromisoformat(meeting_date):
        errors[f"due:{n}"] = f"회의한 날({meeting_date})보다 앞설 수 없습니다."
    #: 이름을 적었으면 고른 사람보다 앞선다. 명단에 있는 이름을 적었으면 저절로 그 사람이 된다 (사람은 이름으로만 구별한다).
    return {"owner": _value(values, f"other:{n}") or (None if owner == _NOBODY else owner), "due": due}


def read_edit(values: dict, draft: dict, meeting_date: str) -> tuple[dict, dict[str, str]]:
    """고치기 창의 값을 (고친 초안, 칸별 오류) 로 읽는다. 고친 곳이 있으면 그 수를 초안의 edits 에 적는다."""
    items, errors, edits = [], {}, 0
    for n, item in enumerate(draft["action_items"]):
        flags = {o["value"] for o in values[f"flags:{n}"]["v"]["selected_options"]}
        if "drop" in flags:
            edits += 1
            continue
        new = {**item, **_read_item(values, n, meeting_date, errors), "status": "확정" if "firm" in flags else "확인 필요"}
        if not new["task"]:
            errors[f"task:{n}"] = "내용을 적어 주세요. 등록하지 않으려면 아래에서 ‘등록하지 않습니다’ 를 고르세요."
        #: ‘확정’ 을 켠 것은 승인 메시지의 체크와 같은 뜻이라 고친 것으로 세지 않는다. 끈 것은 센다.
        edits += any(new[k] != item[k] for k in ("task", "owner", "due")) or (item["status"], new["status"]) == ("확정", "확인 필요")
        items.append(new)

    added = _read_item(values, "new", meeting_date, errors)
    if added["task"]:
        #: 근거 발화가 있을 자리에 이 말을 넣는다. 승인 메시지 · Notion · 캘린더 · DM 이 모두 근거를 보이므로 어디서나 AI 가 뽑은 일과 구별된다.
        items.append({**added, "status": "확정", "evidence": ADDED})
        edits += 1
    elif added["owner"] or added["due"]:
        errors["task:new"] = "더할 할 일의 내용을 적어 주세요. 더하지 않으려면 아래의 담당자와 기한도 비워 주세요."

    kept = {}
    for kind in _KEPT:
        on = {int(o["value"]) for block_id, v in values.items() if block_id.startswith(f"{kind}:") for o in v["v"]["selected_options"]}
        kept[kind] = [note for n, note in enumerate(draft[kind]) if n in on]
        edits += len(draft[kind]) - len(kept[kind])
    return {**draft, "action_items": items, **kept, **({"edits": edits} if edits else {})}, errors


# ── 등록한 뒤 ──────────────────────────────────────────


def pick_modal(run_id: str, items: list[dict]) -> dict:
    """등록한 할 일 가운데 고칠 것 하나를 고르는 창."""
    #: 선택지는 100개까지다 (docs.slack.dev/reference/block-kit/block-elements/select-menu-element).
    options = [{"text": _plain(_short(("[취소됨] " if i.get("cancelled") else "") + i["task"])), "value": i["key"]} for i in items[:100]]
    return _modal("pick", "할 일 고치기", "다음", run_id, [_input("item", "고칠 할 일", {"type": "static_select", "options": options}, "끝난 일은 여기에 없습니다. 고치려면 먼저 완료 체크를 끕니다.")])


def change_modal(metadata: str, item: dict, review: dict) -> dict:
    """등록한 할 일 하나의 담당자 · 기한을 바꾸거나 취소하는 창."""
    cancel = {"text": _plain("이 할 일을 취소합니다"), "value": "cancel"}
    flags = {"type": "checkboxes", "options": [cancel], **({"initial_options": [cancel]} if item.get("cancelled") else {})}
    return _modal("change", "할 일 고치기", "저장", metadata, [
        _rich(_line(_t(item["task"], bold=True))),
        *_who_when("now", item, _owners(review, item["owner"])),
        _input("flags", "취소", flags, "하지 않기로 했거나 잘못 등록된 일입니다. 나중에 이 창에서 체크를 끄면 되살아납니다.", optional=True),
        _foot("저장하면 담당자의 DM · 현황판 · Notion · 캘린더가 함께 바뀌고, 바뀐 사람에게 새 DM 이 갑니다."),
    ])


def read_change(values: dict, meeting_date: str) -> tuple[dict, dict[str, str]]:
    """고치기 창의 값을 (담당자 · 기한 · 취소, 칸별 오류) 로 읽는다."""
    errors: dict[str, str] = {}
    return {**_read_who_when(values, "now", meeting_date, errors), "cancelled": bool(values["flags"]["v"]["selected_options"])}, errors


def _by_due(items: list[dict]) -> list[dict]:
    """기한이 빠른 것부터. 기한이 없는 것은 맨 뒤."""
    return sorted(items, key=lambda i: i["due"] or "9999")


def _dm_top(title: str, data: dict, link: str, summary: str) -> list[dict]:
    """두 DM 의 머리: 제목 → 어느 회의인지와 회의록 → 한 줄 요약."""
    meeting = data["meeting"]
    where = f"회의한 날 {_day(meeting['date'])} · <{link}|회의록 보기>"
    return [{"type": "header", "text": _plain(f"{title} · {meeting['title']}"[:150])}, _section(f"{where}\n{summary}"), {"type": "divider"}]


def _foot(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def _short(text: str) -> str:
    """체크박스 한 칸에 들어갈 길이로."""
    text = " ".join(text.split())
    return text if len(text) <= MAX_OPTION_TEXT else text[:MAX_OPTION_TEXT - 1] + "…"


def _is_done(item: dict, checks: dict[str, dict]) -> bool:
    return bool(checks.get(item["key"], {}).get("done"))


def _box(item: dict, checks: dict[str, dict]) -> dict:
    """할 일 하나의 체크박스. 끝난 일은 켜진 채로, 언제 끝났는지와 함께 보인다."""
    parts = [item["whose"]] if "whose" in item else []
    #: first 는 승인할 때의 값이다. 고친 할 일에만 있다 (registration.revised).
    first = item.get("first")
    if first and item["owner"] and item["owner"] != first["owner"]:
        parts.append("담당자 바뀜")
    parts.append(f"기한 {_day(item['due'])}" + (f" (처음 {first['due'] or '없음'})" if first and item["due"] != first["due"] else ""))
    if item["status"] == "확인 필요":
        parts.append("확인 필요")
    done = _is_done(item, checks)
    if done:
        parts.insert(0, f"✅ {checks[item['key']]['checked_at'][5:10]} 완료")
    #: 글자 모양(mrkdwn)이 아니라 plain_text 로 싣는다. 할 일의 글에 `<!channel>` 이 있어도 아무도 부르지 않는다.
    option = {"text": _plain(_short(item["task"])), "description": _plain(_short(" · ".join(parts))), "value": item["key"]}
    #: action_id 에 항목 키를 싣는다. 체크를 끈 요청에는 선택된 칸이 하나도 없어서 value 만으로는 무엇을 껐는지 알 수 없다.
    return {"type": "checkboxes", "action_id": f"done:{item['key']}", "options": [option], **({"initial_options": [option]} if done else {})}


def _boxes(items: list[dict], checks: dict[str, dict], full: bool) -> list[dict]:
    """할 일마다 체크박스 한 칸과 근거 발화. full 이 아니면 근거를 빼고 한 블록에 여럿 담는다. 이제 이 사람의 일이 아닌 것(gone)은 맨 아래에 줄을 그어 보인다."""
    blocks, gone = [], [i for i in items if "gone" in i]
    items = _mine(items)
    #: 메시지를 고칠 때는 block_id 를 새로 써야 한다 (docs.slack.dev/reference/block-kit/blocks/actions-block).
    #: 그대로 두면 화면에 남은 옛 체크가 계속 보일 수 있다. 그래서 이 회의에서 마지막으로 누른 체크의 번호를 붙인다.
    last = max((c["check_id"] for c in checks.values()), default=0)
    for pack in _chunks(items, 1 if full else MAX_ELEMENTS):
        blocks.append({"type": "actions", "block_id": f"done:{pack[0]['key']}:{last}", "elements": [_box(i, checks) for i in pack]})
        if full:
            [item] = pack
            whole = [_line(_t(item["task"], bold=True))] if _short(item["task"]).endswith("…") else []
            quote = [{"type": "rich_text_preformatted", "elements": [_t(item["evidence"][:200])]}] if item["evidence"] and not _is_done(item, checks) else []
            if whole or quote:
                blocks.append(_rich(*whole, *quote))
    return blocks + ([_struck(gone)] if gone else [])


def _mine(items: list[dict]) -> list[dict]:
    """받는 사람이 지금 체크하는 일만."""
    return [i for i in items if "gone" not in i]


def _struck(items: list[dict]) -> dict:
    return _rich(_list([_line(_t(_short(i["task"]), strike=True), _t(f" · {i['gone']}")) for i in items]))


def _chunks(rows: list, size: int) -> list[list]:
    return [rows[i:i + size] for i in range(0, len(rows), size)]


def _fit(draw: Callable[[bool], list[dict]]) -> list[dict]:
    """근거까지 그려 보고, 메시지 하나에 담기지 않으면 근거를 뺀다."""
    blocks = draw(True)
    return blocks if len(blocks) <= MAX_MESSAGE_BLOCKS else draw(False)


def _changer(run_id: str, items: list[dict], checks: dict[str, dict]) -> list[dict]:
    """승인자의 DM 맨 아래에 붙는 [고치기]. 고칠 수 있는 일이 하나도 없으면 붙이지 않는다."""
    if all(_is_done(i, checks) for i in items):
        return []
    return [{**_section("담당자나 기한을 바꾸거나 할 일을 취소할 수 있습니다."), "accessory": _button("open_change", "고치기", run_id)}]


def _code(name: str) -> str:
    """이름을 코드 모양으로. 이름에 든 글이 `@` 나 링크로 바뀌지 않는다."""
    return f"`{esc(name).replace('`', chr(39))}`"


def _so_far(items: list[dict], checks: dict[str, dict]) -> str:
    done = sum(_is_done(i, checks) for i in items)
    return f"\n{len(items)}건 가운데 {done}건 완료" if done else ""


_HOW = "끝난 일은 체크해 주세요. 잘못 눌렀으면 체크를 끄면 됩니다."


def notice_message(data: dict, link: str, checks: dict[str, dict]) -> tuple[str, list[dict]]:
    """담당자에게 가는 DM: 내 할 일. (알림 창에 뜨는 글, 블록) 을 돌려준다. checks 는 할 일마다 마지막 체크다 (store.checks)."""
    [person] = data["people"]
    every = _by_due(person["items"])
    items = _mine(every)
    left = [i for i in items if not _is_done(i, checks)]
    text = f"{esc(data['meeting']['title'])}: 맡은 일이 {len(items)}건 있습니다."
    summary = f"*가장 빠른 기한*: {_day(left[0]['due'])}" if left else "*모두 끝냈습니다.*" if items else "*지금 맡은 일이 없습니다.*"
    summary += _so_far(items, checks) + ("\n회의에 참석하지 않았지만 배정된 일입니다." if person["absent"] else "")
    top = _dm_top(f"내 할 일 {len(items)}건", data, link, summary)
    foot = _foot(f"{_HOW}\n<@{data['approver']}> 님이 승인했습니다. 틀린 것이 있으면 알려 주세요. 이 DM 의 답장은 봇이 읽지 않습니다.")
    #: 승인자가 맡은 일만 있는 회의는 이 DM 한 통이 전부라 [고치기] 도 여기에 둔다.
    change = _changer(every[0]["key"].split(":")[0], every, checks) if person["contact"] == data["approver"] else []
    return text, _fit(lambda full: [*top, *_boxes(every, checks, full), *change, foot])


def handover_message(data: dict, link: str, checks: dict[str, dict]) -> tuple[str, list[dict]]:
    """승인자에게 가는 DM: 승인한 뒤에 할 일. 내가 맡은 일 → 직접 전할 사람 → 담당자를 정할 일 → 본인이 체크하는 사람의 진행 → 취소한 일. 없는 칸은 적지 않는다."""
    mine, unowned = _by_due([i for p in data["mine"] for i in p["items"]]), _by_due(data["unowned"])
    #: 급한 사람부터 전하도록 가장 빠른 기한의 순서로 놓는다.
    people = sorted(data["people"], key=lambda p: _by_due(p["items"])[0]["due"] or "9999")
    to_check = [*mine, *(i for p in people for i in p["items"]), *unowned]
    everything = [*to_check, *(i for p in data.get("team", []) for i in p["items"])]

    def why(p: dict) -> str:
        return ("외부" if p["contact"] == OUTSIDE else "Slack 을 쓰지 않음") + (" · 회의에 없었음" if p["absent"] else "")

    def told(full: bool) -> list[dict]:
        if not full:
            #: 사람마다 머리 줄을 두면 한 메시지에 담기지 않는다. 누구의 일인지를 체크박스 아래 작은 글씨로 옮긴다.
            return _boxes([{**i, "whose": f"{p['name']} · {why(p)}"} for p in people for i in _by_due(p["items"])], checks, full)
        heads = [_rich(_line(_t(p["name"], code=True), _t(f" · {why(p)} · 할 일 {len(p['items'])}건"))) for p in people]
        return [b for head, p in zip(heads, people) for b in (head, *_boxes(_by_due(p["items"]), checks, full))]

    team = data.get("team", [])

    def progress(p: dict) -> dict:
        """본인이 체크하는 사람 하나: 얼마나 끝났고 무엇이 남았나. 남은 일이 있으면 [다시 알리기] 를 붙인다."""
        left = [i for i in _by_due(p["items"]) if not _is_done(i, checks)]
        head = f"{_code(p['name'])} · {len(p['items'])}건 가운데 {len(p['items']) - len(left)}건 완료"
        if when := data.get("nudged", {}).get(p["contact"]):
            head += f" · {when[5:16].replace('T', ' ')} 에 다시 알림"
        rows = [f"• {esc(_short(i['task']))} · 기한 {_day(i['due'])}{' (바뀜)' if 'first' in i else ''}" for i in left[:MAX_LEFT]] + ([f"• 외 {len(left) - MAX_LEFT}건"] if len(left) > MAX_LEFT else [])
        block = _section("\n".join([head, *rows]))
        if not left:
            return block
        #: value 는 이 사람의 할 일 하나의 항목 키다. 어느 회의의 누구인지를 이것으로 안다. 확인 창 없이 바로 간다. 잘못 눌러도 DM 한 통이고 하루에 한 번뿐이다.
        return {**block, "accessory": _button("nudge", "다시 알리기", p["items"][0]["key"])}

    def follow(full: bool) -> list[dict]:
        more = [_foot(f"외 {len(team) - MAX_TEAM}명은 채널의 현황판에서 봅니다.")] if len(team) > MAX_TEAM else []
        return [progress(p) for p in team[:MAX_TEAM]] + more

    parts = [(f"📌 내가 맡은 일 {len(mine)}건", "", lambda full: _boxes(mine, checks, full))] if mine else []
    if people:
        parts.append((f"📣 직접 전해 주세요 {len(people)}명", "\n시스템이 알리지 않는 사람들입니다. 전한 뒤 진행을 확인하고, 끝나면 대신 체크해 주세요.", told))
    if unowned:
        parts.append((f"🙋 담당자를 정해 주세요 {len(unowned)}건", "\n맡은 사람이 없어 아무에게도 알리지 않았습니다.", lambda full: _boxes(unowned, checks, full)))
    if team:
        parts.append((f"👀 팀 진행 확인 {len(team)}명", "\n각자 받은 DM 에서 체크하고, 체크하면 여기에 나타납니다. [다시 알리기] 를 누르면 남은 일이 바로 DM 으로 갑니다. 모든 회의를 합친 현황은 위의 홈 탭에 있습니다.", follow))
    if cancelled := [{**i, "gone": f"담당자 {i['owner'] or '없음'}"} for i in data.get("cancelled", [])]:
        parts.append((f"🚫 취소한 일 {len(cancelled)}건", "", lambda full: [_struck(cancelled)]))
    change = _changer((everything + cancelled)[0]["key"].split(":")[0], everything + cancelled, checks)
    text = f"{esc(data['meeting']['title'])}: 승인한 뒤 할 일이 있습니다."
    top = _dm_top("승인한 뒤 할 일", data, link, " · ".join(title for title, _, _ in parts) + _so_far(everything, checks))
    foot = _foot(f"{_HOW if to_check else ''} 이 메시지는 승인자에게만 갑니다.".strip())

    def draw(full: bool) -> list[dict]:
        blocks = [b for title, note, body in parts for b in (_section(f"*{title}*{note}"), *body(full), {"type": "divider"})]
        return [*top, *blocks[:-1], *change, foot]

    return text, _fit(draw)


def reminder_message(data: dict, links: list[str], checks: dict[str, dict]) -> tuple[str, list[dict]]:
    """열린 일을 다시 알리는 DM. 체크박스는 처음 DM 의 것과 같은 할 일을 가리켜서 어느 쪽에서 체크해도 된다."""
    mine = [i for g in data["meetings"] for i in _mine(g["items"])]
    left = [i for i in mine if not _is_done(i, checks)]
    why = f"<@{data['asked_by']}> 님이 {'할 일을 고쳤습니다' if data.get('changed') else '다시 알렸습니다'}." if data["asked_by"] else f"알린 지 {data['days']}일이 지나 다시 보냅니다. 오래된 메시지는 Slack 에서 보이지 않게 될 수 있습니다."

    def draw(full: bool) -> list[dict]:
        groups = [
            [_section(f"*{esc(g['meeting']['title'])}* · 회의한 날 {_day(g['meeting']['date'])} · <{link}|회의록 보기>"), *_boxes(_by_due(g["items"]), checks, full)]
            for g, link in zip(data["meetings"], links)
        ]
        return [b for group in groups for b in group]

    title = "할 일이 바뀌었습니다" if data.get("changed") else f"아직 열려 있는 일 {len(left)}건" if left else "모두 끝냈습니다" if mine else "지금 맡은 일이 없습니다"
    top = [{"type": "header", "text": _plain(title)}, _section(why), {"type": "divider"}]
    foot = _foot((f"{_HOW} 전에 받은 메시지에서 체크해도 됩니다. " if mine else "") + "이 DM 의 답장은 봇이 읽지 않습니다.")
    return "할 일이 바뀌었습니다." if data.get("changed") else f"아직 열려 있는 일이 {len(left)}건 있습니다.", _fit(lambda full: [*top, *draw(full), foot])


def _remains(remains: list[tuple[str, str | None]], link_of: Callable[[str], str | None]) -> str:
    """남아 있을 수 있는 것을 종류마다 한 줄로. 할 일의 글은 싣지 않고 링크만 단다."""
    lines = []
    for label in dict.fromkeys(name for name, _ in remains):
        links = [link_of(i) if i else None for name, i in remains if name == label]
        #: 할 일이 많아도 Slack 의 글자 수 한도를 넘지 않게 링크는 열 개까지만 단다.
        opened = " ".join(f"<{url}|열기>" for url in links[:10] if url)
        lines.append(f"• {label} {len(links)}건 {opened}".rstrip())
    return "\n남아 있을 수 있는 것:\n" + "\n".join(lines) if lines else ""


def closing(
    run: dict, result: dict | None = None, link: str | None = None, archived: bool = False,
    link_of: Callable[[str], str | None] = lambda page_id: None, unfiled: str | None = None, shared: str | None = None,
) -> str:
    """끝난 실행을 접수 스레드에 알리는 말. result 는 승인한 실행의 결과다 (registration.outcome).

    archived 는 원본을 Drive 에 보관했는가, link_of 는 Notion ID 를 주소로 바꾸는 함수, unfiled 는 전사본과 회의록을 Drive 에 넣지 못한 까닭이다.
    shared 는 채널에 올린 회의록의 주소다. 올릴 회의가 아니면 None, 올렸는지 확인하지 못했으면 빈 글이다.
    """
    reason = f"\n사유: {esc(run['reason'])}" if run["reason"] else ""
    if result is None:
        #: 등록하지 않았어도 보관본은 남는다. 지우는 것은 사람이 정한다.
        kept = " 올린 파일의 보관본은 Drive 에 남아 있습니다." if archived else ""
        return _CLOSING[run["status"]] + kept + reason
    call = f"<@{run['approver']}> 님, "
    made = _made(result["counts"])
    links = " · ".join(f"<{url}|{name}>" for url, name in ((link, "회의록 보기"), (shared, "채널에 올린 글")) if url)
    minutes = f"\n{links}" if links else ""
    if shared == "":
        minutes += "\n:warning: 회의록을 채널에 올렸는지 확인하지 못했습니다. 채널에 없으면 직접 전해 주세요. 등록은 그대로입니다."
    if unfiled:
        minutes += f"\n:warning: 전사본과 회의록을 Drive 에 넣지 못했습니다 ({esc(unfiled)}). 등록은 그대로입니다."
    if run["status"] == "FAILED":
        return call + _NOT_REGISTERED + reason
    if run["status"] == "SUCCEEDED" and not result["dry"]:
        off = f"\n담당자나 기한이 없는 {result['off_calendar']}건은 캘린더에 없습니다." if result["off_calendar"] else ""
        return f"{call}등록했습니다. {made}{off}{minutes}"
    if result["untold"]:
        #: 등록은 다 됐고 알림만 확인되지 않았다. 다시 보내면 두 번 갈 수 있어 사람에게 넘긴다 (D-045).
        return f"{call}등록은 끝났지만 알림이 갔는지 확인하지 못했습니다: {esc(', '.join(result['untold']))}. 직접 전해 주세요.{minutes}{reason}"
    left = f"\n확인된 것: {made}" if made and not result["dry"] else ""
    return f"{call}{_CLOSING[run['status']]}{left}{minutes}{_remains(result['remains'], link_of)}{reason}"


# ── 홈 탭 ─────────────────────────────────────────────


def percent(squares: str) -> int:
    """끝난 일이 몇 퍼센트인가."""
    #: 나머지는 버린다. 반올림하면 200건 가운데 199건을 끝냈을 때 100% 로 보인다.
    return squares.count(DONE) * 100 // len(squares)


def _progress(squares: str) -> str:
    """현황 한 줄과, 그 아래에 네모와 완료율."""
    late = squares.count(LATE)
    line = f"*{len(squares)}건 중 {squares.count(DONE)}건 완료*" + (f" · 기한 지남 {late}건" if late else "")
    #: 네모 뒤에 완료율을 붙인다 (현황판의 "진행" 칸과 같은 모양). 회색 네모만 한 줄에 남으면 그림이 깨진 것처럼 보인다.
    #: 네모가 아주 많으면 그리지 않는다. 글 한 덩이는 3,000자까지이고, Slack 이 네모 하나를 스무 글자 남짓한 이름(:large_green_square:)으로 셀 수도 있다.
    bar = "".join(s * squares.count(s) for s in SQUARES) + " " if len(squares) <= MAX_SQUARES else ""
    return f"{line}\n{bar}{percent(squares)}%"


def home(people: list[dict], waiting: dict[str, list[str]], told: dict[str, dict], user: str, at: str, moving: list[dict] | None = None, said: str = "") -> list[dict]:
    """승인자가 보는 홈 탭: 전체 현황과 [모두에게 알리기] → 사람마다 현황과 [알리기].

    people 은 board.people, waiting 은 지금 알릴 수 있는 사람(followup.to_urge), told 는 오늘 이미 알린 할 일(followup.told_today)이다.
    user 는 이 화면을 보는 승인자, at 은 읽은 시각, moving 은 알리는 동안의 움직이는 줄(live), said 는 알린 결과다.
    """
    top = [{"type": "header", "text": _plain("할 일 현황")}, *(moving or []), *(only(said) if said else [])]
    foot = _foot(f"{at} 에 읽은 현황입니다. 이 탭을 다시 열면 새로 읽습니다.")
    if not people:
        return [*top, *only("할 일이 없습니다. 회의를 등록하면 사람마다 몇 건 중 몇 건을 끝냈는지 여기에 나타납니다."), foot]

    def person(p: dict) -> dict:
        where = f" <@{p['contact']}>" if p["member"] else f" · {OUTSIDE if p['contact'] == OUTSIDE else NO_SLACK}"
        who = _code(" / ".join(p["names"])) + where if p["names"] else "담당자 없음"
        more = len(p["left"]) - 3
        #: 할 일 앞에는 네모를 두지 않는다. 바로 위의 진행 네모와 위아래로 붙어 한 덩어리로 보인다.
        rows = [f"• {esc(_short(t['task']))} · 기한 {_day(t['due'])}" + (" · *지남*" if t["square"] == LATE else "") for t in p["left"][:3]] + ([f"외 {more}건"] if more > 0 else [])
        block = _section("\n".join([f"{who} · {_progress(p['squares'])}", *rows, *state(p)]))
        #: 알리는 동안에는 버튼을 치운다. 남아 있으면 가고 있는 것을 또 누르게 된다.
        return {**block, "accessory": _button("urge", "알리기", p["contact"])} if p["contact"] in waiting and not moving else block

    def state(p: dict) -> list[str]:
        """버튼이 없는 까닭이나, 오늘 이미 알린 시각."""
        if not p["left"]:
            return ["✅ 모두 끝냈습니다."]
        if p["contact"] == user:
            return ["내가 맡은 일입니다. 위의 메시지 탭에서 체크해 주세요."]
        if not p["names"]:
            return ["🙋 담당자를 정해 주세요. 그 회의의 승인자가 받은 메시지의 [고치기] 에서 정합니다."]
        if sent := [told[t["key"]] for t in p["left"] if t["key"] in told]:
            when = max(r["sent_at"] for r in sent)[11:16]
            if all(r["state"] == "done" for r in sent):
                return [f"🔔 오늘 {when} 에 알렸습니다."]
            return ["⏳ 알리는 중입니다."] if moving else [f"⚠️ 오늘 {when} 에 보냈지만 갔는지 확인하지 못했습니다. 직접 확인해 주세요."]
        return [] if p["contact"] in waiting else ["🗣️ 봇이 알릴 수 없습니다. 직접 전해 주세요."]

    total = _section("전체 " + _progress("".join(p["squares"] for p in people)))
    if waiting and not moving:
        total["accessory"] = _button("urge", f"모두에게 알리기 ({len(waiting)}명)", "all", style="primary")
    return [
        *top, total, _foot(f"네모 하나가 할 일 하나입니다. {DONE} 완료 · {LEFT} 남은 일 · {LATE} 기한 지남\n버튼을 누르면 남은 일이 바로 DM 으로 갑니다. 같은 일은 하루에 한 번만 알립니다."),
        {"type": "divider"}, *(person(p) for p in people[:MAX_HOME]),
        *([_foot(f"외 {len(people) - MAX_HOME}명은 채널의 현황판에서 봅니다. [모두에게 알리기] 는 이 사람들에게도 갑니다.")] if len(people) > MAX_HOME else []), foot,
    ]
