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
        self.credentials = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=secret,
            scopes=[SCOPE],
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        missing_ok: bool = False,
        conflict_ok: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        try:
            if not self.credentials.valid:
                self.credentials.refresh(BoundedRequest())
            headers = kwargs.pop("headers", {})
            headers["Authorization"] = "Bearer " + self.credentials.token
            with httpx.Client(timeout=15, follow_redirects=False) as client:
                response = client.request(
                    method,
                    "https://www.googleapis.com/calendar/v3/" + path,
                    headers=headers,
                    **kwargs,
                )
            if missing_ok and response.status_code in {404, 410}:
                return None
            if conflict_ok and response.status_code == 409:
                return None
            if response.status_code == 204:
                return {}
            if response.status_code not in {200, 201}:
                raise ServiceFailure(
                    response.status_code == 429 or response.status_code >= 500,
                    method != "GET" and response.status_code >= 500,
                    manual=response.status_code == 412,
                )
            return response.json()
        except GoogleAuthError:
            raise ServiceFailure() from None
        except httpx.HTTPError:
            raise ServiceFailure(True, method != "GET") from None
        except ValueError:
            raise ServiceFailure(manual=method != "GET") from None

    def path(self, identity: str = "") -> str:
        return (
            "calendars/"
            + quote(self.calendar, safe="")
            + "/events"
            + ("/" + identity if identity else "")
        )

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
            self.request(
                "POST",
                self.path(),
                conflict_ok=True,
                params={"sendUpdates": "none"},
                json={
                    "id": identity,
                    "summary": f"[{item['owner_name']}] {item['text']}",
                    "start": {"date": due.isoformat()},
                    "end": {"date": (due + timedelta(days=1)).isoformat()},
                    "description": item["evidence"],
                    "extendedProperties": {"private": {"dispatch_item": identity}},
                },
            )
            existing = self.request("GET", self.path(identity))
        if (
            not existing
            or existing.get("status") == "cancelled"
            or existing.get("extendedProperties", {}).get("private", {}).get("dispatch_item")
            != identity
            or existing.get("summary") != f"[{item['owner_name']}] {item['text']}"
            or existing.get("start", {}).get("date") != due.isoformat()
            or existing.get("end", {}).get("date") != (due + timedelta(days=1)).isoformat()
        ):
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

    def apply_task(self, task: dict[str, Any], previous: dict[str, Any]) -> None:
        # https://developers.google.com/workspace/calendar/api/v3/reference/events/patch
        identity = task["calendar_id"]
        if not identity:
            return
        item = task["item"]
        existing = self.request("GET", self.path(identity), missing_ok=True)
        if existing is None:
            if previous["calendar_id"] is None and item.get("due") and task["state"] != "CANCELLED":
                self.ensure({**item, "key": identity}, True)
                return
            raise ServiceFailure(manual=True)
        if (
            existing.get("extendedProperties", {}).get("private", {}).get("dispatch_item")
            != identity
        ):
            raise ServiceFailure(manual=True)

        def shape(value: dict[str, Any]) -> tuple[str, str, str | None]:
            item = value["item"]
            cancelled = value["state"] == "CANCELLED" or not item.get("due")
            prefix = "[완료] " if value["state"] == "COMPLETED" else ""
            return (
                "cancelled" if cancelled else "confirmed",
                prefix + f"[{item['owner_name']}] {item['text']}",
                item.get("due"),
            )

        desired, old = shape(task), shape(previous)
        current = (
            existing.get("status", "confirmed"),
            existing.get("summary"),
            existing.get("start", {}).get("date"),
        )
        if current == desired or (current[0] == "cancelled" and desired[0] == "cancelled"):
            return
        if current != old:
            raise ServiceFailure(manual=True)
        patch: dict[str, Any] = {"status": desired[0], "summary": desired[1]}
        if desired[2]:
            due = date.fromisoformat(desired[2])
            patch.update(
                start={"date": due.isoformat()}, end={"date": (due + timedelta(days=1)).isoformat()}
            )
        # https://developers.google.com/workspace/calendar/api/guides/version-resources
        self.request(
            "PATCH",
            self.path(identity),
            params={"sendUpdates": "none"},
            json=patch,
            headers={"If-Match": existing["etag"]} if existing.get("etag") else {},
        )
