"""시나리오 실행기: 발제 시험 T1 ~ T8 을 봇 그대로 돌리고, 예상과 실제를 나란히 적어 남긴다. 고장을 일부러 내는 코드는 이 파일에만 있다.

사용법 (저장소 루트에서. 평소의 봇(slack_door)을 먼저 끈다. 기록은 tests/scenarios/ 에 쌓인다)
  uv run --project members/youngmin python -m meeting_note_agent.scenario_run T3    (가짜 LLM. 계정도 사람도 필요 없다)
  uv run --project members/youngmin python -m meeting_note_agent.scenario_run T1    (실제 등록. T4 와 T5 도 함께 기록한다)
  T2 · T6 · T7 · T8 도 같다. 켠 뒤 화면의 안내대로 Slack 에서 올리고 누른다. 그만두려면 Ctrl+C
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Iterable, Iterator

from . import audit, config, gcal, llm, registration, slack_door
from .approval import ApprovalService
from .registration import Refused, Step, Tool, ToolError, Unclear, build_plan, dry_tools
from .slack_door import SlackDoor
from .store import Store
from .transcript import load_eval_meeting

#: ── 1. 돌리기 전에 정해 둔 것 ──
#: 이 표가 "예상" 이다. 코드로 커밋해 두고 돌리므로, 결과를 보고 예상을 고치면 git 에 남는다.

MEETING = "P2"
RECORDS = config.MEMBER_DIR / "tests" / "scenarios"

#: 승인자 목록에 없는 사람. 실제로 있는 사람의 ID 를 쓰지 않으려고 지어낸 값이다.
OUTSIDER = "U0SCENARIO"

_EVERYTHING = ("minutes", "task", "meeting", "due", "notice", "handover")
_ENDS = ("SUCCEEDED", "REJECTED", "FAILED", "COMPENSATED", "MANUAL_REQUIRED")

#: 방금 쓴 줄은 Notion 찾기에 늦게 나올 수 있다. 둘이 생겼는데 하나만 보고 통과라고 하지 않으려고 기다린다.
_SETTLE_SECONDS = 10


@dataclass(frozen=True)
class Fault:
    """일부러 낼 고장 하나. sent 가 참이면 진짜로 쓴 뒤에 답만 버리고, 거짓이면 보내지 않고 거절한다."""
    tool: str
    action: str
    kind: str
    sent: bool = False

    def __str__(self) -> str:
        return f"{self.tool} {self.action} ({self.kind}) 첫 호출: " + ("실제로 쓴 뒤 답을 버림" if self.sent else "보내지 않고 거절")


@dataclass(frozen=True)
class Case:
    """시험 하나. left 는 끝난 뒤 밖에 남아 있어야 하는 것의 종류다. 원본 보관 1건은 언제나 남는다."""
    button: str
    status: str
    left: tuple[str, ...] = ()
    faults: tuple[Fault, ...] = ()


#: T7 의 고장을 첫 캘린더 쓰기가 아니라 사람별 일정(due)에 둔 까닭: 공통 일정이 이미 실제로 쓰인 뒤라
#: Notion 과 Calendar 두 곳의 되돌리기를 모두 진짜로 볼 수 있다.
_CALENDAR_DOWN = Fault("calendar", "create", "due")

CASES = {
    "T1": Case("승인", "SUCCEEDED", _EVERYTHING),
    "T2": Case("거절", "REJECTED"),
    "T6": Case("승인", "SUCCEEDED", _EVERYTHING, (Fault("notion", "create", "minutes", sent=True),)),
    "T7": Case("승인", "COMPENSATED", (), (_CALENDAR_DOWN,)),
    "T8": Case("승인", "MANUAL_REQUIRED", ("minutes",), (_CALENDAR_DOWN, Fault("notion", "remove", "minutes"))),
}


#: ── 2. 고장 내기 ──

class Broken:
    """도구 하나를 감싸 정해 둔 호출만 한 번씩 실패시킨다. 나머지는 진짜 도구로 그대로 간다."""

    def __init__(self, tool: Tool, faults: list[Fault]):
        self.tool, self.faults = tool, faults

    def __getattr__(self, name: str):
        #: 여기에 없는 것(check · find · tidy)을 부르면 진짜 도구의 것을 준다.
        return getattr(self.tool, name)

    def create(self, step: Step, ids: dict[str, str]) -> str:
        return self._send("create", step, ids)

    def remove(self, step: Step, external_id: str | None) -> None:
        return self._send("remove", step, external_id)

    def _send(self, action: str, step: Step, given):
        real = getattr(self.tool, action)
        fault = next((f for f in self.faults if (f.action, f.kind) == (action, step.kind)), None)
        if fault is None:
            return real(step, given)
        self.faults.remove(fault)
        #: 코드 자리의 "injected" 는 감사 기록에 그대로 남는다. 진짜 오류와 일부러 낸 오류를 기록만 보고 가를 수 있다.
        if fault.sent:
            real(step, given)
            raise Unclear("시나리오 실행기가 답을 버림", "injected")
        raise Refused("시나리오 실행기가 막음", "injected")


#: ── 3. 지켜보는 문 ──

class Stage(SlackDoor):
    """봇의 문 그대로다. P2 를 올린 실행 하나를 따라가며, 온 요청을 기억해 두었다가 한 번 더 넣는다."""

    def __init__(self, service: ApprovalService, client, channel: str, approvers: set[str], tools: dict[str, Tool], drive, **door):
        super().__init__(service, client, channel, approvers, link=tools["notion"].page_url, **door)
        #: 고장을 씌우지 않은 진짜 도구. 끝난 뒤 밖을 다시 볼 때 쓴다.
        self.tools, self.drive = tools, drive
        self.script = (config.EVAL_SET_DIR / MEETING / "script.md").read_text(encoding="utf-8-sig")
        self.run_id: str | None = None
        self.uploaded: Callable | None = None
        self.approved: Callable | None = None
        self.told = ""
        self.waiting, self.ended = threading.Event(), threading.Event()

    def on_file(self, event, body) -> None:
        super().on_file(event, body)
        if self.run_id and self.uploaded is None:
            self.uploaded = lambda event_id: SlackDoor.on_file(self, event, {**body, "event_id": event_id or body["event_id"]})

    def on_approve(self, ack, body, action) -> None:
        self.approved = partial(SlackDoor.on_approve, self, _no_ack, body, action)
        super().on_approve(ack, body, action)

    def on_edit(self, ack, body) -> None:
        self.approved = partial(SlackDoor.on_edit, self, _no_ack, body)
        super().on_edit(ack, body)

    def announce(self, run_id: str) -> None:
        super().announce(run_id)
        if self.run_id is None:
            if self.store.get_intake(run_id)["content"] != self.script:
                print(f"{MEETING} 의 전사본이 아닙니다. Slack 에서 [접수 안 함] 을 누르고 {MEETING} 을 올려 주세요.")
                return
            self.run_id = run_id
        if run_id == self.run_id:
            status = self.store.get_run(run_id)["status"]
            if status == "WAITING_APPROVAL" or status in _ENDS:
                self.waiting.set()
            if status in _ENDS:
                self.ended.set()

    def _whisper(self, body: dict, run_id: str, text: str) -> None:
        self.told = text
        #: 지어낸 사람에게는 보낼 수 없다. 무엇이라고 답하려 했는지만 남긴다.
        if body["user"]["id"] != OUTSIDER:
            super()._whisper(body, run_id, text)

    def _say(self, thread: str | None, text: str) -> None:
        self.told = text
        super()._say(thread, text)

    def press_as_outsider(self) -> None:
        """승인자가 아닌 사람이 모두 체크하고 [승인] 을 누른 것과 같은 요청을 넣는다."""
        version = self.store.get_run(self.run_id)["draft_version"]
        everything = " ".join(str(n) for n, _ in enumerate(self.store.get_draft(self.run_id, version)["action_items"]))
        state = {"values": {"check:0": {"check": {"selected_options": [{"value": everything}]}}}}
        SlackDoor.on_approve(self, _no_ack, {"user": {"id": OUTSIDER}, "state": state}, {"value": f"{self.run_id}:{version}"})

    def outside(self) -> dict[str, int]:
        """밖에 있는 것과 그 수. 저장소의 말을 옮긴 것이 아니라 Notion 과 Google 에 다시 물은 답이다."""
        state, found = self.service.review(self.run_id), {}
        run = self.store.get_run(self.run_id)
        #: DM 만은 다시 볼 권한이 없어 대장에 "끝남" 으로 적힌 것을 센다.
        sent = {r["item_key"] for r in self.store.ledger(self.run_id) if r["tool"] == "slack" and r["state"] == "done"}
        count = {"notion": self._rows, "calendar": self._events, "slack": lambda step: int(step.key in sent)}
        try:
            for step in build_plan(self.run_id, state) if state.get("draft") else []:
                found[step.key.split(":", 1)[1]] = count[step.tool](step)
            found["archive"] = int(self.drive._find(run["meeting_key"]) is not None)
            if run["status"] in ("COMPENSATED", "MANUAL_REQUIRED"):
                #: 되돌렸다면 이 실행이 새로 만든 캘린더도 없어야 한다.
                found["new_calendar"] = sum(self.tools["calendar"]._listed(name) is not None for name in self.store.made_calendars(self.run_id))
        except ToolError as e:
            found[f"다시 보지 못함 ({type(e).__name__})"] = 1
        return {what: n for what, n in found.items() if n}

    def _rows(self, step: Step) -> int:
        """항목 키가 같은 줄의 수. 도구의 find 는 하나만 가져오므로 둘이 된 것을 보지 못한다."""
        notion = self.tools["notion"]
        query = {"filter": {"property": "항목 키", "rich_text": {"equals": step.key}}}
        return len(notion.api.call("POST", f"/data_sources/{notion.sources[step.kind]}/query", json=query)["results"])

    def _events(self, step: Step) -> int:
        """일정 ID 를 항목 키로 정하므로 한 캘린더에 둘일 수 없다. 있는지만 본다."""
        calendar, name = self.tools["calendar"], gcal._name(step)
        home = self.store.calendar(name) or calendar._listed(name)
        return int(home is not None and calendar._exists(home, gcal._event_id(step)))


def _no_ack(**_) -> None:
    """다시 넣은 요청에는 응답을 기다리는 Slack 이 없다."""


#: ── 4. 돌리고 판정하기 ──

def build(name: str, path: Path, tools: dict[str, Tool], drive, client, channel: str, approvers: set[str], llm_extract=llm.extract, **door) -> Stage:
    """시험 하나의 봇을 조립한다. 등록에는 고장을 씌운 도구를 준다."""
    broken = {n: Broken(tool, list(CASES[name].faults)) for n, tool in tools.items()}
    service = ApprovalService(broken, path, llm_extract, archive=drive.save)
    return Stage(service, client, channel, approvers, tools, drive, **door)


def play(name: str, stage: Stage, wait: Callable[[threading.Event], object] = threading.Event.wait, sleep: Callable[[float], None] = time.sleep) -> Iterator[dict]:
    """사람이 Slack 에서 하는 일을 기다렸다가 판정한다. 기록할 것을 판정하는 대로 하나씩 내놓는다."""
    #: 모아서 돌려주지 않고 yield 한다. 뒤의 시험에서 연결이 끊겨도 앞에서 실제로 등록한 T1 의 기록은 이미 파일에 있다.
    try:
        wait(stage.waiting)
        if name == "T1" and not stage.ended.is_set():
            yield _outsider(stage)
            print("승인자가 아닌 사람의 누름을 넣어 봤습니다 (T5-b). 이제 [승인] 을 눌러 주세요.")
        wait(stage.ended)
    except KeyboardInterrupt:
        print("그만둡니다. 지금 상태를 그대로 기록합니다.")
    if stage.run_id is None:
        return
    if stage.store.get_run(stage.run_id)["status"] == "WAITING_APPROVAL":
        stage._cancel_reminder(stage.store.get_intake(stage.run_id))
    sleep(_SETTLE_SECONDS)
    record = _main_record(name, stage)
    yield record
    if name == "T1" and record["passed"]:
        for again in _again(stage):
            yield _replay(stage, record["actual"]["outside"], *again, sleep)


def _main_record(name: str, stage: Stage) -> dict:
    case, run = CASES[name], stage.store.get_run(stage.run_id)
    state, rows = stage.service.review(stage.run_id), _log(stage)
    plan = build_plan(stage.run_id, state) if state.get("draft") else []
    left = {s.key.split(":", 1)[1]: 1 for s in plan if s.kind in case.left}
    kinds = {s.kind for s in plan}
    checks = {
        #: 고장이 실제로 났는가. 기한 있는 할 일이 없으면 T7 의 고장은 날 자리가 없고, 그런 실행은 시험이 아니다.
        "일부러 낸 고장이 모두 일어남": sum("injected" in r.get("error", "") for r in rows) == len(case.faults),
        #: 비어 있는 계획으로도 "밖에 남은 것이 맞다" 가 통과하지 않게 한다.
        "초안에 할 일과 기한이 있음": {"task", "due"} <= kinds,
    }
    if name == "T8":
        remains = [label for label, _ in registration.outcome(stage.run_id, state, stage.store.ledger(stage.run_id))["remains"]]
        checks["남은 것을 회의록 하나로 안내함"] = remains == ["Notion 회의록"]
    real = "Slack · LLM · Drive · Notion · Calendar · DM 모두 실제 서비스 호출" + ("" if not case.faults else ". 아래 injected 만 일부러 냄")
    return _record(name, stage.run_id, (case.status, {**left, "archive": 1}), (run["status"], stage.outside()), checks, rows, real, injected=[str(f) for f in case.faults], seconds=_seconds(rows))


def _outsider(stage: Stage) -> dict:
    """T5-b. 승인자가 아닌 사람의 승인은 기록만 남고 아무것도 바꾸지 않는다."""
    since = len(_log(stage))
    stage.press_as_outsider()
    run, last = stage.store.get_run(stage.run_id), stage.store.presses(stage.run_id)[-1]
    checks = {"거부됨": (last["user"], last["action"], last["result"]) == (OUTSIDER, "approve", "denied")}
    real = "실제로 승인을 기다리는 실행에 요청을 직접 넣음. 멤버 ID 는 지어낸 것이고, 본인에게만 보이는 거부 안내는 보내지 않음"
    return _record("T5-b", stage.run_id, ("WAITING_APPROVAL", {"archive": 1}), (run["status"], stage.outside()), checks, _log(stage)[since:], real, origin=stage.run_id, answer=stage.told)


def _again(stage: Stage) -> list[tuple]:
    """T1 이 끝난 뒤 한 번 더 넣을 것: (시험, 넣는 함수, 따로 볼 것, 설명)."""
    last = lambda: stage.store.presses(stage.run_id)[-1]["result"]
    return [
        ("T4-a", lambda: stage.uploaded(None), {"말없이 넘어감": lambda: stage.told == ""}, "T1 의 파일 이벤트를 event_id 까지 그대로 다시 넣음"),
        ("T4-b", lambda: stage.uploaded("again"), {"이미 있다고 답함": lambda: "이미 접수됐거나" in stage.told}, "T1 의 파일을 새 이벤트로 다시 넣음. 파일은 Slack 에서 다시 내려받음"),
        ("T5-a", stage.approved, {"이미 처리됐다고 답함": lambda: last() == "already"}, "T1 의 승인 요청을 그대로 다시 넣음"),
    ]


def _replay(stage: Stage, before: dict[str, int], label: str, send: Callable, checks: dict[str, Callable], real: str, sleep: Callable) -> dict:
    """요청을 한 번 더 넣고, 실행의 수와 밖에 있는 것이 그대로인지 본다."""
    since, stage.told = len(_log(stage)), ""
    send()
    sleep(_SETTLE_SECONDS)
    with closing(stage.store._connect()) as db:
        runs = db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    done = {"실행이 하나": runs == 1, **{what: check() for what, check in checks.items()}}
    return _record(label, stage.run_id, ("SUCCEEDED", before), (stage.store.get_run(stage.run_id)["status"], stage.outside()), done, _log(stage)[since:], real, origin=stage.run_id)


def bad_inputs(path: Path) -> list[dict]:
    """T3. 빈 전사본과, 없는 줄 번호만 대는 LLM. 둘 다 아무것도 쓰지 않고 끝나야 한다."""
    meeting, utterances = load_eval_meeting(MEETING)
    answer = {"action_items": [{"task": "없는 줄", "owner": None, "due": None, "due_phrase": None, "status": "확정", "evidence_lines": [len(utterances) + 1]}], "decisions": [], "open_items": []}
    response = SimpleNamespace(status="completed", output_text=json.dumps(answer), model="fake", usage=None)
    client = SimpleNamespace(responses=SimpleNamespace(create=lambda **_: response))
    service = ApprovalService(dry_tools(), path, partial(llm.extract, client=client, sleep=lambda seconds: None))
    records = []
    for label, lines, calls, real in (
        ("T3-a", [], 0, "발화가 하나도 없는 입력을 그래프에 직접 넣음. Slack 으로 올리면 실행을 만들기 전에 돌려보낸다"),
        ("T3-b", utterances, 1 + config.LLM_MAX_RETRIES, "LLM 의 답만 가짜. 전사본에 없는 줄 번호를 근거로 댄다"),
    ):
        run = service.start(meeting, lines, approver=OUTSIDER)
        rows = [r for r in audit.read(audit.path_for(path)) if r["run_id"] == run["run_id"]]
        checks = {f"LLM 요청 {calls}번": sum(r["event"] == "llm" for r in rows) == calls, "바깥 호출 없음": not any(r["event"] == "tool" for r in rows)}
        written = {r["item_key"]: 1 for r in service.store.ledger(run["run_id"])}
        records.append(_record(label, run["run_id"], ("FAILED", {}), (run["status"], written), checks, rows, real))
    return records


#: ── 5. 기록 ──

_TOGETHER = {"T1": ("T1", "T4-a", "T4-b", "T5-a", "T5-b"), "T3": ("T3-a", "T3-b")}


def _log(stage: Stage) -> list[dict]:
    return [r for r in audit.read(audit.path_for(stage.store.path)) if r["run_id"] == stage.run_id]


def _seconds(rows: list[dict]) -> dict[str, float]:
    """기계가 일한 시간과, 접수와 승인을 기다린 시간까지 더한 시간."""
    first, last = (datetime.fromisoformat(r["ts"]) for r in (rows[0], rows[-1]))
    return {"working": round(audit.working_seconds(rows), 1), "total": round((last - first).total_seconds(), 1)}


def _record(label: str, run_id: str, expected: tuple, actual: tuple, checks: dict[str, bool], rows: list[dict], real: str, **extra) -> dict:
    """기록 하나. 상태와 밖에 있는 것이 예상과 같고, 따로 본 것도 모두 맞아야 통과다."""
    names = ("status", "outside")
    checks = {"상태가 같음": expected[0] == actual[0], "밖에 있는 것이 같음": expected[1] == actual[1], **checks}
    return {
        "scenario": label, "run_id": run_id, "origin_run_id": extra.pop("origin", None), "input": f"shared/eval-set/{MEETING}/script.md",
        "expected": dict(zip(names, expected)), "actual": dict(zip(names, actual)), "checks": checks, "passed": all(checks.values()), "real": real, **extra,
        #: 감사 기록에서 옮긴 것이라 글과 온전한 ID 가 없다 (D-053).
        "log": [{k: v for k, v in r.items() if k != "run_id"} for r in rows],
    }


def _code_version() -> tuple[str, bool]:
    """(커밋 해시 앞 7자리, src/ 에 커밋하지 않은 변경이 있는가)."""
    git = lambda *args: subprocess.run(["git", *args], cwd=config.MEMBER_DIR, capture_output=True, text=True).stdout.strip()
    #: src/ 만 본다. 앞에 돌린 시험의 기록 파일이 아직 커밋 전이라는 것은 코드가 바뀐 것이 아니다.
    return git("rev-parse", "--short=7", "HEAD"), bool(git("status", "--porcelain", "--", "src"))


def next_attempt(name: str, folder: Path = RECORDS) -> int:
    """이 시험의 다음 회차. 함께 기록되는 것 가운데 하나라도 있는 회차는 쓴 것으로 본다."""
    labels, n = _TOGETHER.get(name, (name,)), 1
    while any((folder / f"{label}_r{n}.json").exists() for label in labels):
        n += 1
    return n


def save(records: Iterable[dict], attempt: int, folder: Path = RECORDS) -> None:
    """회차마다 새 파일로 남긴다. 실패한 기록도 지우거나 덮어쓰지 않는다."""
    commit, dirty = _code_version()
    folder.mkdir(parents=True, exist_ok=True)
    for record in records:
        log = ",\n    ".join(json.dumps(row, ensure_ascii=False) for row in record["log"])
        about = {"attempt": attempt, "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"), "commit": commit, "uncommitted_changes": dirty}
        body = json.dumps({**record, **about, "log": []}, ensure_ascii=False, indent=2)
        path = folder / f"{record['scenario']}_r{attempt}.json"
        #: "x" 는 이미 있으면 쓰지 않고 오류를 낸다.
        with path.open("x", encoding="utf-8") as f:
            f.write(body.replace('"log": []', f'"log": [\n    {log}\n  ]' if log else '"log": []') + "\n")
        failed = [what for what, ok in record["checks"].items() if not ok]
        print(f"{'✅ 통과' if record['passed'] else '❌ 실패'}  {record['scenario']}  예상 {record['expected']['status']} · 실제 {record['actual']['status']}  {path.name}" + (f"  (어긋난 것: {', '.join(failed)})" if failed else ""))


def _guide(name: str) -> str:
    meeting, _ = load_eval_meeting(MEETING)
    people = "\n".join(f"     {a['name']} / {a['role']}" for a in meeting["attendees"])
    case = CASES[name]
    return f"""
{name}: 예상 상태 {case.status}{''.join(f'{chr(10)}  일부러 낼 고장: {f}' for f in case.faults)}
  1. 테스트 채널에 shared/eval-set/{MEETING}/script.md 를 올리고 [접수] 를 누른다. 창에 적을 것:
     제목 {meeting['title']} · 날짜 {meeting['date']} · 말한 사람마다 고를 것 (계정이 없는 사람은 `Slack 을 쓰지 않음`) 과 역할
{people}
  2. 초안이 오면 {'이 화면의 안내를 기다렸다가 ' if name == 'T1' else ''}[{case.button}] 을 누른다
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="발제 시험 T1 ~ T8 을 돌리고 기록한다")
    parser.add_argument("scenario", choices=["T3", *CASES], help="T4 와 T5 는 T1 과 함께 기록된다")
    name = parser.parse_args().scenario
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    path = config.DB_PATH.parent / "scenario" / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.db"
    attempt = next_attempt(name)
    if name == "T3":
        return save(bad_inputs(path), attempt)

    slack_door.require_env()
    lock = slack_door.alone()
    tools, drive = slack_door.real_tools(Store(path))
    slack_door.check_tools({**tools, "drive": drive})
    stage = build(name, path, tools, drive, slack_door.door_client(config.SLACK_BOT_TOKEN), config.SLACK_CHANNEL_ID, config.SLACK_APPROVERS)
    handler = slack_door.listen(stage)
    handler.connect()
    print(_guide(name))
    try:
        save(play(name, stage), attempt)
    finally:
        handler.close()


if __name__ == "__main__":
    main()
