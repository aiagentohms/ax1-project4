"""현황판: 등록된 회의의 결정과 할 일을 저장소에서 모아 채널 캔버스 하나에 통째로 다시 쓴다."""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timedelta
from typing import Callable, Iterable

from .approval import ApprovalService
from .registration import Refused, Unclear, audited, build_plan, checker
from .slack_view import DONE, LATE, LEFT, OUTSIDE, SQUARES, percent

log = logging.getLogger(__name__)

TITLE = "회의 할 일 현황"
DAYS = 30
PEOPLE = 70

_PLAIN = str.maketrans("<>[]`*~\\|", "＜＞［］｀＊～＼｜")

_TAKEN = "채널에 다른 캔버스가 이미 있다. 그것을 써도 되면 .env 의 SLACK_CANVAS_ID 에 ID 를 적고, 아니면 그 캔버스를 지운다 (docs/SLACK.md 5절)"
_HINTS = {
    "missing_scope": "앱에 canvases:write 권한이 없다. manifest 를 다시 붙이고 앱을 다시 설치한다 (docs/SLACK.md 1절)",
    "free_team_canvas_tab_already_exists": _TAKEN,
    "channel_canvas_already_exists": _TAKEN,
}


class Board:
    """채널 하나의 현황판. 캔버스에서 고친 것은 읽지 않는다."""

    def __init__(self, service: ApprovalService, channel: str, canvas_id: str = "", now: Callable[[], datetime] = datetime.now):
        self.service, self.store, self.slack = service, service.store, service.registrar.tools["slack"]
        self.channel, self.given, self.now = channel, canvas_id, now
        self._lock = threading.Lock()
        self._drawn_on: date | None = None

    def draw(self, run_id: str | None = None) -> None:
        """지금의 저장소로 캔버스 전체를 다시 쓴다. 실패해도 오류를 내지 않는다. run_id 는 감사 기록에 적을, 갱신을 부른 실행이다."""
        with self._lock:
            self._drawn_on = None
            try:
                self._write(run_id)
                self._drawn_on = self.now().date()
            except (Refused, Unclear) as e:
                log.warning("현황판을 그리지 못함: %s. %s", e, _HINTS.get(e.code, "다음에 다시 해 봅니다"))
            except Exception:
                log.exception("현황판을 그리지 못함")

    def people(self) -> list[dict]:
        """현황판에 실린 사람마다 맡은 일. 앱의 홈 탭이 쓴다. 같은 함수로 세므로 두 화면의 수가 같다."""
        return by_person(recent(self._meetings(), self.now().date()))

    def refresh(self) -> None:
        """켠 직후와, 날이 바뀌거나 앞의 갱신이 실패했을 때만 다시 그린다. 문이 10분마다 부른다."""
        if self._drawn_on != self.now().date():
            self.draw()

    def _write(self, run_id: str | None) -> None:
        meetings = self._meetings()
        canvas = self.given or self.store.canvas(self.channel)
        if not canvas and not meetings:
            return
        text = page(meetings, self._titles("WAITING_APPROVAL"), self._titles("MANUAL_REQUIRED", DAYS), self.now())
        if canvas:
            try:
                self._send(run_id, "redraw", self.slack.edit_canvas, canvas, text)
            except Refused as e:
                if e.code == "canvas_not_found" and not self.given:
                    self.store.save_canvas(self.channel, None)
                raise
            return
        canvas = self._send(run_id, "create", self.slack.create_canvas, self.channel, TITLE, text)
        self.store.save_canvas(self.channel, canvas)
        try:
            self._send(run_id, "lock", self.slack.lock_canvas, canvas, self.channel)
        except (Refused, Unclear) as e:
            log.info("현황판을 읽기 전용으로 잠그지 못함: %s. 사람이 고쳐도 다음 갱신이 덮는다", e)

    def _send(self, run_id: str | None, action: str, send: Callable, *args):
        return audited(self.store.note, run_id, "canvas", action, send, *args) if run_id else send(*args)

    def _meetings(self) -> list[dict]:
        """등록된 회의 전부. 오래된 것부터."""
        return [m for run in self.store.runs_in("SUCCEEDED", "MANUAL_REQUIRED") if (m := self._registered(run["run_id"]))]

    def _registered(self, run_id: str) -> dict | None:
        """밖에 등록된 회의 하나: 결정과, 할 일마다 마지막 체크. 되돌린 회의면 None."""
        done = {r["item_key"] for r in self.store.ledger(run_id) if r["state"] == "done"}
        if f"{run_id}:minutes:1" not in done:
            return None
        state, checks = self.service.current(run_id), self.store.checks(run_id)
        items = [s.data["item"] for s in build_plan(run_id, state) if s.kind == "task" and s.key in done and not s.data["item"].get("cancelled")]
        tasks = [{**i, "check": checks.get(i["key"]), "checker": checker(state, i)} for i in items]
        return {**state["meeting"], "decisions": state["draft"]["decisions"], "tasks": tasks, "contacts": state.get("contacts") or {}}

    def _titles(self, status: str, days: int | None = None) -> list[str]:
        """이 상태에 있는 회의의 이름. days 를 주면 접수한 지 그만큼 지나지 않은 것만."""
        since = str(self.now().date() - timedelta(days)) if days else ""
        meetings = [self.service.review(r["run_id"])["meeting"] for r in self.store.runs_in(status) if r["created_at"] >= since]
        return [f"{plain(m['title'])} ({m['date']})" for m in meetings]


def plain(text: str) -> str:
    """캔버스에서 글자로만 보이게, 한 줄로."""
    return " ".join(text.split()).translate(_PLAIN)


def recent(meetings: list[dict], today: date) -> list[dict]:
    """현황판에 실을 회의만 새것부터. 할 일마다 네모(square)를 붙인다."""
    shown = [{**m, "tasks": [{**t, "square": _square(t, today)} for t in m["tasks"]]} for m in meetings]
    shown = sorted(reversed(shown), key=lambda m: m["date"], reverse=True)
    since = str(today - timedelta(DAYS))
    return [m for m in shown if m["date"] >= since or any(t["square"] != DONE for t in m["tasks"])]


def by_person(meetings: list[dict]) -> list[dict]:
    """사람마다 맡은 일: contact(멤버 ID · 외부 · 없음) · names(적힌 이름들) · squares(네모) · left(남은 일, 급한 것부터). 맡은 일이 많은 사람부터다."""
    contacts, people = {}, {}
    for m in reversed(meetings):
        contacts |= m["contacts"]
    for task in (t for m in meetings for t in m["tasks"]):
        owner = task["owner"]
        member = _is_member(contacts.get(owner))
        person = people.setdefault(contacts[owner] if member else owner, {"contact": contacts.get(owner), "member": member, "names": [], "squares": "", "left": []})
        person["squares"] += task["square"]
        if task["square"] != DONE:
            person["left"].append(task)
        if owner and owner not in person["names"]:
            person["names"].append(owner)
    for p in people.values():
        p["squares"], p["left"] = _bar(p["squares"]), _urgent(p["left"])
    return sorted(people.values(), key=lambda p: (not p["names"], -len(p["squares"]), -len(p["left"]), p["names"]))


def page(meetings: list[dict], waiting: list[str], stuck: list[str], now: datetime) -> str:
    """캔버스에 쓸 글 전체. 위에서부터: 모든 회의의 결정 → 한눈에 보는 할 일 현황 → 회의마다 결정과 사람별 할 일."""
    today, since = now.date(), str(now.date() - timedelta(DAYS))
    shown = recent(meetings, today)
    decisions = [f"- **{plain(d['text'])}** · {_short(m['title'])} ({m['date']})" for m in shown if m["date"] >= since for d in m["decisions"]]
    lines = [
        f"{now:%Y-%m-%d %H:%M} 갱신 · 봇이 쓰는 글이라 여기서 고치면 다음 갱신 때 사라집니다 · 끝난 일은 각자 받은 DM 에서 체크합니다",
        "", f"# ✅ 결정 {len(decisions)}건", *(decisions or [f"최근 {DAYS}일의 결정이 없습니다."]),
        "", "---", "", *_overview(shown, today), "",
    ]
    if waiting or stuck:
        lines += [
            f"## ⚠️ 확인이 필요한 회의 {len(waiting) + len(stuck)}건",
            *(f"- 승인을 기다리는 회의: {title}" for title in waiting), *(f"- 사람 손이 필요한 회의: {title}" for title in stuck), "",
        ]
    if shown:
        lines += ["---", "", "# 🗂 회의별", ""]
    for m in shown:
        lines += _meeting(m, today)
    return "\n".join(lines)


def _overview(meetings: list[dict], today: date) -> list[str]:
    """한눈에 보는 현황: 전체 수 → 사람마다 맡은 일 → 기한이 지난 일."""
    people = by_person(meetings)
    every = _bar("".join(p["squares"] for p in people))
    if not every:
        return ["# 📊 할 일 현황", "할 일이 없습니다."]
    contact = {name: p["contact"] for p in people for name in p["names"]}
    late = [
        (t["due"], f"- {_line(t, today)} · {_who(t['owner'], contact.get(t['owner']))} · {_short(m['title'])}")
        for m in meetings for t in m["tasks"] if t["square"] == LATE
    ]
    undated = sum(not t["due"] and t["square"] == LEFT for m in meetings for t in m["tasks"])
    table = [f"|{_who(' / '.join(p['names']) or None, p['contact'])}|{_done(p['squares'])}|{p['squares']} {percent(p['squares'])}%|{_late(p['squares'])}|" for p in people[:PEOPLE]]
    return [
        f"# 📊 할 일 현황 · {percent(every)}% 완료",
        f"최근 {DAYS}일의 회의와, 더 오래됐어도 남은 일이 있는 회의의 할 일입니다.",
        "", "|전체 할 일|완료|남은 일|기한 지남|", "|---|---|---|---|",
        f"|**{len(every)}건**|**{every.count(DONE)}건**|**{_left(every)}건**|**{_late(every)}**|",
        "", every,
        "", f"네모 하나가 할 일 하나입니다. {DONE} 완료 · {LEFT} 남은 일 · {LATE} 기한 지남",
        "", "## 사람별 현황", "맡은 일이 많은 사람부터입니다. 외부이거나 Slack 을 쓰지 않는 사람의 일은 승인자가 대신 체크합니다.",
        "", "|담당자|완료|진행|기한 지남|", "|---|---|---|---|", *table,
        *(["", f"그 밖에 {len(people) - PEOPLE}명이 더 있습니다. 회의별 목록에서 봅니다."] if len(people) > PEOPLE else []),
        "", "🔔 승인자는 Slack 에서 이 봇을 열어, 홈 탭의 버튼 하나로 남은 일을 알릴 수 있습니다.",
        "", f"## {LATE + ' ' if late else ''}기한이 지난 일 {len(late)}건", *([line for _, line in sorted(late)] or ["없습니다."]),
        *(["", f"남은 일 {_left(every)}건 가운데 {undated}건은 기한이 없어 여기에 나오지 않습니다."] if undated else []),
    ]


def _meeting(m: dict, today: date) -> list[str]:
    """회의 하나: 진행 → 결정 → 사람별 할 일."""
    squares = _bar("".join(t["square"] for t in m["tasks"]))
    lines = [f"## {plain(m['title'])} · {m['date']}", *([f"{squares} {len(squares)}건 가운데 {squares.count(DONE)}건 완료"] if squares else [])]
    lines += ["", "### 결정", *([f"- {plain(d['text'])}" for d in m["decisions"]] or ["없습니다."]), "", "### 사람별 할 일"]
    if not squares:
        return [*lines, "없습니다.", ""]
    lines += ["", "|담당자|완료|할 일|", "|---|---|---|"]
    for owner in sorted({t["owner"] for t in m["tasks"]}, key=lambda o: (o is None, o)):
        mine = _urgent(t for t in m["tasks"] if t["owner"] == owner)
        lines.append(f"|{_who(owner, m['contacts'].get(owner))}|{_done(''.join(t['square'] for t in mine))}|{'<br>'.join(_line(t, today) for t in mine)}|")
    return [*lines, ""]


def _urgent(tasks: Iterable[dict]) -> list[dict]:
    """급한 것이 위에 온다: 기한이 지난 일 → 남은 일(기한이 이른 것부터) → 끝난 일."""
    return sorted(tasks, key=lambda t: (-SQUARES.index(t["square"]), t["due"] or "9999"))


def _line(task: dict, today: date) -> str:
    """할 일 한 줄."""
    what = plain(task["task"])
    if task["square"] == DONE:
        return f"{DONE} {what} · {task['check']['checked_at'][5:10]} 완료"
    due = date.fromisoformat(task["due"]) if task["due"] else None
    when = f"{due} ({'월화수목금토일'[due.weekday()]})" if due else "기한 없음"
    return f"{task['square']} **{what}** · {when}" + (f" · {(today - due).days}일 지남" if task["square"] == LATE else "")


def _square(task: dict, today: date) -> str:
    if task["check"] and task["check"]["done"]:
        return DONE
    #: 기한 당일은 지난 것이 아니다. 날짜는 2027-03-01 처럼 자릿수가 같아 글자로 견줘도 순서가 맞는다.
    return LATE if task["due"] and task["due"] < str(today) else LEFT


def _bar(squares: str) -> str:
    """네모를 완료 → 남은 일 → 기한 지남의 순서로 모은다."""
    return "".join(sorted(squares, key=SQUARES.index))


def _done(squares: str) -> str:
    return f"{len(squares)}건 중 **{squares.count(DONE)}건**"


def _left(squares: str) -> int:
    """남은 일의 수. 기한이 지난 일도 남은 일이다."""
    return len(squares) - squares.count(DONE)


def _late(squares: str) -> str:
    n = squares.count(LATE)
    return f"{LATE} {n}건" if n else "0건"


def _who(owner: str | None, contact: str | None) -> str:
    """담당자의 이름. 본인이 체크할 수 없는 사람이면 그 까닭을 붙인다."""
    if owner is None:
        return "**담당자 없음**"
    return f"**{plain(owner)}**" + ("" if _is_member(contact) else " (외부)" if contact == OUTSIDE else " (Slack 안 씀)")


def _is_member(contact: str | None) -> bool:
    """Slack 멤버의 ID 인가. 아니면 "외부" 이거나 비어 있다."""
    return (contact or "").startswith(("U", "W"))


def _short(title: str) -> str:
    """여러 줄에 되풀이되는 회의 제목. 온전한 제목은 회의별 목록에 있다."""
    title = plain(title)
    return title if len(title) <= 24 else title[:23] + "…"
