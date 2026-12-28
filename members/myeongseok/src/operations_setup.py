"""추가 권한 확인 후 직접 입력·상태판과 본인 후속 관리 화면을 연결합니다."""

from __future__ import annotations

import argparse
import asyncio
import sys

from dotenv import set_key

from .archive_store import ArchiveStore
from .control import Store
from .drive_watch import DriveWatch, watch_api
from .extraction_store import ExtractionStore
from .followup_store import Followups
from .review_store import Reviews
from .service_config import ServiceSettings
from .slack_api import SlackAPI
from .slack_config import SlackSettings
from .slack_intake import IntakeStore
from .status_canvas import StatusCanvas
from .test_dm import TestDM, notify_test_dm
from .workflow import MEMBER


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", line_buffering=True)
    parser = argparse.ArgumentParser(description="본인 테스트용 후속 기능 연결")
    parser.add_argument("command", choices=["enable-drive", "enable-canvas", "send-board"])
    command = parser.parse_args().command
    try:
        settings = SlackSettings.load()
        store = Store(MEMBER / "data" / "control.sqlite3")
        intakes = IntakeStore(store, settings)
        jobs = ExtractionStore(ArchiveStore(intakes))
        dm = TestDM(store, settings.admin)
        slack = SlackAPI(settings.bot_token.get_secret_value())
        if command == "enable-drive":
            api = watch_api()
            api.check_folder(api.settings.folder_id)
            watcher = DriveWatch(intakes, api)
            with store.connect() as db:
                db.execute(
                    "UPDATE drive_watch_state SET failures=0,due=0 WHERE folder=?",
                    (watcher.folder,),
                )
            if not watcher.poll():
                raise ValueError("Drive 폴더 읽기 검사가 실패했습니다.")
            set_key(str(MEMBER / ".env"), "DRIVE_WATCH_ENABLED", "true")
            print("전용 Drive 폴더 접근과 기준선 저장 완료. 서버 재시작 후 신규 파일을 감지합니다.")
        elif command == "enable-canvas":
            reviews = Reviews(jobs, ServiceSettings.load().target())
            canvas = StatusCanvas(Followups(reviews, settings.admin), settings.team)
            success = asyncio.run(canvas.update(slack))
            with store.connect() as db:
                row = db.execute("SELECT state,error FROM status_canvas WHERE id=1").fetchone()
            if not success and row["state"] != "READY":
                print(
                    "캔버스 준비 중단:",
                    row["state"],
                    row["error"],
                    "기존 업무 등록에는 영향 없습니다.",
                )
                return 1
            set_key(str(MEMBER / ".env"), "SLACK_CANVAS_ENABLED", "true")
            print("본인 전용 상태 캔버스 준비 완료. 서버 재시작 후 변경을 갱신합니다.")
        else:
            with store.connect() as db:
                row = db.execute(
                    "SELECT approval FROM registration_batches WHERE status='SUCCEEDED' ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                if row is None:
                    raise ValueError("등록 완료된 회의가 없습니다.")
                db.execute(
                    "INSERT OR IGNORE INTO test_dm_outbox(approval,part,owner,recipient,text) VALUES(?,0,?,?,?)",
                    (
                        "board:" + row[0],
                        settings.admin,
                        settings.admin,
                        "[Dispatch 본인 전용 후속 관리]\n아래 버튼으로 업무 확인·이의·현황을 시험할 수 있습니다.\n처리 승인 시 실제 테스트 Notion·Calendar에 반영됩니다. 다른 팀원에게는 전송하지 않습니다.",
                    ),
                )
            asyncio.run(notify_test_dm(dm, slack))
            print("본인 후속 관리 화면 안내를 발송함에 저장했습니다. 중복 안내는 만들지 않습니다.")
        return 0
    except Exception as exc:
        print("후속 기능 연결 중단:", type(exc).__name__, "인증 오류 원문은 출력하지 않습니다.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
