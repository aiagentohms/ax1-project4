"""등록: 승인된 초안을 쓰기 목록으로 펴고, 대장에 적으면서 하나씩 쓴다."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Callable, Protocol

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
    """바깥 서비스 하나. notion · gcal · slack_notice 의 도구와 가짜 도구가 모두 이 모양이다."""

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
    "handover": ("slack", "notify", "승인자가 할 일"),
}


def build_plan(run_id: str, state: dict) -> list[Step]:
    """그래프 상태의 초안에서 쓸 것 전부를 순서대로 편다."""
    meeting, draft = state["meeting"], state["draft"]
    contacts, approval, present = state.get("contacts") or {}, state.get("approval") or {}, {a["name"] for a in meeting["attendees"]}

    def step(kind: str, n: int, **data) -> Step:
        tool, action, _ = _KINDS[kind]
        return Step(f"{run_id}:{kind}:{n}", tool, kind, action, {"meeting": meeting, **data})

    items = list(enumerate(draft["action_items"], 1))
    people = [
        {"name": o, "contact": contacts.get(o), "absent": o not in present, "items": [i for _, i in items if i["owner"] == o]}
        for o in dict.fromkeys(i["owner"] for _, i in items if i["owner"])
    ]
    
    direct = [p for p in people if (p["contact"] or "").startswith(("U", "W"))]
    others = [p for p in people if p not in direct]
    #: 승인자에게는 할 일을 한 통에 모은다: 본인이 맡은 일 · 직접 전할 사람 · 담당자를 정할 일. 맡은 일뿐이면 다른 담당자와 같은 알림이면 된다.
    approver, unowned = approval.get("approver"), [i for _, i in items if not i["owner"]]
    mine = [p for p in direct if p["contact"] == approver] if others or unowned else []
    return [
        step("minutes", 1, draft=draft, approved_at=approval.get("decided_at")),
        *(step("task", n, item=i) for n, i in items),
        step("meeting", 1),
        *(step("due", n, item=i) for n, i in items if i["owner"] and i["due"]),
        *(step("notice", n, to=p["contact"], people=[p], approver=approver) for n, p in enumerate((p for p in direct if p not in mine), 1)),
        *([step("handover", 1, to=approver, people=others, mine=mine, unowned=unowned)] if others or unowned else []),
    ]


def minutes_key(step: Step) -> str:
    """이 쓰기와 같은 실행의 회의록 항목 키. ids 에서 회의록 ID 를 꺼낼 때 쓴다."""
    return step.key.split(":")[0] + ":minutes:1"


def count(steps: list[Step]) -> dict[str, int]:
    """종류마다 몇 건인가. 알림 둘은 메시지 수가 아니라 사람 수로, 담당자를 정할 일은 따로 센다."""
    counts = Counter()
    for s in steps:
        counts[s.kind] += len(s.data["people"]) if s.tool == "slack" else 1
        counts["notice"] += len(s.data.get("mine", []))
        counts["unowned"] += len(s.data.get("unowned", []))
    return {kind: n for kind, n in counts.items() if n}


def outcome(run_id: str, state: dict, rows: list[dict]) -> dict:
    """끝 안내에 적을 것. 계획이 아니라 대장에 "끝남" 으로 적힌 것만 센다."""
    done = {r["item_key"]: r["external_id"] for r in rows if r["state"] == "done"}
    plan = build_plan(run_id, state)
    left = [s for s in plan if s.key not in done]
    counts = count(plan)
    return {
        "counts": count([s for s in plan if s.key in done]),
        "off_calendar": counts.get("task", 0) - counts.get("due", 0),
        "minutes_id": done.get(f"{run_id}:minutes:1"),
        #: 등록은 다 됐는데 알림만 남았으면 그 사람들의 이름. 등록이 남았으면 비운다.
        "untold": [who for s in left for who in _told(s)] if all(s.tool == "slack" for s in left) else [],
        "dry": any(i.startswith(_DRY) for i in done.values()),
    }


class Registrar:
    """그래프의 등록 노드들이 부르는 것. 그래프는 저장소와 도구를 모르고 이 객체만 안다."""

    def __init__(self, store: Store, tools: dict[str, Tool]):
        self.store = store
        self.tools = tools
        #: 등록이 어디까지 왔는지 듣는 함수. Slack 문이 자기 것으로 바꿔 끼운다. 명령줄 실행과 시험에서는 아무 일도 하지 않는다.
        self.progress: Callable[[str, int, int], None] = lambda run_id, done, total: None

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
        plan = build_plan(run_id, state)
        #: 한 건마다가 아니라 도구가 바뀔 때만 알린다. 한 건마다 메시지를 고치면 Slack 의 호출 한도에 걸린다.
        self.progress(run_id, sum(r["state"] == "done" for r in self.store.ledger(run_id)), len(plan))
        for step in plan:
            if step.kind not in kinds:
                continue
            if problem := self._write_one(run_id, step):
                problems.append(problem)
                #: 알림은 한 사람에게 못 갔다고 다른 사람을 거르지 않는다. 나머지는 하나가 막히면 거기서 멈춘다.
                if step.tool != "slack":
                    stopped = True
                    break
        rows = self.store.ledger(run_id)
        update = {"effects": _effects(rows), "errors": problems}
        if stopped:
            update["status"] = "FAILED" if all(r["state"] == "failed" for r in rows) else "MANUAL_REQUIRED"
        return update

    def verify(self, run_id: str, state: dict) -> dict:
        """계획한 것이 모두 끝났고 밖에서도 보일 때만 SUCCEEDED."""
        done = {r["item_key"]: r["external_id"] for r in self.store.ledger(run_id) if r["state"] == "done"}
        problems, missing = [], False
        for step in build_plan(run_id, state):
            if step.key not in done:
                missing = True
            elif step.tool != "slack":
                try:
                    problem = "쓴 뒤에 사라짐" if self._find(step) is None else None
                except Unclear as e:
                    problem = f"썼지만 다시 확인하지 못함 ({e})"
                if problem:
                    problems.append(f"{_label(step)}: {problem}")
                    #: 대장에서도 "끝남" 을 거둔다. 그래야 끝 안내와 결과가 확인하지 못한 것을 만들었다고 세지 않는다.
                    self.store.ledger_end(step.key, "unknown", done[step.key])
        status = "MANUAL_REQUIRED" if missing or problems else "SUCCEEDED"
        return {"status": status, "errors": problems, "effects": _effects(self.store.ledger(run_id))}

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
            return f"{_label(step)}: {'쓰였는지 알 수 없음' if unknown else '쓰지 못함'} ({e})"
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


def _told(step: Step) -> list[str]:
    """이 알림이 가지 않으면 사람이 챙겨야 하는 것."""
    unowned = step.data.get("unowned")
    return [p["name"] for p in step.data["people"] + step.data.get("mine", [])] + ([f"담당자 없는 일 {len(unowned)}건"] if unowned else [])


def _label(step: Step) -> str:
    """사람에게 보일 이름. 알림은 누구에게 못 갔는지까지 적는다."""
    label = _KINDS[step.kind][2]
    return f"{label} ({', '.join(_told(step))})" if step.tool == "slack" else label


def _effects(rows: list[dict]) -> list[dict]:
    """대장을 팀 결과 형식(shared/schemas/result.py 의 Effect)으로 바꾼다."""
    states = {"done": "ok", "failed": "failed"}
    return [{"tool": r["tool"], "action": r["action"], "external_id": r["external_id"], "status": states.get(r["state"], "unknown")} for r in rows]


#: 가짜 도구가 준 ID 는 이 글자로 시작한다. 끝 안내가 이것을 보고 "아무것도 쓰지 않았다" 고 말한다.
_DRY = "dry-"


class DryTool:
    """아무것도 쓰지 않는 도구. 계정 없이 흐름만 돌려 볼 때 쓴다 (approval_run, slack_door --dry)."""

    def check(self) -> None:
        pass

    def find(self, step: Step) -> str | None:
        return f"{_DRY}{step.key}"

    def create(self, step: Step, ids: dict[str, str]) -> str:
        print(f"  [가짜 등록] {_KINDS[step.kind][2]} · {step.key}")
        return f"{_DRY}{step.key}"


def dry_tools() -> dict[str, Tool]:
    return {name: DryTool() for name in ("notion", "calendar", "slack")}
