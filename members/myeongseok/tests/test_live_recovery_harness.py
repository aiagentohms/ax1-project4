"""실제 시험용 하네스는 운영 장부와 별도로 승인된 가상 요청만 처리합니다."""

import pytest

from members.myeongseok.src.registration_worker import RegistrationRunner
from members.myeongseok.tests.test_drive_archive import archive
from members.myeongseok.tests.test_live_extraction import live
from members.myeongseok.tests.test_registration import TARGET, registration
from members.myeongseok.tools.live_recovery_check import (
    CalendarFault,
    UndoFault,
    reserve_case,
    run_case,
)


@pytest.mark.parametrize("name,expected", [("T7", "COMPENSATED"), ("T8", "MANUAL_REQUIRED")])
def test_live_harness_faults_preserve_original_intake_and_record_bounded_outcome(
    registration, name, expected
):
    reviews, original, _, _, notion, calendar, _ = registration
    settings = reviews.jobs.archives.intakes.settings
    before = reviews.jobs.archives.intakes.get(original)["status"]
    jobs = reviews.registrations
    approval = reserve_case(
        reviews.store, reviews.jobs.archives.intakes, jobs, settings, TARGET, name
    )
    runner = RegistrationRunner(
        jobs, TARGET, notion if name == "T7" else UndoFault(notion), CalendarFault(calendar)
    )
    run_case(jobs, runner, approval, expected)
    assert jobs.get(approval)["status"] == expected
    assert reviews.jobs.archives.intakes.get(original)["status"] == before
    assert calendar.creations == 0
    assert notion.creations == 1
    assert bool(notion.data) == (name == "T8")
    assert jobs.get(approval)["undo_attempts"] == (4 if name == "T8" else 1)
