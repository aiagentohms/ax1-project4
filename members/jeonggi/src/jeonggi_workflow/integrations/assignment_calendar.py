"""호출자가 승인한 업무만 앱 전용 보조 캘린더에 반영한다."""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from ..calendar_setup import _SCOPE, target_id
from ..config import intake_env_path

Event = dict[str, Any]


# https://developers.google.com/workspace/calendar/api/v3/reference/events/insert
def _fields(title: str, due: str, url: str) -> Event:
    day = date.fromisoformat(due)
    if not title.strip() or day.isoformat() != due or day == date.max:
        raise ValueError('업무 제목·기한 오류')
    if not re.fullmatch(r'https://(?:[a-z0-9-]+\.)*notion\.(?:so|site)/[^\s<>"\\]+', url):
        raise ValueError('Notion 링크 오류')
    return {'summary': title, 'description': url, 'start': {'date': due},
            'end': {'date': (day + timedelta(days=1)).isoformat()}}


def _snapshot(event: Event) -> Event:
    return {name: event[name] for name in ('summary', 'description', 'start', 'end')}


class AssignmentCalendar:
    def __init__(self, path: Path) -> None:
        path = intake_env_path(path)
        if any((parent / '.git').exists() for parent in path.parents):
            raise ValueError('저장소 외부 설정 필요')
        values = dotenv_values(path, interpolate=False)
        target = target_id(values)
        if not target or not all((values.get('CALENDAR_' + key) or '').strip()
                                 for key in ('CLIENT_ID', 'CLIENT_SECRET', 'REFRESH_TOKEN')):
            raise ValueError('Calendar 인증 또는 대상 누락')
        self._target = target
        self._credentials = Credentials(
            token=None, client_id=values['CALENDAR_CLIENT_ID'],
            client_secret=values['CALENDAR_CLIENT_SECRET'],
            refresh_token=values['CALENDAR_REFRESH_TOKEN'],
            token_uri='https://oauth2.googleapis.com/token', scopes=[_SCOPE])

    # https://developers.google.com/workspace/calendar/api/auth
    # https://developers.google.com/workspace/calendar/api/v3/reference/calendars/get
    @contextmanager
    def _events(self) -> Iterator[Any]:
        self._credentials.refresh(Request())
        if set(self._credentials.granted_scopes or ()) != {_SCOPE}:
            raise ValueError('Calendar 권한 불일치')
        with build('calendar', 'v3', credentials=self._credentials, cache_discovery=False) as api:
            result = api.calendars().get(calendarId=self._target, fields='id').execute(num_retries=0)
            if result.get('id') != self._target:
                raise ValueError('Calendar 대상 불일치')
            yield api.events()

    def identity(self) -> str:
        with self._events():
            return self._target

    # https://developers.google.com/workspace/calendar/api/v3/reference/events/get
    def _read(self, events: Any, eid: str) -> Event | None:
        if not re.fullmatch('[0-9a-f]{64}', eid):
            raise ValueError('업무 일정 ID 오류')
        try:
            event = events.get(calendarId=self._target, eventId=eid).execute(num_retries=0)
        except HttpError as exc:
            if exc.resp.status in (404, 410):
                return None
            raise
        if event.get('id') != eid:
            raise RuntimeError('일정 ID 불일치')
        if event.get('status') == 'cancelled':
            return None
        private = event.get('extendedProperties', {}).get('private', {})
        if (private.get('assignmentKey') != eid or not event.get('etag')
                or event.get('status') != 'confirmed' or event.get('attendees')
                or event.get('recurrence') or event.get('recurringEventId')):
            raise RuntimeError('업무 일정 소유권 또는 상태 불일치')
        return event

    # https://developers.google.com/workspace/calendar/api/guides/version-resources
    # https://developers.google.com/workspace/calendar/api/v3/reference/events/patch
    # https://developers.google.com/workspace/calendar/api/v3/reference/events/delete
    def _write(self, events: Any, eid: str, before: Event | None,
               values: Event | None, *, compensate: bool = True) -> Event | None:
        if before is None:
            body = dict(values or {}, id=eid, extendedProperties={'private': {'assignmentKey': eid}})
            request = events.insert(calendarId=self._target, body=body)
        else:
            if values is None:
                request = events.delete(calendarId=self._target, eventId=eid)
            else:
                request = events.patch(calendarId=self._target, eventId=eid, body=values)
            request.headers['If-Match'] = before['etag']
        try:
            receipt = request.execute(num_retries=0)
        except HttpError as exc:
            status = exc.resp.status
            duplicate = before is None and status == 409
            deleted = values is None and status in (404, 410)
            if status < 500 and not (duplicate or deleted or status == 408):
                raise RuntimeError('일정 쓰기 거부 또는 버전 충돌') from None
            receipt = None
        except OSError:
            receipt = None
        # 쓰기는 반복하지 않고, 통신 장애 시 재조회만 한 번 더 한다.
        try:
            current = self._read(events, eid)
        except OSError:
            current = self._read(events, eid)
        if values is None:
            if current is None:
                return None
            raise RuntimeError('일정 삭제 미확인')
        if receipt and current and (receipt.get('id') != eid or receipt.get('etag') != current['etag']):
            raise RuntimeError('쓰기 이후 일정 버전 불일치, 수동 점검 필요')
        if current and all(current.get(k) == v for k, v in values.items()):
            return current
        # 직접 쓴 버전임을 증명할 수 있을 때만 한 번 보상한다.
        if compensate and current and receipt:
            self._write(events, eid, current, _snapshot(before) if before else None,
                        compensate=False)
            raise RuntimeError('일정 대조 실패, 보상 완료')
        raise RuntimeError('일정 반영 미확인, 수동 점검 필요')

    def create(self, key: str, title: str, due: str, url: str) -> str:
        if not key.strip():
            raise ValueError('업무 키 누락')
        eid = sha256(('assignment:' + key).encode()).hexdigest()
        values = _fields(title, due, url)
        with self._events() as events:
            existing = self._read(events, eid)
            if existing is None:
                self._write(events, eid, None, values)
            elif _snapshot(existing) != values:
                raise RuntimeError('같은 업무 키에 다른 일정 존재')
        return eid

    def change(self, event_id: str, title: str, due: str, url: str) -> Callable[[], None]:
        values = _fields(title, due, url)
        with self._events() as events:
            before = self._read(events, event_id)
            if before is None:
                raise RuntimeError('수정할 일정 없음')
            original = _snapshot(before)
            if original == values:
                return lambda: None
            changed = self._write(events, event_id, before, values)
            assert changed is not None

        def undo() -> None:
            with self._events() as events:
                current = self._read(events, event_id)
                if current and _snapshot(current) == original:
                    return
                if not current or current['etag'] != changed['etag']:
                    raise RuntimeError('수정 이후 일정 변경, 복원 중단')
                self._write(events, event_id, current, original, compensate=False)

        return undo

    def remove(self, event_id: str) -> None:
        with self._events() as events:
            current = self._read(events, event_id)
            if current:
                self._write(events, event_id, current, None)