"""완료 보고와 다시 알리기: DM 의 체크를 저장소에 적어 사본(DM · 현황판 · Notion)을 맞추고, 열린 일을 새 DM 으로 다시 알린다."""
from __future__ import annotations

import logging
import threading
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Callable

from .approval import ApprovalService
from .registration import Refused, Step, Unclear, assigned, audited, build_plan, shown

log = logging.getLogger(__name__)


RENEW_DAYS = 60
RENEW_HOUR = 9
RENEW_ITEMS = 20


class FollowUp:
    """등록이 끝난 할 일을 챙기는 것. 할 일 상태의 기준은 저장소이고 DM 과 Notion 은 그것을 보고 그린 사본이다 (D-007)."""

    def __init__(self, service: ApprovalService, now: Callable[[], datetime] = datetime.now):
        self.service, self.store, self.tools, self.now = service, service.store, service.registrar.tools, now
        self._drawing, self._copying = threading.Lock(), threading.Lock()
        self.show: Callable[[str], None] = lambda run_id: None
        self._renewed_on: date | None = None

    def check(self, key: str, user: str, done: bool) -> str:
        """체크 하나를 처리한다. key 는 할 일의 항목 키다. 결과: applied / already / denied / gone."""
        run_id = key.split(":")[0]
        if key not in self._ids(run_id):
            return "gone"
        [message] = [s for s in self._messages(run_id) if key in _keys(assigned(s))]
        if message.data["to"] != user:
            result = "denied"
        else:
            result = "applied" if self.store.check(run_id, key, user, done) else "already"
        self.store.note(run_id, "check", actor=user, item_key=key, done=done, result=result)
        if result == "applied":
            self.catch_up()
        return result

    def catch_up(self) -> None:
        """아직 옮기지 못한 체크를 DM 과 Notion 에 옮긴다. 막혀도 체크는 저장소에 남고, 다음에 부를 때 다시 해 본다."""
        with self._drawing:
            keys = {r["item_key"] for r in self.store.uncopied()}
            for run_id in {k.split(":")[0] for k in keys}:
                for step in self._messages(run_id):
                    if keys & set(_keys(shown(step))):
                        self._redraw(step)
            for sent in self.store.reminders():
                if sent["place"] and keys & set(sent["item_keys"]):
                    self._try(sent["item_keys"], "slack", "redraw_reminder", sent["place"], *self._reminder(sent["user"], sent["item_keys"], sent["asked_by"]))
        if keys:
            self.show(next(iter(keys)).split(":")[0])
        with self._copying:
            for row in self.store.uncopied():
                run_id, key = row["run_id"], row["item_key"]
                done_on = row["checked_at"][:10] if row["done"] else None
                if self._try([key], "notion", "report", self._ids(run_id)[key], done_on, self._name(run_id, row["user"])):
                    self.store.check_copied(row["check_id"])

    def nudge(self, key: str, user: str) -> str:
        """승인자가 한 사람에게 이 회의의 열린 일을 다시 알린다. key 는 그 사람의 할 일 하나다.

        결과: sent / today / finished / denied / gone / failed / unsure.
        """
        run_id = key.split(":")[0]
        ids = self._ids(run_id)
        handover = next((s for s in self._messages(run_id) if s.kind == "handover"), None) if key in ids else None
        person = handover and next((p for p in handover.data["team"] if key in _keys(p["items"])), None)
        if not person:
            return "gone"
        checks = self.store.checks(run_id)
        left = [i["key"] for i in person["items"] if i["key"] in ids and not _done(checks, i["key"])]
        if handover.data["to"] != user:
            result = "denied"
        else:
            result = self._remind(person["contact"], left, run_id, user) if left else "finished"
        self.store.note(run_id, "nudge", actor=user, item_key=key, result=result)
        if result == "sent":
            #: 누른 DM 에 보낸 시각을 보인다.
            with self._drawing:
                self._redraw(handover)
        return result

    def renew(self) -> None:
        """마지막 알림에서 60일이 지난 열린 일을 받는 사람별로 모아 새로 보낸다. 하루에 한 번만 센다. 문이 10분마다 부른다."""
        now = self.now().astimezone()
        if now.hour < RENEW_HOUR or self._renewed_on == now.date():
            return
        #: 보내다 막혀도 오늘은 다시 하지 않는다. 받지 않는 사람에게 10분마다 보내 보지 않으려는 것이다. 못 간 것은 내일 다시 센다.
        self._renewed_on = now.date()
        for user, keys in self._stale(now - timedelta(RENEW_DAYS)).items():
            for i in range(0, len(keys), RENEW_ITEMS):
                self._remind(user, keys[i:i + RENEW_ITEMS])

    def _stale(self, before: datetime) -> dict[str, list[str]]:
        """before 뒤로 알린 적이 없는 열린 일. 받는 사람 → 항목 키들."""
        renewed = {key: r["sent_at"] for r in self.store.reminders() for key in r["item_keys"]}
        stale = defaultdict(list)
        for run in self.store.runs_in("SUCCEEDED", "MANUAL_REQUIRED"):
            run_id = run["run_id"]
            sent = {r["item_key"]: r["sent_at"] for r in self.store.ledger(run_id)}
            ids, checks = self._ids(run_id), self.store.checks(run_id)
            if f"{run_id}:minutes:1" not in ids:
                continue
            for step in self._messages(run_id):
                for key in _keys(assigned(step)):
                    last = renewed.get(key) or sent.get(step.key) or sent.get(key)
                    if key in ids and not _done(checks, key) and datetime.fromisoformat(last) < before:
                        stale[step.data["to"]].append(key)
        return stale

    def _remind(self, user: str, keys: list[str], run_id: str | None = None, asked_by: str | None = None) -> str:
        """새 DM 하나를 보낸다. 갔는지 모르면 다시 보내지 않는다 (D-045). 결과: sent / today / failed / unsure."""
        with self._drawing:
            reminder_id = self.store.begin_reminder(user, keys, run_id, asked_by)
            if reminder_id is None:
                return "today"
            try:
                place = self._send(keys, "slack", "remind", user, *self._reminder(user, keys, asked_by))
            except (Refused, Unclear) as e:
                log.warning("다시 알리지 못함: %s", e)
                self.store.end_reminder(reminder_id, "failed" if isinstance(e, Refused) else "unknown")
                return "failed" if isinstance(e, Refused) else "unsure"
            self.store.end_reminder(reminder_id, "done", place)
            return "sent"

    def _reminder(self, user: str, keys: list[str], asked_by: str | None) -> tuple[dict, dict[str, dict]]:
        """다시 알리는 DM 에 그릴 것: (회의마다 할 일, 할 일마다 마지막 체크). 처음 보낼 때와 다시 그릴 때 같은 함수를 쓴다."""
        meetings, checks = [], {}
        for run_id in dict.fromkeys(k.split(":")[0] for k in keys):
            state = self.service.review(run_id)
            contacts = state.get("contacts") or {}
            items = [s.data["item"] for s in build_plan(run_id, state) if s.key in keys]
            items = [i if contacts.get(i["owner"]) == user else {**i, "whose": i["owner"] or "담당자 없음"} for i in items]
            meetings.append({"meeting": state["meeting"], "minutes_id": self._ids(run_id)[f"{run_id}:minutes:1"], "items": items})
            checks |= self.store.checks(run_id)
        return {"meetings": meetings, "asked_by": asked_by, "days": RENEW_DAYS}, checks

    #: ── 공통 ──

    def _redraw(self, step: Step) -> None:
        """등록할 때 보낸 DM 하나를 지금의 저장소로 다시 그린다. 자리를 모르는 DM 은 그대로 둔다."""
        run_id = step.key.split(":")[0]
        ids = self._ids(run_id)
        if step.key in ids:
            nudged = {r["user"]: r["sent_at"] for r in self.store.reminders() if r["run_id"] == run_id and r["state"] == "done"}
            step = replace(step, data={**step.data, "nudged": nudged})
            self._try([step.key], "slack", "redraw", step, ids[step.key], ids, self.store.checks(run_id))

    def _try(self, keys: list[str], tool: str, action: str, *args) -> bool:
        """사본 하나를 고친다. 못 고쳐도 멈추지 않는다. 체크는 이미 저장됐다."""
        try:
            self._send(keys, tool, action, *args)
            return True
        except (Refused, Unclear):
            log.exception("사본을 고치지 못함 %s %s", tool, keys)
            return False

    def _send(self, keys: list[str], tool: str, action: str, *args):
        """바깥 호출 하나. 여러 회의의 일을 모은 DM 이면 회의마다 감사 기록에 남긴다."""
        def note(_, event, **facts):
            for run_id in dict.fromkeys(k.split(":")[0] for k in keys):
                self.store.note(run_id, event, item_key=next(k for k in keys if k.startswith(run_id)), **facts)
        return audited(note, "", tool, action, getattr(self.tools[tool], action), *args)

    def _messages(self, run_id: str) -> list[Step]:
        """이 회의를 등록할 때 보낸 DM 들."""
        return [s for s in build_plan(run_id, self.service.review(run_id)) if s.tool == "slack"]

    def _ids(self, run_id: str) -> dict[str, str]:
        return {r["item_key"]: r["external_id"] for r in self.store.ledger(run_id) if r["state"] == "done"}

    def _name(self, run_id: str, user: str) -> str:
        """체크한 사람의 이름. 접수 창에 적힌 멤버 ID 에서 찾는다."""
        contacts = {**self.store.known_contacts(), **self.service.review(run_id).get("contacts", {})}
        return next((name for name, contact in contacts.items() if contact == user), "승인자")


def _keys(items: list[dict]) -> list[str]:
    return [i["key"] for i in items]


def _done(checks: dict[str, dict], key: str) -> bool:
    return bool(checks.get(key, {}).get("done"))
