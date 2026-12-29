"""서명된 Slack 접수에서 비공개 검토와 별도 게시 승인까지 합성 검증한다."""
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from http.client import HTTPConnection
import json
import sqlite3
from threading import Thread
from time import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from test_drive_intake import FakeSlack, _FOLDER, _SETTINGS
from test_notion_publish import DummyNotion, _SOURCE

from jeonggi_workflow.integrations.drive import ChangePage
from jeonggi_workflow.integrations.notion import NotionClient
from jeonggi_workflow.integrations.slack import ACTION_ID, DATE_BLOCK, DECISION_BLOCK, SlackRequestError
from jeonggi_workflow.integrations.slack_review import Blocks, Clip
from jeonggi_workflow.server import create_server
from jeonggi_workflow.workflow.drive_intake import DriveIntake
from jeonggi_workflow.workflow.slack_intake import SlackIntake
from jeonggi_workflow.workflow.notion_publish import NotionPublisher

_DM, _TS = "DTEST", "1234567890.012345"
_ACTOR = f"slack:{_SETTINGS.team_id}:{_SETTINGS.app_id}:{_SETTINGS.approver_user_id}"


class ReviewTransport:
    def __init__(self, slack: FakeSlack) -> None:
        self.slack = slack
        self.messages: list[tuple[str, str, Blocks]] = []
        self.uploads: list[list[Clip]] = []
        self.post_response_lost = False
        self.update_response_lost = False
        self.share_response_lost = False

    def open_dm(self) -> str:
        return _DM

    def post_status(self, channel: str, text: str, blocks: Blocks) -> str:
        assert channel == _DM
        self.messages.append(("post", text, blocks))
        if self.post_response_lost:
            raise SlackRequestError("synthetic response loss")
        return _TS

    def update_status(self, channel: str, ts: str, text: str, blocks: Blocks) -> None:
        assert (channel, ts) == (_DM, _TS)
        self.messages.append(("update", text, blocks))
        if self.update_response_lost:
            raise SlackRequestError("synthetic response loss")

    def open_modal(self, trigger: str, view: dict[str, object]) -> str:
        return self.slack.open_modal(trigger, view)

    def send_samples(self, channel: str, ts: str, clips: Sequence[Clip]) -> tuple[str, ...]:
        assert (channel, ts) == (_DM, _TS)
        self.uploads.append(list(clips))
        if self.share_response_lost:
            raise SlackRequestError("synthetic response loss")
        return tuple(f"FCLIP{i}" for i in range(len(clips)))


class SlackReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        from test_speaker_review import SpeakerReviewTests
        from jeonggi_workflow.storage.slack_review import SlackReviewStore
        from jeonggi_workflow.workflow.slack_review import SlackReview

        self.upstream = SpeakerReviewTests()
        self.upstream.setUp()
        self.addCleanup(self.upstream.doCleanups)
        self.upstream.enable_review()
        self.transport = ReviewTransport(self.upstream.slack)
        self.notion = DummyNotion()
        runtime = self.upstream.settings.runtime_dir
        client = NotionClient("fixture-not-a-token", _SOURCE)
        mocked = patch.object(client, "_request", side_effect=self.notion.request)
        mocked.start()
        self.addCleanup(mocked.stop)
        self.publisher = NotionPublisher(runtime, client, _ACTOR)
        self.state = SlackReviewStore(self.upstream.store.path, _SETTINGS, _FOLDER)
        self.review = SlackReview(self.state, self.transport, self.upstream.review,
                                  publisher=self.publisher, allow_samples=True)
        self.upstream.intake = SlackIntake(_SETTINGS, self.upstream.store, self.upstream.slack, drive=DriveIntake(
            self.upstream.store, self.upstream.slack, self.upstream.drive, _FOLDER, transcribe=True, speaker_review=True,
        ), review=self.review)

    def intake(self, choice: str = "accept_review_dm", *, copy: bool = True) -> dict:
        self.run_id = self.upstream.open()
        req: dict = self.upstream.submission(self.run_id, choice)
        del req["view"]["state"]["values"][DATE_BLOCK]
        for ack in (self.upstream.send(req), self.upstream.send(req)):
            self.assertEqual(ack.status, 200)
            self.assertIsNone(ack.payload)
            if copy and choice != "reject":
                assert ack.after_ack is not None
                ack.after_ack()
        return req

    def test_alert_excludes_existing_approvals(self) -> None:
        from jeonggi_workflow.workflow.alerts import Alerts
        self.intake(copy=False)
        self.review.project_once()
        self.transport.messages.clear()
        alerts = Alerts(self.state, self.transport, lambda: False)
        for _ in range(4):
            alerts.tick()
        self.assertFalse(self.transport.messages)

    def test_alert_outage_and_recovery_once(self) -> None:
        from jeonggi_workflow.workflow.alerts import Alerts
        alerts = Alerts(self.state, self.transport, lambda: False)
        self.intake(copy=False)
        self.review.project_once()
        self.transport.messages.clear()
        alerts.tick()
        alerts.tick()
        self.assertFalse(self.transport.messages)
        alerts.tick()
        Alerts(self.state, self.transport, lambda: False).tick()
        self.assertEqual(len(self.transport.messages), 1)
        self.assertIn('Langfuse', self.transport.messages[-1][1])
        healthy = Alerts(self.state, self.transport, lambda: True)
        healthy.tick()
        healthy.tick()
        self.assertEqual(len(self.transport.messages), 2)
        self.assertIn('복구', self.transport.messages[-1][1])

    def test_alert_requires_active_dm_and_never_replays_unknown(self) -> None:
        from jeonggi_workflow.workflow.alerts import Alerts
        alerts = Alerts(self.state, self.transport, lambda: True)
        self.intake(copy=False)
        with self.state._connect() as db:
            db.execute("UPDATE drive_copy_jobs SET status='MANUAL_REQUIRED' WHERE run_id=?", (self.run_id,))
        alerts.tick()
        self.assertFalse(self.transport.messages)
        self.review.project_once()
        self.transport.messages.clear()
        self.transport.post_response_lost = True
        alerts.tick()
        Alerts(self.state, self.transport, lambda: True).tick()
        self.assertEqual(len(self.transport.messages), 1)
        self.assertIn('긴급', self.transport.messages[0][1])

    def transcribe(self) -> None:
        watch = self.upstream.store.watch_for(_FOLDER)
        assert watch is not None
        drive = self.upstream.drive
        drive.pages[watch.cursor] = ChangePage(tuple(drive.uploads), watch.cursor + "-next", False)
        self.assertEqual(self.upstream.feed.notify(self.upstream.headers()), 204)
        self.assertTrue(self.upstream.worker.run_one())
        self.review.project_once()

    def button(self, action: str) -> dict:
        return {"type": "block_actions", "team": {"id": _SETTINGS.team_id},
                "api_app_id": _SETTINGS.app_id, "user": {"id": _SETTINGS.approver_user_id},
                "trigger_id": uuid4().hex, "channel": {"id": _DM}, "message": {"ts": _TS},
                "container": {"type": "message", "channel_id": _DM, "message_ts": _TS},
                "actions": [{"type": "button", "action_id": action, "value": self.run_id}]}

    def modal(self, action: str) -> tuple[dict, str]:
        click = self.button(action)
        size = len(self.upstream.slack.views)
        callback = self.upstream.send(click)
        self.assertEqual(callback.status, 200)
        assert callback.after_ack is not None
        callback.after_ack()
        self.assertEqual(len(self.upstream.slack.views), size + 1)
        self.assertIsNone(self.upstream.send(click).after_ack)
        return self.upstream.slack.views[-1], f"VTEST{size + 1}"

    def submit(self, view: dict, view_id: str, values: dict) -> dict:
        return {"type": "view_submission", "team": {"id": _SETTINGS.team_id}, "api_app_id": _SETTINGS.app_id,
                "user": {"id": _SETTINGS.approver_user_id}, "view": {"callback_id": view["callback_id"],
                    "id": view_id, "private_metadata": view["private_metadata"], "state": {"values": values}}}

    def speaker(self) -> None:
        _, self.speaker_submission = self.speaker_form()
        outcome = self.upstream.send(self.speaker_submission)
        self.assertIsNone(outcome.payload)
        self.assertEqual(outcome.status, 200)
        self.assertTrue(self.upstream.review.extract_one())
        self.assertFalse(self.upstream.review.extract_one())
        self.review.project_once()

    def speaker_form(self) -> tuple[dict, dict]:
        view, vid = self.modal("review_speakers")
        inputs = {block["block_id"]: {ACTION_ID: {"type": block["element"]["type"]}}
                  for block in view["blocks"] if block["type"] == "input"}
        inputs["review_date"][ACTION_ID]["selected_date"] = "2026-12-21"
        inputs["speaker_0"][ACTION_ID]["value"] = "가상검토자"
        return view, self.submit(view, vid, inputs)

    def publication(self, decision: str = "approve", reason: str = "") -> tuple[dict, dict]:
        view, vid = self.modal("review_draft")
        values = {"publish_decision": {ACTION_ID: {"type": "radio_buttons", "selected_option": {"value": decision}}}}
        values["publish_reason"] = {ACTION_ID: {"type": "plain_text_input", "value": reason}}
        return view, self.submit(view, vid, values)

    def event_count(self, kind: str) -> int:
        with closing(sqlite3.connect(self.upstream.store.path)) as db:
            return db.execute("SELECT count(*) FROM slack_intake_events WHERE run_id=? AND kind=?",
                              (self.run_id, kind)).fetchone()[0]

    def test_editor_without_publisher_requires_original_dm(self) -> None:
        self.review._publisher = None
        self.intake()
        self.transcribe()
        self.speaker()
        blocks = json.dumps(self.transport.messages[-1][2], ensure_ascii=False)
        self.assertIn("edit_actions", blocks)
        self.assertNotIn("review_draft", blocks)
        self.assertNotIn("자료 정리", blocks)
        wrong = self.button("edit_actions")
        wrong["container"]["channel_id"] = "DOTHER"
        self.assertEqual(self.upstream.send(wrong).status, 403)
        view, _ = self.modal("edit_actions")
        self.assertIn("자료 정리", json.dumps(view, ensure_ascii=False))
        self.assertEqual(self.event_count("SLACK_DRAFT_EDITED"), 0)

    @staticmethod
    def edit_values(view: dict) -> dict:
        values = {}
        for block in view["blocks"]:
            if block["type"] == "input":
                el = block["element"]
                values[block["block_id"]] = {ACTION_ID: {"type": el["type"], "value": el.get("initial_value"),
                    "selected_date": el.get("initial_date"), "selected_option": el.get("initial_option")}}
        return values

    def test_assignment_review_reassign_and_accept(self) -> None:
        from unittest.mock import Mock
        self.intake()
        self.transcribe()
        self.speaker()
        _, approval = self.publication()
        self.upstream.send(approval)
        self.assertTrue(self.review.work_once())
        self.review.project_once()
        self.assertIn("assign_1", str(self.transport.messages[-1]))
        from typing import Any
        api: Any = self.transport
        api.member_dm = Mock(side_effect=lambda uid: "D" + uid)
        api.send_assignment = Mock(return_value="123.456")
        api.update_status = Mock()
        service: Any = self.review.assignments
        service.calendar = Mock()
        service.calendar.identity.return_value = "selected"
        service.calendar.create.return_value = "event"
        service.notion = Mock()
        service.notion.assignment_url.return_value = "https://www.notion.so/abc"

        def dispatch(uid: str) -> dict:
            edit, vid = self.modal("assign_1")
            data = {"member": {ACTION_ID: {"type": "users_select", "selected_user": uid}},
                    "owner": {ACTION_ID: {"type": "plain_text_input", "value": "검토자"}},
                    "due": {ACTION_ID: {"type": "datepicker", "selected_date": "2027-01-06"}},
                    "schedule": {ACTION_ID: {"type": "checkboxes", "selected_options": [{"value": "yes"}]}},
                    "note": {ACTION_ID: {"type": "plain_text_input", "value": "담당 확인"}}}
            result = self.upstream.send(self.submit(edit, vid, data)).payload
            assert result is not None
            preview = result["view"]
            assert isinstance(preview, dict)
            self.assertEqual(api.send_assignment.call_count, 0 if uid == first else 1)
            self.assertIn(uid, str(preview))
            submit = self.submit(preview, vid, {})
            self.assertEqual(self.upstream.send(submit).status, 200)
            self.upstream.send(submit)
            self.assertTrue(self.review.work_once())
            self.assertFalse(self.review.work_once())
            return api.send_assignment.call_args.args[-1][-1]["elements"][0]

        def respond(uid: str, action: dict, name: str) -> dict:
            request = self.button(name)
            request["actions"][0]["value"] = action["value"]
            request["user"]["id"] = uid
            request["channel"]["id"] = request["container"]["channel_id"] = "D" + uid
            request["message"]["ts"] = request["container"]["message_ts"] = "123.456"
            return request

        first, second = "U0012345678", "U0023456789"
        old = dispatch(first)
        bad = respond(second, old, "job_accept")
        self.assertEqual(self.upstream.send(bad).status, 403)
        ack = self.upstream.send(respond(first, old, "job_review"))
        assert ack.after_ack is not None
        ack.after_ack()
        view = self.upstream.slack.views[-1]
        req = self.submit(view, f"VTEST{len(self.upstream.slack.views)}", {})
        req["user"]["id"] = first
        self.assertIn("errors", str(self.upstream.send(req).payload))
        req["view"]["state"]["values"] = {
            "reason": {ACTION_ID: {"type": "plain_text_input", "value": "잘못된 배정"}},
            "category": {ACTION_ID: {"type": "static_select", "selected_option": {"value": "담당자 오류"}}}}
        self.assertEqual(self.upstream.send(req).status, 200)
        self.review.work_once()
        run = self.state.get_dm(self.run_id)
        assert run is not None
        self.assertIn("재검토", str(self.review._render(run, self.publisher.status(self.run_id))))
        self.assertEqual(self.upstream.send(req).status, 403)
        current = dispatch(second)
        self.assertIn("이전 배정 취소", str(api.update_status.call_args))
        self.assertEqual(self.upstream.send(respond(first, old, "job_accept")).status, 403)
        self.assertEqual(self.upstream.send(respond(second, current, "job_accept")).status, 200)
        self.review.work_once()
        self.assertIn("수락 완료", str(self.review._render(run, self.publisher.status(self.run_id))))
        self.assertEqual(api.send_assignment.call_count, 2)
        service.calendar.create.assert_called_once()
        service.calendar.change.assert_called_once()
        self.assertEqual(len(self.notion.pages), 2)

    def test_revise_requires_changed_draft_and_fresh_approval(self) -> None:
        from jeonggi_workflow.storage.notion_publish import PublishError
        self.intake()
        self.transcribe()
        self.speaker()
        _, blank = self.publication("revise", "  ")
        self.assertIn("publish_reason", str(self.upstream.send(blank).payload))
        view, req = self.publication("revise", "기한 재확인")
        self.assertIn("revise", str(view))
        for _ in range(2):
            self.assertIsNone(self.upstream.send(req).payload)
        self.review.project_once()
        self.assertNotIn("review_draft", str(self.transport.messages[-1]))
        self.assertNotIn("기한 재확인", str(self.transport.messages[-1]))
        with self.assertRaises(PublishError):
            self.publisher.prepare(self.run_id, _ACTOR)
        editor, vid = self.modal("edit_actions")
        self.assertIn("기한 재확인", str(editor))
        values = self.edit_values(editor)
        self.upstream.send(self.submit(editor, vid, values))
        self.assertEqual(self.publisher.store.pending_reason(self.run_id), "기한 재확인")
        editor, vid = self.modal("edit_actions")
        values["task_0"][ACTION_ID]["value"] = "수정한 업무"
        self.assertIsNone(self.upstream.send(self.submit(editor, vid, values)).payload)
        self.assertIsNone(self.publisher.store.pending_reason(self.run_id))
        self.assertEqual(self.notion.calls, [])
        self.review.project_once()
        _, approval = self.publication()
        self.upstream.send(approval)
        self.assertTrue(self.review.work_once())
        outcome = self.publisher.status(self.run_id)
        assert outcome is not None
        self.assertEqual(outcome.state, "SUCCEEDED")

    def test_edit_draft_preserves_original_and_blocks_stale_approval(self) -> None:
        self.intake()
        self.transcribe()
        self.speaker()
        original = self.publisher.store.draft(self.run_id)
        plan = self.publisher.prepare(self.run_id, _ACTOR)
        old, old_id = self.modal("edit_actions")
        view, vid = self.modal("edit_actions")
        self.assertIn("근거", json.dumps(view, ensure_ascii=False))
        values = self.edit_values(view)
        def errors(payload: dict) -> dict:
            response = self.upstream.send(payload).payload
            assert response and isinstance(response["errors"], dict)
            return response["errors"]

        values["task_0"][ACTION_ID]["value"] = "검토자가 수정한 업무"
        values["owner_0"][ACTION_ID]["value"] = "미등록"
        request = self.submit(view, vid, values)
        self.assertIn("owner_0", errors(request))
        values["owner_0"][ACTION_ID]["value"] = None
        values["due_0"][ACTION_ID]["selected_date"] = "2026-12-20"
        self.assertIn("due_0", errors(request))
        values["due_0"][ACTION_ID]["selected_date"] = None
        wrong = deepcopy(request)
        wrong["view"]["id"] = "VOTHER"
        self.assertEqual(self.upstream.send(wrong).status, 403)
        for _ in range(2):
            self.assertIsNone(self.upstream.send(request).payload)
        self.assertEqual(self.event_count("SLACK_DRAFT_EDITED"), 1)
        self.assertIn("task_0", errors(self.submit(old, old_id, values)))
        updated = self.publisher.store.draft(self.run_id)
        action = json.loads(updated.result)["action_items"][0]
        self.assertEqual((action["task"], action["owner"], action["status"]), ("검토자가 수정한 업무", None, "확인 필요"))
        self.assertEqual(updated.evidence, original.evidence)
        self.assertEqual((self.publisher.store.runtime / original.stamp.draft).read_bytes(), original.result)
        from jeonggi_workflow.storage.notion_publish import PublishError
        with self.assertRaises(PublishError):
            self.publisher.decide(plan, _ACTOR, "approve")
        self.assertEqual(self.publisher.preview(self.run_id, _ACTOR).held, plan.held + 1)
        again, again_id = self.modal("edit_actions")
        self.assertIn("검토자가 수정한 업무", json.dumps(again, ensure_ascii=False))
        self.assertIsNone(self.upstream.send(self.submit(again, again_id, values)).payload)
        self.assertEqual(self.event_count("SLACK_DRAFT_EDITED"), 1)
        self.assertFalse(self.upstream.review.extract_one())
        self.assertEqual(self.event_count("DRAFT_EXTRACTION_STARTED"), 1)
        self.review.project_once()
        self.assertIn("수정본 1", self.transport.messages[-1][1])

    def test_status_sample_speaker_and_publish_use_one_run(self):
        self.intake()
        self.assertEqual(self.transport.messages, [])
        self.review.project_once()
        self.assertIn("Drive", self.transport.messages[-1][1])
        self.transcribe()
        self.assertIn("화자 확인", self.transport.messages[-1][1])
        self.assertEqual(self.transport.uploads, [])
        callback = self.upstream.send(self.button("review_share_samples"))
        self.assertEqual(callback.status, 200)
        self.assertEqual(self.transport.uploads, [])
        self.assertTrue(self.review.work_once())
        self.assertFalse(self.review.work_once())
        clips, = self.transport.uploads
        self.assertEqual(len(clips), 2)
        self.assertTrue(all(audio.startswith(b"RIFF") and audio[8:12] == b"WAVE" for _, _, audio in clips))
        self.assertEqual(len(self.upstream.drive.uploads), 1)
        self.assertEqual(len(self.upstream.drive.downloads), 1)
        self.speaker()
        self.assertEqual(self.notion.calls, [])
        self.assertIn("초안", self.transport.messages[-1][1])
        view, req = self.publication()
        preview = json.dumps(view, ensure_ascii=False)
        self.assertIn(_SOURCE, preview)
        self.assertIn("자료 정리", preview)
        self.assertIn("기한 없음", preview)
        self.assertNotIn("자료는 제가 정리할게요", preview)
        self.assertEqual(self.notion.calls, [])
        with ThreadPoolExecutor(2) as pool:
            self.assertTrue(all(response.status == 200 for response in pool.map(self.upstream.send, (req, req))))
        self.assertEqual(self.notion.calls, [])
        self.assertTrue(self.review.work_once())
        self.assertFalse(self.review.work_once())
        outcome = self.publisher.status(self.run_id)
        assert outcome is not None and outcome.meeting_url is not None
        self.assertEqual(outcome.state, "SUCCEEDED")
        self.assertEqual(len(self.notion.pages), 2)
        self.assertEqual(len(self.notion.taken), 2)
        self.assertIn(("GET", f"/pages/{outcome.meeting_page_id}", None), self.notion.calls)
        self.review.project_once()
        self.assertIn("재조회", self.transport.messages[-1][1])
        self.assertIn(outcome.meeting_url, json.dumps(self.transport.messages[-1][2]))
        self.assertEqual([call[0] for call in self.transport.messages].count("post"), 1)
        for kind in ("APPROVED", "SLACK_DM_AUTHORIZED", "SLACK_SAMPLES_APPROVED", "SLACK_PUBLICATION_APPROVE_QUEUED"):
            self.assertEqual(self.event_count(kind), 1)

    def test_refusal_or_local_only_never_retroactively_authorizes_dm(self):
        self.intake("reject")
        self.review.project_once()
        self.assertEqual(self.upstream.drive.uploads, [])
        self.assertEqual(self.event_count("SLACK_DM_AUTHORIZED"), 0)
        req = self.intake("accept")
        self.transcribe()
        req["view"]["state"]["values"][DECISION_BLOCK][ACTION_ID]["selected_option"]["value"] = "accept_review_dm"
        replay = self.upstream.send(req)
        if replay.after_ack:
            replay.after_ack()
        self.review.project_once()
        self.assertEqual(self.transport.messages, [])
        self.assertEqual(self.event_count("SLACK_DM_AUTHORIZED"), 0)

    def test_signed_click_must_match_approver_app_workspace_and_exact_dm_message(self):
        self.intake()
        self.transcribe()
        original = self.button("review_share_samples")
        for mutate in (lambda p: p["user"].update(id="UOTHER"), lambda p: p.update(api_app_id="AOTHER"),
                       lambda p: p["team"].update(id="TOTHER"), lambda p: p["channel"].update(id="COTHER"),
                       lambda p: p["container"].update(message_ts="1.000000"),
                       lambda p: p["actions"][0].update(value="0" * 32)):
            callback = deepcopy(original)
            mutate(callback)
            self.assertEqual(self.upstream.send(callback).status, 403)
        self.assertFalse(self.review.work_once())
        self.assertEqual(self.transport.uploads, [])

    def test_missing_or_wrong_signature_on_public_callback_never_releases_sharing(self):
        self.intake()
        self.transcribe()
        self.assertFalse(self.review.work_once())
        with create_server(self.upstream.settings, self.upstream.intake) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as http:
                    data = urlencode({"payload": json.dumps(self.button("review_share_samples"))}).encode()
                    headers = {"Content-Type": "application/x-www-form-urlencoded", "X-Slack-Request-Timestamp": str(int(time())),
                               "X-Slack-Signature": "v0=" + "0" * 64}
                    http.request("POST", "/slack/interactions", data, headers)
                    self.assertEqual(http.getresponse().status, 401)
                    http.request("GET", "/api/runs/" + self.run_id)
                    self.assertEqual(http.getresponse().status, 404)
            finally:
                server.shutdown()
                thread.join()
        self.assertFalse(self.review.work_once())
        self.assertEqual(self.transport.uploads, [])

    def test_uncertain_message_or_sample_write_is_not_automatically_repeated(self):
        self.transport.post_response_lost = True
        self.intake()
        self.review.project_once()
        self.review.project_once()
        self.assertEqual(len(self.transport.messages), 1)
        self.assertEqual(self.event_count("SLACK_DM_UNVERIFIED"), 1)
        self.assertEqual(self.upstream.send(self.button("review_share_samples")).status, 403)

    def test_lost_sample_response_reports_manual_readback_without_resending(self):
        self.intake()
        self.transcribe()
        self.transport.share_response_lost = True
        click = self.button("review_share_samples")
        for _ in range(2):
            self.upstream.send(click)
            self.review.work_once()
        self.review.project_once()
        self.assertEqual(len(self.transport.uploads), 1)
        self.assertIn("확인하지 못", self.transport.messages[-1][1])
        self.assertEqual(self.event_count("SLACK_SAMPLES_UNVERIFIED"), 1)

    def test_publication_hold_is_reversible_and_preview_is_complete(self) -> None:
        from dataclasses import replace
        from jeonggi_workflow.workflow.slack_review_views import notion_view
        self.intake()
        self.transcribe()
        self.speaker()
        plan = self.publisher.preview(self.run_id, _ACTOR)
        long = replace(plan.records[0], paragraphs=("가" * 3000 + "끝",))
        blocks = notion_view("ticket", replace(plan, records=(long,)))["blocks"]
        assert isinstance(blocks, list)
        self.assertEqual("".join(b["text"]["text"] for b in blocks[1:] if b["type"] == "section"), long.title + "\n" + long.paragraphs[0])
        _, hold = self.publication("hold")
        self.assertIsNone(self.upstream.send(hold).payload)
        self.assertFalse(self.review.work_once())
        self.assertEqual(self.event_count("SLACK_PUBLICATION_HELD"), 1)
        self.assertEqual(self.notion.calls, [])
        self.modal("edit_actions")
        self.publication()

    def test_publish_reject_requires_exact_modal_and_creates_no_pages(self):
        self.intake()
        self.transcribe()
        self.speaker()
        _, blank = self.publication("reject")
        self.assertIn("publish_reason", str(self.upstream.send(blank).payload))
        _, req = self.publication("reject", "종료 사유")
        forged = deepcopy(req)
        forged["view"]["id"] = "VOTHER"
        self.assertEqual(self.upstream.send(forged).status, 403)
        self.assertFalse(self.review.work_once())
        self.assertEqual(self.upstream.send(req).status, 200)
        self.assertFalse(self.review.work_once())
        outcome = self.publisher.status(self.run_id)
        assert outcome is not None
        self.assertEqual(outcome.state, "REJECTED")
        self.assertEqual(self.notion.calls, [])

    def test_older_draft_modal_and_modified_artifact_cannot_publish(self):
        self.intake()
        self.transcribe()
        self.speaker()
        _, old = self.publication()
        _, newer = self.publication()
        self.upstream.send(old)
        self.review.work_once()
        self.assertEqual(self.notion.calls, [])
        job = self.upstream.review_store.get_review(self.run_id)
        assert job is not None and job.draft is not None
        path = self.upstream.settings.runtime_dir / job.draft
        path.write_bytes(path.read_bytes() + b" ")
        self.upstream.send(newer)
        self.review.work_once()
        self.assertEqual(self.notion.calls, [])

    def test_invalid_model_output_never_displays_publish_action(self):
        self.intake()
        self.transcribe()
        self.upstream.model.failure = True
        self.speaker()
        _, text, blocks = self.transport.messages[-1]
        self.assertIn("추출 실패", text)
        self.assertNotIn("review_draft", json.dumps(blocks))
        self.assertEqual(self.notion.calls, [])

    def test_expired_modal_cannot_queue_posting_and_approved_pages_can_be_compensated(self) -> None:
        self.intake()
        self.transcribe()
        self.speaker()
        _, stale = self.publication()
        with patch("jeonggi_workflow.workflow.slack_review.time", return_value=time() + 901):
            payload = self.upstream.send(stale).payload
            assert payload is not None
            self.assertEqual(payload["response_action"], "errors")
        self.assertFalse(self.review.work_once())
        self.assertEqual(self.notion.calls, [])
        _, confirmed = self.publication()
        self.notion.fail_create_at = 2
        self.assertEqual(self.upstream.send(confirmed).status, 200)
        self.assertTrue(self.review.work_once())
        self.review.project_once()
        self.assertIn("되돌리고 확인", self.transport.messages[-1][1])
        self.assertNotIn("Notion 회의록 열기", json.dumps(self.transport.messages[-1][2], ensure_ascii=False))
        self.assertTrue(all(page["in_trash"] for page in self.notion.pages.values()))

    def test_an_update_response_loss_does_not_repeat_the_same_write(self) -> None:
        self.intake()
        self.review.project_once()
        self.transport.update_response_lost = True
        self.transcribe()
        self.review.project_once()
        self.assertEqual([item[0] for item in self.transport.messages], ["post", "update"])
        self.assertEqual(self.event_count("SLACK_DM_UPDATE_UNVERIFIED"), 1)
