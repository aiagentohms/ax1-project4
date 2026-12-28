"""Drive 직접 입력의 폴더 경계·중복·승인·원본 변경을 검증합니다."""

import asyncio
from types import SimpleNamespace

import pytest

from members.myeongseok.src.drive_api import DriveFailure
from members.myeongseok.src.drive_watch import DriveWatch
from members.myeongseok.src.drive_worker import archive_one
from members.myeongseok.src.slack_server import process_one
from members.myeongseok.tests.test_drive_archive import approve, archive


class Drive:
    settings = SimpleNamespace(folder_id="folder1")

    def __init__(self):
        self.files = []
        self.calls = []
        self.fail = False

    def request(self, method, path, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise DriveFailure()
        return {"files": self.files}

    def metadata(self, identity):
        return next((item for item in self.files if item["id"] == identity), None)


def file(identity="new1", **changes):
    return {
        "id": identity,
        "name": "회의.txt",
        "size": "100",
        "md5Checksum": "digest",
        "parents": ["folder1"],
        "appProperties": {},
        **changes,
    }


def poll(jobs):
    with jobs.store.connect() as db:
        db.execute("UPDATE drive_watch_state SET due=0")
    return jobs.poll()


@pytest.fixture
def watch(archive):
    archives, *_ = archive
    api = Drive()
    jobs = DriveWatch(archives.intakes, api)
    return archives, api, jobs


def test_initial_baseline_is_not_retroactively_processed_and_queries_only_folder(watch):
    archives, api, jobs = watch
    api.files = [file()]
    assert jobs.poll()
    with archives.store.connect() as db:
        assert db.execute("SELECT intake FROM drive_inputs").fetchone()[0] is None
    assert api.calls[0]["params"]["q"] == "'folder1' in parents and trashed=false"


def test_new_direct_file_uses_common_receipt_without_slack_download_or_upload(watch, archive):
    archives, api, jobs = watch
    _, old, slack, regular = archive
    assert jobs.poll()
    api.files = [file()]
    assert poll(jobs)
    assert poll(jobs)
    with archives.store.connect() as db:
        intake = db.execute("SELECT intake FROM drive_inputs WHERE intake IS NOT NULL").fetchone()[
            0
        ]
        db.execute("UPDATE slack_intakes SET status='FAILED' WHERE id=?", (old,))
    assert asyncio.run(process_one(archives.intakes, slack, jobs))
    assert archives.intakes.get(intake)["status"] == "WAITING_INFO"
    assert not asyncio.run(archive_one(archives, slack, regular, jobs))
    approve(archives, intake)
    assert asyncio.run(archive_one(archives, slack, regular, jobs))
    assert archives.get(intake)["status"] == "STORED"
    assert regular.uploads == slack.downloads == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "회의.m4a"},
        {"parents": ["elsewhere"]},
        {"trashed": True},
        {"size": "999999999"},
        {"appProperties": {"dispatch_intake": "existing"}},
    ],
)
def test_other_folder_audio_trash_oversize_and_slack_archive_are_not_enqueued(
    watch, changes, monkeypatch
):
    monkeypatch.setattr("members.myeongseok.src.audio_config.enabled", lambda: False)
    archives, api, jobs = watch
    jobs.poll()
    api.files = [file(**changes)]
    poll(jobs)
    with archives.store.connect() as db:
        assert db.execute("SELECT count(*) FROM drive_inputs").fetchone()[0] == 0


def test_enabled_audio_is_enqueued_with_separate_size_limit(watch, monkeypatch):
    monkeypatch.setattr("members.myeongseok.src.audio_config.enabled", lambda: True)
    archives, api, jobs = watch
    jobs.poll()
    api.files = [file(name="virtual.m4a", size="9000000")]
    poll(jobs)
    with archives.store.connect() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM slack_intakes WHERE file_id LIKE 'drive:%'"
            ).fetchone()[0]
            == 1
        )


def test_file_changed_after_receipt_is_blocked(watch):
    archives, api, jobs = watch
    jobs.poll()
    api.files = [file()]
    poll(jobs)
    with archives.store.connect() as db:
        intake = db.execute("SELECT intake FROM drive_inputs").fetchone()[0]
    api.files[0]["md5Checksum"] = "changed"
    with pytest.raises(DriveFailure):
        jobs.metadata(intake)


def test_failure_stops_after_four_attempts_and_new_restart_does_not_reset(watch):
    archives, api, jobs = watch
    api.fail = True
    for _ in range(6):
        assert not poll(jobs)
    assert len(api.calls) == 4
    assert not poll(DriveWatch(archives.intakes, api))
    assert len(api.calls) == 4
