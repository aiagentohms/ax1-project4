"""앱 전용 캘린더에 승인된 종일 마감을 생성·복구합니다."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

import httpx
from google.auth.exceptions import GoogleAuthError
from google.oauth2.credentials import Credentials

from .drive_api import BoundedRequest
from .service_config import ServiceFailure

SCOPE = "https://www.googleapis.com/auth/calendar.app.created"


class CalendarAPI:
    def __init__(self, client_id: str, secret: str, refresh_token: str, calendar: str):
        self.calendar = calendar
        self.credentials = Credentials(token=None, refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token", client_id=client_id, client_secret=secret, scopes=[SCOPE])

    def request(self, method: str, path: str, *, missing_ok: bool = False,
                conflict_ok: bool = False, **kwargs: Any) -> dict[str, Any] | None:
        try:
            if not self.credentials.valid:
                self.credentials.refresh(BoundedRequest())
            with httpx.Client(timeout=15, follow_redirects=False) as client:
                response = client.request(method, "https://www.googleapis.com/calendar/v3/" + path,
                    headers={"Authorization": "Bearer " + self.credentials.token}, **kwargs)
            if missing_ok and response.status_code in {404, 410}:
                return None
            if conflict_ok and response.status_code == 409:
                return None
            if response.status_code == 204:
                return {}
            if response.status_code not in {200, 201}:
                raise ServiceFailure(response.status_code == 429 or response.status_code >= 500,
                                     method != "GET" and response.status_code >= 500)
            return response.json()
        except GoogleAuthError:
            raise ServiceFailure() from None
        except httpx.HTTPError:
            raise ServiceFailure(True, method != "GET") from None
        except ValueError:
            raise ServiceFailure(manual=method != "GET") from None

    def path(self, identity: str = "") -> str:
        return "calendars/" + quote(self.calendar, safe="") + "/events" + ("/" + identity if identity else "")

    def check(self) -> None:
        result = self.request("GET", "calendars/" + quote(self.calendar, safe=""))
        if not result or result.get("id") != self.calendar or self.calendar == "primary":
            raise ServiceFailure()

    def ensure(self, item: dict[str, Any], may_create: bool) -> str:
        # https://developers.google.com/workspace/calendar/api/v3/reference/events/insert
        identity = item["key"]  # 16진수 식별자는 Calendar의 base32hex ID 문자 제한에 맞습니다.
        due = date.fromisoformat(item["due"])
        existing = self.request("GET", self.path(identity), missing_ok=True)
        if existing is None:
            self.request("POST", self.path(), conflict_ok=True, params={"sendUpdates": "none"}, json={
                "id": identity, "summary": f"[{item['owner_name']}] {item['text']}",
                "start": {"date": due.isoformat()}, "end": {"date": (due + timedelta(days=1)).isoformat()},
                "description": item["evidence"], "extendedProperties": {"private": {"dispatch_item": identity}},
            })
            existing = self.request("GET", self.path(identity))
        if (not existing or existing.get("status") == "cancelled"
                or existing.get("extendedProperties", {}).get("private", {}).get("dispatch_item") != identity
                or existing.get("summary") != f"[{item['owner_name']}] {item['text']}"
                or existing.get("start", {}).get("date") != due.isoformat()
                or existing.get("end", {}).get("date") != (due + timedelta(days=1)).isoformat()):
            raise ServiceFailure(manual=True)
        return identity

    def remove(self, identity: str, key: str) -> None:
        # https://developers.google.com/workspace/calendar/api/v3/reference/events/delete
        existing = self.request("GET", self.path(identity), missing_ok=True)
        if existing is None or existing.get("status") == "cancelled":
            return
        if existing.get("extendedProperties", {}).get("private", {}).get("dispatch_item") != key:
            raise ServiceFailure(manual=True)
        self.request("DELETE", self.path(identity), missing_ok=True, params={"sendUpdates": "none"})
