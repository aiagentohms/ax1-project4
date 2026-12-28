"""합성 초안과 대체 Notion API로 게시 승인·재조회·복구를 검증한다."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

from jeonggi_workflow import notion_cli
from jeonggi_workflow.integrations.notion import JsonObject, NotionClient, NotionError
from jeonggi_workflow.workflow.notion_publish import NotionPublisher, PublishError

_SOURCE = "325276cc-fef1-4a0e-9ef6-d4dd1a023865"
_ACTOR = "fixture-operator"
_KEY = "Automation Key"


class DummyNotion:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, JsonObject | None]] = []
        self.pages: dict[str, JsonObject] = {}
        self.children: dict[str, list[JsonObject]] = {}
        self.taken: list[JsonObject] = []
        self.fail_create_at: int | None = None
        self.lose_create = False
        self.drop_create = False
        self.fail_trash = False
        self.bad_readback = False
        self.edit_after_first_write = False
        self.title_field = "이름"

    def request(self, method: str, path: str, payload: JsonObject | None = None) -> JsonObject:
        self.calls.append((method, path, deepcopy(payload)))
        if (method, path) == ("GET", f"/data_sources/{_SOURCE}"):
            return {"object": "data_source", "id": _SOURCE,
                    "properties": {self.title_field: {"type": "title"}, _KEY: {"type": "rich_text"}}}
        if (method, path) == ("POST", f"/data_sources/{_SOURCE}/query"):
            assert payload is not None
            key = payload["filter"]["rich_text"]["equals"]
            matches = [deepcopy(page) for page in self.pages.values() if not page["in_trash"] and
                       page["properties"][_KEY]["rich_text"][0]["text"]["content"] == key]
            return {"object": "list", "results": matches[:2], "has_more": len(matches) > 2}
        if (method, path) == ("POST", "/pages"):
            assert payload is not None
            self.taken.append(deepcopy(payload))
            if len(self.taken) == self.fail_create_at:
                if self.edit_after_first_write:
                    for page in self.pages.values():
                        page["last_edited_time"] = "2026-12-01T00:00:02.000Z"
                raise NotionError("notion_http_403")
            if self.drop_create:
                raise NotionError("notion_network", uncertain=True)
            pid = str(uuid4())
            self.pages[pid] = {"object": "page", "id": pid, "in_trash": False,
                               "parent": deepcopy(payload["parent"]), "properties": deepcopy(payload["properties"]),
                               "last_edited_time": "2026-12-01T00:00:01.000Z", "public_url": None,
                               "url": f"https://app.notion.com/p/{pid.replace('-', '')}"}
            self.children[pid] = deepcopy(payload["children"])
            if self.lose_create:
                raise NotionError("notion_network", uncertain=True)
            return deepcopy(self.pages[pid])
        if method == "GET" and path.startswith("/blocks/"):
            pid = path.split("/")[2]
            blocks = deepcopy(self.children[pid])
            if self.bad_readback:
                blocks[0]["paragraph"]["rich_text"][0]["text"]["content"] = "다른 값"
            return {"object": "list", "results": blocks, "has_more": False}
        if path.startswith("/pages/"):
            pid = path.split("/")[2]
            if method == "PATCH":
                if self.fail_trash:
                    raise NotionError("notion_http_403")
                assert payload == {"in_trash": True}
                self.pages[pid]["in_trash"] = True
            return deepcopy(self.pages[pid])
        raise AssertionError((method, path))


class NotionPublishTests(unittest.TestCase):
    def setUp(self) -> None:
        # 실제 추출 코드를 거친 결과만 사용한다. 음성·LLM·Slack·Drive는 기존 합성 대역이다.
        from test_speaker_review import SpeakerReviewTests

        self.upstream = SpeakerReviewTests()
        self.upstream.setUp()
        self.addCleanup(self.upstream.doCleanups)
        self.run_id = self.upstream.ready_run()
        self.runtime = self.upstream.settings.runtime_dir
        self.api = DummyNotion()
        self.client = NotionClient("fixture-not-a-token", _SOURCE)
        mock = patch.object(self.client, "_request", side_effect=self.api.request)
        mock.start()
        self.addCleanup(mock.stop)
        self.publisher = NotionPublisher(self.runtime, self.client, _ACTOR)

    def plan(self):
        self.upstream.review.confirm(self.run_id, self.upstream.encode(self.upstream.form(self.run_id)))
        self.assertTrue(self.upstream.review.extract_one())
        return self.publisher.prepare(self.run_id, _ACTOR)

    def test_explicit_approval_publishes_only_confirmed_work_then_verifies_once(self):
        plan = self.plan()
        self.assertEqual(self.api.calls, [])
        self.assertEqual(plan.held, 1)
        pending = self.publisher.status(self.run_id)
        assert pending is not None
        self.assertEqual(pending.state, "WAITING_APPROVAL")
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda _: self.publisher.decide(plan, _ACTOR, "approve"), range(2)))
        self.assertIn("SUCCEEDED", {outcome.state for outcome in outcomes})
        final = self.publisher.decide(plan, _ACTOR, "approve")
        self.assertEqual(final.state, "SUCCEEDED")
        assert final.meeting_page_id is not None
        self.assertEqual(final.meeting_url, self.api.pages[final.meeting_page_id]["url"])
        self.assertEqual(len(self.api.pages), 2)
        self.assertEqual(len(self.api.taken), 2)
        text = json.dumps(self.api.taken, ensure_ascii=False)
        self.assertNotIn("저는 표를 만들겠습니다", text)
        self.assertNotIn("자료는 제가 정리할게요", text)
        self.assertNotIn("표 작성", text)
        self.assertIn("자료 정리", text)
        self.assertIn("U0001", text)
        self.assertTrue(all(call["parent"]["data_source_id"] == _SOURCE for call in self.api.taken))
        self.assertIn(("GET", f"/pages/{final.meeting_page_id}", None), self.api.calls)
        self.assertTrue(all(any(row[:2] == ("GET", f"/blocks/{pid}/children?page_size=100")
                                for row in self.api.calls) for pid in self.api.pages))
        with closing(sqlite3.connect(self.runtime / "state.sqlite3")) as db:
            events = [row[0] for row in db.execute("SELECT event FROM notion_publish_events WHERE run_id=? ORDER BY seq",
                                                   (self.run_id,))]
            self.assertEqual(events.count("APPROVED"), 1)
            self.assertEqual(events.count("NOTION_VERIFIED"), 2)

    def test_speaker_review_waiting_and_rejected_draft_never_call_notion(self):
        with self.assertRaises(PublishError):
            self.publisher.prepare(self.run_id, _ACTOR)
        plan = self.plan()
        with self.assertRaises(PublishError):
            self.publisher.decide(plan, "other-local-user", "approve")
        self.assertEqual(self.publisher.decide(plan, _ACTOR, "reject").state, "REJECTED")
        self.assertEqual(self.publisher.decide(plan, _ACTOR, "approve").state, "REJECTED")
        self.assertEqual(self.api.calls, [])

    def test_changed_draft_or_superseded_review_cannot_be_published(self):
        older = self.plan()
        current = self.publisher.prepare(self.run_id, _ACTOR, items=())
        with self.assertRaisesRegex(PublishError, "publish_stale"):
            self.publisher.decide(older, _ACTOR, "approve")
        artifact = self.runtime / current.stamp.draft
        artifact.write_bytes(artifact.read_bytes() + b" ")
        with self.assertRaisesRegex(PublishError, "publish_draft_unverified"):
            self.publisher.decide(current, _ACTOR, "approve")
        self.assertEqual(self.api.calls, [])

    def test_a_definitive_failure_rolls_back_only_verified_pages(self):
        plan = self.plan()
        self.api.fail_create_at = 2
        result = self.publisher.decide(plan, _ACTOR, "approve")
        self.assertEqual(result.state, "COMPENSATED")
        self.assertEqual(result.error_code, "notion_http_403")
        pid, page = next(iter(self.api.pages.items()))
        self.assertTrue(page["in_trash"])
        index = self.api.calls.index(("PATCH", f"/pages/{pid}", {"in_trash": True}))
        self.assertIn(("GET", f"/pages/{pid}", None), self.api.calls[index + 1:])

    def test_lost_create_response_is_reconciled_without_a_second_post(self):
        plan = self.plan()
        self.api.lose_create = True
        self.assertEqual(self.publisher.decide(plan, _ACTOR, "approve").state, "SUCCEEDED")
        self.assertEqual(len(self.api.taken), 2)
        self.assertEqual(len(self.api.pages), 2)

    def test_lost_create_with_no_verified_record_does_not_resend(self):
        plan = self.plan()
        self.api.drop_create = True
        self.assertEqual(self.publisher.decide(plan, _ACTOR, "approve").state, "MANUAL_REQUIRED")
        self.assertEqual(len(self.api.taken), 1)
        self.assertEqual(self.api.pages, {})

    def test_compensation_does_not_erase_a_later_edit(self):
        plan = self.plan()
        self.api.fail_create_at = 2
        self.api.edit_after_first_write = True
        self.assertEqual(self.publisher.decide(plan, _ACTOR, "approve").state, "MANUAL_REQUIRED")
        self.assertFalse(any(method == "PATCH" for method, _, _ in self.api.calls))

    def test_wrong_readback_is_not_labeled_success_or_deleted(self):
        plan = self.plan()
        self.api.bad_readback = True
        self.assertEqual(self.publisher.decide(plan, _ACTOR, "approve").state, "MANUAL_REQUIRED")
        self.assertEqual(len(self.api.taken), 1)
        self.assertFalse(any(method == "PATCH" for method, _, _ in self.api.calls))

    def test_compensation_failure_keeps_original_error_and_residual_page_id(self):
        plan = self.plan()
        self.api.fail_create_at = 2
        self.api.fail_trash = True
        status = self.publisher.decide(plan, _ACTOR, "approve")
        self.assertEqual((status.state, status.error_code), ("MANUAL_REQUIRED", "notion_http_403"))
        pid, page = next(iter(self.api.pages.items()))
        self.assertFalse(page["in_trash"])
        with closing(sqlite3.connect(self.runtime / "state.sqlite3")) as db:
            evidence = db.execute("""SELECT page_id, error_code FROM notion_publish_events WHERE run_id = ?
                                     AND event = 'NOTION_COMPENSATION_FAILED'""", (self.run_id,)).fetchone()
        self.assertEqual(evidence, (pid, "notion_compensation_unverified"))

    def test_existing_effect_blocks_the_batch_before_any_writes(self):
        plan = self.plan()
        pid = str(uuid4())
        self.api.pages[pid] = {"object": "page", "id": pid, "in_trash": False,
                               "properties": {_KEY: {"rich_text": [{"text": {"content": plan.records[1].key}}]}}}
        status = self.publisher.decide(plan, _ACTOR, "approve")
        self.assertEqual((status.state, status.error_code), ("MANUAL_REQUIRED", "notion_key_exists"))
        self.assertEqual(set(self.api.pages), {pid})
        self.assertEqual(self.api.taken, [])

    def test_wrong_target_or_changed_local_confirmation_cannot_use_old_approval(self):
        plan = self.plan()
        other = NotionPublisher(self.runtime, NotionClient("unused", str(uuid4())), _ACTOR)
        with self.assertRaisesRegex(PublishError, "publish_stale"):
            other.decide(plan, _ACTOR, "approve")
        with closing(sqlite3.connect(self.runtime / "state.sqlite3")) as db, db:
            db.execute("UPDATE speaker_review_jobs SET confirmation = confirmation || ' ' WHERE run_id = ?", (self.run_id,))
        with self.assertRaisesRegex(PublishError, "publish_stale"):
            self.publisher.decide(plan, _ACTOR, "approve")
        self.assertEqual(self.api.calls, [])

    def test_cli_requires_a_fresh_explicit_decision_and_reports_verified_url(self):
        self.plan()
        argv = ["--env", "unused", "publish", "--runtime-dir", str(self.runtime), "--run-id", self.run_id]
        output = StringIO()
        with (patch.object(notion_cli, "_actor", return_value=_ACTOR),
              patch.object(notion_cli, "_settings", return_value=(self.client, _ACTOR)), redirect_stdout(output)):
            with patch("builtins.input", return_value="PUBLISH"):
                self.assertEqual(notion_cli.main(argv), 0)
                self.assertEqual(self.api.calls, [])
            with patch("builtins.input", side_effect=lambda prompt: prompt.split(" / ", 1)[0].split(": ", 1)[1]):
                self.assertEqual(notion_cli.main(argv), 0)
        self.assertIn("https://app.notion.com/p/", output.getvalue())
        self.assertEqual(len(self.api.taken), 2)


class NotionTransportTests(unittest.TestCase):
    def test_check_is_read_only_on_the_exact_host_and_target(self) -> None:
        client = NotionClient("fixture-only", _SOURCE)
        with patch("jeonggi_workflow.integrations.notion.HTTPSConnection") as connect:
            conn = connect.return_value
            conn.getresponse.return_value.status = 200
            conn.getresponse.return_value.read.return_value = json.dumps({
                "object": "data_source", "id": _SOURCE,
                "properties": {"제목": {"type": "title"}, _KEY: {"type": "rich_text"}},
            }).encode("utf-8")
            self.assertEqual(client.check(), "제목")
            connect.assert_called_once_with("api.notion.com", timeout=8)
            conn.request.assert_called_once_with("GET", f"/v1/data_sources/{_SOURCE}", None, {
                "Authorization": "Bearer fixture-only", "Notion-Version": "2026-03-11",
                "Content-Type": "application/json", "Accept": "application/json",
            })

    def test_http_status_is_reported_without_redirect_or_body(self) -> None:
        with patch("jeonggi_workflow.integrations.notion.HTTPSConnection") as connect:
            conn = connect.return_value
            conn.getresponse.return_value.status = 307
            with self.assertRaisesRegex(NotionError, "notion_http_307"):
                NotionClient("fixture-only", _SOURCE).check()
            conn.request.assert_called_once()
            conn.getresponse.return_value.read.assert_not_called()

    def test_cli_does_not_open_credentials_or_database_without_a_tty(self) -> None:
        stderr = StringIO()
        with (patch.object(notion_cli.sys.stdin, "isatty", return_value=False),
              patch.object(notion_cli, "_settings") as read_credentials, redirect_stderr(stderr)):
            self.assertEqual(notion_cli.main(["publish", "--runtime-dir", "missing", "--run-id", "a" * 32]), 1)
        read_credentials.assert_not_called()
        self.assertIn("publish_tty_required", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
