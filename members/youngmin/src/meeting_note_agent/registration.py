"""등록: 승인된 초안을 쓰기 목록으로 펴고, 대장에 적으면서 하나씩 쓴다. 도중에 막히면 쓴 것을 거꾸로 되돌린다."""
from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Protocol

from .store import Store

class ToolError(Exception):
    """바깥 서비스를 쓰다 난 오류. code 는 서버가 준 응답 코드(503)나 오류 이름(channel_not_found)이고, 없으면 None."""
    def __init__(self, message: str, code: int | str | None = None):
        super().__init__(message)
        self.code = code


class Unclear(ToolError):
    """답을 받지 못했다. 밖에 쓰였는지 모른다 (시간 초과, 5xx)."""


class Refused(ToolError):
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

    def remove(self, step: Step, external_id: str | None) -> None:
        """쓴 것을 없애고 없어진 것을 다시 본다. 이미 없으면 그대로 끝낸다. 없어졌는지 모르면 Unclear, 막히면 Refused."""
        #: external_id 가 None 이면 쓰였는지 모르는 것이다. 항목 키로 찾아서 있으면 없앤다.

    def tidy(self, run_id: str) -> None:
        """이 실행이 쓰면서 새로 만든 그릇(캘린더)을 치운다. 없으면 아무것도 하지 않는다."""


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
    approval = state.get("approval") or {}

    def step(kind: str, n: int, **data) -> Step:
        tool, action, _ = _KINDS[kind]
        return Step(f"{run_id}:{kind}:{n}", tool, kind, action, {"meeting": meeting, **data})

    #: key 는 이 할 일의 항목 키다. DM 의 체크박스가 이 값을 싣고 다녀서, 눌렀을 때 어느 할 일인지 안다 (6단계).
    items = [(n, {**item, "key": f"{run_id}:task:{n}"}) for n, item in enumerate(draft["action_items"], 1)]
    approver, groups = approval.get("approver"), by_care(state, [i for _, i in items])
    #: 승인자에게는 한 통만 보낸다. 챙길 것 없이 자기가 맡은 일만 있으면 담당자의 DM 과 같다 (D-048).
    alone = not (groups["people"] or groups["unowned"] or groups["team"])
    return [
        step("minutes", 1, draft=draft, approved_at=approval.get("decided_at")),
        *(step("task", n, item=i) for n, i in items),
        step("meeting", 1),
        *(step("due", n, item=i) for n, i in items if i["owner"] and i["due"]),
        *(step("notice", n, to=p["contact"], people=[p], approver=approver) for n, p in enumerate(groups["mine" if alone else "team"], 1)),
        *([step("handover", 1, to=approver, **groups)] if not alone else []),
    ]


def checker(state: dict, item: dict) -> str | None:
    """이 할 일을 체크하는 사람의 멤버 ID. 담당자가 Slack 을 쓰면 본인이고, 아니면 승인자다."""
    contact = (state.get("contacts") or {}).get(item["owner"]) or ""
    return contact if contact.startswith(("U", "W")) else (state.get("approval") or {}).get("approver")


def by_care(state: dict, items: list[dict]) -> dict[str, list]:
    """할 일을 승인자가 챙기는 방법으로 가른다: people(직접 전할 사람) · mine(승인자 자신) · unowned(담당자 없음) · team(자기 DM 에서 체크하는 사람)."""
    contacts, present = state.get("contacts") or {}, {a["name"] for a in state["meeting"]["attendees"]}
    approver, groups = (state.get("approval") or {}).get("approver"), {"people": [], "mine": [], "unowned": [i for i in items if not i["owner"]], "team": []}
    for o in dict.fromkeys(i["owner"] for i in items if i["owner"]):
        person = {"name": o, "contact": contacts.get(o), "absent": o not in present, "items": [i for i in items if i["owner"] == o]}
        direct = (person["contact"] or "").startswith(("U", "W"))
        groups["people" if not direct else "mine" if person["contact"] == approver else "team"].append(person)
    return groups


def revised(run_id: str, state: dict, changes: dict[str, dict]) -> dict:
    """승인된 초안에, 등록한 뒤 승인자가 고친 것(store.changes)을 겹친 상태. 고친 할 일에는 처음 값(first)과 취소 여부(cancelled)가 붙는다."""
    #: 취소한 할 일도 목록에서 빼지 않는다. 빼면 뒤의 순서가 당겨져 항목 키가 다른 할 일을 가리킨다.
    def now(n: int, item: dict) -> dict:
        change = changes.get(f"{run_id}:task:{n}")
        if not change:
            return item
        return {**item, "owner": change["owner"], "due": change["due"], "cancelled": bool(change["cancelled"]), "first": {"owner": item["owner"], "due": item["due"]}}

    items = [now(n, item) for n, item in enumerate(state["draft"]["action_items"], 1)]
    return {**state, "draft": {**state["draft"], "action_items": items}}


def minutes_key(step: Step) -> str:
    """이 쓰기와 같은 실행의 회의록 항목 키. ids 에서 회의록 ID 를 꺼낼 때 쓴다."""
    return step.key.split(":")[0] + ":minutes:1"


def shown(step: Step) -> list[dict]:
    """이 DM 에 보이는 할 일 전부."""
    people = [p for group in ("people", "mine", "team") for p in step.data.get(group, [])]
    return [i for p in people for i in p["items"]] + step.data.get("unowned", []) + step.data.get("cancelled", [])


def count(steps: list[Step]) -> dict[str, int]:
    """종류마다 몇 건인가. 알림 둘은 메시지 수가 아니라 사람 수로, 담당자를 정할 일은 따로 센다."""
    counts = Counter()
    for s in steps:
        counts[s.kind] += len(s.data["people"]) if s.tool == "slack" else 1
        counts["notice"] += len(s.data.get("mine", []))
        counts["unowned"] += len(s.data.get("unowned", []))
    return {kind: n for kind, n in counts.items() if n}


def progress(run_id: str, state: dict, rows: list[dict], undoing: bool) -> tuple[int, int]:
    """(끝난 수, 전체 수). 등록하는 중이면 계획 가운데 쓴 것, 되돌리는 중이면 쓴 것 가운데 없앤 것. rows 는 등록 대장이다."""
    if undoing:
        made = [r for r in rows if r["state"] != "failed"]
        return sum(r["state"] == "undone" for r in made), len(made)
    return sum(r["state"] == "done" for r in rows), len(build_plan(run_id, state))


def outcome(run_id: str, state: dict, rows: list[dict]) -> dict:
    """끝 안내에 적을 것. 계획이 아니라 대장에 "끝남" 으로 적힌 것만 센다."""
    done = {r["item_key"]: r["external_id"] for r in rows if r["state"] == "done"}
    unsure = {r["item_key"]: r["external_id"] for r in rows if r["state"] in ("stuck", "unknown")}
    plan = build_plan(run_id, state)
    left = [s for s in plan if s.key not in done]
    counts = count(plan)
    return {
        "counts": count([s for s in plan if s.key in done]),
        "off_calendar": counts.get("task", 0) - counts.get("due", 0),
        "minutes_id": done.get(f"{run_id}:minutes:1"),
        "untold": [who for s in left for who in _told(s)] if all(s.tool == "slack" for s in left) else [],
        "remains": [(_label(s), unsure[s.key] if s.tool == "notion" else None) for s in plan if s.key in unsure and s.tool != "slack"],
        "dry": any(i.startswith(_DRY) for i in done.values()),
    }


def audited(note: Callable, run_id: str, tool: str, action: str, send: Callable, *args, **facts):
    """바깥 호출 하나를 보내고, 어떻게 끝났든 감사 기록에 한 줄을 남긴다. 답과 오류는 그대로 돌려준다."""
    started, result, error = time.monotonic(), "stopped", None
    try:
        answer = send(*args)
        result = "none" if action == "find" and answer is None else "ok"
        if action in ("find", "create", "archive"):
            facts["external_id"] = answer
        return answer
    except Exception as e:
        result = "refused" if isinstance(e, Refused) else "unclear" if isinstance(e, Unclear) else "error"
        error = _kind_of(e)
        raise
    finally:
        note(run_id, "tool", tool=tool, action=action, result=result, error=error, duration_ms=round((time.monotonic() - started) * 1000), **facts)


def _kind_of(e: Exception) -> str:
    """오류의 종류와 코드만. 오류 글은 적지 않는다."""
    code = next((x.code for x in (e, e.__cause__) if isinstance(x, ToolError) and x.code is not None), "")
    return f"{type(e.__cause__ or e).__name__} {code}".strip()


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
                audited(self.store.note, run_id, name, "check", tool.check)
            except (Unclear, Refused) as e:
                problems.append(f"{name}: {e}")
        return {"effects": [], "errors": problems, **({"status": "FAILED"} if problems else {})}

    def write(self, run_id: str, state: dict, kinds: tuple[str, ...]) -> dict:
        """kinds 에 드는 것을 차례로 쓴다. 이미 끝난 것은 건너뛴다."""
        self._require_approval(run_id, state)
        problems, stopped = [], False
        for step in build_plan(run_id, state):
            if step.kind not in kinds:
                continue
            if problem := self._write_one(run_id, step):
                problems.append(problem)
                if step.tool != "slack":
                    stopped = True
                    break
        rows = self.store.ledger(run_id)
        update = {"effects": _effects(rows), "errors": problems}
        if stopped:
            update["status"] = "FAILED" if all(r["state"] == "failed" for r in rows) else "COMPENSATING"
        return update

    def compensate(self, run_id: str, state: dict) -> dict:
        """이 실행이 쓴 것을 만든 순서의 거꾸로 없앤다. 모두 없어진 것을 봤을 때만 COMPENSATED."""
        self.store.transition(run_id, "EXECUTING", "COMPENSATING")
        rows = [r for r in reversed(self.store.ledger(run_id)) if r["state"] != "failed"]
        steps, problems = {s.key: s for s in build_plan(run_id, state)}, []
        for row in rows:
            if row["state"] == "undone":
                continue
            step, external_id = steps[row["item_key"]], row["external_id"]
            try:
                self._call(step, "remove", external_id, external_id=external_id)
                self.store.ledger_end(step.key, "undone", external_id)
            except (Unclear, Refused) as e:
                self.store.ledger_end(step.key, "stuck" if external_id else "unknown", external_id)
                problems.append(f"{_label(step)}: 되돌리지 못함 ({e})")
        for name in dict.fromkeys(r["tool"] for r in self.store.ledger(run_id)):
            try:
                audited(self.store.note, run_id, name, "tidy", self.tools[name].tidy, run_id)
            except (Unclear, Refused) as e:
                problems.append(f"새로 만든 빈 캘린더: 지우지 못함 ({e})")
        status = "MANUAL_REQUIRED" if problems else "COMPENSATED"
        return {"status": status, "errors": problems, "effects": _effects(self.store.ledger(run_id))}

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
                return self._call(step, "create", ids, attempt=1 + last)
            except Unclear:
                found = self._find(step)
                if found is not None:
                    return found
                if last:
                    raise

    def _find(self, step: Step) -> str | None:
        try:
            return self._call(step, "find")
        except Refused as e:
            raise Unclear(str(e)) from e

    def _call(self, step: Step, action: str, *args, **facts):
        """이 쓰기를 맡은 도구의 action(find · create · remove)을 부른다."""
        return audited(self.store.note, step.key.split(":")[0], step.tool, action, getattr(self.tools[step.tool], action), step, *args, item_key=step.key, **facts)

    def _require_approval(self, run_id: str, state: dict) -> None:
        """승인 기록이 없거나 승인된 판이 아니면 쓰지 않는다."""
        run = self.store.get_run(run_id)
        if (run["status"], run["decision"], run["draft_version"]) != ("EXECUTING", "approve", state["draft_version"]):
            raise RuntimeError(f"승인되지 않은 등록: {run_id}")


def _told(step: Step) -> list[str]:
    """이 알림이 가지 않으면 사람이 챙겨야 하는 것."""
    unowned = step.data.get("unowned")
    told = [p["name"] for p in step.data["people"] + step.data.get("mine", [])] + ([f"담당자 없는 일 {len(unowned)}건"] if unowned else [])
    #: 전할 것 없이 진행만 보이는 DM 도 있다. 이름이 비면 끝 안내가 무엇이 안 갔는지 말하지 못한다.
    return told or ["팀 진행 확인"]


def _label(step: Step) -> str:
    """사람에게 보일 이름. 알림은 누구에게 못 갔는지까지 적는다."""
    label = _KINDS[step.kind][2]
    return f"{label} ({', '.join(_told(step))})" if step.tool == "slack" else label


def _effects(rows: list[dict]) -> list[dict]:
    """대장을 팀 결과 형식(shared/schemas/result.py 의 Effect)으로 바꾼다."""
    states = {"done": "ok", "failed": "failed", "undone": "compensated", "stuck": "compensation_failed"}
    return [{"tool": r["tool"], "action": r["action"], "external_id": r["external_id"], "status": states.get(r["state"], "unknown")} for r in rows]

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

    def remove(self, step: Step, external_id: str | None) -> None:
        print(f"  [가짜 되돌리기] {_KINDS[step.kind][2]} · {step.key}")

    def tidy(self, run_id: str) -> None:
        pass


def dry_tools() -> dict[str, Tool]:
    return {name: DryTool() for name in ("notion", "calendar", "slack")}
