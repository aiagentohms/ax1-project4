"""승인된 업무 일정의 오프라인 API 계약 검사."""

import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from googleapiclient.errors import HttpError
from httplib2 import Response

from jeonggi_workflow.integrations import assignment_calendar as cal

TARGET = 'team@group.calendar.google.com'
ITEM = ('검토', '2028-02-29', 'https://www.notion.so/task')
NEW = ('수정', '2028-03-01', 'https://www.notion.so/other')


class CalendarTests(unittest.TestCase):
    def setUp(self) -> None:
        path = Path.cwd().anchor
        self.path = Path(path) / 'fictional' / '.env'

        def mock(name: str) -> MagicMock:
            return self.enterContext(patch.object(cal, name))

        mock('intake_env_path').return_value = self.path
        self.values = dict(CALENDAR_TEST_ID=TARGET, CALENDAR_CLIENT_ID='client',
                           CALENDAR_CLIENT_SECRET='secret', CALENDAR_REFRESH_TOKEN='refresh')
        mock('dotenv_values').return_value = self.values
        self.credentials = mock('Credentials').return_value
        self.credentials.granted_scopes = [cal._SCOPE]
        service = mock('build').return_value.__enter__.return_value
        self.target = service.calendars().get.return_value.execute
        self.target.return_value = {'id': TARGET}
        self.events = service.events.return_value
        self.event: dict = {}
        self.writes: list[str] = []
        self.fault = ''
        for op in ('get', 'insert', 'patch', 'delete'):
            getattr(self.events, op).side_effect = lambda op=op, **kw: self.request(op, **kw)
        self.adapter = cal.AssignmentCalendar(self.path)

    def request(self, op: str, **kw: Any) -> MagicMock:
        req = MagicMock(headers={})

        def execute(*, num_retries: int) -> dict:
            self.assertEqual(num_retries, 0)
            self.assertEqual(kw['calendarId'], TARGET)
            if op == 'get':
                if self.fault == 'lost-read' and self.event:
                    self.fault = ''
                    raise TimeoutError
                if not self.event:
                    raise HttpError(Response({'status': '404'}), b'{}')
                self.assertEqual(kw['eventId'], self.event['id'])
                return deepcopy(self.event)
            self.writes.append(op)
            if op != 'insert':
                self.assertEqual(req.headers['If-Match'], self.event['etag'])
                self.assertEqual(kw['eventId'], self.event['id'])
            if op == 'delete':
                if self.fault != 'keep':
                    self.event.clear()
                return {}
            self.event.update(deepcopy(kw['body']), status='confirmed', etag=str(len(self.writes)))
            if self.fault == 'race':
                raise HttpError(Response({'status': '412'}), b'{}')
            if self.fault == 'timeout':
                raise TimeoutError
            if self.fault == 'wrong':
                self.fault = ''
                self.event['summary'] = '다른 제목'
            return deepcopy(self.event)

        req.execute.side_effect = execute
        return req

    def test_scope_and_destination(self) -> None:
        self.assertEqual(self.adapter.identity(), TARGET)
        self.credentials.granted_scopes = [cal._SCOPE, 'extra']
        with self.assertRaises(ValueError):
            self.adapter.create('key', *ITEM)
        self.credentials.granted_scopes = [cal._SCOPE]
        self.target.return_value = {'id': 'primary'}
        with self.assertRaises(ValueError):
            self.adapter.create('key', *ITEM)
        self.values.pop('CALENDAR_TEST_ID')
        with self.assertRaises(ValueError):
            cal.AssignmentCalendar(self.path).identity()
        self.assertFalse(self.writes)

    def test_reconcile_and_replay(self) -> None:
        self.fault = 'timeout'
        eid = self.adapter.create('key', *ITEM)
        self.assertRegex(eid, r'^[0-9a-v]{5,1024}$')
        self.assertEqual(self.event['start'], {'date': ITEM[1]})
        self.assertEqual(self.event['end'], {'date': NEW[1]})
        self.assertEqual(self.event['description'], ITEM[2])
        self.assertNotIn('attendees', self.event)
        self.assertEqual(cal.AssignmentCalendar(self.path).create('key', *ITEM), eid)
        with self.assertRaises(RuntimeError):
            self.adapter.create('key', *NEW)
        self.assertEqual(self.writes, ['insert'])

    def test_change_undo_and_delete(self) -> None:
        eid = self.adapter.create('key', *ITEM)
        original = deepcopy(self.event)
        undo = self.adapter.change(eid, *NEW)
        self.assertEqual(self.event['summary'], NEW[0])
        self.adapter.change(eid, *NEW)()
        undo()
        undo()
        self.assertEqual(self.event, dict(original, etag=self.event['etag']))
        self.adapter.remove(eid)
        self.adapter.remove(eid)
        self.assertEqual(self.writes, ['insert', 'patch', 'patch', 'delete'])

    def test_readback_failure_compensates(self) -> None:
        self.fault = 'wrong'
        with self.assertRaises(RuntimeError):
            self.adapter.create('key', *ITEM)
        self.assertFalse(self.event)
        eid = self.adapter.create('other', *ITEM)
        self.fault = 'wrong'
        with self.assertRaises(RuntimeError):
            self.adapter.change(eid, *NEW)
        self.assertEqual(self.event['summary'], ITEM[0])
        self.fault = 'keep'
        with self.assertRaises(RuntimeError):
            self.adapter.remove(eid)

    def test_concurrent_or_foreign_event_not_overwritten(self) -> None:
        eid = self.adapter.create('key', *ITEM)
        undo = self.adapter.change(eid, *NEW)
        self.event['etag'] = 'external'
        with self.assertRaises(RuntimeError):
            undo()
        self.event.pop('extendedProperties')
        with self.assertRaises(RuntimeError):
            self.adapter.remove(eid)
        with self.assertRaises(RuntimeError):
            self.adapter.change(eid, *ITEM)
        self.assertEqual(self.writes, ['insert', 'patch'])

    def test_recheck_lost_read_without_second_insert(self) -> None:
        self.fault = 'lost-read'
        self.assertEqual(self.adapter.create('key', *ITEM), self.event['id'])
        self.assertEqual(self.writes, ['insert'])

    def test_precondition_failure_never_grants_undo(self) -> None:
        eid = self.adapter.create('key', *ITEM)
        self.fault = 'race'
        with self.assertRaises(RuntimeError):
            self.adapter.change(eid, *NEW)
        self.assertEqual(self.writes, ['insert', 'patch'])

    def test_invalid_input(self) -> None:
        for values in [('', *ITEM), ('k', 'x', '20280229', ITEM[2]),
                       ('k', 'x', ITEM[1], 'https://notion.so.example.org/x')]:
            with self.assertRaises(ValueError):
                self.adapter.create(*values)
        self.assertFalse(self.writes)