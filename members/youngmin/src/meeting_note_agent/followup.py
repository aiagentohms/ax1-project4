"""등록한 뒤의 할 일: 완료 체크와 승인자의 고치기를 저장소에 적어 사본(DM · 현황판 · Notion · 캘린더)을 맞추고, 열린 일을 새 DM 으로 다시 알린다."""
from __future__ import annotations

import logging
import threading
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Callable

from .approval import ApprovalService
from .registration import Refused, Step, Unclear, audited, build_plan, by_care, checker, shown

log = logging.getLogger(__name__)


RENEW_DAYS = 60
RENEW_HOUR = 9
RENEW_ITEMS = 20

#: 홈 탭에서 보낸 알림에 회의 대신 적는 말. 한 통에 여러 회의의 일이 들어 있다.
EVERY = "all"


class FollowUp:
    """등록이 끝난 할 일을 챙기는 것. 할 일 상태의 기준은 저장소이고 DM 과 Notion 은 그것을 보고 그린 사본이다 (D-007)."""

    def __init__(self, service: ApprovalService, now: Callable[[], datetime] = datetime.now):
        self.service, self.store, self.tools, self.now = service, service.store, service.registrar.tools, now
        self._drawing, self._copying = threading.Lock(), threading.Lock()
        self.show: Callable[[str], None] = lambda run_id: None
        self._renewed_on: date | None = None

    def check(self, key: str, user: str, done: bool) -> str:
        """체크 하나를 처리한다. key 는 할 일의 항목 키다. 결과: applied / already / denied / cancelled / gone."""
        run_id = key.split(":")[0]
        if key not in self._ids(run_id):
            return "gone"
        #: 고친 번호를 할 일보다 먼저 읽는다. 읽는 사이에 승인자가 고치면 번호가 어긋나 저장소가 체크를 받지 않는다.
        seen = self._seen(key)
        state = self.service.current(run_id)
        item = self._items(run_id, state)[key]
        if item.get("cancelled"):
            result = "cancelled"
        elif checker(state, item) != user:
            result = "denied"
        else:
            result = "applied" if self.store.check(run_id, key, user, done, seen) else "already"
        self.store.note(run_id, "check", actor=user, item_key=key, done=done, result=result)
        if result == "applied":
            self.catch_up()
        return result

    def changeable(self, run_id: str, user: str) -> list[dict] | str:
        """[고치기] 창에서 고를 수 있는 할 일. 고칠 수 없으면 까닭: denied / finished / gone."""
        ids, state = self._ids(run_id), self.service.current(run_id)
        if f"{run_id}:minutes:1" not in ids:
            return "gone"
        if state["approval"]["approver"] != user:
            return "denied"
        checks = self.store.checks(run_id)
        return [i for key, i in self._items(run_id, state).items() if key in ids and not _done(checks, key)] or "finished"

    def to_change(self, key: str) -> tuple[str, dict, dict]:
        """고치기 창에 그릴 것: (항목 키와 고친 번호, 지금의 할 일, 명단이 든 회의 상태)."""
        #: 번호는 창과 함께 갔다가 돌아온다. 창을 열어 둔 사이에 다른 창에서 고쳤으면 저장할 때 안다.
        seen, run_id = self._seen(key), key.split(":")[0]
        state = self.service.current(run_id)
        return f"{key}:{seen}", self._items(run_id, state)[key], state

    def change(self, metadata: str, user: str, now: dict) -> str:
        """승인자가 고친 담당자 · 기한 · 취소를 저장하고 사본을 맞춘다. metadata 는 to_change 가 준 것이다.

        결과: applied / untold(저장했지만 알림이 가지 않음) / already / finished / stale / denied / gone.
        """
        key, seen = metadata.rsplit(":", 1)
        run_id = key.split(":")[0]
        ids, state = self._ids(run_id), self.service.current(run_id)
        if key not in ids:
            return "gone"
        item = self._items(run_id, state)[key]
        changed = [name for name in ("owner", "due", "cancelled") if (item.get(name) or None) != (now[name] or None)]
        if state["approval"]["approver"] != user:
            result = "denied"
        elif not changed:
            result = "already"
        elif self.store.change(run_id, key, user, now, item["owner"], int(seen)):
            result = "applied"
        else:
            result = "finished" if _done(self.store.checks(run_id), key) else "stale"
        #: 무엇을 고쳤는지는 칸의 이름만 적는다. 담당자의 이름이나 기한은 감사 기록에 싣지 않는다 (D-053).
        self.store.note(run_id, "change", actor=user, item_key=key, fields=changed, result=result)
        if result == "applied":
            told = self._tell()
            self.catch_up()
            return "applied" if told else "untold"
        return result

    def _tell(self) -> bool:
        """고침마다, 그 일을 하던 사람과 이제 할 사람에게 새 DM 을 보낸다. 고친 승인자 자신에게는 보내지 않는다. 모두 갔으면 True."""
        #: DM 을 고쳐 그리는 것(chat.update)은 알림이 가지 않는다. 그것만 하면 취소된 일을 계속하거나 새로 맡은 줄 모른다.
        results = []
        for row in self.store.pending("told_at"):
            #: 보내기 전에 적는다. 보내다 꺼지면 다시 보내지 않는다. 두 번 가는 것보다 낫다 (D-045).
            if self.store.mark(row["change_id"], "told_at"):
                state = self.service.current(row["run_id"])
                people = dict.fromkeys(checker(state, {"owner": owner}) for owner in (row["owner"], row["was_owner"]))
                results += [self._remind(p, [row["item_key"]], asked_by=row["user"]) for p in people if p != row["user"]]
        return all(r == "sent" for r in results)

    def catch_up(self) -> None:
        """아직 옮기지 못한 체크와 고침을 DM · 현황판 · Notion · 캘린더에 옮긴다. 막혀도 저장소에 남고, 다음에 부를 때 다시 해 본다."""
        self._tell()
        with self._drawing:
            keys = {r["item_key"] for r in self.store.uncopied() + self.store.pending("copied_at")}
            for run_id in {k.split(":")[0] for k in keys}:
                for step in self._messages(run_id):
                    if keys & set(_keys(shown(step))):
                        self._redraw(step)
            for sent in self.store.reminders():
                if sent["place"] and keys & set(sent["item_keys"]):
                    self._try(sent["item_keys"], "slack", "redraw_reminder", sent["place"], *self._reminder(sent["user"], sent["item_keys"], sent["run_id"], sent["asked_by"]))
        if keys:
            self.show(next(iter(keys)).split(":")[0])
        with self._copying:
            checks, changes = self.store.uncopied(), self.store.pending("copied_at")
            #: 체크와 고침을 따로 옮기지 않고 할 일마다 지금 값을 통째로 쓴다. 밀린 것이 어떤 순서로 풀려도 옛 값이 새 값을 덮지 않는다.
            for key in dict.fromkeys(r["item_key"] for r in checks + changes):
                if self._report(key):
                    for row in checks:
                        if row["item_key"] == key:
                            self.store.check_copied(row["check_id"])
                    for row in changes:
                        if row["item_key"] == key:
                            self.store.mark(row["change_id"], "copied_at")
            #: 캘린더는 고친 순서대로 하나씩 옮긴다. 앞의 것을 건너뛰면 그때 만든 일정이 지워지지 않고 남을 수 있다.
            stuck = set()
            for row in self.store.pending("moved_at"):
                if row["item_key"] in stuck or not self._move(row):
                    stuck.add(row["item_key"])
                else:
                    self.store.mark(row["change_id"], "moved_at")

    def _report(self, key: str) -> bool:
        """Notion 의 할 일 줄을 저장소의 지금 값으로 고친다."""
        run_id = key.split(":")[0]
        item, check = self._items(run_id, self.service.current(run_id))[key], self.store.checks(run_id).get(key)
        done_on, reporter = (check["checked_at"][:10], self._name(run_id, check["user"])) if check and check["done"] else (None, None)
        return self._try([key], "notion", "report", self._ids(run_id)[key], item, done_on, reporter)

    def _move(self, change: dict) -> bool:
        """캘린더의 기한을 이 고침에 맞춘다. 새 일정을 만들고 옛 일정을 지운다. 어디서 끊겨도 처음부터 다시 하면 같은 결과가 된다."""
        #: 캘린더 사이를 옮기는 요청(events.move)은 이 앱이 받은 권한(calendar.app.created)으로는 쓸 수 없다.
        #: https://developers.google.com/workspace/calendar/api/v3/reference/events/move
        run_id, key = change["run_id"], change["item_key"].replace(":task:", ":due:")
        state = self.service.current(run_id)
        item = {**self._items(run_id, state)[change["item_key"]], "owner": change["owner"], "due": change["due"]}
        #: 일정 ID 가 고친 번호에서 나온다. 답을 놓치고 다시 만들어도 구글이 같은 일정으로 알아보아 둘이 되지 않는다.
        step = Step(key, "calendar", "due", "create", {"meeting": state["meeting"], "item": item, "change": change["change_id"]})
        row = next((r for r in self.store.ledger(run_id) if r["item_key"] == key), None)
        old, new = row["external_id"] if row else None, None
        try:
            if item["owner"] and item["due"] and not change["cancelled"]:
                self.store.ledger_begin(run_id, key, "calendar", "create")
                new = self._send([key], "calendar", "create", step, self._ids(run_id))
            if old and old != new:
                self._send([key], "calendar", "remove", step, old, external_id=old)
        except (Refused, Unclear):
            log.exception("캘린더를 고치지 못함 %s", key)
            return False
        self.store.ledger_end(key, "done" if new else "undone", new or old)
        return True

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

    def told_today(self) -> dict[str, dict]:
        """오늘 승인자가 눌러서 알린 할 일: 항목 키 → 그 알림. 갔는지 모르는 것도 들어 있다."""
        today = str(self.now().date())
        return {key: r for r in self.store.reminders() if r["run_id"] and r["sent_at"][:10] == today for key in r["item_keys"]}

    def to_urge(self, people: list[dict], user: str) -> dict[str, list[str]]:
        """승인자 user 가 지금 알릴 수 있는 사람(멤버 ID) → 그 사람에게 남은 일의 키. people 은 board.people 이다."""
        told = self.told_today()
        #: 자기 DM 에서 스스로 체크하는 일만 알린다. 같은 사람이라도 "외부" 로 접수된 회의의 일은 그 회의의 승인자가 체크한다.
        keys = {p["contact"]: [t["key"] for t in p["left"] if t["checker"] == p["contact"] and t["key"] not in told] for p in people if p["contact"] != user}
        return {contact: left for contact, left in keys.items() if left}

    def urge(self, contact: str, keys: list[str], user: str) -> str:
        """승인자가 홈 탭에서 한 사람에게 모든 회의의 남은 일을 알린다. 결과: sent / today / failed / unsure."""
        results = self._remind_all(contact, keys, EVERY, user)
        #: 여러 통으로 나눠 보냈으면, 하나라도 가지 않은 쪽을 말한다.
        result = next(r for r in ("failed", "unsure", "today", "sent") if r in results)
        for run_id, key in {k.split(":")[0]: k for k in keys}.items():
            self.store.note(run_id, "nudge", actor=user, item_key=key, result=result)
        return result

    def renew(self) -> None:
        """마지막 알림에서 60일이 지난 열린 일을 받는 사람별로 모아 새로 보낸다. 하루에 한 번만 센다. 문이 10분마다 부른다."""
        now = self.now().astimezone()
        if now.hour < RENEW_HOUR or self._renewed_on == now.date():
            return
        #: 보내다 막혀도 오늘은 다시 하지 않는다. 받지 않는 사람에게 10분마다 보내 보지 않으려는 것이다. 못 간 것은 내일 다시 센다.
        self._renewed_on = now.date()
        for user, keys in self._stale(now - timedelta(RENEW_DAYS)).items():
            self._remind_all(user, keys)

    def _stale(self, before: datetime) -> dict[str, list[str]]:
        """before 뒤로 알린 적이 없는 열린 일. 받는 사람 → 항목 키들."""
        told = {key: r["sent_at"] for r in self.store.reminders() for key in r["item_keys"]}
        stale = defaultdict(list)
        for run in self.store.runs_in("SUCCEEDED", "MANUAL_REQUIRED"):
            run_id = run["run_id"]
            sent = {r["item_key"]: r["sent_at"] for r in self.store.ledger(run_id)}
            ids, checks, state = self._ids(run_id), self.store.checks(run_id), self.service.current(run_id)
            if f"{run_id}:minutes:1" not in ids:
                continue
            for key, item in self._items(run_id, state).items():
                if key in ids and not _done(checks, key) and not item.get("cancelled") and datetime.fromisoformat(told.get(key) or sent[key]) < before:
                    stale[checker(state, item)].append(key)
        return stale

    def _remind_all(self, user: str, keys: list[str], run_id: str | None = None, asked_by: str | None = None) -> list[str]:
        """할 일이 많으면 여러 통으로 나눠 보낸다."""
        return [self._remind(user, keys[i:i + RENEW_ITEMS], run_id, asked_by) for i in range(0, len(keys), RENEW_ITEMS)]

    def _remind(self, user: str, keys: list[str], run_id: str | None = None, asked_by: str | None = None) -> str:
        """새 DM 하나를 보낸다. 갔는지 모르면 다시 보내지 않는다 (D-045). 결과: sent / today / failed / unsure."""
        with self._drawing:
            reminder_id = self.store.begin_reminder(user, keys, run_id, asked_by)
            if reminder_id is None:
                return "today"
            try:
                place = self._send(keys, "slack", "remind", user, *self._reminder(user, keys, run_id, asked_by))
            except (Refused, Unclear) as e:
                log.warning("다시 알리지 못함: %s", e)
                self.store.end_reminder(reminder_id, "failed" if isinstance(e, Refused) else "unknown")
                return "failed" if isinstance(e, Refused) else "unsure"
            self.store.end_reminder(reminder_id, "done", place)
            return "sent"

    def _reminder(self, user: str, keys: list[str], asked_run: str | None, asked_by: str | None) -> tuple[dict, dict[str, dict]]:
        """등록한 뒤에 보내는 DM 에 그릴 것: (회의마다 할 일, 할 일마다 마지막 체크). 처음 보낼 때와 다시 그릴 때 같은 함수를 쓴다."""
        #: 세 가지 DM 을 저장소의 두 칸으로 가른다. 다시 알리기는 둘 다 있고, 고쳐서 알리는 것은 asked_by 만 있고, 60일 알림은 둘 다 없다.
        #: 고쳐서 알리는 것에 회의(run_id)를 적으면 "같은 할 일은 하루 한 번" 에 걸려 새 담당자가 알지 못할 수 있다.
        changed = bool(asked_by and not asked_run)
        meetings, checks = [], {}
        for run_id in dict.fromkeys(k.split(":")[0] for k in keys):
            #: 여러 회의의 일을 모은 DM 에 그 뒤로 현황에서 뺀 회의가 있으면, 다시 그릴 때 그 회의만 빠진다.
            if not self._ids(run_id):
                continue
            state = self.service.current(run_id)
            contacts = state.get("contacts") or {}
            items = [_to(user, state, i) for key, i in self._items(run_id, state).items() if key in keys]
            items = [i if contacts.get(i["owner"]) == user or "gone" in i else {**i, "whose": i["owner"] or "담당자 없음"} for i in items]
            meetings.append({"meeting": state["meeting"], "minutes_id": self._ids(run_id)[f"{run_id}:minutes:1"], "items": items})
            checks |= self.store.checks(run_id)
        return {"meetings": meetings, "asked_by": asked_by, "changed": changed, "days": RENEW_DAYS}, checks

    #: ── 공통 ──

    def _redraw(self, step: Step) -> None:
        """등록할 때 보낸 DM 하나를 지금의 저장소로 다시 그린다. 자리를 모르는 DM 은 그대로 둔다."""
        run_id = step.key.split(":")[0]
        ids = self._ids(run_id)
        if step.key in ids:
            nudged = {r["user"]: r["sent_at"] for r in self.store.reminders() if r["run_id"] and r["state"] == "done" and any(k.startswith(f"{run_id}:") for k in r["item_keys"])}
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

    def _send(self, keys: list[str], tool: str, action: str, *args, **facts):
        """바깥 호출 하나. 여러 회의의 일을 모은 DM 이면 회의마다 감사 기록에 남긴다."""
        def note(_, event, **facts):
            for run_id in dict.fromkeys(k.split(":")[0] for k in keys):
                self.store.note(run_id, event, item_key=next(k for k in keys if k.startswith(run_id)), **facts)
        return audited(note, "", tool, action, getattr(self.tools[tool], action), *args, **facts)

    def _messages(self, run_id: str) -> list[Step]:
        """이 회의를 등록할 때 보낸 DM 들. 자리(항목 키)는 등록할 때의 것이고, 담긴 할 일은 지금 값이다."""
        messages = [s for s in build_plan(run_id, self.service.review(run_id)) if s.tool == "slack"]
        if not self.store.changes(run_id):
            return messages
        state = self.service.current(run_id)
        items = self._items(run_id, state)
        live, cancelled = [i for i in items.values() if not i.get("cancelled")], [i for i in items.values() if i.get("cancelled")]
        for n, s in enumerate(messages):
            if s.data["to"] == state["approval"]["approver"]:
                #: 승인자가 맡은 일만 있던 회의에서 담당자를 바꾸면 챙길 사람이 생긴다. 그래서 고친 회의의 승인자에게는 언제나 "승인한 뒤 할 일" 로 그린다.
                messages[n] = replace(s, kind="handover", data={**s.data, **by_care(state, live), "cancelled": cancelled})
            else:
                [person] = s.data["people"]
                messages[n] = replace(s, data={**s.data, "people": [{**person, "items": [_to(s.data["to"], state, items[k]) for k in _keys(person["items"])]}]})
        return messages

    def _items(self, run_id: str, state: dict) -> dict[str, dict]:
        """항목 키 → 할 일."""
        return {s.key: s.data["item"] for s in build_plan(run_id, state) if s.kind == "task"}

    def _seen(self, key: str) -> int:
        """이 할 일을 마지막으로 고친 번호. 고친 적이 없으면 0."""
        return self.store.changes(key.split(":")[0]).get(key, {}).get("change_id", 0)

    def _ids(self, run_id: str) -> dict[str, str]:
        """항목 키 → 밖에 등록된 것의 ID. 현황에서 뺀 회의는 등록이 없는 것처럼 비어 있다."""
        #: 체크 · 고치기 · 다시 알리기가 모두 여기서 기록을 찾는다. 비어 있으면 옛 DM 의 버튼을 눌러도 아무 일도 하지 않는다.
        run = self.store.get_run(run_id)
        if not run or run["hidden_at"]:
            return {}
        return {r["item_key"]: r["external_id"] for r in self.store.ledger(run_id) if r["state"] == "done"}

    def _name(self, run_id: str, user: str) -> str:
        """체크한 사람의 이름. 접수 창에 적힌 멤버 ID 에서 찾는다."""
        contacts = {**self.store.known_contacts(), **self.service.review(run_id).get("contacts", {})}
        return next((name for name, contact in contacts.items() if contact == user), "승인자")


def _to(user: str, state: dict, item: dict) -> dict:
    """user 의 DM 에 그릴 할 일. 취소됐거나 이제 user 가 체크하는 일이 아니면 그 까닭(gone)을 붙인다."""
    if item.get("cancelled"):
        return {**item, "gone": "취소된 일입니다"}
    if checker(state, item) != user:
        return {**item, "gone": f"담당자가 바뀌었습니다 ({item['owner'] or '정하는 중'})"}
    return item


def _keys(items: list[dict]) -> list[str]:
    return [i["key"] for i in items]


def _done(checks: dict[str, dict], key: str) -> bool:
    return bool(checks.get(key, {}).get("done"))
