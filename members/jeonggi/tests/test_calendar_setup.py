"""캘린더 사전 점검의 대상·권한 경계."""

import unittest

from jeonggi_workflow.calendar_setup import target_id


class CalendarChecks(unittest.TestCase):
    def test_missing_target_allows_auth_check_only(self) -> None:
        self.assertIsNone(target_id({}))
        for invalid in ("primary", "", "other@example.org", "../bad@group.calendar.google.com"):
            with self.assertRaises(ValueError):
                target_id({"CALENDAR_TEST_ID": invalid})
        target = "test@group.calendar.google.com"
        self.assertEqual(target_id({"CALENDAR_TEST_ID": target}), target)
