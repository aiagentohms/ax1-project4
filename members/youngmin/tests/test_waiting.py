"""기다리는 동안의 화면 시험: 봇이 일하는 동안 메시지가 움직이는지, 끝나거나 멈추면 그 모습도 바뀌는지 본다. (네트워크 없음)"""
import json
import re
import threading
import time
from types import SimpleNamespace

import pytest

from meeting_note_agent import slack_door, slack_view as view
from meeting_note_agent.graph import draft_version
from meeting_note_agent.registration import Refused

from test_approval import start
from test_graph import fake_ok
from test_recording import Booth
from test_slack import BOSS, World, draft_of


REAL = slack_door._BEAT, slack_door._SLOW_BEAT, slack_door._QUICK_BEATS


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """3초마다 움직이는 화면을 시험에서는 0.01초마다 움직이게 한다."""
    monkeypatch.setattr(slack_door, "_BEAT", 0.01)
    monkeypatch.setattr(slack_door, "_SLOW_BEAT", 0.01)


def said(call):
    """메시지 하나에 보이는 글 전부."""
    return json.dumps(call.get("blocks") or call.get("view"), ensure_ascii=False)


def until(true, seconds=5):
    """다른 스레드가 하는 일이 true 가 될 때까지 기다린다."""
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "기다린 일이 일어나지 않음"
        time.sleep(0.002)


def moved(world, words, since=0):
    """words 가 적힌 채로 다시 그려진 화면들의 글."""
    return [t for t in (said(a) for a in world.slack.calls("chat.update")[since:]) if words in t]


def test_draft_shows_that_it_is_working_until_it_is_done(tmp_path):
    seen = []

    def slow(*args):
        #: LLM 이 답하지 않는 동안 화면이 세 번 움직일 때까지 붙잡아 둔다.
        until(lambda: len(moved(world, "초안을 만드는 중입니다")) > 3)
        seen.extend(moved(world, "초안을 만드는 중입니다"))
        return fake_ok(*args)

    world = World(tmp_path, llm_extract=slow)
    world.upload()
    world.accept()
    #: 모래시계가 번갈아 뒤집히고 막대가 한 칸씩 간다. 처음에는 "방금 시작" 이다.
    assert "⏳ *초안을 만드는 중입니다*" in seen[0] and "방금 시작" in seen[0] and "🟦⬜" in seen[0]
    assert "⌛ *초안을 만드는 중입니다*" in seen[1] and "⬜🟦⬜" in seen[1] and "⏳" in seen[2]
    #: 어디까지 왔는지: 접수는 끝났고 초안을 만드는 중이다.
    assert "✅ 접수  ›  ⏳ *초안*  ›  ⬜ 승인  ›  ⬜ 등록" in seen[0] and "받아쓰기" not in seen[0]
    #: 끝난 뒤에 늦게 도착한 "만드는 중" 이 없다. 마지막 접수 메시지는 사람의 차례라고 말한다.
    run_id = world.last_button("open_accept")
    intake_ts = world.store.get_intake(run_id)["intake_ts"]
    last = [said(a) for a in world.slack.calls("chat.update") if a["ts"] == intake_ts][-1]
    assert "중입니다" not in last and "✅ 초안  ›  🙋 *승인*" in last
    before = len(world.slack.sent)
    time.sleep(0.05)
    assert len(world.slack.sent) == before


def test_registration_moves_where_the_button_was(tmp_path):
    world, seen = World(tmp_path), {}
    create = world.tool.create

    def slow(step, ids):
        if step.kind == "meeting":
            #: 여기까지 회의록과 할 일을 썼다. 그 뒤에 그린 화면이 둘 나올 때까지 붙잡아 둔다 (하나는 그 전에 읽은 수일 수 있다).
            since = len(world.slack.calls("chat.update"))
            until(lambda: len(moved(world, "등록하는 중입니다*", since)) > 1)
            seen["all"] = moved(world, "등록하는 중입니다*")
        return create(step, ids)

    world.tool.create, world.tool.find = slow, lambda step: "id" if "all" in seen else None
    world.upload()
    world.accept()
    approval_ts = world.store.get_intake(world.last_button("open_accept"))["approval_ts"]
    world.click("approve", world.last_button("approve"))
    first, last = seen["all"][0], seen["all"][-1]
    #: 버튼이 있던 메시지에 몇 건이 끝났는지 막대와 수로 보인다. 수는 등록 대장에서 센다.
    total = first.split("건 가운데 0건")[0].split()[-1]
    assert "⬜" * view.BAR in first and '"actions"' not in first and int(total) > 3
    done = last.split(f"{total}건 가운데 ")[1].split("건")[0]
    assert done == "2" and "🟩" in last
    assert all(a["ts"] == approval_ts for a in world.slack.calls("chat.update") if "등록하는 중입니다*" in said(a))
    #: 끝나면 그 자리에 끝났다고 적힌다.
    end = [said(a) for a in world.slack.calls("chat.update") if a["ts"] == approval_ts][-1]
    assert "✅ 끝났습니다" in end and "중입니다" not in end
    assert "✅ 승인  ›  ✅ 등록" in said(world.slack.calls("chat.update")[-1]) or "✅ 승인  ›  ✅ 등록" in "".join(said(a) for a in world.slack.calls("chat.update")[-3:])


def test_total_is_the_same_from_the_first_screen(tmp_path):
    #: 첫 화면은 그래프가 움직이기 전에 그린다. 그때는 승인자와 고친 초안이 아직 그래프에 없다. 그래프만 보고 세면 도중에 전체 수가 바뀐다.
    world, made = World(tmp_path), set()

    def slow(step, ids):
        since = len(world.slack.calls("chat.update"))
        until(lambda: moved(world, "등록하는 중입니다*", since))
        made.add(step.key)
        return "id"

    world.tool.create, world.tool.find = slow, lambda step: "id" if step.key in made else None
    world.upload()
    #: 승인자가 자기 일만 맡았다. 승인자를 모르고 세면 남에게 보낼 알림이 하나 더 있는 것으로 보인다.
    world.accept(people=f"배수현 / 진행\n임준혁 / 총무 / {BOSS}\n노아름 / 디자인 / 외부")
    run_id = world.last_button("open_accept")
    draft = {**draft_of(("하나", "임준혁", "2027-02-10", "확정"), ("둘", "임준혁", None, "확정")), "edits": 1}
    world.store.save_draft(run_id, draft_version(draft), draft)
    world.click("approve", f"{run_id}:{draft_version(draft)}")
    totals = [re.search(r"(\d+)건 가운데", t)[1] for t in moved(world, "등록하는 중입니다*")]
    #: 회의록 1 · 할 일 2 · 회의 일정 1 · 기한 1 · 알림 1.
    assert {*totals} == {"6"} and len(made) == 6 and world.status(run_id) == "SUCCEEDED"


def test_undoing_is_counted_too(tmp_path):
    world = World(tmp_path)

    def create(step, ids):
        if step.kind == "meeting":
            raise Refused("403")
        return "id"

    def remove(step, external_id):
        until(lambda: moved(world, "되돌리는 중입니다"))

    world.tool.create, world.tool.remove = create, remove
    world.upload()
    world.accept()
    world.click("approve", world.last_button("approve"))
    #: 쓴 것은 둘(회의록과 할 일)이다. 막힌 것은 되돌릴 것이 아니라 세지 않는다.
    first = moved(world, "되돌리는 중입니다")[0]
    assert "2건 가운데 0건" in first and world.status(world.last_button("open_accept")) == "COMPENSATED"


def test_filing_the_papers_is_shown_too(tmp_path):
    world = World(tmp_path)

    def archive(key, kind, *more):
        if kind == "transcript":
            since = len(world.slack.calls("chat.update"))
            until(lambda: moved(world, "전사본과 회의록을 Drive 에 넣는 중입니다", since))
        return "f1"

    world.service.archive = archive
    world.upload()
    world.accept()
    world.click("approve", world.last_button("approve"))
    #: 파일까지 다 넣은 뒤에야 끝났다고 그린다.
    texts = [said(a) for a in world.slack.calls("chat.update")]
    assert max(n for n, t in enumerate(texts) if "넣는 중입니다" in t) < min(n for n, t in enumerate(texts) if "✅ 끝났습니다" in t)
    assert "Drive 에 넣지 못했습니다" not in world.slack.said()


def test_rejected_message_does_not_point_to_a_result(tmp_path):
    world = World(tmp_path)
    world.upload()
    world.accept()
    world.submit("reject", world.last_button("open_reject"), {"reason": {"value": "다시 회의하기로 함"}})
    last = said(world.slack.calls("chat.update")[-1])
    assert "님이 거절했습니다" in last and "끝났습니다. 결과는" not in last and "확인할 것이 있습니다" not in last


def test_moving_line_never_sends_the_approval_message(tmp_path):
    #: 초안을 저장하고 상태를 바꾸기 전의 짧은 사이에 화면이 움직일 수 있다. 그때 승인 메시지를 보내면 버튼 없는 승인 요청이 먼저 간다.
    world = World(tmp_path)
    world.service.proceed = lambda run_id: None
    world.upload()
    world.accept()
    run_id, posts = world.last_button("open_accept"), len(world.slack.calls("chat.postMessage"))
    world.store.save_draft(run_id, "v1", draft_of(("가", None, None, "확정")))
    world.door._show_work(run_id, 1, 3)
    last = world.slack.calls("chat.update")[-1]
    assert len(world.slack.calls("chat.postMessage")) == posts and "초안을 만드는 중입니다" in said(last) and last["ts"] == world.store.get_intake(run_id)["intake_ts"]


def test_board_is_drawn_only_when_it_changed(tmp_path):
    #: 현황판을 고치는 데 1 ~ 2초가 걸린다. 봇이 일하는 동안에는 바뀔 것이 없으니 그만큼 더 기다리게 하지 않는다.
    world, drawn = World(tmp_path), []
    world.door.board = SimpleNamespace(draw=lambda run_id: drawn.append(world.status(run_id)))
    world.upload()
    world.accept()
    world.click("approve", world.last_button("approve"))
    assert drawn == ["WAITING_APPROVAL", "SUCCEEDED"]


def test_a_crash_does_not_look_like_working(tmp_path):
    world = World(tmp_path)

    def crash(run_id):
        until(lambda: len(moved(world, "초안을 만드는 중입니다")) > 1)
        raise RuntimeError("꺼짐")

    world.service.proceed = crash
    world.upload()
    world.accept()
    last = said(world.slack.calls("chat.update")[-1])
    assert "⏸️ *멈췄습니다*" in last and "중입니다" not in last and "처리가 중간에 멈췄습니다" in world.slack.said()


def test_runs_from_the_command_line_have_nothing_to_draw(tmp_path, caplog):
    #: approval_run 으로 시작한 실행에는 Slack 메시지가 없다. 봇을 켤 때 함께 이어지지만, 그릴 것도 멈췄다고 말할 곳도 없다.
    world = World(tmp_path)
    world.service.proceed = lambda run_id: (_ for _ in ()).throw(RuntimeError("꺼짐"))
    with pytest.raises(RuntimeError):
        start(world.service)
    [run_id] = world.store.unfinished()
    world.door._advance(run_id)
    assert world.slack.sent == [] and f"실행 {run_id} 이 멈춤" in caplog.text and "고치지 못함" not in caplog.text


def test_nothing_is_drawn_after_the_work_ends():
    #: 늦게 끝난 그리기 하나가 "끝났습니다" 위에 "하는 중입니다" 를 다시 그릴 수 있다. 그래서 마지막 그리기를 기다렸다가 나온다.
    door, drawing = object.__new__(slack_door.SlackDoor), []

    def slow(beat, seconds):
        drawing.append("시작")
        time.sleep(0.05)
        drawing.append("끝")

    with door._alive(slow):
        until(lambda: drawing)
    assert drawing[-1] == "끝"


def test_slack_trouble_while_moving_does_not_stop_the_work(tmp_path):
    tried = []

    def slow(*args):
        until(lambda: len(tried) > 2)
        world.slack.api_call = real
        return fake_ok(*args)

    world = World(tmp_path, llm_extract=slow)
    real = world.slack.api_call

    def broken(method, **args):
        if method == "chat.update" and "초안을 만드는 중" in str(args):
            tried.append(1)
            raise ConnectionResetError("끊김")
        return real(method, **args)

    world.slack.api_call = broken
    world.upload()
    world.accept()
    assert world.status(world.last_button("open_accept")) == "WAITING_APPROVAL"


def test_recording_moves_while_downloading_and_listening(tmp_path):
    booth, seen = Booth(tmp_path), {}
    save, fetch = booth.door.fetch_to, booth.stt.fetch

    def slow_save(*args):
        until(lambda: len(moved(booth, "녹음을 내려받는 중입니다")) > 1)
        return save(*args)

    def slow_fetch(job):
        until(lambda: len(moved(booth, "받아쓰는 중입니다")) > 2)
        seen["heard"] = moved(booth, "받아쓰는 중입니다")
        return fetch(job)

    booth.door.fetch_to, booth.stt.fetch = slow_save, slow_fetch
    booth.record()
    run_id = booth.last_button("transcribe")
    #: 내려받는다고 적은 그 메시지가 접수 메시지가 된다. 스레드에 글이 하나 더 생기지 않는다.
    [first] = booth.slack.calls("chat.postMessage")
    assert "녹음을 내려받는 중입니다" in said(first) and first["thread_ts"] == "100.0"
    assert booth.store.get_intake(run_id)["intake_ts"] == "2.0"
    assert "🙋 *받아쓰기*  ›  ⬜ 접수" in said(booth.slack.calls("chat.update")[-1])
    booth.click("transcribe", run_id)
    assert "⏳ *받아쓰기*  ›  ⬜ 접수" in seen["heard"][0] and "30분이 넘게" in seen["heard"][0]
    assert "✅ 받아쓰기  ›  🙋 *접수*" in said(booth.slack.calls("chat.update")[-1]) and "중입니다" not in said(booth.slack.calls("chat.update")[-1])


def test_late_drawing_does_not_cover_what_was_just_pressed(tmp_path):
    #: 받아쓰는 도중에 [접수 안 함] 을 눌렀다. 이미 나가고 있던 "받아쓰는 중" 이 늦게 도착해도, 마지막에 보이는 것은 방금 누른 결과다.
    booth, leaving = Booth(tmp_path), threading.Event()
    real, fetch = booth.slack.api_call, booth.stt.fetch

    def late(method, **args):
        if method == "chat.update" and "받아쓰는 중입니다" in str(args):
            leaving.set()
            time.sleep(0.05)
        return real(method, **args)

    def press(job):
        leaving.clear()
        assert leaving.wait(5)
        booth.click("decline", run_id)
        return fetch(job)

    booth.record()
    run_id = booth.last_button("transcribe")
    booth.slack.api_call, booth.stt.fetch = late, press
    booth.click("transcribe", run_id)
    last = said(booth.slack.calls("chat.update")[-1])
    assert booth.status(run_id) == "REJECTED" and "접수하지 않았습니다" in last and "중입니다" not in last


@pytest.mark.parametrize("trouble, words", [("lost", "녹음을 내려받지 못했습니다"), ("again", "이미 접수됐거나")])
def test_download_that_ends_early_says_so_in_place(tmp_path, trouble, words):
    booth = Booth(tmp_path)
    if trouble == "again":
        booth.record()
    else:
        booth.sound = OSError("끊김")
    posts, before = len(booth.slack.calls("chat.postMessage")), len(booth.slack.calls("chat.update"))
    booth.record(name="다시.m4a")
    #: "내려받는 중" 이 남아 있으면 기다리는 사람은 끝난 줄 모른다.
    assert len(booth.slack.calls("chat.update")) > before
    end = booth.slack.calls("chat.update")[-1]
    assert words in said(end) and words in end["text"] and "중입니다" not in said(end) and len(booth.slack.calls("chat.postMessage")) == posts + 1


def test_turning_on_moves_the_screen_of_what_was_left(tmp_path, monkeypatch):
    #: 초안을 만들다 꺼졌다. 다시 켜면 멈춰 있던 화면이 움직이고 끝까지 간다.
    world = World(tmp_path)
    world.service.proceed = lambda run_id: (_ for _ in ()).throw(RuntimeError("꺼짐"))
    world.upload()
    world.accept()
    run_id, seen = world.last_button("open_accept"), []

    def slow(*args):
        since = len(world.slack.calls("chat.update"))
        until(lambda: moved(world, "초안을 만드는 중입니다", since))
        seen.append(1)
        return fake_ok(*args)

    after = World(tmp_path, slack=world.slack, llm_extract=slow)
    monkeypatch.setattr("sys.argv", ["slack_door", "--dry"])
    for name, fake in {
        "require_env": lambda dry: None, "check_tools": lambda tools: None, "ApprovalService": lambda *a, **more: after.service, "SlackDoor": lambda *a, **more: after.door,
        "open_recorder": lambda store: (None, "녹음은 받지 않습니다"), "listen": lambda door: type("H", (), {"start": lambda self: None})(),
    }.items():
        monkeypatch.setattr(slack_door, name, fake)
    slack_door.main()
    assert seen == [1] and after.status(run_id) == "WAITING_APPROVAL" and after.last_button("approve").startswith(run_id)


def test_what_the_moving_line_says():
    def line(*args):
        return view.live(*args)[0]["text"]["text"]
    assert line("VALIDATED", 1, 59).startswith("⌛ *초안을 만드는 중입니다* · 59초째") and "· 1분 0초째" in line("running", 20, 60) and "61분 5초째" in line("running", 9, 3665)
    #: 막대는 끝까지 가면 처음으로 돌아온다. 언제나 열 칸이고 한 칸만 파랗다.
    bars = [line("sending", n, n).split("\n")[1] for n in range(view.BAR + 1)]
    assert len({*bars}) == view.BAR and bars[0] == bars[-1] and {b.count("🟦") + b.count("⬜") for b in bars} == {view.BAR}
    #: 수를 알면 찬 만큼 채운다. 다 끝나기 전에는 가득 차지 않는다.
    assert line("EXECUTING", 0, 3, (0, 7)).endswith("⬜" * 10 + " 7건 가운데 0건") and line("EXECUTING", 0, 3, (6, 7)).endswith("🟩" * 8 + "⬜" * 2 + " 7건 가운데 6건")
    assert line("COMPENSATING", 0, 3, (3, 3)).endswith("🟩" * 10 + " 3건 가운데 3건") and "가운데" not in line("COMPENSATING", 0, 3, (0, 0))
    assert "초가 올라가는 동안은" in view.live("VALIDATED", 0, 0)[1]["elements"][0]["text"]
    #: 알림만 확인되지 않은 회의(D-045)도 파일을 넣는 동안에는 똑같이 움직인다.
    assert view.live("MANUAL_REQUIRED", 1, 5) == view.live("SUCCEEDED", 1, 5) != []
    #: 사람을 기다리는 상태에는 움직이는 줄이 없다.
    assert view.live("WAITING_APPROVAL", 3, 9) == view.live("RECEIVED", 3, 9) == view.live("REJECTED", 3, 9) == []


@pytest.mark.parametrize("status, decision, steps", [
    ("RECEIVED", None, "🙋 *접수*  ›  ⬜ 초안  ›  ⬜ 승인  ›  ⬜ 등록"),
    ("WAITING_APPROVAL", None, "✅ 접수  ›  ✅ 초안  ›  🙋 *승인*  ›  ⬜ 등록"),
    ("EXECUTING", "approve", "✅ 접수  ›  ✅ 초안  ›  ✅ 승인  ›  ⏳ *등록*"),
    ("SUCCEEDED", "approve", "✅ 접수  ›  ✅ 초안  ›  ✅ 승인  ›  ✅ 등록"),
    ("REJECTED", "reject", "✅ 접수  ›  ✅ 초안  ›  🚫 *승인*  ›  ⬜ 등록"),
    ("FAILED", None, "✅ 접수  ›  ⚠️ *초안*  ›  ⬜ 승인  ›  ⬜ 등록"),
    ("FAILED", "approve", "✅ 접수  ›  ✅ 초안  ›  ✅ 승인  ›  ⚠️ *등록*"),
    ("COMPENSATED", "approve", "✅ 접수  ›  ✅ 초안  ›  ✅ 승인  ›  ⚠️ *등록*"),
    ("MANUAL_REQUIRED", "approve", "✅ 접수  ›  ✅ 초안  ›  ✅ 승인  ›  ⚠️ *등록*"),
])
def test_where_we_are_is_always_on_top(status, decision, steps):
    run = {"run_id": "r", "status": status, "decision": decision, "approver": BOSS}
    first = view.intake_message(run, "회의.md", [{"speaker": "가", "text": "네"}], 0)[0]["text"]["text"]
    assert first == steps
    assert view.intake_message(run, "회의.m4a", [{"speaker": "가", "text": "네"}], 0, recorded=True)[0]["text"]["text"] == "✅ 받아쓰기  ›  " + steps


def test_the_screen_slows_down_after_a_minute(monkeypatch):
    #: 한 시간이 걸릴 수 있는 받아쓰기를 3초마다 고치면 회의 몇 개가 Slack 의 호출 한도를 다 쓴다.
    assert REAL == (3, 10, 20)
    monkeypatch.setattr(slack_door, "_SLOW_BEAT", 100)
    beats, door = [], object.__new__(slack_door.SlackDoor)
    with door._alive(lambda beat, seconds: beats.append(beat)):
        until(lambda: len(beats) == 20)
        time.sleep(0.05)
    #: 느려진 뒤에도 일이 끝나면 기다리지 않고 바로 나온다.
    assert beats == [*range(1, 21)]
