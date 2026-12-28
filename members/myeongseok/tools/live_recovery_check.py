"""명시적 사람 승인 후 가상 업무 두 건으로 실제 보상·보상 실패를 검증합니다."""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from members.myeongseok.src.approval import Approvals
from members.myeongseok.src.archive_store import ArchiveStore
from members.myeongseok.src.calendar_api import CalendarAPI
from members.myeongseok.src.control import Store
from members.myeongseok.src.extraction_store import ExtractionStore
from members.myeongseok.src.notion_api import NotionAPI
from members.myeongseok.src.registration_store import Registrations
from members.myeongseok.src.registration_worker import RegistrationRunner
from members.myeongseok.src.service_config import ServiceFailure, ServiceSettings
from members.myeongseok.src.slack_config import SlackSettings
from members.myeongseok.src.slack_intake import IntakeStore
from members.myeongseok.src.workflow import MEMBER


class CalendarFault:
    def __init__(self, actual: Any):
        self.actual = actual

    def check(self) -> None:
        self.actual.check()

    def ensure(self, *_: Any) -> str:
        # 실제 일정 생성 직전에 확정 실패를 주입합니다.
        raise ServiceFailure()


class UndoFault:
    def __init__(self, actual: Any):
        self.actual = actual

    def check(self) -> None:
        self.actual.check()

    def ensure(self, *args: Any) -> str:
        return self.actual.ensure(*args)

    def remove(self, *_: Any) -> None:
        raise ServiceFailure()


def reserve_case(
    store: Store,
    intakes: IntakeStore,
    jobs: Registrations,
    settings: SlackSettings,
    target: dict[str, str],
    name: str,
) -> str:
    identity = uuid4().hex
    with store.connect() as db:
        db.execute(
            "INSERT INTO slack_intakes(id,team,channel,file_id,uploader,status) VALUES(?,?,?,?,?,'APPROVED')",
            (identity, settings.team, settings.channel, "scenario:" + identity, settings.admin),
        )
    item = {
        "position": 0,
        "kind": "action_items",
        "disposition": "REGISTER",
        "edited": {
            "text": "Dispatch 실제 복구 시험 " + name,
            "owner": settings.admin,
            "owner_name": "테스트 관리자",
            "due": (date.today() + timedelta(days=7)).isoformat(),
        },
        "original": {
            "evidence": "사람이 승인한 가상 복구 시험용 업무입니다. 실제 업무가 아닙니다."
        },
    }
    payload = {"intake": identity, "registration_items": [item], "scenario": name}
    approval = store.create_approval(settings.project, settings.admin, payload)
    with store.connect() as db:
        jobs.enqueue(db, approval, payload, target)
        db.execute("UPDATE registration_batches SET notified=1 WHERE approval=?", (approval,))
    approvals = Approvals(store, store.path.with_name("scenario_checkpoints.sqlite3"))
    approvals.start(approval)
    approvals.resume(approval, settings.admin, 1, "approve")
    return approval


def run_case(jobs: Registrations, runner: RegistrationRunner, approval: str, expected: str) -> None:
    # 별도 시험 장부에서만 동작하며 운영 큐와 교차하지 않습니다.
    for _ in range(5):
        with jobs.store.connect() as db:
            db.execute(
                "UPDATE registration_batches SET due=0,lease=0 WHERE approval=?", (approval,)
            )
        row = jobs.claim()
        if row is None:
            break
        if row["approval"] != approval:
            raise ValueError("별도 시험 장부에 미완료된 다른 시나리오가 있습니다.")
        runner.run(row)
        if jobs.get(approval)["status"] == expected:
            return
    raise ValueError("예상 상태에 도달하지 못했습니다. 장부를 확인하고 자동 반복하지 마세요.")


def main() -> int:
    import sys

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", line_buffering=True)
    parser = argparse.ArgumentParser(
        description="실제 복구 시험: Notion 가상 페이지 생성·보상·잔여 확인·정리"
    )
    parser.add_argument(
        "--execute-approved",
        action="store_true",
        help="두 가상 페이지 생성과 시험 후 정리를 사람이 승인했을 때만 지정",
    )
    args = parser.parse_args()
    if not args.execute_approved:
        print("계획: T7·T8 각각 Notion 가상 페이지 1개 생성. Calendar 생성 전 실패 주입.")
        print(
            "T7은 자동 보상 후 휴지통 상태 확인. T8은 보상 실패·잔여 기록 확인 후 승인된 정리 수행."
        )
        print("운영 장부·기존 업무·다른 팀원 DM에는 영향 없음. 외부 변경을 시작하지 않았습니다.")
        return 0
    report_path = MEMBER / "docs" / "live_recovery_report.json"
    if report_path.exists():
        print("기존 실제 시험 기록이 있어 재실행하지 않습니다.")
        return 1
    settings, services = SlackSettings.load(), ServiceSettings.load()
    store = Store(MEMBER / "data" / "live_scenarios.sqlite3")
    intakes = IntakeStore(store, settings)
    intakes.bootstrap()
    ExtractionStore(ArchiveStore(intakes))
    jobs = Registrations(store)
    notion = NotionAPI(services.notion_token.get_secret_value(), services.notion_source)
    calendar = CalendarAPI(
        services.google_client_id.get_secret_value(),
        services.google_client_secret.get_secret_value(),
        services.calendar_token.get_secret_value(),
        services.calendar_id,
    )
    report = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "scope": "isolated live service recovery",
        "other_users_messaged": 0,
        "cases": [],
    }
    try:
        for name, expected in (("T7", "COMPENSATED"), ("T8", "MANUAL_REQUIRED")):
            notion.check()
            approval = reserve_case(store, intakes, jobs, settings, services.target(), name)
            runner = RegistrationRunner(
                jobs,
                services.target(),
                notion if name == "T7" else UndoFault(notion),
                CalendarFault(calendar),
            )
            run_case(jobs, runner, approval, expected)
            operation = next(op for op in jobs.operations(approval) if op["service"] == "notion")
            remote = notion.request("GET", "pages/" + operation["remote_id"])
            archived = bool(remote.get("in_trash") or remote.get("archived"))
            if archived != (name == "T7"):
                raise ValueError("실제 보상 또는 잔여 상태가 예상과 다릅니다.")
            if name == "T8":
                # 처음 받은 사람 승인에는 가상 페이지의 시험 후 정리도 포함됩니다.
                notion.remove(operation["remote_id"], operation["item"]["key"])
                remote = notion.request("GET", "pages/" + operation["remote_id"])
                if not (remote.get("in_trash") or remote.get("archived")):
                    raise ValueError("T8 시험 페이지 정리 확인이 필요합니다.")
            report["cases"].append(
                {
                    "id": name,
                    "status": jobs.get(approval)["status"],
                    "remote_state_verified": True,
                    "cleanup_verified": True,
                    "test_time_backoff_skipped": True,
                }
            )
            print(name, expected, "원격 재조회·시험 후 정리 확인 성공")
    except Exception as exc:
        report["error"] = type(exc).__name__
        print(
            "실제 시험 중단:",
            type(exc).__name__,
            "자동 재시도하지 않습니다. 별도 시험 장부 확인 필요.",
        )
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    with report_path.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 1 if "error" in report else 0


if __name__ == "__main__":
    raise SystemExit(main())
