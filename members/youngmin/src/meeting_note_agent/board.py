"""현황판: 등록된 회의의 결정과 할 일을 저장소에서 모아 채널 캔버스 하나에 통째로 다시 쓴다."""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Callable

from .approval import ApprovalService
from .registration import Refused, Unclear, audited, build_plan
from .slack_view import OUTSIDE

log = logging.getLogger(__name__)

TITLE = "회의 할 일 현황"
DECISION_DAYS = 30
DONE_DAYS = 7
_EVERY_SECONDS = 600

_PLAIN = str.maketrans("<>[]`*~\\", "＜＞［］｀＊～＼")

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
                #: 현황판의 오류로 등록이나 완료 체크가 멈추면 안 된다.
                log.exception("현황판을 그리지 못함")

    def keep(self) -> None:
        """켠 직후와, 날이 바뀌거나 앞의 갱신이 실패했을 때 다시 그린다. 봇이 켜져 있는 동안 끝나지 않는다."""
        #: 자정까지 한 번에 자지 않는다. 맥이 잠들면 그동안 시간이 흐르지 않아 늦게 깬다.
        while True:
            if self._drawn_on != self.now().date():
                self.draw()
            time.sleep(_EVERY_SECONDS)

    def _write(self, run_id: str | None) -> None:
        meetings = [m for run in self.store.runs_in("SUCCEEDED", "MANUAL_REQUIRED") if (m := self._registered(run["run_id"]))]
        canvas = self.given or self.store.canvas(self.channel)
        if not canvas and not meetings:
            return
        text = page(meetings, self._titles("WAITING_APPROVAL"), self._titles("MANUAL_REQUIRED", DECISION_DAYS), self.now())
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

    def _registered(self, run_id: str) -> dict | None:
        """밖에 등록된 회의 하나: 결정과, 할 일마다 마지막 체크. 되돌린 회의면 None."""
        done = {r["item_key"] for r in self.store.ledger(run_id) if r["state"] == "done"}
        if f"{run_id}:minutes:1" not in done:
            return None
        state, checks = self.service.review(run_id), self.store.checks(run_id)
        tasks = [{**s.data["item"], "check": checks.get(s.key)} for s in build_plan(run_id, state) if s.kind == "task" and s.key in done]
        return {**state["meeting"], "decisions": state["draft"]["decisions"], "tasks": tasks, "contacts": state.get("contacts") or {}}

    def _titles(self, status: str, days: int | None = None) -> list[str]:
        """이 상태에 있는 회의의 이름. days 를 주면 접수한 지 그만큼 지나지 않은 것만."""
        since = str(self.now().date() - timedelta(days)) if days else ""
        meetings = [self.service.review(r["run_id"])["meeting"] for r in self.store.runs_in(status) if r["created_at"] >= since]
        return [f"{plain(m['title'])} ({m['date']})" for m in meetings]


def plain(text: str) -> str:
    """캔버스에서 글자로만 보이게, 한 줄로."""
    return " ".join(text.split()).translate(_PLAIN)


def page(meetings: list[dict], waiting: list[str], stuck: list[str], now: datetime) -> str:
    """캔버스에 쓸 글 전체. 순서는 승인 메시지와 같다: 결정 → 사람별 할 일 → 확인이 필요한 것."""
    today = now.date()
    people, contacts, counts, late = defaultdict(list), {}, {"열림": 0, "완료": 0}, defaultdict(int)
    for m in meetings:
        contacts |= m["contacts"]
        for task in m["tasks"]:
            check, owner = task["check"], task["owner"]
            done_on = date.fromisoformat(check["checked_at"][:10]) if check and check["done"] else None
            if done_on and done_on < today - timedelta(DONE_DAYS):
                continue
            counts["완료" if done_on else "열림"] += 1
            #: 기한 당일은 지난 것이 아니다.
            overdue = not done_on and bool(task["due"]) and task["due"] < str(today)
            late[owner] += overdue
            people[owner].append((bool(done_on), task["due"] or "9999", _line(task, m["title"], done_on, overdue)))

    lines = [
        f"{now:%Y-%m-%d %H:%M} 갱신 · 봇이 쓰는 글이라 여기서 고치면 다음 갱신 때 사라집니다 · 끝난 일은 각자 받은 DM 에서 체크합니다",
        "", f"**열림 {counts['열림']} · 최근 {DONE_DAYS}일 완료 {counts['완료']} · 기한 지남 {sum(late.values())}**",
        "", "## 결정",
    ]
    recent = [m for m in reversed(meetings) if m["date"] >= str(today - timedelta(DECISION_DAYS))]
    lines += [f"- **{plain(d['text'])}** · {plain(m['title'])} ({m['date']})" for m in recent for d in m["decisions"]] or [f"최근 {DECISION_DAYS}일의 결정이 없습니다."]
    lines += ["", "## 사람별 할 일"]
    for owner in sorted(people, key=lambda o: (o is None, o)):
        rows = sorted(people[owner])
        whose = plain(owner) + _checked_by_approver(contacts.get(owner)) if owner else "담당자를 정할 일"
        lines += [f"### {whose} · 열린 일 {sum(not done for done, _, _ in rows)}건", *(line for _, _, line in rows), ""]
    if not people:
        lines += ["열린 할 일이 없습니다.", ""]
    lines.append("## 확인이 필요한 것")
    lines += [f"- 기한 지남: {plain(owner) if owner else '담당자 없음'} {n}건" for owner, n in late.items() if n]
    lines += [f"- 승인을 기다리는 회의: {title}" for title in waiting]
    lines += [f"- 사람 손이 필요한 회의: {title}" for title in stuck]
    return "\n".join(lines + (["없습니다."] if lines[-1] == "## 확인이 필요한 것" else []))


def _line(task: dict, title: str, done_on: date | None, overdue: bool) -> str:
    what = plain(task["task"])
    if done_on:
        return f"- ✅ {what} · {done_on:%m-%d} 완료 · {plain(title)}"
    due = f"{task['due']} ({'월화수목금토일'[date.fromisoformat(task['due']).weekday()]})" if task["due"] else "기한 없음"
    return f"- {'⚠️' if overdue else '⬜'} **{what}** · {due}{' 지남' if overdue else ''} · {plain(title)}"


def _checked_by_approver(contact: str | None) -> str:
    """본인이 체크할 수 없는 사람이면 그 까닭."""
    if (contact or "").startswith(("U", "W")):
        return ""
    return f" · {'외부' if contact == OUTSIDE else 'Slack 을 쓰지 않음'} · 승인자가 체크"
