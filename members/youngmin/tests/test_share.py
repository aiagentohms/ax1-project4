"""채널에 올리는 회의록 시험: 등록이 끝난 회의만, 한 번만, 스레드가 아니라 채널에 올라가는지 본다. (네트워크 없음)"""
import json
import sqlite3
from contextlib import closing

import pytest
from slack_sdk.errors import SlackApiError

from meeting_note_agent import audit, slack_view as view
from meeting_note_agent.registration import Refused, Unclear, dry_tools
from meeting_note_agent.store import Store

from test_slack import BOSS, CHANNEL, MEMBER, SCRIPT, World, draft_of

WITH_MEMBER = f"배수현 / 진행\n임준혁 / 총무 / {MEMBER}\n노아름 / 디자인 / 외부"


def shared(world):
    """스레드가 아니라 채널에 바로 올라간 글들."""
    return [a for a in world.slack.calls("chat.postMessage") if a["channel"] == CHANNEL and not a.get("thread_ts")]


def approve(world, people=WITH_MEMBER, **changes):
    world.upload()
    world.accept(people=people, **changes)
    run_id = world.last_button("approve").split(":")[0]
    world.click("approve", world.last_button("approve"))
    return run_id


def text_of(call):
    return json.dumps(call["blocks"], ensure_ascii=False)


def test_approved_minutes_go_to_the_channel(tmp_path):
    world = World(tmp_path)
    world.door.link = lambda page_id: "https://notion.example/m"
    world.upload()
    world.accept(people=WITH_MEMBER)
    assert shared(world) == []
    world.click("approve", world.last_button("approve"))
    [post] = shared(world)
    run_id = world.last_button("open_accept")
    first = text_of(post)
    #: 승인 메시지에 있던 결정 · 할 일 · 근거가 그대로 있고, 승인자에게만 하던 말과 버튼은 없다.
    #: 제목은 Drive 폴더의 이름과 같다.
    assert post["blocks"][0]["text"]["text"] == "2027-02-01 회식 준비" and "2027-02-01 회식 준비" in post["text"]
    assert "✅ 결정" in first and "할 일 1건" in first and "rich_text_preformatted" in first
    assert "<https://notion.example/m|Notion 에서 보기>" in first and "<https://example.slack.com/x|스레드 보기>" in first and f"<@{BOSS}> 님이 승인했습니다" in first
    for only_for_approver in ("초안을 확인해 주세요", "주의해서 볼 것", "결정권자", "승인하면 만들 것", '"actions"', "checkboxes"):
        assert only_for_approver not in first
    #: 할 일을 맡은 사람은 이미 DM 을 받는다. 처음 보낼 때는 @ 없이 보내고 곧바로 고친다.
    ts = world.store.get_intake(run_id)["minutes_ts"]
    [redrawn] = [text_of(a) for a in world.slack.calls("chat.update") if a["ts"] == ts]
    assert MEMBER not in first and f'"user_id": "{MEMBER}"' in redrawn
    #: 스레드의 끝 안내에서 채널에 올린 글로 갈 수 있다.
    assert "<https://notion.example/m|회의록 보기> · <https://example.slack.com/x|채널에 올린 글>" in world.slack.said()
    #: 감사 기록에는 올렸다는 것만 남고 회의록의 글은 남지 않는다 (D-053).
    [row] = [r for r in audit.read(audit.path_for(world.store.path)) if r.get("action") == "share"]
    assert (row["tool"], row["result"], row["run_id"]) == ("slack", "ok", run_id) and "회식" not in str(row)


def test_what_was_changed_in_the_window_is_what_is_shared(tmp_path):
    world = World(tmp_path)
    world.upload()
    world.accept(people=WITH_MEMBER)
    run_id = world.last_button("approve").split(":")[0]
    draft = draft_of(("새로 적은 일", "임준혁", "2027-02-10", "확정"), ("확인 못 한 일", None, None, "확인 필요"))
    world.store.save_draft(run_id, "edited", {**draft, "edits": 1})
    world.click("approve", f"{run_id}:edited", checks=[1])
    [post] = shared(world)
    assert "새로 적은 일" in text_of(post) and "2027-02-10 (수)" in text_of(post) and "담당자 없음" in text_of(post)


@pytest.mark.parametrize("trouble", ["dry", "undone", "stuck", "rejected"])
def test_meetings_that_were_not_registered_are_not_shared(tmp_path, trouble):
    world = World(tmp_path)

    def refuse(step, *more):
        if step.kind == "task":
            raise Refused("403")
        return "id"

    if trouble == "dry":
        world.service.registrar.tools = dry_tools()
    elif trouble in ("undone", "stuck"):
        world.tool.create = refuse
    if trouble == "stuck":
        world.tool.remove = lambda step, i: (_ for _ in ()).throw(Refused("403"))
    if trouble == "rejected":
        world.upload()
        world.accept()
        world.submit("reject", world.last_button("open_reject"), {"reason": {"value": "x"}})
    else:
        approve(world)
    assert world.status(world.last_button("open_accept")) == {"dry": "SUCCEEDED", "undone": "COMPENSATED", "stuck": "MANUAL_REQUIRED", "rejected": "REJECTED"}[trouble]
    assert shared(world) == [] and "채널에" not in world.slack.said()


def test_shared_even_when_only_the_notice_is_unsure(tmp_path):
    world = World(tmp_path)
    create = world.tool.create

    def unsure(step, ids):
        if step.tool == "slack":
            raise Unclear("시간 초과")
        return create(step, ids)

    world.tool.create, world.tool.find = unsure, lambda step: (_ for _ in ()).throw(Unclear("모름")) if step.tool == "slack" else f"fake-{step.key}" if world.tool.drafts else None
    run_id = approve(world)
    assert world.status(run_id) == "MANUAL_REQUIRED" and len(shared(world)) == 1 and "등록은 끝났지만" in world.slack.said() and "채널에 올린 글" in world.slack.said()


def test_channel_trouble_does_not_hide_the_result(tmp_path):
    world = World(tmp_path)
    real = world.slack.api_call

    def broken(method, **args):
        if method == "chat.postMessage" and not (args.get("json") or args.get("params") or {}).get("thread_ts"):
            raise SlackApiError("x", {"error": "restricted_action"})
        return real(method, **args)

    world.slack.api_call = broken
    run_id = approve(world)
    assert world.status(run_id) == "SUCCEEDED" and world.store.get_intake(run_id)["announced"] == "SUCCEEDED"
    assert "등록했습니다" in world.slack.said() and "채널에 올렸는지 확인하지 못했습니다" in world.slack.said()
    assert [r["result"] for r in audit.read(audit.path_for(world.store.path)) if r.get("action") == "share"] == ["error"]


def test_restart_does_not_share_twice(tmp_path):
    world = World(tmp_path)
    world.door._say = lambda *a: (_ for _ in ()).throw(RuntimeError("올린 뒤 꺼짐"))
    approve(world)
    assert len(shared(world)) == 1 and "등록했습니다" not in world.slack.said()
    after = World(tmp_path, slack=world.slack)
    [run_id] = after.store.unannounced()
    after.door.announce(run_id)
    assert len(shared(after)) == 1 and "등록했습니다" in after.slack.said() and after.store.unannounced() == []


def test_storage_made_before_this_gets_the_new_column(tmp_path):
    #: 이미 쓰던 runs.db 에는 minutes_ts 칸이 없다. 봇을 새로 켜면 생기고, 있던 회의는 그대로다.
    path = tmp_path / "runs.db"
    world = World(tmp_path)
    world.upload()
    run_id = world.last_button("open_accept")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE intakes DROP COLUMN minutes_ts")
    before = {k: v for k, v in Store(path).get_intake(run_id).items() if k != "minutes_ts"}
    assert before == {k: v for k, v in Store(path).get_intake(run_id).items() if k != "minutes_ts"} and before["content"] == SCRIPT.decode()
    assert Store(path).get_intake(run_id)["minutes_ts"] is None


def test_meeting_without_tasks_or_decisions_is_still_readable():
    run = {"run_id": "r", "approver": BOSS, "decided_at": "2026-12-29T12:26:00+09:00"}
    state = {"meeting": {"title": "잡담 <모임>", "date": "2026-12-29", "attendees": []}, "draft": {"decisions": [], "action_items": [], "open_items": []}}
    text, blocks = view.minutes_message(run, state, None, "https://t")
    shown = json.dumps(blocks, ensure_ascii=False)
    assert "정한 것과 할 일이 없는 회의입니다" in shown and "Notion" not in shown and "2026-12-29 12:26" in shown and "&lt;모임&gt;" in text


def test_tasks_left_unconfirmed_are_shared_with_a_mark():
    #: [고쳐서 승인] 창에서 '확정' 을 끄고 승인한 일도 등록된 일이다. 채널의 글에서 빠지면 맡은 사람 말고는 아무도 모른다.
    run = {"run_id": "r", "approver": BOSS, "decided_at": None}
    state = {"meeting": {"title": "점검", "date": "2026-12-29", "attendees": [{"name": "임준혁"}]}, "draft": draft_of(("한번 알아보기", "임준혁", None, "확인 필요"))}
    shown = json.dumps(view.minutes_message(run, state, None, "https://t")[1], ensure_ascii=False)
    assert "한번 알아보기" in shown and "기한 없음 · 확인 필요" in shown
