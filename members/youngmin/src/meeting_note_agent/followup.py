"""완료 보고: DM 의 체크를 저장소에 적고, 그 DM 과 현황판과 Notion 의 할 일 줄을 저장소에 맞춘다."""
from __future__ import annotations

import logging
import threading
from typing import Callable

from .approval import ApprovalService
from .registration import Refused, Step, Unclear, assigned, audited, build_plan

log = logging.getLogger(__name__)


class FollowUp:
    """등록이 끝난 할 일을 챙기는 것. 할 일 상태의 기준은 저장소이고 DM 과 Notion 은 그것을 보고 그린 사본이다 (D-007)."""

    def __init__(self, service: ApprovalService):
        self.service, self.store, self.tools = service, service.store, service.registrar.tools
        self._drawing, self._copying = threading.Lock(), threading.Lock()
        #: 현황판을 다시 그리는 함수. 문이 끼워 넣고, 연습에는 없다.
        self.show: Callable[[str], None] = lambda run_id: None

    def check(self, key: str, user: str, done: bool) -> str:
        """체크 하나를 처리한다. key 는 할 일의 항목 키다. 결과: applied / already / denied / gone."""
        run_id = key.split(":")[0]
        if not any(r["item_key"] == key and r["state"] == "done" for r in self.store.ledger(run_id)):
            return "gone"
        [message] = self._messages(run_id, {key})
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
                ids = self._ids(run_id)
                for step in self._messages(run_id, keys):
                    if step.key in ids:
                        self._try(run_id, "slack", "redraw", step.key, step, ids[step.key], ids, self.store.checks(run_id))
        #: 순서는 메시지 → 캔버스 → Notion 이다 (D-007). 캔버스는 채널에 하나라, 밀린 체크가 여럿이어도 한 번만 그린다.
        if keys:
            self.show(next(iter(keys)).split(":")[0])
        with self._copying:
            for row in self.store.uncopied():
                run_id, key = row["run_id"], row["item_key"]
                done_on = row["checked_at"][:10] if row["done"] else None
                if self._try(run_id, "notion", "report", key, self._ids(run_id)[key], done_on, self._name(run_id, row["user"])):
                    self.store.check_copied(row["check_id"])

    def _try(self, run_id: str, tool: str, action: str, key: str, *args) -> bool:
        """사본 하나를 고친다. 못 고쳐도 멈추지 않는다. 체크는 이미 저장됐다."""
        try:
            audited(self.store.note, run_id, tool, action, getattr(self.tools[tool], action), *args, item_key=key)
            return True
        except (Refused, Unclear):
            log.exception("사본을 고치지 못함 %s %s", tool, key)
            return False

    def _messages(self, run_id: str, keys: set[str]) -> list[Step]:
        """keys 의 할 일이 실린 DM 들."""
        plan = build_plan(run_id, self.service.review(run_id))
        return [s for s in plan if s.tool == "slack" and keys & {i["key"] for i in assigned(s)}]

    def _ids(self, run_id: str) -> dict[str, str]:
        return {r["item_key"]: r["external_id"] for r in self.store.ledger(run_id) if r["state"] == "done"}

    def _name(self, run_id: str, user: str) -> str:
        """체크한 사람의 이름. 접수 창에 적힌 멤버 ID 에서 찾는다."""
        contacts = {**self.store.known_contacts(), **self.service.review(run_id).get("contacts", {})}
        return next((name for name, contact in contacts.items() if contact == user), "승인자")
