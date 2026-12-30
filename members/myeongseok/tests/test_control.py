"""시간·프로세스 경계와 중복 요청에 대한 운영 기반 검사."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from members.myeongseok.src.approval import Approvals
from members.myeongseok.src.budget import metered
from members.myeongseok.src.control import BudgetExceeded, Store, micros
from members.myeongseok.src.workflow import Reply, read_practice

NOW = datetime(2026, 12, 22, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path: Path) -> Store:
    result = Store(tmp_path / "control.sqlite3")
    result.create_project("dispatch", "admin")
    result.allow_approver("dispatch", "admin", "reviewer")
    return result


def test_concurrent_budget_reservations_are_atomic(store: Store) -> None:
    def reserve(index: int) -> bool:
        try:
            store.reserve("dispatch", str(index), "0.216", NOW)
            return True
        except BudgetExceeded:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(8)))
    assert sum(results) == 4
    assert store.budget("dispatch", NOW)["spent_or_reserved_usd"] == pytest.approx(0.864)


def test_settlement_and_unknown_preserve_budget(store: Store) -> None:
    first = store.reserve("dispatch", "first", "0.216", NOW)
    store.settle(first, 0.001)
    unknown = store.reserve("dispatch", "unknown", "0.216", NOW)
    store.settle(unknown, None)
    assert Store(store.path).budget("dispatch", NOW)["spent_or_reserved_usd"] == pytest.approx(
        0.217
    )
    with pytest.raises(ValueError):
        store.settle(first, 0)
    with pytest.raises(ValueError):
        store.reserve("dispatch", "first", "0.216", NOW)


def test_day_changes_at_korea_midnight(store: Store) -> None:
    before = datetime(2026, 12, 22, 14, 59, tzinfo=timezone.utc)
    after = before + timedelta(minutes=1)
    store.reserve("dispatch", "before", "1", before)
    assert store.budget("dispatch", before)["day"] == "2026-12-22"
    assert store.budget("dispatch", after)["day"] == "2026-12-23"
    assert store.budget("dispatch", after)["spent_or_reserved_usd"] == 0


def test_cost_limit_is_admin_only(store: Store) -> None:
    with pytest.raises(PermissionError):
        store.set_limit("dispatch", "reviewer", "5")
    store.set_limit("dispatch", "admin", "0")
    with pytest.raises(BudgetExceeded):
        store.reserve("dispatch", "blocked", "0.001", NOW)


@pytest.mark.parametrize("value", ["-1", "NaN", "Infinity"])
def test_invalid_cost(value: str) -> None:
    with pytest.raises(ValueError):
        micros(value)


def test_meter_blocks_before_call_and_records_success(store: Store) -> None:
    meeting, transcript = read_practice("P1")
    calls = []

    def extract(*_: Any) -> Reply:
        calls.append(1)
        return Reply("{}", input_tokens=1000, output_tokens=200)

    metered(extract, store, "dispatch", "ok")(meeting, transcript)
    assert store.budget("dispatch")["spent_or_reserved_usd"] == pytest.approx(0.0002)
    store.set_limit("dispatch", "admin", "0")
    with pytest.raises(BudgetExceeded):
        metered(extract, store, "dispatch", "blocked")(meeting, transcript)
    assert calls == [1]


def test_meter_unknown_exception_cannot_free_budget(store: Store) -> None:
    def fail(*_: Any) -> Reply:
        raise TimeoutError("외부 오류 원문은 저장하지 않습니다.")

    meeting, transcript = read_practice("P1")
    with pytest.raises(TimeoutError):
        metered(fail, store, "dispatch", "unknown")(meeting, transcript)
    assert store.budget("dispatch")["spent_or_reserved_usd"] == pytest.approx(0.216)


def test_only_allowed_approvers_can_be_selected(store: Store) -> None:
    with pytest.raises(PermissionError):
        store.allow_approver("dispatch", "reviewer", "stranger")
    with pytest.raises(PermissionError):
        store.create_approval("dispatch", "stranger", {})


@pytest.mark.parametrize("decision,status", [("approve", "APPROVED"), ("reject", "REJECTED")])
def test_approval_resumes_after_reconstruction(
    store: Store, tmp_path: Path, decision: str, status: str
) -> None:
    approval_id = store.create_approval("dispatch", "reviewer", {"tasks": ["검토할 일"]}, NOW)
    path = tmp_path / "checkpoints.sqlite3"
    state = Approvals(store, path).start(approval_id)
    assert state["status"] == "WAITING_APPROVAL" and state["__interrupt__"]
    restarted = Approvals(Store(store.path), path)
    result = restarted.resume(approval_id, "reviewer", 1, decision)
    assert result["status"] == status and store.approval(approval_id)["status"] == status
    assert restarted.resume(approval_id, "reviewer", 1, decision)["status"] == status
    assert store.dispatch(lambda _: pytest.fail("취소한 알림입니다."), NOW + timedelta(days=2)) == 0


def test_reassignment_rejects_old_ui_and_accepts_new(store: Store, tmp_path: Path) -> None:
    approval_id = store.create_approval("dispatch", "reviewer", {}, NOW)
    service = Approvals(store, tmp_path / "checkpoints.sqlite3")
    service.start(approval_id)
    with pytest.raises(PermissionError):
        store.reassign(approval_id, "reviewer", "admin", NOW)
    store.reassign(approval_id, "admin", "admin", NOW + timedelta(minutes=30))
    with pytest.raises(PermissionError):
        service.resume(approval_id, "reviewer", 1, "approve")
    assert service.resume(approval_id, "admin", 2, "approve")["status"] == "APPROVED"


def test_reminder_and_escalation_once_without_auto_approval(store: Store) -> None:
    approval_id = store.create_approval("dispatch", "reviewer", {}, NOW)
    deliveries = []
    assert store.dispatch(deliveries.append, NOW + timedelta(minutes=59)) == 0
    assert store.dispatch(deliveries.append, NOW + timedelta(hours=1)) == 1
    assert store.dispatch(deliveries.append, NOW + timedelta(hours=2)) == 0
    assert store.dispatch(deliveries.append, NOW + timedelta(hours=24)) == 1
    assert [job["recipient"] for job in deliveries] == ["reviewer", "admin"]
    assert store.approval(approval_id)["status"] == "PENDING"


def test_reassigned_reminders_restart_for_new_approver(store: Store) -> None:
    approval_id = store.create_approval("dispatch", "reviewer", {}, NOW)
    store.reassign(approval_id, "admin", "admin", NOW + timedelta(minutes=30))
    deliveries = []
    assert store.dispatch(deliveries.append, NOW + timedelta(hours=1)) == 0
    assert store.dispatch(deliveries.append, NOW + timedelta(minutes=90)) == 1
    assert deliveries[0]["recipient"] == "admin" and deliveries[0]["version"] == 2


def test_notification_failure_has_three_retries_and_redacts_errors(store: Store) -> None:
    store.create_approval("dispatch", "reviewer", {}, NOW)
    calls = []

    def fail(job: dict[str, Any]) -> None:
        calls.append(job["id"])
        raise RuntimeError("secret-test-marker")

    for minutes in [60, 61, 63, 67, 80]:
        store.dispatch(fail, NOW + timedelta(minutes=minutes))
    assert len(calls) == 4 and len(set(calls)) == 1
    with store.connect() as db:
        job = db.execute("SELECT * FROM notifications WHERE kind='REMIND_APPROVER'").fetchone()
        assert job["status"] == "DEAD" and job["last_error"] == "RuntimeError"


def test_expired_final_send_is_marked_dead(store: Store) -> None:
    store.create_approval("dispatch", "reviewer", {}, NOW)
    with store.connect() as db:
        db.execute(
            "UPDATE notifications SET status='SENDING',attempts=4,lease_until=? WHERE kind='REMIND_APPROVER'",
            (NOW.timestamp(),),
        )
    store.dispatch(lambda _: pytest.fail("재전송 금지"), NOW + timedelta(hours=2))
    with store.connect() as db:
        assert (
            db.execute("SELECT status FROM notifications WHERE kind='REMIND_APPROVER'").fetchone()[
                0
            ]
            == "DEAD"
        )


def test_naive_time_is_rejected(store: Store) -> None:
    with pytest.raises(ValueError):
        store.budget("dispatch", datetime(2026, 12, 22))


def test_imported_cost_is_once_on_original_day(store: Store) -> None:
    with pytest.raises(PermissionError):
        store.import_charge("dispatch", "reviewer", "old", 0.1, NOW)
    store.import_charge("dispatch", "admin", "old", 0.1, NOW)
    store.import_charge("dispatch", "admin", "old", 0.1, NOW)
    assert store.budget("dispatch", NOW)["spent_or_reserved_usd"] == pytest.approx(0.1)
    assert store.budget("dispatch", NOW + timedelta(days=1))["spent_or_reserved_usd"] == 0
    with pytest.raises(ValueError):
        store.import_charge("dispatch", "admin", "old", 0.2, NOW)


def test_budget_block_saves_failed_run_with_zero_calls(store: Store, tmp_path: Path) -> None:
    from members.myeongseok.src.workflow import run

    store.set_limit("dispatch", "admin", "0")

    def forbidden(*_: Any) -> Reply:
        pytest.fail("예산 차단 후 API를 호출하면 안 됩니다.")

    output = tmp_path / "practice" / "P1_transcript_r1.json"
    state = run("P1", 1, output, metered(forbidden, store, "dispatch", "blocked-run"))
    assert state["result"].run.final_status == "FAILED"
    assert state["result"].run.metrics.llm_calls == 0
    assert state["result"].run.metrics.cost_usd == 0 and output.is_file()


def test_cli_permission_error_is_utf8(store: Store) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "members.myeongseok.src.control_cli",
            "--data-dir",
            str(store.path.parent),
            "limit",
            "--project",
            "dispatch",
            "--actor",
            "outsider",
            "--usd",
            "5",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 1
    assert "관리자만 비용 상한을 변경" in result.stderr
