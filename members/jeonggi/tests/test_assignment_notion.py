"""외부 통신 없이 기존 업무의 조회·재배정·보상을 검증한다."""
from copy import deepcopy
import unittest
from unittest.mock import patch
from uuid import uuid4

from jeonggi_workflow.integrations.notion import JsonObject, NotionClient, NotionError


def rich(text: str) -> list[JsonObject]:
    return [{"type": "text", "text": {"content": text}}]


class AssignmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = NotionClient("fixture", str(uuid4()))
        self.pid, run = str(uuid4()), uuid4().hex
        self.key = f"jp1:{run}:1"
        self.page: JsonObject = {
            "object": "page", "id": self.pid, "in_trash": False, "public_url": None,
            "url": f"https://app.notion.com/p/{self.pid.replace('-', '')}",
            "parent": {"type": "data_source_id", "data_source_id": self.client.data_source_id},
            "properties": {"Automation Key": {"type": "rich_text", "rich_text": rich(self.key)}},
        }
        self.blocks: list[JsonObject] = [
            {"object": "block", "id": str(uuid4()), "type": "paragraph", "paragraph": {"rich_text": rich(line)}}
            for line in ("담당: 가", "기한: 2026-01-01", f"회의 실행: {run}", "근거 발화: U1")]
        self.writes = 0
        self.reject: set[int] = set()
        self.lost: set[int] = set()
        self.drop: set[int] = set()
        self.enterContext(patch.object(self.client, "_request", self.request))

    def request(self, method: str, path: str, payload: JsonObject | None = None) -> JsonObject:
        if method == "GET" and path == f"/pages/{self.pid}":
            return deepcopy(self.page)
        if method == "GET" and path == f"/blocks/{self.pid}/children?page_size=100":
            return {"object": "list", "results": deepcopy(self.blocks), "has_more": False}
        self.assertEqual(method, "PATCH")
        block = next(b for b in self.blocks if path == f"/blocks/{b['id']}")
        assert payload is not None
        self.assertEqual(set(payload), {"paragraph"})
        self.writes += 1
        if self.writes in self.reject:
            raise NotionError("notion_http_403")
        if self.writes not in self.drop:
            block.update(deepcopy(payload))
        if self.writes in self.lost:
            raise NotionError("notion_network", uncertain=True)
        return deepcopy(block)

    def test_link_and_write_require_active_private_task(self) -> None:
        self.assertEqual(self.client.assignment_url(self.pid, self.key), self.page["url"])
        for bad in ({"in_trash": True}, {"public_url": "https://example.org"}, {"id": str(uuid4())},
                    {"url": "https://example.org"}, {"url": "https://www.notion.so/other"},
                    {"parent": {"type": "data_source_id", "data_source_id": str(uuid4())}},
                    {"properties": {"Automation Key": {"rich_text": rich(self.key + "2")}}}):
            with self.subTest(bad=bad), patch.dict(self.page, bad):
                with self.assertRaises(NotionError):
                    self.client.assignment_url(self.pid, self.key)
                with self.assertRaises(NotionError):
                    self.client.change_assignment(self.pid, self.key, "나", None)
        meeting = self.key[:-1] + "0"
        self.page["properties"]["Automation Key"]["rich_text"] = rich(meeting)
        with self.assertRaises(NotionError):
            self.client.assignment_url(self.pid, meeting)
        self.assertEqual(self.writes, 0)

    def test_update_and_verified_undo(self) -> None:
        before = deepcopy(self.blocks)
        undo = self.client.change_assignment(self.pid, self.key, "나", "2026-02-01")
        self.assertEqual(self.blocks[0]["paragraph"]["rich_text"], rich("담당: 나"))
        self.assertEqual(self.blocks[1]["paragraph"]["rich_text"], rich("기한: 2026-02-01"))
        self.assertEqual(self.blocks[2:], before[2:])
        undo()
        undo()
        self.assertEqual(self.blocks, before)
        self.assertEqual(self.writes, 4)

    def test_optional_date_round_trip(self) -> None:
        before = deepcopy(self.blocks)
        undo = self.client.change_assignment(self.pid, self.key, "나", None)
        self.assertNotIn("2026-01-01", str(self.blocks))
        undo()
        self.assertEqual(self.blocks, before)
        self.blocks.pop(1)
        before = deepcopy(self.blocks)
        undo = self.client.change_assignment(self.pid, self.key, "나", "2026-02-01")
        self.assertIn("기한: 2026-02-01", str(self.blocks))
        undo()
        self.assertEqual(self.blocks, before)

    def test_reconcile_and_compensate_failures(self) -> None:
        before = deepcopy(self.blocks)
        for failure in (self.reject, self.lost, self.drop):
            failure.add(self.writes + 2)
            with self.assertRaises(NotionError):
                self.client.change_assignment(self.pid, self.key, "나", "2026-02-01")
            self.assertEqual(self.blocks, before)

    def test_undo_does_not_overwrite_manual_change(self) -> None:
        undo = self.client.change_assignment(self.pid, self.key, "나", "2026-02-01")
        self.blocks[0]["paragraph"]["rich_text"] = rich("담당: 다")
        edited = deepcopy(self.blocks)
        with self.assertRaises(NotionError):
            undo()
        self.assertEqual(self.blocks, edited)

    def test_moved_paragraph_is_not_a_write_target(self) -> None:
        self.blocks[0]["parent"] = {"type": "page_id", "page_id": str(uuid4())}
        with self.assertRaises(NotionError):
            self.client.change_assignment(self.pid, self.key, "나", None)
        self.assertEqual(self.writes, 0)

    def test_failed_restore_is_uncertain(self) -> None:
        self.reject = {2, 3}
        with self.assertRaises(NotionError) as caught:
            self.client.change_assignment(self.pid, self.key, "나", "2026-02-01")
        self.assertTrue(caught.exception.uncertain)

    def test_invalid_inputs_or_ambiguous_blocks_never_write(self) -> None:
        for name, due in (("가\n기한: 내일", None), ("", None), ("나", "2026-02-30")):
            with self.assertRaises(NotionError):
                self.client.change_assignment(self.pid, self.key, name, due)
        self.blocks.append(deepcopy(self.blocks[0]))
        with self.assertRaises(NotionError):
            self.client.change_assignment(self.pid, self.key, "나", None)
        self.assertEqual(self.writes, 0)