"""Slack 설정 확인과 로컬 프로젝트 명단 준비."""

from __future__ import annotations

import argparse
import asyncio
import sys

from .control import Store
from .slack_api import SlackAPI, SlackFailure
from .slack_config import SlackSettings
from .slack_intake import IntakeStore
from .workflow import MEMBER


def main() -> int:
    for stream in [sys.stdout, sys.stderr]:
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Slack 테스트 연결 설정·명단 관리")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    admin = sub.add_parser("admin")
    admin.add_argument("--name", required=True)
    admin.add_argument("--role", default="관리자")
    member = sub.add_parser("member")
    member.add_argument("--user", required=True)
    member.add_argument("--name", required=True)
    member.add_argument("--role", default="")
    member.add_argument("--approver", action="store_true")
    sub.add_parser("status")
    args = parser.parse_args()
    try:
        settings = SlackSettings.load()
        if args.command == "check":
            # https://docs.slack.dev/reference/methods/auth.test/
            result = asyncio.run(SlackAPI(settings.bot_token.get_secret_value()).call("auth.test"))
            if result.get("team_id") != settings.team:
                raise ValueError("토큰의 워크스페이스와 SLACK_TEAM_ID가 다릅니다.")
            print("Slack 봇 인증과 워크스페이스 일치를 확인했습니다. 메시지는 보내지 않았습니다.")
            return 0
        store = Store(MEMBER / "data" / "control.sqlite3")
        intakes = IntakeStore(store, settings)
        intakes.bootstrap()
        if args.command == "admin":
            intakes.add_member(settings.admin, args.name, args.role, True)
            print("관리자 이름과 역할을 저장했습니다. 외부 서비스는 변경하지 않았습니다.")
        elif args.command == "member":
            intakes.add_member(args.user, args.name, args.role, args.approver)
            print("프로젝트 명단을 저장했습니다. 외부 서비스는 변경하지 않았습니다.")
        else:
            with store.connect() as db:
                rows = db.execute(
                    "SELECT status,COUNT(*) AS count FROM slack_intakes GROUP BY status"
                ).fetchall()
            print("프로젝트 참여자:", len(intakes.members()))
            for row in rows:
                print(row["status"], row["count"])
        return 0
    except (ValueError, PermissionError, SlackFailure) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
