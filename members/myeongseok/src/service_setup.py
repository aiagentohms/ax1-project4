"""Notion 테스트 DB와 앱 전용 Calendar의 로컬 연결 도구."""

from __future__ import annotations

import argparse
import re
import sys
from typing import Any, Callable

from dotenv import dotenv_values, set_key
from google_auth_oauthlib.flow import InstalledAppFlow

from .calendar_api import SCOPE, CalendarAPI
from .control import Store
from .drive_api import DriveSettings
from .notion_api import NotionAPI, rich, schema
from .service_config import ServiceFailure, ServiceSettings, notion_id
from .workflow import MEMBER

ENV = MEMBER / ".env"


def values() -> dict[str, Any]:
    return dotenv_values(ENV, interpolate=False)


def controlled_create(key: str, creator: Callable[[], str]) -> str:
    store = Store(MEMBER / "data" / "control.sqlite3")
    with store.connect() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS service_setup(key TEXT PRIMARY KEY,status TEXT NOT NULL,value TEXT)"
        )
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM service_setup WHERE key=?", (key,)).fetchone()
        if row and row["status"] == "DONE":
            return row["value"]
        if row and row["status"] in {"SENT", "UNKNOWN"}:
            raise ValueError(
                "설정 생성 응답이 불명확합니다. 기존 생성 여부를 확인한 뒤 ID를 입력해 주세요."
            )
        db.execute(
            "INSERT INTO service_setup VALUES(?,'SENT',NULL) ON CONFLICT(key) DO UPDATE SET status='SENT'",
            (key,),
        )
    try:
        identity = creator()
    except ServiceFailure as exc:
        with store.connect() as db:
            db.execute(
                "UPDATE service_setup SET status=? WHERE key=?",
                ("UNKNOWN" if exc.uncertain or exc.manual else "FAILED", key),
            )
        raise
    except Exception:
        with store.connect() as db:
            db.execute("UPDATE service_setup SET status='UNKNOWN' WHERE key=?", (key,))
        raise
    with store.connect() as db:
        db.execute("UPDATE service_setup SET status='DONE',value=? WHERE key=?", (identity, key))
    return identity


def notion_init(parent: str | None) -> None:
    config = values()
    token = config.get("NOTION_TOKEN")
    if not token:
        raise ValueError(".env의 NOTION_TOKEN을 입력해 주세요.")
    if config.get("NOTION_DATA_SOURCE_ID"):
        api = NotionAPI(token, config["NOTION_DATA_SOURCE_ID"])
        api.check()
        print("기존 Notion 데이터 소스의 구성과 접근을 확인했습니다.")
        return
    identity = parent or config.get("NOTION_PARENT_PAGE_ID") or ""
    matched = re.search(
        r"([0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})(?:[/?#]|$)",
        identity,
    )
    parent_id = notion_id(matched.group(1) if matched else identity)
    set_key(str(ENV), "NOTION_PARENT_PAGE_ID", parent_id)
    api = NotionAPI(token, "00000000-0000-0000-0000-000000000000")
    api.request("GET", "pages/" + parent_id)

    def create() -> str:
        # https://developers.notion.com/reference/create-a-database
        result = api.request(
            "POST",
            "databases",
            json={
                "parent": {"type": "page_id", "page_id": parent_id},
                "title": rich("Dispatch 테스트"),
                "is_inline": True,
                "initial_data_source": {"properties": schema()},
            },
        )
        return notion_id(result["id"])

    database = controlled_create("notion:" + parent_id, create)
    metadata = api.request("GET", "databases/" + database)
    sources = metadata.get("data_sources", [])
    if len(sources) != 1:
        raise ValueError("생성한 DB의 단일 데이터 소스 ID를 확인해야 합니다.")
    source = notion_id(sources[0]["id"])
    NotionAPI(token, source).check()
    set_key(str(ENV), "NOTION_DATA_SOURCE_ID", source)
    print("Notion 테스트 DB 준비 완료: https://www.notion.so/" + database.replace("-", ""))


def calendar_login() -> None:
    config = DriveSettings.load(require_ready=False)
    # Drive 갱신 토큰은 그대로 두고 Calendar 전용 토큰을 별도로 저장합니다.
    # https://developers.google.com/identity/protocols/oauth2/native-app
    flow = InstalledAppFlow.from_client_config(
        {
            "installed": {
                "client_id": config.client_id.get_secret_value(),
                "client_secret": config.client_secret.get_secret_value(),
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": ["http://localhost"],
            }
        },
        scopes=[SCOPE],
        autogenerate_code_verifier=True,
    )
    print("Google에서 앱 전용 Calendar 접근을 허용해 주세요.")
    credentials = flow.run_local_server(
        host="localhost",
        bind_addr="127.0.0.1",
        port=0,
        authorization_prompt_message="",
        timeout_seconds=180,
        access_type="offline",
        prompt="consent",
        success_message="Calendar 연결이 완료됐습니다. 작업 화면으로 돌아가 주세요.",
    )
    if not credentials.refresh_token:
        raise ValueError("Calendar 갱신 토큰을 받지 못했습니다.")
    set_key(str(ENV), "GOOGLE_CALENDAR_REFRESH_TOKEN", credentials.refresh_token)
    print("Calendar 전용 토큰 저장 완료. 토큰 값은 출력하지 않습니다.")


def calendar_init() -> None:
    config = values()
    for key in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_CALENDAR_REFRESH_TOKEN"):
        if not config.get(key):
            raise ValueError("Calendar 로그인 설정이 필요합니다.")
    api = CalendarAPI(
        config["GOOGLE_CLIENT_ID"],
        config["GOOGLE_CLIENT_SECRET"],
        config["GOOGLE_CALENDAR_REFRESH_TOKEN"],
        config.get("GOOGLE_CALENDAR_ID") or "",
    )
    if api.calendar:
        api.check()
        print("기존 전용 캘린더 접근 확인 완료.")
        return

    def create() -> str:
        # https://developers.google.com/workspace/calendar/api/v3/reference/calendars/insert
        result = api.request(
            "POST",
            "calendars",
            json={
                "summary": "Dispatch 테스트 업무",
                "timeZone": "Asia/Seoul",
                "description": "Dispatch 프로그램에서 승인한 테스트 업무의 마감을 보관하는 전용 캘린더",
            },
        )
        return result["id"]

    identity = controlled_create("calendar:dispatch", create)
    set_key(str(ENV), "GOOGLE_CALENDAR_ID", identity)
    print("전용 캘린더 생성·ID 저장 완료. 팀원 공유 권한은 Calendar 설정에서 별도로 확인합니다.")


def check() -> None:
    settings = ServiceSettings.load()
    NotionAPI(settings.notion_token.get_secret_value(), settings.notion_source).check()
    CalendarAPI(
        settings.google_client_id.get_secret_value(),
        settings.google_client_secret.get_secret_value(),
        settings.calendar_token.get_secret_value(),
        settings.calendar_id,
    ).check()
    print("Notion 필드·접근과 전용 Calendar 접근 확인 성공.")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", line_buffering=True)
    parser = argparse.ArgumentParser(description="Notion·Calendar 실제 등록 연결 준비")
    parser.add_argument(
        "command", choices=["notion-init", "calendar-login", "calendar-init", "check", "enable"]
    )
    parser.add_argument("--parent", help="새 Notion DB를 넣을 상위 페이지 URL 또는 ID")
    args = parser.parse_args()
    try:
        if args.command == "notion-init":
            notion_init(args.parent)
        elif args.command == "calendar-login":
            calendar_login()
        elif args.command == "calendar-init":
            calendar_init()
        else:
            check()
            if args.command == "enable":
                set_key(str(ENV), "REGISTRATION_ENABLED", "true")
                print(
                    "새 최종 승인 화면의 실제 등록을 활성화했습니다. 서버를 재시작해야 반영됩니다. 과거 승인 건은 자동 등록하지 않습니다."
                )
    except Exception as exc:
        print(
            "서비스 설정 준비 실패 ("
            + type(exc).__name__
            + "). 설정·권한을 확인해 주세요. 인증 오류 원문은 출력하지 않습니다.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
