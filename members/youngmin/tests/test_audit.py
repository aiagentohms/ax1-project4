"""감사 기록 시험: 등록 · 실패 · 되돌리기가 빠짐없이 남는지, 회의 내용과 비밀 값이 새지 않는지 본다. (네트워크 없음)"""
#: 도구는 진짜가 돌고 서버만 가짜다 (test_tools 의 World). 오류의 종류와 코드가 진짜 오류에서 나온 것이어야 하기 때문이다.
import re
import sys

import pytest

from meeting_note_agent import audit, config
from meeting_note_agent.audit import Audit, read, working_seconds

from test_graph import fake_fail
from test_tools import EVENTS, World

NOTION = "POST /v1/pages"


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    world.store = world.service.store
    return world


def log(world, run=None):
    return [r for r in read(audit.path_for(world.path)) if not run or r["run_id"] == run["run_id"]]


def statuses(rows):
    return [(r.get("status_from"), r["status_to"]) for r in rows if r["event"] == "status"]


def tools(rows, *actions):
    return [(r["tool"], r["action"], r["result"], r.get("error")) for r in rows if r["event"] == "tool" and r["action"] in actions]


def test_a_finished_run_can_be_followed_line_by_line(world):
    run = world.register()
    rows = log(world, run)
    assert run["status"] == "SUCCEEDED" and [r["seq"] for r in rows] == list(range(1, len(rows) + 1))
    assert statuses(rows) == [(None, "VALIDATED"), ("VALIDATED", "WAITING_APPROVAL"), ("WAITING_APPROVAL", "EXECUTING"), ("EXECUTING", "SUCCEEDED")]
    #: 1초 안에 여러 줄이 생긴다. 걸린 시간을 셈하려면 초보다 잘게 적혀야 한다.
    assert all(re.fullmatch(r".+T\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d", r["ts"]) for r in rows)
    [call] = [r for r in rows if r["event"] == "llm"]
    assert (call["result"], call["attempt"], call["input_tokens"], call["output_tokens"], call["cost_usd"]) == ("ok", 1, 1000, 200, 0.0002)
    [press] = [r for r in rows if r["event"] == "press"]
    assert (press["action"], press["result"], press["actor"], press["version"]) == ("approve", "applied", "…BOSS", run["draft_version"])
    #: 쓰기 전 확인 셋, 쓰기 다섯, 쓴 뒤 다시 찾기 넷(알림은 찾지 않는다). 쓴 줄은 등록 대장과 짝이 맞는다.
    assert [t[0] for t in tools(rows, "check")] == ["notion", "calendar", "slack"] and len(tools(rows, "find")) == 4
    made = [r for r in rows if r.get("action") == "create"]
    assert [(r["item_key"], r["external_id"]) for r in made] == [(r["item_key"], "…" + r["external_id"][-4:]) for r in world.store.ledger(run["run_id"])]
    assert all(r["result"] == "ok" and r["attempt"] == 1 and r["duration_ms"] >= 0 and "error" not in r for r in made)


def test_failure_and_undoing_stay_in_the_record(world):
    #: 거절당한 줄은 되돌린 뒤에도 그대로 있다. 같은 회의를 다시 등록해 성공해도 앞의 기록은 바뀌지 않는다.
    world.net.trouble[EVENTS] = [None, 400]
    run = world.register()
    rows = log(world, run)
    assert statuses(rows)[-2:] == [("EXECUTING", "COMPENSATING"), ("COMPENSATING", "COMPENSATED")]
    assert tools(rows, "create")[-1] == ("calendar", "create", "refused", "HttpRefused 400")
    assert tools(rows, "remove", "tidy") == [("calendar", "remove", "ok", None), ("notion", "remove", "ok", None), ("notion", "remove", "ok", None), ("notion", "tidy", "ok", None), ("calendar", "tidy", "ok", None)]
    removed = [r["external_id"] for r in rows if r.get("action") == "remove"]
    assert removed == [r["external_id"] for r in rows if r.get("action") == "create" and r["result"] == "ok"][::-1]
    before = audit.path_for(world.path).read_text(encoding="utf-8")
    assert world.register()["status"] == "SUCCEEDED"
    assert audit.path_for(world.path).read_text(encoding="utf-8").startswith(before)


@pytest.mark.parametrize("trouble, expected", [
    ([503], [("unclear", "Unclear 503", 1), ("none", None, None), ("ok", None, 2)]),
    (["dropped"], [("unclear", "ReadTimeout", 1), ("none", None, None), ("ok", None, 2)]),
    (["lost"], [("unclear", "ReadTimeout", 1), ("ok", None, None)]),
])
def test_unanswered_write_shows_what_was_tried(world, trouble, expected):
    #: 답을 못 받음 → 찾아봄 → (없으면) 한 번 더. 왜 두 번 보냈는지가 기록만으로 읽혀야 한다.
    world.net.trouble[NOTION] = trouble
    rows = [r for r in log(world, world.register()) if r.get("item_key", "").endswith(":minutes:1")]
    assert [(r["result"], r.get("error"), r.get("attempt")) for r in rows][: len(expected)] == expected


def test_slack_error_name_is_kept_but_not_its_text(world):
    for error, status, expected in [("channel_not_found", 200, "refused SlackApiError channel_not_found"), ("<html> 장애 안내", 502, "unclear SlackApiError 502")]:
        world.dm.error, world.dm.status = error, status
        run = world.register(error)
        last = [r for r in log(world, run) if r.get("action") == "create"][-1]
        assert f"{last['result']} {last['error']}" == expected


def test_expired_login_shows_the_code_behind_it(world):
    #: 도구가 오류를 자기 말로 바꿔 내도(구글 토큰을 받지 못함), 서버가 준 코드는 안쪽 오류에서 꺼내 적는다.
    world.net.trouble["POST /token"] = [400]
    run = world.register()
    assert run["status"] == "FAILED" and ("calendar", "check", "refused", "HttpRefused 400") in tools(log(world, run), "check")


def test_nothing_from_the_meeting_and_no_whole_id_is_written(world):
    #: 되돌리기까지 가는 실행과 끝까지 가는 실행을 다 돌린 뒤, 파일 전체에서 있으면 안 되는 글을 찾는다.
    people = {"노아름": "U0NOH0001", "임준혁": "U0LIM0001", "배수현": "U0BAE0001"}
    run = world.register(contacts=people)
    world.net.trouble[EVENTS] = [None, 400]
    world.register("m2", people)
    world.intake(content="배수현: 비밀 이야기\n")
    rejected = world.intake("m_3")
    world.service.decide(rejected["run_id"], "U0BOSS", "reject", rejected["draft_version"], reason="담당자가 틀림")
    state, text = world.service.review(run["run_id"]), audit.path_for(world.path).read_text(encoding="utf-8")
    item = state["draft"]["action_items"][0]
    secret = [
        item["task"], item["evidence"], state["meeting"]["title"], state["draft"]["decisions"][0]["text"], "비밀 이야기", "올린 파일", "담당자가 틀림", "까닭",
        "U0BOSS", "fake", *people, *people.values(), *world.net.pages, *world.net.calendars, *(e for _, e in world.net.events),
    ]
    assert len(text) > 1000 and [s for s in secret if s in text] == []
    #: 원본을 보관한 것도 한 줄로 남는다. 등록이 끝난 회의의 전사본과 회의록은 test_drive_papers.py 가 본다.
    assert tools(log(world), "archive") == [("drive", "archive", "ok", None)] * 2


def test_refused_presses_and_edits_are_recorded(world):
    run_id = world.intake()["run_id"]
    run = world.store.get_run(run_id)
    world.store.press(run_id, "U0OTHER", "approve", run["draft_version"])
    world.store.press(run_id, "U0BOSS", "open_edit", run["draft_version"])
    #: 이미 다른 상태라 바뀌지 않은 것도 상태 줄을 남기지 않는다.
    assert not world.store.transition(run_id, "EXECUTING", "COMPENSATING")
    draft = {**world.store.get_draft(run_id, run["draft_version"]), "edits": 2}
    world.store.press(run_id, "U0BOSS", "approve", run["draft_version"], new_draft=("새판", draft))
    world.store.press(run_id, "U0BOSS", "approve", run["draft_version"])
    rows = [r for r in log(world, run) if r["event"] == "press"]
    assert [(r["actor"], r["result"], r.get("edits")) for r in rows] == [("…THER", "denied", None), ("…BOSS", "applied", None), ("…BOSS", "applied", 2), ("…BOSS", "already", None)]
    #: 받아들이지 않은 누름과 창만 연 누름은 상태를 바꾸지 않는다.
    assert statuses(log(world, run))[-1] == ("WAITING_APPROVAL", "EXECUTING") and len(statuses(log(world, run))) == 3


def test_every_llm_request_is_one_line(tmp_path):
    world = World(tmp_path)
    world.llm = fake_fail
    world.start()
    world.store = world.service.store
    rows = log(world, world.intake())
    assert [(r["result"], r["attempt"]) for r in rows if r["event"] == "llm"] == [("error", 1), ("error", 2), ("error", 3)]
    assert statuses(rows)[-1] == ("VALIDATED", "FAILED")


def test_numbers_continue_after_a_restart(world):
    world.net.trouble[NOTION] = ["crash"]
    with pytest.raises(KeyboardInterrupt):
        world.register()
    #: 도중에 꺼진 호출은 "끊김" 으로 남는다.
    assert tools(log(world), "create") == [("notion", "create", "stopped", None)]
    world.start()
    world.service.recover()
    rows = log(world)
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1)) and statuses(rows)[-1] == ("EXECUTING", "SUCCEEDED")


def test_registration_goes_on_when_the_record_cannot_be_written(world):
    audit.path_for(world.path).mkdir()
    assert world.register()["status"] == "SUCCEEDED"


def test_a_broken_line_does_not_hide_the_rest(tmp_path):
    path = tmp_path / "x.audit.jsonl"
    Audit(path).add("r_1", "status", status_to="VALIDATED")
    with path.open("a", encoding="utf-8") as f:
        f.write('{"run_id": "r_1", "se\n')
    Audit(path).add("r_1", "status", status_to="PLANNED")
    assert [r["seq"] for r in read(path)] == [1, 2]


def test_waiting_for_people_is_not_working_time():
    steps = [("RECEIVED", "09:00:00"), ("VALIDATED", "10:00:00"), ("WAITING_APPROVAL", "10:00:12"), ("EXECUTING", "15:00:00"), ("COMPENSATING", "15:00:05"), ("COMPENSATED", "15:00:07.500")]
    rows = [{"event": "status", "status_to": s, "ts": f"2027-02-01T{t}+09:00"} for s, t in steps]
    rows.insert(3, {"event": "press", "ts": "2027-02-01T14:59:59+09:00"})
    assert working_seconds(rows) == 19.5


def test_reading_a_run_on_the_screen(world, monkeypatch, capsys):
    first, second = world.register("m1"), world.register("m2")
    monkeypatch.setattr(config, "DB_PATH", world.path)
    monkeypatch.setattr(config, "DRY_DB_PATH", world.path.with_name("dry.db"))

    def show(*args):
        monkeypatch.setattr(sys, "argv", ["audit", *args])
        audit.main()
        return capsys.readouterr().out

    assert show().startswith(second["run_id"]) and "기계가 일한 시간" in show()
    assert show(first["run_id"]).startswith(first["run_id"]) and second["run_id"] not in show(first["run_id"])
    #: 연습의 기록은 다른 파일이다.
    with pytest.raises(SystemExit):
        show("--dry")
