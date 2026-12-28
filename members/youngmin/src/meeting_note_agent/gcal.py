"""Google Calendar 도구: 공통 캘린더에 회의 1건, 사람마다의 캘린더에 기한 있는 할 일을 넣는다."""
from __future__ import annotations

import base64
import hashlib
import time
from datetime import date, timedelta
from html import escape
from typing import Callable
from urllib.parse import quote

import httpx

from .registration import Refused, Step, Unclear, minutes_key
from .store import Store
from .web import Api, HttpRefused

SCOPES = (
    "https://www.googleapis.com/auth/calendar.app.created",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    #: Drive 보관(gdrive)이 쓴다. 로그인은 한 번에 다 받으므로 여기에 함께 적는다. 이 앱이 만든 파일만 보이고 고칠 수 있다.
    "https://www.googleapis.com/auth/drive.file",
)

COMMON = "회의록 · 공통"

#: 봇이 만든 캘린더의 표시. 사람이 같은 이름으로 만든 캘린더를 봇의 것으로 잘못 집지 않게 한다.
_MARK = "회의록 봇이 만든 캘린더입니다."


class GoogleAuth:
    """갱신 토큰으로 한 시간짜리 접근 토큰을 받아 둔다."""

    def __init__(self, client_id: str, client_secret: str, refresh_token: str, client: httpx.Client | None = None, **api):
        self.api = Api("https://oauth2.googleapis.com", client=client, **api)
        self.form = {"client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token, "grant_type": "refresh_token"}
        self.answer, self.until = {}, 0.0

    def headers(self) -> dict:
        if time.time() > self.until:
            try:
                self.answer = self.api.call("POST", "/token", data=self.form)
            except HttpRefused as e:
                #: 테스트 상태의 구글 앱은 갱신 토큰이 7일 뒤 종료
                again = " 구글 로그인이 끝났습니다. google_login 을 다시 실행해 주세요 (docs/ACCOUNTS.md)" if "invalid_grant" in str(e) else ""
                raise Refused(f"구글 토큰을 받지 못함 ({e}){again}") from e
            except Unclear as e:
                raise Refused(f"구글 토큰을 받지 못함 ({e})") from e
            self.until = time.time() + self.answer["expires_in"] - 60
        return {"Authorization": f"Bearer {self.answer['access_token']}"}


class CalendarTool:
    def __init__(self, auth: GoogleAuth, store: Store, link: Callable[[str], str], client: httpx.Client | None = None, **api):
        #: link 는 회의록 ID 를 주소로 바꾸는 함수다. 이 파일이 Notion 을 몰라도 되게 밖에서 받는다.
        self.api = Api("https://www.googleapis.com/calendar/v3", auth.headers, client, **api)
        self.auth, self.store, self.link = auth, store, link

    def check(self) -> None:
        """로그인이 살아 있고 SCOPES 의 권한이 모두 있는가."""
        self.auth.headers()
        if missing := [s.rsplit("/", 1)[1] for s in SCOPES if s not in self.auth.answer.get("scope", "").split()]:
            raise Refused(f"구글 권한이 모자람: {', '.join(missing)}. google_login 을 다시 실행해 모두 허용해 주세요")
        self.api.call("GET", "/users/me/calendarList", params={"maxResults": 1})

    def find(self, step: Step) -> str | None:
        calendar = self.store.calendar(_name(step))
        if calendar is None:
            return None
        try:
            event = self.api.call("GET", f"/calendars/{quote(calendar, safe='')}/events/{_event_id(step)}")
        except HttpRefused as e:
            if e.status in (404, 410):
                return None
            raise
        return None if event.get("status") == "cancelled" else f"{calendar}/{event['id']}"

    def create(self, step: Step, ids: dict[str, str]) -> str:
        name, event = _name(step), _event(step, self.link(ids[minutes_key(step)]))
        for again in (False, True):
            calendar = self._calendar(name)
            try:
                self.api.call(
                    "POST", f"/calendars/{quote(calendar, safe='')}/events", write=True,
                    params={"sendUpdates": "none"}, json=event,
                )
                return f"{calendar}/{event['id']}"
            except HttpRefused as e:
                if e.status == 409 and (found := self.find(step)):
                    return found
                if e.status != 404 or again:
                    raise
                self.store.drop_calendar(name)

    def _calendar(self, name: str) -> str:
        """이 이름의 캘린더 ID. 저장소 → 구글의 목록 → 새로 만들기 순서로 찾는다."""
        if saved := self.store.calendar(name):
            return saved
        calendar = self._listed(name)
        if calendar is None:
            try:
                calendar = self.api.call("POST", "/calendars", write=True, json={"summary": name, "description": _MARK})["id"]
            except Unclear:
                self.api.sleep(2)
                raise
        self.store.save_calendar(name, calendar)
        return calendar

    def _listed(self, name: str) -> str | None:
        page: dict = {}
        while True:
            token = {"pageToken": page["nextPageToken"]} if page else {}
            page = self.api.call("GET", "/users/me/calendarList", params={"minAccessRole": "owner", "maxResults": 250, **token})
            for c in page.get("items", []):
                if c["summary"] == name and c.get("description") == _MARK:
                    return c["id"]
            if "nextPageToken" not in page:
                return None


def _name(step: Step) -> str:
    return COMMON if step.kind == "meeting" else f"할 일 · {step.data['item']['owner']}"


def _event_id(step: Step) -> str:
    """항목 키로 정한 일정 ID. 같은 항목이면 언제나 같다."""
    return base64.b32hexencode(hashlib.sha256(step.key.encode()).digest()).decode().rstrip("=").lower()


def _event(step: Step, link: str) -> dict:
    meeting = step.data["meeting"]
    if step.kind == "meeting":
        title, day = meeting["title"], meeting["date"]
        lines = ["참석자: " + ", ".join(a["name"] for a in meeting["attendees"])]
    else:
        item = step.data["item"]
        title, day = item["task"], item["due"]
        lines = [f"회의: {meeting['title']} ({meeting['date']})", f"근거: {item['evidence']}"]
    return {
        "id": _event_id(step), "summary": title,
        "description": escape("\n".join([*lines, f"회의록: {link}"]), quote=False),
        "start": {"date": day}, "end": {"date": (date.fromisoformat(day) + timedelta(days=1)).isoformat()},
        "transparency": "transparent",
    }
