"""등록: 승인된 초안을 쓰기 목록으로 펴고, 대장에 적으면서 하나씩 쓴다."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .store import Store

class Unclear(Exception):
    """답을 받지 못했다. 밖에 쓰였는지 모른다 (시간 초과, 5xx)."""


class Refused(Exception):
    """도구가 받지 않았다. 쓰이지 않은 것이 확실하다 (값이 틀림, 권한 없음)."""


@dataclass(frozen=True)
class Step:
    """밖에 쓸 것 하나."""
    key: str
    tool: str
    kind: str
    action: str
    data: dict


class Tool(Protocol):
    """바깥 서비스 하나. 다음 묶음의 Notion · Calendar · Slack 도구가 이 모양을 따른다."""

    def check(self) -> None:
        """쓸 준비가 됐는지 읽기만 해서 본다. 안 됐으면 Refused 나 Unclear."""

    def find(self, step: Step) -> str | None:
        """이미 쓴 것이 있으면 그 ID. 없는 것이 확실하면 None, 알 수 없으면 Unclear."""

    def create(self, step: Step, ids: dict[str, str]) -> str:
        """쓰고 ID 를 돌려준다. ids 는 이 실행이 지금까지 쓴 것의 항목 키 → ID (할 일이 회의록을 가리킬 때 쓴다)."""


_KINDS = {
    "minutes": ("notion", "create", "Notion 회의록"),
    "task": ("notion", "create", "Notion 할 일"),
    "meeting": ("calendar", "create", "공통 캘린더의 회의"),
    "due": ("calendar", "create", "담당자 캘린더의 기한"),
    "notice": ("slack", "notify", "담당자 알림"),
}


def build_plan(run_id: str, meeting: dict, draft: dict) -> list[Step]:
    """승인된 초안에서 쓸 것 전부를 순서대로 편다."""
    def step(kind: str, n: int, **data) -> Step:
        tool, action, _ = _KINDS[kind]
        return Step(f"{run_id}:{kind}:{n}", tool, kind, action, {"meeting": meeting, **data})

    items = list(enumerate(draft["action_items"], 1))
    owners = dict.fromkeys(i["owner"] for _, i in items if i["owner"])
    return [
        step("minutes", 1, draft=draft),
        *(step("task", n, item=i) for n, i in items),
        step("meeting", 1),
        *(step("due", n, item=i) for n, i in items if i["owner"] and i["due"]),
        #: 지금은 담당자마다 알림 하나다. Slack 으로 직접 알릴 수 있는 사람과 없는 사람을 나누는 것(D-032)은 뒤 묶음에서 한다.
        *(step("notice", n, owner=o, items=[i for _, i in items if i["owner"] == o]) for n, o in enumerate(owners, 1)),
    ]


class Registrar:
    """그래프의 등록 노드들이 부르는 것. 그래프는 저장소와 도구를 모르고 이 객체만 안다."""

    def __init__(self, store: Store, tools: dict[str, Tool]):
        self.store = store
        self.tools = tools

    def precheck(self, run_id: str, state: dict) -> dict:
        """첫 쓰기 전에 도구마다 준비가 됐는지 본다. 하나라도 안 되면 아무것도 쓰지 않고 FAILED."""
        self._require_approval(run_id, state)
        problems = []
        for name, tool in self.tools.items():
            try:
                tool.check()
            except (Unclear, Refused) as e:
                problems.append(f"{name}: {e}")
        return {"effects": [], "errors": problems, **({"status": "FAILED"} if problems else {})}

    def write(self, run_id: str, state: dict, kinds: tuple[str, ...]) -> dict:
        """kinds 에 드는 것을 차례로 쓴다. 이미 끝난 것은 건너뛴다."""
        self._require_approval(run_id, state)
        problems, stopped = [], False
        for step in build_plan(run_id, state["meeting"], state["draft"]):
            if step.kind not in kinds:
                continue
            if problem := self._write_one(run_id, step):
                problems.append(problem)
                #: 알림은 한 사람에게 못 갔다고 다른 사람을 거르지 않는다. 나머지는 하나가 막히면 거기서 멈춘다.
                if step.kind != "notice":
                    stopped = True
                    break
        rows = self.store.ledger(run_id)
        update = {"effects": _effects(rows), "errors": problems}
        if stopped:
            update["status"] = "FAILED" if all(r["state"] == "failed" for r in rows) else "MANUAL_REQUIRED"
        return update

    def verify(self, run_id: str, state: dict) -> dict:
        """계획한 것이 모두 끝났고 밖에서도 보일 때만 SUCCEEDED."""
        done = {r["item_key"] for r in self.store.ledger(run_id) if r["state"] == "done"}
        problems, missing = [], False
        for step in build_plan(run_id, state["meeting"], state["draft"]):
            if step.key not in done:
                missing = True
            elif step.kind != "notice":
                try:
                    if self._find(step) is None:
                        problems.append(f"{_KINDS[step.kind][2]}: 쓴 뒤에 사라짐")
                except Unclear as e:
                    problems.append(f"{_KINDS[step.kind][2]}: 썼지만 다시 확인하지 못함 ({e})")
        return {"status": "MANUAL_REQUIRED" if missing or problems else "SUCCEEDED", "errors": problems}

    def _write_one(self, run_id: str, step: Step) -> str | None:
        """하나를 쓴다. 끝났으면 None, 아니면 사람에게 보일 까닭."""
        first, row = self.store.ledger_begin(run_id, step.key, step.tool, step.action)
        if row["state"] == "done":
            return None
        try:
            found = None if first else self._find(step)
            external_id = found if found is not None else self._create(run_id, step)
        except (Unclear, Refused) as e:
            unknown = isinstance(e, Unclear)
            self.store.ledger_end(step.key, "unknown" if unknown else "failed")
            return f"{_KINDS[step.kind][2]}: {'쓰였는지 알 수 없음' if unknown else '쓰지 못함'} ({e})"
        self.store.ledger_end(step.key, "done", external_id)
        return None

    def _create(self, run_id: str, step: Step) -> str:
        """쓴다. 답을 못 받으면 있는지 찾아보고, 없을 때만 한 번 더 쓴다. 보내는 것은 많아야 두 번이다."""
        ids = {r["item_key"]: r["external_id"] for r in self.store.ledger(run_id) if r["state"] == "done"}
        for last in (False, True):
            try:
                return self.tools[step.tool].create(step, ids)
            except Unclear:
                found = self._find(step)
                if found is not None:
                    return found
                if last:
                    raise

    def _find(self, step: Step) -> str | None:
        try:
            return self.tools[step.tool].find(step)
        except Refused as e:
            raise Unclear(str(e)) from e

    def _require_approval(self, run_id: str, state: dict) -> None:
        """승인 기록이 없거나 승인된 판이 아니면 쓰지 않는다."""
        run = self.store.get_run(run_id)
        if (run["status"], run["decision"], run["draft_version"]) != ("EXECUTING", "approve", state["draft_version"]):
            raise RuntimeError(f"승인되지 않은 등록: {run_id}")


def _effects(rows: list[dict]) -> list[dict]:
    """대장을 팀 결과 형식(shared/schemas/result.py 의 Effect)으로 바꾼다."""
    states = {"done": "ok", "failed": "failed"}
    return [{"tool": r["tool"], "action": r["action"], "external_id": r["external_id"], "status": states.get(r["state"], "unknown")} for r in rows]


class DryTool:
    """아무것도 쓰지 않는 도구. 진짜 도구를 붙이기 전까지 자리를 채운다."""

    def check(self) -> None:
        pass

    def find(self, step: Step) -> str | None:
        return f"dry-{step.key}"

    def create(self, step: Step, ids: dict[str, str]) -> str:
        print(f"  [가짜 등록] {_KINDS[step.kind][2]} · {step.key}")
        return f"dry-{step.key}"


def dry_tools() -> dict[str, Tool]:
    return {name: DryTool() for name in ("notion", "calendar", "slack")}
