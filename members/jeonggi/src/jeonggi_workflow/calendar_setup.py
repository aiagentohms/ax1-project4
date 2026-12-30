"""기존 Calendar 인증 및 선택적 대상 ID의 읽기 점검."""

import argparse
import logging
import re
from pathlib import Path

from dotenv import dotenv_values
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from .config import intake_env_path

# https://developers.google.com/workspace/calendar/api/auth
_SCOPE = "https://www.googleapis.com/auth/calendar.app.created"


def target_id(values: dict[str, str | None]) -> str | None:
    if "CALENDAR_TEST_ID" not in values:
        return None
    target = values["CALENDAR_TEST_ID"] or ""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+@group[.]calendar[.]google[.]com", target):
        raise ValueError("앱이 만든 전용 보조 캘린더 ID를 지정하세요.")
    return target


def preflight(path: Path) -> bool:
    path = intake_env_path(path)
    if any((p / ".git").exists() for p in path.parents):
        raise ValueError("저장소 외부 설정 필요")
    values = dotenv_values(path, interpolate=False)
    target = target_id(values)
    # https://developers.google.com/identity/protocols/oauth2/native-app#offline
    credentials = Credentials(token=None, client_id=values.get("CALENDAR_CLIENT_ID"),
                              client_secret=values.get("CALENDAR_CLIENT_SECRET"),
                              refresh_token=values.get("CALENDAR_REFRESH_TOKEN"),
                              token_uri="https://oauth2.googleapis.com/token", scopes=[_SCOPE])
    credentials.refresh(Request())
    if set(credentials.granted_scopes or ()) != {_SCOPE}:
        raise ValueError("권한 불일치")
    with build("calendar", "v3", credentials=credentials, cache_discovery=False) as service:
        # https://developers.google.com/workspace/calendar/api/v3/reference/colors/get
        if service.colors().get(fields="kind").execute(num_retries=0).get("kind") != "calendar#colors":
            raise ValueError("응답 불일치")
        if target is None:
            return False
        # https://developers.google.com/workspace/calendar/api/v3/reference/calendars/get
        entry = service.calendars().get(calendarId=target, fields="id").execute(num_retries=0)
        if entry.get("id") != target:
            raise ValueError("대상 불일치")
        return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calendar-env", required=True, type=Path)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        verified = preflight(args.calendar_env)
    except Exception:
        print("점검 실패: 기존 인증·Calendar API·대상 설정을 확인하세요.")
        return 1
    if not verified:
        print("인증 및 API 읽기 성공. 대상 ID 미설정으로 캘린더 확인 보류.")
        return 2
    print("인증 및 보조 캘린더 ID 읽기 성공. 일정 쓰기 미검증.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
